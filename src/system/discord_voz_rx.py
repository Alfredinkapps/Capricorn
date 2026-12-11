"""
Recepção e decodificação de voz na call do Discord (RTP AEAD + DAVE E2EE + Opus -> PCM 16 kHz mono).

Permite que a Capri ouça e compreenda os participantes em uma call do Discord usando:
- VoiceConnectionState.add_socket_listener(...) do discord.py 2.7+
- Decifração de transporte aead_xchacha20_poly1305_rtpsize (PyNaCl) / aead_aes256_gcm_rtpsize
- Decifração E2EE por usuário via davey.DaveSession.decrypt(...)
- Decodificação Opus por usuário (discord.opus.Decoder) + downsampling 48 kHz estéreo -> 16 kHz mono
- Segmentação VAD por participante com pré-buffer para não cortar o início da fala ("Capri...").
"""
from __future__ import annotations

import time
import struct
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from core.logger import obter_logger

log = obter_logger("discord.voz_rx")

try:
    import nacl.secret as _nacl_secret
    NACL_DISPONIVEL = True
except ImportError:
    _nacl_secret = None
    NACL_DISPONIVEL = False

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
except ImportError:
    _AESGCM = None

try:
    import davey as _davey
except ImportError:
    _davey = None

try:
    import discord as _discord
except ImportError:
    _discord = None

_QUADRO_SILENCIO_OPUS = b"\xf8\xff\xfe"


def pcm48k_estereo_para_16k_mono(pcm_bytes: bytes) -> np.ndarray:
    """Converte PCM int16 48 kHz estéreo (padrão Opus do Discord) para 16 kHz mono (Vosk)."""
    if not pcm_bytes:
        return np.empty(0, dtype=np.int16)
    arr = np.frombuffer(pcm_bytes, dtype=np.int16)
    pares = (len(arr) // 2) * 2
    if pares == 0:
        return np.empty(0, dtype=np.int16)
    estereo = arr[:pares].reshape(-1, 2)
    mono_48k = (estereo[:, 0].astype(np.int32) + estereo[:, 1].astype(np.int32)) >> 1
    n3 = (len(mono_48k) // 3) * 3
    if n3 == 0:
        return np.empty(0, dtype=np.int16)
    # Filtro média 3:1 (48000 / 3 = 16000 Hz exatos)
    return (mono_48k[:n3].reshape(-1, 3).sum(axis=1) // 3).astype(np.int16)


def normalizar_pcm_16k(quadros: list[np.ndarray]) -> bytes:
    """Concatena quadros 16 kHz int16 e aplica ganho suave para melhorar o reconhecimento no Vosk."""
    if not quadros:
        return b""
    gravacao = np.concatenate(quadros, axis=0).astype(np.float32)
    pico_max = float(np.max(np.abs(gravacao))) if gravacao.size else 0.0
    if pico_max > 0.0:
        ganho = min(3.2, 24000.0 / pico_max)
        gravacao = np.clip(gravacao * ganho, -32768.0, 32767.0)
    return gravacao.astype(np.int16).tobytes()


class DecifradorRTPDiscord:
    """Decifra pacotes UDP RTP recebidos do servidor de voz do Discord."""

    def __init__(self) -> None:
        self._chave_cache: bytes = b""
        self._aead_xchacha: Any = None
        self._aead_aes: Any = None
        self._secret_box: Any = None

    def _garantir_cifras(self, chave: bytes) -> None:
        if chave == self._chave_cache:
            return
        self._chave_cache = chave
        self._aead_xchacha = _nacl_secret.Aead(chave) if (NACL_DISPONIVEL and _nacl_secret) else None
        self._secret_box = _nacl_secret.SecretBox(chave) if (NACL_DISPONIVEL and _nacl_secret) else None
        self._aead_aes = _AESGCM(chave) if _AESGCM is not None else None

    def decifrar_pacote(self, pkt: bytes, secret_key: bytes, mode: str) -> tuple[int, bytes] | None:
        """
        Retorna (ssrc, payload_opus_ou_dave) se for um pacote RTP de áudio válido;
        retorna None para pacotes RTCP, keepalive ou inválidos.
        """
        if len(pkt) < 20:
            return None
        # RTP versão 2 e payload type 0x78 (120 = Opus no Discord; filtra RTCP 200-207)
        if (pkt[0] >> 6) != 2 or (pkt[1] & 0x7F) != 0x78:
            return None

        csrc_count = pkt[0] & 0x0F
        has_ext = bool(pkt[0] & 0x10)
        has_pad = bool(pkt[0] & 0x20)
        ssrc = struct.unpack_from(">I", pkt, 8)[0]

        header_end = 12 + (4 * csrc_count)
        if len(pkt) <= header_end + 4:
            return None

        ext_payload_len = 0
        if has_ext:
            if len(pkt) < header_end + 4:
                return None
            ext_words = struct.unpack_from(">H", pkt, header_end + 2)[0]
            ext_payload_len = 4 * ext_words
            # Nos modos *_rtpsize, o preâmbulo de 4 bytes da extensão fica em claro no AAD
            # e o corpo da extensão (4 * ext_words bytes) vem cifrado dentro do payload.
            if mode.endswith("_rtpsize"):
                header_end += 4

        self._garantir_cifras(secret_key)

        try:
            if mode == "aead_xchacha20_poly1305_rtpsize":
                if self._aead_xchacha is None or len(pkt) < header_end + 20:
                    return None
                nonce = pkt[-4:] + (b"\x00" * 20)
                aad = pkt[:header_end]
                ciphertext = pkt[header_end:-4]
                plaintext = self._aead_xchacha.decrypt(ciphertext, aad=aad, nonce=nonce)
            elif mode == "aead_aes256_gcm_rtpsize":
                if self._aead_aes is None or len(pkt) < header_end + 20:
                    return None
                nonce = pkt[-4:] + (b"\x00" * 8)
                aad = pkt[:header_end]
                ciphertext = pkt[header_end:-4]
                plaintext = self._aead_aes.decrypt(nonce, ciphertext, aad)
            elif mode == "xsalsa20_poly1305_lite":
                if self._secret_box is None or len(pkt) < header_end + 20:
                    return None
                nonce = pkt[-4:] + (b"\x00" * 20)
                plaintext = self._secret_box.decrypt(pkt[header_end:-4], nonce)
                if has_ext and len(plaintext) >= 4:
                    ext_words = struct.unpack_from(">H", plaintext, 2)[0]
                    ext_payload_len = 4 + 4 * ext_words
            elif mode == "xsalsa20_poly1305_suffix":
                if self._secret_box is None or len(pkt) < header_end + 40:
                    return None
                nonce = pkt[-24:]
                plaintext = self._secret_box.decrypt(pkt[header_end:-24], nonce)
                if has_ext and len(plaintext) >= 4:
                    ext_words = struct.unpack_from(">H", plaintext, 2)[0]
                    ext_payload_len = 4 + 4 * ext_words
            elif mode == "xsalsa20_poly1305":
                if self._secret_box is None or len(pkt) < header_end + 16:
                    return None
                nonce = pkt[:12] + (b"\x00" * 12)
                plaintext = self._secret_box.decrypt(pkt[header_end:], nonce)
                if has_ext and len(plaintext) >= 4:
                    ext_words = struct.unpack_from(">H", plaintext, 2)[0]
                    ext_payload_len = 4 + 4 * ext_words
            else:
                return None
        except Exception:
            return None

        if ext_payload_len > 0:
            if len(plaintext) <= ext_payload_len:
                return None
            plaintext = plaintext[ext_payload_len:]

        if has_pad and plaintext:
            pad_len = plaintext[-1]
            if 0 < pad_len <= len(plaintext):
                plaintext = plaintext[:-pad_len]

        if not plaintext or plaintext == _QUADRO_SILENCIO_OPUS:
            return None

        return ssrc, plaintext


@dataclass
class _BufferUsuario:
    pre_buffer: deque[np.ndarray] = field(default_factory=lambda: deque(maxlen=10))
    quadros: list[np.ndarray] = field(default_factory=list)
    falando: bool = False
    inicio_fala_ts: float = 0.0
    ultimo_som_ts: float = 0.0


class EscutadorVozCall:
    """
    Escuta pacotes de áudio recebidos de um VoiceClient (por servidor), decifra RTP + DAVE,
    decodifica Opus por usuário e segmenta falas completas prontas para STT (16 kHz mono).
    """

    def __init__(
        self,
        vc: Any,
        bot_user_id: int,
        deve_ignorar_fn: Callable[[], bool] | None = None,
        limiar_voz: int = 340,
        silencio_fim_s: float = 1.05,
        duracao_max_s: float = 11.0,
    ) -> None:
        self.vc = vc
        self.bot_user_id = int(bot_user_id or 0)
        self._deve_ignorar_fn = deve_ignorar_fn
        self.limiar_voz = max(120, int(limiar_voz))
        self.silencio_fim_s = float(silencio_fim_s)
        self.duracao_max_s = float(duracao_max_s)

        self._ativo = False
        self._lock = threading.Lock()
        self._decifrador = DecifradorRTPDiscord()
        self._decoders: dict[int, Any] = {}
        self._buffers: dict[int, _BufferUsuario] = {}
        self._pausar_ate_ts = 0.0
        self._erros_dave = 0
        self._ultimo_log_erro_dave = 0.0
        self._pacotes_ok = 0

    @property
    def ativo(self) -> bool:
        return self._ativo

    @property
    def pacotes_decodificados(self) -> int:
        return self._pacotes_ok

    def pausar_temporariamente(self, segundos: float = 0.5) -> None:
        self._pausar_ate_ts = max(self._pausar_ate_ts, time.time() + max(0.0, segundos))

    def iniciar(self) -> bool:
        if self._ativo:
            return True
        if not NACL_DISPONIVEL or _discord is None or not hasattr(_discord.opus, "Decoder"):
            log.warning("[Discord VozRX] PyNaCl ou discord.opus.Decoder indisponível.")
            return False
        conn = getattr(self.vc, "_connection", None)
        if conn is None or not hasattr(conn, "add_socket_listener"):
            log.warning("[Discord VozRX] VoiceConnectionState não suporta add_socket_listener.")
            return False

        # Garante que a libopus esteja carregada antes de criar decoders na thread do socket
        try:
            if not _discord.opus.is_loaded():
                _discord.opus.Decoder()
        except Exception as e:
            log.warning("[Discord VozRX] Falha ao carregar libopus: %s", e)
            return False

        self._ativo = True
        conn.add_socket_listener(self._ao_receber_udp)
        log.info("[Discord VozRX] Escuta na call iniciada (guild=%s).", getattr(self.vc.guild, "name", "?"))
        return True

    def parar(self) -> None:
        if not self._ativo:
            return
        self._ativo = False
        conn = getattr(self.vc, "_connection", None)
        if conn is not None and hasattr(conn, "remove_socket_listener"):
            try:
                conn.remove_socket_listener(self._ao_receber_udp)
            except Exception:
                pass
        with self._lock:
            self._buffers.clear()
            self._decoders.clear()
        log.info("[Discord VozRX] Escuta na call encerrada.")

    def _obter_decoder(self, user_id: int) -> Any | None:
        dec = self._decoders.get(user_id)
        if dec is None and _discord is not None:
            try:
                dec = _discord.opus.Decoder()
                self._decoders[user_id] = dec
            except Exception as e:
                log.warning("[Discord VozRX] Erro criando Opus Decoder: %s", e)
                return None
        return dec

    def _ao_receber_udp(self, pkt: bytes) -> None:
        if not self._ativo:
            return
        agora = time.time()
        if agora < self._pausar_ate_ts:
            return
        if self._deve_ignorar_fn is not None:
            try:
                if self._deve_ignorar_fn():
                    return
            except Exception:
                pass

        conn = getattr(self.vc, "_connection", None)
        if conn is None:
            return
        secret_key_raw = getattr(conn, "secret_key", None)
        mode = getattr(conn, "mode", None)
        if not secret_key_raw or not isinstance(mode, str):
            return

        res = self._decifrador.decifrar_pacote(pkt, bytes(secret_key_raw), mode)
        if res is None:
            return
        ssrc, payload = res

        ssrc_map: dict[int, int] = getattr(conn, "_capri_ssrc_map", {})
        user_id = ssrc_map.get(ssrc, 0)
        if not user_id or user_id == self.bot_user_id:
            return

        # Camada E2EE DAVE (quando a call usa protocolo DAVE v1+)
        dave_v = int(getattr(conn, "dave_protocol_version", 0) or 0)
        ds = getattr(conn, "dave_session", None)
        if dave_v > 0 and ds is not None and _davey is not None:
            try:
                payload = ds.decrypt(user_id, _davey.MediaType.audio, payload)
            except Exception as e:
                self._erros_dave += 1
                if agora - self._ultimo_log_erro_dave >= 10.0:
                    self._ultimo_log_erro_dave = agora
                    log.debug(
                        "[Discord VozRX] Pacote DAVE não decifrado (user=%d, total_erros=%d): %s",
                        user_id,
                        self._erros_dave,
                        e,
                    )
                return

        if not payload or payload == _QUADRO_SILENCIO_OPUS:
            return

        dec = self._obter_decoder(user_id)
        if dec is None:
            return

        try:
            pcm_48k = dec.decode(payload, fec=False)
        except Exception:
            return

        mono_16k = pcm48k_estereo_para_16k_mono(pcm_48k)
        if mono_16k.size == 0:
            return

        self._pacotes_ok += 1
        pico = int(np.max(np.abs(mono_16k)))

        with self._lock:
            buf = self._buffers.get(user_id)
            if buf is None:
                buf = _BufferUsuario()
                self._buffers[user_id] = buf

            if not buf.falando:
                buf.pre_buffer.append(mono_16k)
                if pico >= self.limiar_voz:
                    buf.falando = True
                    buf.inicio_fala_ts = agora
                    buf.ultimo_som_ts = agora
                    buf.quadros.extend(buf.pre_buffer)
                    buf.pre_buffer.clear()
            else:
                if len(buf.quadros) < 600:  # ~12s máximo em 20ms/quadro
                    buf.quadros.append(mono_16k)
                if pico >= self.limiar_voz:
                    buf.ultimo_som_ts = agora

    def coletar_falas_prontas(self) -> list[tuple[int, bytes]]:
        """Retorna [(user_id, bytes_pcm_16k), ...] para usuários que terminaram uma frase."""
        prontas: list[tuple[int, bytes]] = []
        agora = time.time()

        with self._lock:
            for user_id, buf in list(self._buffers.items()):
                if not buf.falando or not buf.quadros:
                    continue
                tempo_silencio = agora - buf.ultimo_som_ts
                duracao_fala = agora - buf.inicio_fala_ts
                if tempo_silencio >= self.silencio_fim_s or duracao_fala >= self.duracao_max_s:
                    quadros = buf.quadros
                    buf.quadros = []
                    buf.falando = False
                    buf.inicio_fala_ts = 0.0
                    buf.ultimo_som_ts = 0.0
                    # Ignora ruídos/cliques muito curtos (< ~0.32s = 16 quadros de 20ms)
                    if len(quadros) >= 16:
                        bytes_pcm = normalizar_pcm_16k(quadros)
                        if bytes_pcm:
                            prontas.append((user_id, bytes_pcm))

        return prontas

    def obter_resumo_status(self) -> dict[str, Any]:
        conn = getattr(self.vc, "_connection", None)
        ssrc_map = getattr(conn, "_capri_ssrc_map", {}) if conn is not None else {}
        return {
            "ativo": self._ativo,
            "pacotes_ok": self._pacotes_ok,
            "erros_dave": self._erros_dave,
            "usuarios_mapeados": len(ssrc_map),
        }
