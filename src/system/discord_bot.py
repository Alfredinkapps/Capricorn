import os
import re
import json
import time
import math
import array
import shutil
import struct
import inspect
import logging
import asyncio
import threading
import subprocess
from collections import deque
from typing import Any

from core.config import PASTA_CACHE, PASTA_DATA, PASTA_PROJETO, carregar_configuracoes
from core.logger import obter_logger
from ai.cerebro import responder_mensagem_discord
from audio.comandos import extrair_comando_apos_nome, normalizar_frase, remover_acentos

log = obter_logger("discord")

discord: Any = None
commands: Any = None
try:
    import discord as _discord_mod
    from discord.ext import commands as _commands_mod
    discord = _discord_mod
    commands = _commands_mod
    DISCORD_DISPONIVEL = True
except ImportError:
    DISCORD_DISPONIVEL = False

davey: Any = None
try:
    import davey as _davey_mod
    davey = _davey_mod
    DAVEY_DISPONIVEL = True
except ImportError:
    DAVEY_DISPONIVEL = False

yt_dlp: Any = None
try:
    import yt_dlp as _yt_dlp_mod
    yt_dlp = _yt_dlp_mod
    YTDLP_DISPONIVEL = True
except ImportError:
    YTDLP_DISPONIVEL = False

edge_tts: Any = None
try:
    import edge_tts as _edge_tts_mod
    edge_tts = _edge_tts_mod
except ImportError:
    edge_tts = None

try:
    from audio.voz import VOZ_FALLBACK, gerar_voz_fish_audio, transcrever_offline_vosk
except Exception as e:
    log.warning("Módulo de voz indisponível para TTS/STT do Discord: %s", e)
    VOZ_FALLBACK = "pt-BR-FranciscaNeural"
    gerar_voz_fish_audio = None
    transcrever_offline_vosk = None

try:
    from system.discord_voz_rx import EscutadorVozCall
except Exception as e:
    log.warning("Módulo de escuta de call indisponível (system.discord_voz_rx): %s", e)
    EscutadorVozCall = None

YDL_OPTS_BUSCA: Any = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_BEFORE_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTS = "-vn"
PASTA_CACHE_DISCORD_TTS = os.path.join(PASTA_CACHE, "discord_tts")
ARQUIVO_CONTATOS_DISCORD = os.path.join(PASTA_DATA, "discord_contatos.json")

_REGEX_BLOCO_CODIGO = re.compile(r"```.*?```", flags=re.DOTALL)
_REGEX_URL = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_REGEX_MENCAO_EMOJI = re.compile(r"<a?:[a-zA-Z0-9_]+:\d+>|<[@#][!&]?\d+>")
_REGEX_MARKDOWN = re.compile(r"[*_`#~>|]+")
_REGEX_ESPACOS = re.compile(r"\s+")
_REGEX_ID_MENCAO = re.compile(r"^(?:<[@#][!&]?)?(\d{15,22})>?$")

_PATCH_DAVE_APLICADO = False
_CONTADOR_TTS = 0
_LOCK_CONTADOR_TTS = threading.Lock()


# =====================================================================
# 1. COMPATIBILIDADE DAVE (discord.py 2.7.1 + davey 0.2.0+) & MAPA SSRC
# =====================================================================
def _atualizar_mapa_ssrc(state: Any, op: int, data: dict[str, Any], ws_cls: Any) -> None:
    """Mantém state._capri_ssrc_map[ssrc] = user_id a partir dos pacotes SPEAKING/CLIENT_CONNECT."""
    if op == ws_cls.SPEAKING:
        uid = _parse_int_seguro(data.get("user_id"))
        ssrc = _parse_int_seguro(data.get("ssrc"))
        if uid and ssrc:
            mapa = getattr(state, "_capri_ssrc_map", None)
            if mapa is None:
                mapa = {}
                state._capri_ssrc_map = mapa
            mapa[ssrc] = uid
    elif op == ws_cls.CLIENT_CONNECT:
        uid = _parse_int_seguro(data.get("user_id"))
        ssrc = _parse_int_seguro(data.get("audio_ssrc"))
        if uid and ssrc:
            mapa = getattr(state, "_capri_ssrc_map", None)
            if mapa is None:
                mapa = {}
                state._capri_ssrc_map = mapa
            mapa[ssrc] = uid
    elif op == ws_cls.CLIENT_DISCONNECT:
        uid = _parse_int_seguro(data.get("user_id"))
        mapa = getattr(state, "_capri_ssrc_map", None)
        if uid and isinstance(mapa, dict):
            for k in [k for k, v in mapa.items() if v == uid]:
                mapa.pop(k, None)


def _aplicar_patch_davey_02() -> bool:
    """
    Corrige a incompatibilidade entre discord.py 2.7.1 e davey 0.2.0+ e registra
    o mapeamento ssrc -> user_id para escuta de participantes na call.

    No davey 0.2.0+, process_commit() e process_welcome() não ativam as chaves
    automaticamente: é obrigatório chamar prepare_transition(transition_id, version)
    após commit/welcome e execute_transition(transition_id) no op=22 (ou na
    transição 0). Sem isso, DaveSession.ready e can_encrypt permanecem False e o
    bot fica mudo na call mesmo com o anel verde aceso.
    """
    global _PATCH_DAVE_APLICADO
    if _PATCH_DAVE_APLICADO:
        return True
    if not DISCORD_DISPONIVEL or discord is None:
        return False

    try:
        from discord.gateway import DiscordVoiceWebSocket, VoiceKeepAliveHandler
        from discord.voice_state import VoiceConnectionState
    except Exception as e:
        log.warning("[Discord DAVE] Não foi possível importar internals do discord.py: %s", e)
        return False

    if getattr(VoiceConnectionState, "_capri_davey02_patched", False):
        _PATCH_DAVE_APLICADO = True
        return True

    # Mesmo se o discord.py já tiver suporte nativo ao davey 0.2+, garantimos a captura do mapa SSRC
    precisa_patch_dave = False
    if DAVEY_DISPONIVEL and davey is not None:
        dave_cls = getattr(davey, "DaveSession", None)
        if dave_cls is not None and hasattr(dave_cls, "prepare_transition") and hasattr(dave_cls, "execute_transition"):
            precisa_patch_dave = True
            try:
                src_bin = inspect.getsource(DiscordVoiceWebSocket.received_binary_message)
                if "prepare_transition" in src_bin:
                    precisa_patch_dave = False
            except Exception:
                pass

    if not precisa_patch_dave:
        orig_recv_msg = DiscordVoiceWebSocket.received_message

        async def _received_message_ssrc_only(self: Any, msg: dict[str, Any]) -> None:
            _atualizar_mapa_ssrc(self._connection, msg.get("op", -1), msg.get("d") or {}, DiscordVoiceWebSocket)
            await orig_recv_msg(self, msg)

        DiscordVoiceWebSocket.received_message = _received_message_ssrc_only  # type: ignore[method-assign]
        VoiceConnectionState._capri_davey02_patched = True  # type: ignore[attr-defined]
        log.info("[Discord DAVE] discord.py já tem suporte nativo; ativado apenas rastreamento SSRC.")
        return False

    @property
    def _can_encrypt_patched(self: Any) -> bool:
        ds = self.dave_session
        if self.dave_protocol_version == 0 or ds is None:
            return False
        return bool(ds.ready and getattr(ds, "can_encrypt", True))

    async def _execute_transition_patched(self: Any, transition_id: int) -> None:
        if transition_id not in self.dave_pending_transitions:
            log.debug("[Discord DAVE] Transição %d ignorada (não estava pendente).", transition_id)
            return

        old_version = self.dave_protocol_version
        self.dave_protocol_version = self.dave_pending_transitions.pop(transition_id)

        ds = self.dave_session
        if ds is not None and hasattr(ds, "execute_transition"):
            try:
                executada = ds.execute_transition(transition_id)
                log.info(
                    "[Discord DAVE] execute_transition(tid=%d) -> %s | v=%d | ready=%s | can_encrypt=%s",
                    transition_id,
                    executada,
                    self.dave_protocol_version,
                    ds.ready,
                    getattr(ds, "can_encrypt", None),
                )
            except Exception as e:
                log.warning("[Discord DAVE] Erro em execute_transition(%d): %s", transition_id, e)

        if old_version != self.dave_protocol_version and self.dave_protocol_version == 0:
            self.dave_downgraded = True
            log.debug("[Discord DAVE] Sessão rebaixada para protocolo 0.")
        elif transition_id > 0 and self.dave_downgraded:
            self.dave_downgraded = False
            if ds is not None:
                ds.set_passthrough_mode(True, 10)
            log.debug("[Discord DAVE] Sessão promovida novamente para DAVE v%d.", self.dave_protocol_version)

    async def _received_message_patched(self: Any, msg: dict[str, Any]) -> None:
        op = msg["op"]
        data = msg["d"]
        self.seq_ack = msg.get("seq", self.seq_ack)
        state = self._connection

        if isinstance(data, dict):
            _atualizar_mapa_ssrc(state, op, data, DiscordVoiceWebSocket)

        if op == self.READY:
            await self.initial_connection(data)
        elif op == self.HEARTBEAT_ACK:
            if self._keep_alive:
                self._keep_alive.ack()
        elif op == self.RESUMED:
            log.debug("[Discord DAVE] Voice RESUME concluído.")
        elif op == self.SESSION_DESCRIPTION:
            state.mode = data["mode"]
            await self.load_secret_key(data)
            state.dave_protocol_version = data["dave_protocol_version"]
            if data["dave_protocol_version"] > 0:
                await state.reinit_dave_session()
        elif op == self.HELLO:
            interval = data["heartbeat_interval"] / 1000.0
            self._keep_alive = VoiceKeepAliveHandler(ws=self, interval=min(interval, 5.0))
            self._keep_alive.start()
        elif op == self.DAVE_PREPARE_EPOCH:
            if data.get("epoch") == 1:
                state.dave_protocol_version = data["protocol_version"]
                await state.reinit_dave_session()
        elif state.dave_session is not None:
            if op == self.DAVE_PREPARE_TRANSITION:
                tid = int(data["transition_id"])
                pv = int(data["protocol_version"])
                state.dave_pending_transitions[tid] = pv
                try:
                    state.dave_session.prepare_transition(tid, pv)
                except Exception as e:
                    log.warning("[Discord DAVE] Erro em prepare_transition(op=21, tid=%d, v=%d): %s", tid, pv, e)
                if tid == 0:
                    await state._execute_transition(tid)
                else:
                    if pv == 0:
                        state.dave_session.set_passthrough_mode(True, 120)
                    await self.send_transition_ready(tid)
            elif op == self.DAVE_EXECUTE_TRANSITION:
                await state._execute_transition(int(data["transition_id"]))

        await self._hook(self, msg)

    async def _received_binary_message_patched(self: Any, msg: bytes) -> None:
        if len(msg) < 3:
            return
        self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
        op = msg[2]
        state = self._connection
        ds = state.dave_session
        if ds is None:
            return

        if op == self.MLS_EXTERNAL_SENDER:
            ds.set_external_sender(msg[3:])
            log.debug("[Discord DAVE] External sender MLS configurado.")
        elif op == self.MLS_PROPOSALS:
            optype = msg[3]
            result = ds.process_proposals(
                davey.ProposalsOperationType.append if optype == 0 else davey.ProposalsOperationType.revoke,
                msg[4:],
            )
            if isinstance(result, davey.CommitWelcome):
                await self.send_binary(
                    DiscordVoiceWebSocket.MLS_COMMIT_WELCOME,
                    result.commit + result.welcome if result.welcome else result.commit,
                )
        elif op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                deve_preparar = ds.process_commit(msg[5:])
                if deve_preparar is not False:
                    ds.prepare_transition(transition_id, state.dave_protocol_version)
                    if transition_id == 0:
                        if not ds.ready:
                            ds.execute_transition(0)
                        log.info(
                            "[Discord DAVE] Commit MLS tid=0 pronto | v=%d | ready=%s | can_encrypt=%s",
                            state.dave_protocol_version,
                            ds.ready,
                            getattr(ds, "can_encrypt", None),
                        )
                    else:
                        state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                        await self.send_transition_ready(transition_id)
                else:
                    log.debug("[Discord DAVE] Commit MLS tid=%d ignorado (aguardando grupo/welcome).", transition_id)
            except Exception as e:
                log.warning("[Discord DAVE] Falha no commit MLS tid=%d (%s); recuperando...", transition_id, e)
                await state._recover_from_invalid_commit(transition_id)
        elif op == self.MLS_WELCOME:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                ds.process_welcome(msg[5:])
                ds.prepare_transition(transition_id, state.dave_protocol_version)
                if transition_id == 0:
                    if not ds.ready:
                        ds.execute_transition(0)
                    log.info(
                        "[Discord DAVE] Welcome MLS tid=0 pronto | v=%d | ready=%s | can_encrypt=%s",
                        state.dave_protocol_version,
                        ds.ready,
                        getattr(ds, "can_encrypt", None),
                    )
                else:
                    state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                    await self.send_transition_ready(transition_id)
            except Exception as e:
                log.warning("[Discord DAVE] Falha no welcome MLS tid=%d (%s); recuperando...", transition_id, e)
                await state._recover_from_invalid_commit(transition_id)

    VoiceConnectionState.can_encrypt = _can_encrypt_patched  # type: ignore[assignment]
    VoiceConnectionState._execute_transition = _execute_transition_patched  # type: ignore[method-assign]
    DiscordVoiceWebSocket.received_message = _received_message_patched  # type: ignore[method-assign]
    DiscordVoiceWebSocket.received_binary_message = _received_binary_message_patched  # type: ignore[method-assign]
    VoiceConnectionState._capri_davey02_patched = True  # type: ignore[attr-defined]
    _PATCH_DAVE_APLICADO = True
    log.info(
        "[Discord DAVE] Patch de compatibilidade aplicado (discord.py %s + davey %s).",
        getattr(discord, "__version__", "?"),
        getattr(davey, "__version__", "?"),
    )
    return True


# =====================================================================
# 2. UTILITÁRIOS DE ÁUDIO, YOUTUBE, TTS E CONTATOS LOCAIS
# =====================================================================
def _localizar_ffmpeg() -> str:
    candidato_bin = os.path.join(PASTA_PROJETO, "bin", "ffmpeg.exe")
    if os.path.isfile(candidato_bin):
        return candidato_bin
    encontrado = shutil.which("ffmpeg")
    return encontrado or "ffmpeg"


def _extrair_faixa_youtube(consulta: str) -> dict[str, str] | None:
    """Resolve título, webpage_url e stream de áudio direto (sem baixar arquivo)."""
    if not YTDLP_DISPONIVEL or yt_dlp is None:
        return None
    with yt_dlp.YoutubeDL(YDL_OPTS_BUSCA) as ydl:
        info = ydl.extract_info(consulta, download=False)
        if not info:
            return None
        if "entries" in info:
            entradas = [e for e in (info.get("entries") or []) if e]
            if not entradas:
                return None
            info = entradas[0]
        stream_url = str(info.get("url") or "").strip()
        if not stream_url:
            return None
        return {
            "titulo": str(info.get("title") or consulta).strip(),
            "webpage_url": str(info.get("webpage_url") or consulta).strip(),
            "stream_url": stream_url,
            "extraido_em": str(time.time()),
        }


def _parse_int_seguro(valor: Any) -> int:
    try:
        limpo = str(valor or "").strip()
        return int(limpo) if limpo.isdigit() else 0
    except Exception:
        return 0


def _norm_nome(texto: str) -> str:
    return _REGEX_ESPACOS.sub(" ", remover_acentos((texto or "").lower())).strip(" @#.,!?;:\"'")


def _limpar_texto_para_call(texto: str, max_chars: int = 520) -> str:
    """Limpa Markdown, código e links para leitura natural da Capri na call."""
    bruto = (texto or "").strip()
    if not bruto:
        return ""
    tem_codigo = "```" in bruto
    sem_cod = _REGEX_BLOCO_CODIGO.sub(" Enviei o código no chat. ", bruto)
    sem_url = _REGEX_URL.sub("", sem_cod)
    sem_mencao = _REGEX_MENCAO_EMOJI.sub("", sem_url)
    limpo = _REGEX_MARKDOWN.sub("", sem_mencao)
    limpo = _REGEX_ESPACOS.sub(" ", limpo).strip()
    if not limpo and tem_codigo:
        limpo = "Enviei o código pronto no chat."
    if len(limpo) > max_chars:
        corte = limpo[:max_chars]
        ultimo_ponto = max(corte.rfind("."), corte.rfind("!"), corte.rfind("?"))
        if ultimo_ponto >= int(max_chars * 0.55):
            limpo = corte[: ultimo_ponto + 1].strip()
        else:
            limpo = corte.rsplit(" ", 1)[0].strip() + "..."
    return limpo


def _proximo_caminho_tts_discord(guild_id: int) -> str:
    global _CONTADOR_TTS
    os.makedirs(PASTA_CACHE_DISCORD_TTS, exist_ok=True)
    with _LOCK_CONTADOR_TTS:
        _CONTADOR_TTS += 1
        seq = _CONTADOR_TTS
    return os.path.join(PASTA_CACHE_DISCORD_TTS, f"fala_{guild_id}_{int(time.time() * 1000)}_{seq}.mp3")


def _limpar_cache_tts_discord() -> None:
    if not os.path.isdir(PASTA_CACHE_DISCORD_TTS):
        return
    for nome in os.listdir(PASTA_CACHE_DISCORD_TTS):
        if nome.lower().endswith(".mp3"):
            try:
                os.remove(os.path.join(PASTA_CACHE_DISCORD_TTS, nome))
            except OSError:
                pass


def _remover_arquivo_silencioso(caminho: str) -> None:
    if not caminho:
        return
    try:
        if os.path.exists(caminho):
            os.remove(caminho)
    except OSError:
        pass


class _AgendaContatosDiscord:
    """Cache 100% local (data/discord_contatos.json) de usuários vistos pelo bot."""

    def __init__(self, caminho: str = ARQUIVO_CONTATOS_DISCORD) -> None:
        self.caminho = caminho
        self._lock = threading.Lock()
        self.contatos: dict[str, dict[str, Any]] = {}
        self._carregar()

    def _carregar(self) -> None:
        try:
            if os.path.exists(self.caminho):
                with open(self.caminho, "r", encoding="utf-8") as f:
                    dados = json.load(f)
                if isinstance(dados, dict):
                    self.contatos = dados
        except Exception as e:
            log.debug("Aviso ao carregar discord_contatos.json: %s", e)

    def _salvar_unlocked(self) -> None:
        tmp = f"{self.caminho}.tmp"
        try:
            os.makedirs(os.path.dirname(self.caminho), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.contatos, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.caminho)
        except Exception as e:
            log.debug("Aviso ao salvar discord_contatos.json: %s", e)

    def registrar_usuario(self, usuario: Any, salvar: bool = True) -> None:
        if usuario is None or getattr(usuario, "bot", False):
            return
        uid = int(getattr(usuario, "id", 0) or 0)
        if not uid:
            return
        chave = str(uid)
        novo = {
            "id": uid,
            "name": str(getattr(usuario, "name", "") or "").strip(),
            "global_name": str(getattr(usuario, "global_name", "") or "").strip(),
            "display_name": str(getattr(usuario, "display_name", "") or "").strip(),
        }
        with self._lock:
            antigo = self.contatos.get(chave)
            if antigo == novo:
                return
            self.contatos[chave] = novo
            if salvar:
                self._salvar_unlocked()

    def registrar_lote(self, usuarios: list[Any]) -> None:
        alterou = False
        with self._lock:
            for usuario in usuarios:
                if usuario is None or getattr(usuario, "bot", False):
                    continue
                uid = int(getattr(usuario, "id", 0) or 0)
                if not uid:
                    continue
                chave = str(uid)
                novo = {
                    "id": uid,
                    "name": str(getattr(usuario, "name", "") or "").strip(),
                    "global_name": str(getattr(usuario, "global_name", "") or "").strip(),
                    "display_name": str(getattr(usuario, "display_name", "") or "").strip(),
                }
                if self.contatos.get(chave) != novo:
                    self.contatos[chave] = novo
                    alterou = True
            if alterou:
                self._salvar_unlocked()

    def listar_todos(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self.contatos.values()]


# =====================================================================
# 3. GERENCIADOR DO BOT DISCORD (CHAT + MÚSICA + VOZ BI-DIRECIONAL + DM)
# =====================================================================
class GerenciadorBotDiscord:
    """Executa o bot da Capri no Discord em uma thread asyncio isolada (daemon=True)."""

    def __init__(self, hud: Any, estado_compartilhado: dict[str, Any], lock_execucao: threading.Lock):
        self.hud = hud
        self.estado = estado_compartilhado
        self.lock_execucao = lock_execucao

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bot: Any = None
        self._rodando = False
        self._ffmpeg = _localizar_ffmpeg()
        self._agenda = _AgendaContatosDiscord()

        self._historicos_canal: dict[int, list[dict[str, str]]] = {}
        self._filas_musica: dict[int, deque[dict[str, str]]] = {}
        self._tocando_agora: dict[int, str] = {}
        self._filas_fala: dict[int, deque[str]] = {}
        self._falando_agora: dict[int, bool] = {}
        self._voz_auto_guild: dict[int, bool] = {}
        self._modo_escuta_guild: dict[int, str] = {}  # "capri" | "livre" | "off"
        self._escutadores: dict[int, Any] = {}
        self._tasks_escuta: dict[int, asyncio.Task[Any]] = {}
        self._janela_dialogo_call: dict[tuple[int, int], float] = {}
        self._cooldown_recado: dict[int, float] = {}
        self._canal_texto_voz: dict[int, Any] = {}
        self._locks_voz: dict[int, asyncio.Lock] = {}

        self._coro_enfileirar_fala: Any = None
        self._coro_enviar_mensagem: Any = None
        self._coro_listar_contatos: Any = None

    def iniciar(self) -> None:
        if self._rodando:
            return
        if not DISCORD_DISPONIVEL:
            log.info("discord.py não instalado; bot Discord desativado.")
            return

        cfg = self.hud.config
        if not bool(cfg.get("discord_ativo", True)):
            log.info("Bot Discord desativado nas configurações.")
            return

        token = str(cfg.get("discord_bot_token", "")).strip()
        if not token:
            log.info("discord_bot_token vazio; bot Discord não iniciado.")
            return

        _aplicar_patch_davey_02()
        _limpar_cache_tts_discord()

        self._rodando = True
        self._thread = threading.Thread(
            target=self._executar_thread,
            args=(token,),
            name="CapriDiscordBot",
            daemon=True,
        )
        self._thread.start()

    def parar(self) -> None:
        self._rodando = False
        for esc in list(self._escutadores.values()):
            try:
                esc.parar()
            except Exception:
                pass
        self._escutadores.clear()

        if self._loop is not None and self._bot is not None:
            try:
                if not self._bot.is_closed():
                    fut = asyncio.run_coroutine_threadsafe(self._bot.close(), self._loop)
                    fut.result(timeout=2.0)
            except Exception as e:
                log.debug("Aviso ao encerrar bot Discord: %s", e)

    def falar_na_call(self, texto: str, guild_id: int = 0) -> tuple[bool, str]:
        """Dispara uma fala TTS da Capri na call ativa do Discord (thread-safe)."""
        if not self._rodando or self._loop is None or self._bot is None or self._coro_enfileirar_fala is None:
            return False, "Bot do Discord não está online."
        texto_limpo = _limpar_texto_para_call(texto)
        if not texto_limpo:
            return False, "Texto vazio para falar na call."

        async def _disparar() -> tuple[bool, str]:
            vcs = list(getattr(self._bot, "voice_clients", []) or [])
            vc_alvo = None
            for vc in vcs:
                if vc.is_connected() and (guild_id == 0 or getattr(vc.guild, "id", 0) == guild_id):
                    vc_alvo = vc
                    break
            if vc_alvo is None:
                return False, "A Capri não está conectada em nenhuma call do Discord."
            if self._tocando_agora.get(vc_alvo.guild.id):
                return False, "A Capri está tocando música na call no momento."
            ok = await self._coro_enfileirar_fala(vc_alvo.guild, texto_limpo)
            if ok:
                return True, f"Falando na call '{vc_alvo.channel.name}'."
            return False, "Não consegui sintetizar ou enviar a voz para a call."

        try:
            fut = asyncio.run_coroutine_threadsafe(_disparar(), self._loop)
            return fut.result(timeout=15.0)
        except Exception as e:
            log.warning("[Discord Voz] Falha em falar_na_call: %s", e)
            return False, f"Erro ao falar na call: {e}"

    def enviar_mensagem_para_destino(
        self,
        destinatario: str,
        mensagem: str,
        tipo: str = "usuario",
    ) -> tuple[bool, str]:
        """Envia mensagem (DM ou canal de servidor) pelo bot do Discord (thread-safe)."""
        if not self._rodando or self._loop is None or self._bot is None or self._coro_enviar_mensagem is None:
            return False, "Bot do Discord não está online."
        dest = (destinatario or "").strip()
        conteudo = (mensagem or "").strip()
        if not dest or not conteudo:
            return False, "Informe o destinatário e o texto da mensagem."

        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._coro_enviar_mensagem(dest, conteudo, tipo=tipo),
                self._loop,
            )
            return fut.result(timeout=15.0)
        except Exception as e:
            log.warning("[Discord Msg] Falha em enviar_mensagem_para_destino: %s", e)
            return False, f"Erro ao enviar mensagem no Discord: {e}"

    def listar_contatos(self, filtro: str = "") -> str:
        """Lista usuários e canais que o bot enxerga no Discord (thread-safe)."""
        if not self._rodando or self._loop is None or self._bot is None or self._coro_listar_contatos is None:
            return "Bot do Discord não está online."
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._coro_listar_contatos(filtro),
                self._loop,
            )
            return fut.result(timeout=8.0)
        except Exception as e:
            log.warning("[Discord Contatos] Falha ao listar contatos: %s", e)
            return f"Erro ao consultar contatos do Discord: {e}"

    def _executar_thread(self, token: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            # Tenta primeiro com intents.members=True (para listar/encontrar qualquer membro).
            # Se o usuário não ativou Server Members Intent no portal, faz fallback limpo para False.
            for tentar_members in (True, False):
                if not self._rodando:
                    break
                bot = self._construir_bot(usar_intent_members=tentar_members)
                self._bot = bot
                try:
                    loop.run_until_complete(bot.start(token))
                    break
                except Exception as e:
                    priv_cls = getattr(getattr(discord, "errors", None), "PrivilegedIntentsRequired", None)
                    if tentar_members and priv_cls is not None and isinstance(e, priv_cls):
                        log.warning(
                            "[Discord] Server Members Intent não habilitado no Developer Portal; "
                            "reconectando em modo compatível (contatos por cache/call/ID)."
                        )
                        try:
                            if not bot.is_closed():
                                loop.run_until_complete(bot.close())
                        except Exception:
                            pass
                        continue
                    raise
        except Exception as e:
            log.warning("Bot Discord encerrado com aviso: %s", e)
        finally:
            self._rodando = False
            for esc in list(self._escutadores.values()):
                try:
                    esc.parar()
                except Exception:
                    pass
            self._escutadores.clear()
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None
            self._bot = None
            self._coro_enfileirar_fala = None
            self._coro_enviar_mensagem = None
            self._coro_listar_contatos = None

    def _construir_bot(self, usar_intent_members: bool = True) -> Any:
        _aplicar_patch_davey_02()

        capri_root = logging.getLogger("capri")
        discord_logger = logging.getLogger("discord")
        discord_logger.setLevel(logging.WARNING)
        if not discord_logger.handlers and capri_root.handlers:
            for handler in capri_root.handlers:
                discord_logger.addHandler(handler)

        cfg = carregar_configuracoes()
        prefixo = str(cfg.get("discord_prefixo", "!") or "!").strip()
        dono_id = _parse_int_seguro(cfg.get("discord_dono_id"))
        canal_dedicado_id = _parse_int_seguro(cfg.get("discord_canal_id"))
        voz_auto_padrao = bool(cfg.get("discord_voz_call_auto", True))
        escuta_padrao = str(cfg.get("discord_escuta_call_padrao", "capri") or "capri").strip().lower()
        if escuta_padrao not in ("capri", "livre", "off"):
            escuta_padrao = "capri"

        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        intents.members = bool(usar_intent_members)

        bot = commands.Bot(command_prefix=prefixo, intents=intents, help_command=None)

        def _obter_lock_voz(guild_id: int) -> asyncio.Lock:
            lock = self._locks_voz.get(guild_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks_voz[guild_id] = lock
            return lock

        # -----------------------------------------------------------------
        # BUSCA E ENVIO DE MENSAGENS PARA OUTRAS PESSOAS / CANAIS
        # -----------------------------------------------------------------
        def _coletar_candidatos_usuario(guild_preferida: Any = None) -> dict[int, dict[str, Any]]:
            candidatos: dict[int, dict[str, Any]] = {}
            bot_uid = int(getattr(bot.user, "id", 0) or 0)

            def _add_obj(obj: Any, prioridade_guild: bool = False) -> None:
                if obj is None or getattr(obj, "bot", False):
                    return
                uid = int(getattr(obj, "id", 0) or 0)
                if not uid or uid == bot_uid:
                    return
                existente = candidatos.get(uid)
                nomes = set(existente["nomes"]) if existente else set()
                for campo in ("name", "global_name", "display_name"):
                    val = str(getattr(obj, campo, "") or "").strip()
                    if val:
                        nomes.add(val)
                if existente is None or prioridade_guild:
                    candidatos[uid] = {
                        "id": uid,
                        "obj": obj,
                        "display": str(getattr(obj, "display_name", "") or getattr(obj, "name", uid)),
                        "username": str(getattr(obj, "name", "") or ""),
                        "nomes": nomes,
                    }
                else:
                    existente["nomes"] = nomes

            # 1) Contatos persistidos localmente (data/discord_contatos.json)
            for item in self._agenda.listar_todos():
                uid = int(item.get("id") or 0)
                if not uid or uid == bot_uid:
                    continue
                nomes = {
                    str(item.get(c, "")).strip()
                    for c in ("name", "global_name", "display_name")
                    if str(item.get(c, "")).strip()
                }
                candidatos[uid] = {
                    "id": uid,
                    "obj": bot.get_user(uid),
                    "display": item.get("display_name") or item.get("global_name") or item.get("name") or str(uid),
                    "username": item.get("name") or "",
                    "nomes": nomes,
                }

            # 2) Membros de servidores e canais de voz em cache
            for g in getattr(bot, "guilds", []) or []:
                pref = guild_preferida is not None and g.id == guild_preferida.id
                for m in getattr(g, "members", []) or []:
                    _add_obj(m, prioridade_guild=pref)
                for vc_ch in getattr(g, "voice_channels", []) or []:
                    for m in getattr(vc_ch, "members", []) or []:
                        _add_obj(m, prioridade_guild=pref)
            for u in getattr(bot, "users", []) or []:
                _add_obj(u, prioridade_guild=False)

            return candidatos

        async def _resolver_usuario_discord(
            destinatario: str, guild_preferida: Any = None
        ) -> tuple[str, Any, str]:
            """Retorna ('ok', user, rotulo) | ('ambiguo', None, lista) | ('nao_encontrado', None, msg)."""
            bruto = (destinatario or "").strip()
            m_id = _REGEX_ID_MENCAO.match(bruto)
            if m_id:
                uid = int(m_id.group(1))
                alvo = bot.get_user(uid)
                if alvo is None:
                    try:
                        alvo = await bot.fetch_user(uid)
                    except Exception:
                        alvo = None
                if alvo is not None and not getattr(alvo, "bot", False):
                    self._agenda.registrar_usuario(alvo)
                    return "ok", alvo, str(getattr(alvo, "display_name", alvo.name))
                return "nao_encontrado", None, f"Não encontrei nenhum usuário com ID `{uid}`."

            alvo_norm = _norm_nome(bruto)
            if not alvo_norm:
                return "nao_encontrado", None, "Informe o nome, @menção ou ID da pessoa."

            candidatos = _coletar_candidatos_usuario(guild_preferida=guild_preferida)

            def _buscar_no_mapa(mapa: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
                exatos: list[dict[str, Any]] = []
                prefixos: list[dict[str, Any]] = []
                parciais: list[dict[str, Any]] = []
                for c in mapa.values():
                    nomes_norm = [_norm_nome(n) for n in c["nomes"] if n]
                    if alvo_norm in nomes_norm:
                        exatos.append(c)
                    elif any(n.startswith(alvo_norm) for n in nomes_norm):
                        prefixos.append(c)
                    elif any(alvo_norm in n for n in nomes_norm):
                        parciais.append(c)
                return exatos or prefixos or parciais

            achados = _buscar_no_mapa(candidatos)

            # Se não achou no cache local, consulta a API do Discord nos servidores do bot
            if not achados:
                guilds_busca = []
                if guild_preferida is not None:
                    guilds_busca.append(guild_preferida)
                for g in getattr(bot, "guilds", []) or []:
                    if g not in guilds_busca:
                        guilds_busca.append(g)
                novos_objs: list[Any] = []
                for g in guilds_busca[:3]:
                    try:
                        encontrados_api = await g.query_members(query=bruto.lstrip("@"), limit=5)
                        for m in encontrados_api:
                            if not getattr(m, "bot", False):
                                novos_objs.append(m)
                    except Exception:
                        continue
                if novos_objs:
                    self._agenda.registrar_lote(novos_objs)
                    candidatos = _coletar_candidatos_usuario(guild_preferida=guild_preferida)
                    achados = _buscar_no_mapa(candidatos)

            if not achados:
                return (
                    "nao_encontrado",
                    None,
                    f"Não encontrei ninguém chamado '{destinatario}' nos servidores do Discord.",
                )

            if len(achados) > 1:
                opcoes = ", ".join(
                    f"{c['display']} (@{c['username']})" if c["username"] else c["display"]
                    for c in achados[:6]
                )
                return (
                    "ambiguo",
                    None,
                    f"Encontrei mais de uma pessoa parecida com '{destinatario}': {opcoes}. Especifique qual delas.",
                )

            escolhido = achados[0]
            user_obj = escolhido["obj"]
            if user_obj is None:
                try:
                    user_obj = await bot.fetch_user(escolhido["id"])
                except Exception as e:
                    return "nao_encontrado", None, f"Não consegui acessar o perfil de {escolhido['display']}: {e}"
            self._agenda.registrar_usuario(user_obj)
            return "ok", user_obj, str(escolhido["display"])

        def _resolver_canal_discord(destino: str, guild_preferida: Any = None) -> tuple[str, Any, str]:
            bruto = (destino or "").strip()
            m_id = _REGEX_ID_MENCAO.match(bruto)
            if m_id:
                cid = int(m_id.group(1))
                ch = bot.get_channel(cid)
                if ch is not None and hasattr(ch, "send"):
                    return "ok", ch, f"#{getattr(ch, 'name', cid)}"
                return "nao_encontrado", None, f"Não encontrei canal de texto com ID `{cid}`."

            alvo_norm = _norm_nome(bruto)
            if not alvo_norm:
                return "nao_encontrado", None, "Informe o nome ou #menção do canal."

            guilds_ord = []
            if guild_preferida is not None:
                guilds_ord.append(guild_preferida)
            for g in getattr(bot, "guilds", []) or []:
                if g not in guilds_ord:
                    guilds_ord.append(g)

            exatos: list[Any] = []
            parciais: list[Any] = []
            for g in guilds_ord:
                for ch in getattr(g, "text_channels", []) or []:
                    cn = _norm_nome(ch.name)
                    if cn == alvo_norm:
                        exatos.append(ch)
                    elif alvo_norm in cn:
                        parciais.append(ch)

            lista = exatos or parciais
            if not lista:
                return "nao_encontrado", None, f"Não encontrei nenhum canal de texto parecido com '#{destino.lstrip('#')}'."
            if len(lista) > 1 and not (guild_preferida and lista[0].guild.id == guild_preferida.id):
                nomes = ", ".join(f"#{c.name} ({c.guild.name})" for c in lista[:5])
                return "ambiguo", None, f"Encontrei mais de um canal: {nomes}."
            ch_alvo = lista[0]
            return "ok", ch_alvo, f"#{ch_alvo.name} ({ch_alvo.guild.name})"

        async def _enviar_mensagem_core(
            destinatario: str,
            conteudo: str,
            tipo: str = "usuario",
            guild_preferida: Any = None,
        ) -> tuple[bool, str]:
            texto_limpo = (conteudo or "").strip()
            if not texto_limpo:
                return False, "A mensagem está vazia."

            tipo_norm = (tipo or "usuario").strip().lower()
            if tipo_norm in ("canal", "channel") or destinatario.strip().startswith(("<#", "#")):
                status, canal, rotulo = _resolver_canal_discord(destinatario, guild_preferida=guild_preferida)
                if status != "ok" or canal is None:
                    return False, rotulo
                try:
                    for i in range(0, len(texto_limpo), 1950):
                        await canal.send(texto_limpo[i : i + 1950])
                    log.info("[Discord Msg] Mensagem enviada para canal %s: '%s'", rotulo, texto_limpo[:80])
                    return True, f"Mensagem enviada no canal {rotulo}."
                except Exception as e:
                    log.warning("[Discord Msg] Falha ao enviar no canal %s: %s", rotulo, e)
                    return False, f"Não consegui enviar mensagem no canal {rotulo}: {e}"

            status, usuario, rotulo = await _resolver_usuario_discord(destinatario, guild_preferida=guild_preferida)
            if status != "ok" or usuario is None:
                return False, rotulo

            try:
                for i in range(0, len(texto_limpo), 1950):
                    await usuario.send(texto_limpo[i : i + 1950])
                log.info("[Discord DM] Mensagem enviada para %s (ID=%s): '%s'", rotulo, usuario.id, texto_limpo[:80])
                return True, f"Mensagem enviada na DM de {rotulo}."
            except Exception as e:
                forbidden_cls = getattr(getattr(discord, "errors", None), "Forbidden", None)
                if forbidden_cls is not None and isinstance(e, forbidden_cls):
                    return (
                        False,
                        f"{rotulo} não aceita DMs de bots ou bloqueou mensagens diretas do servidor.",
                    )
                log.warning("[Discord DM] Erro ao enviar DM para %s: %s", rotulo, e)
                return False, f"Não consegui enviar DM para {rotulo}: {e}"

        async def _listar_contatos_core(filtro: str = "") -> str:
            candidatos = _coletar_candidatos_usuario()
            f_norm = _norm_nome(filtro)
            itens: list[str] = []
            for c in candidatos.values():
                rot = f"{c['display']} (@{c['username']})" if c["username"] else c["display"]
                if not f_norm or any(f_norm in _norm_nome(n) for n in c["nomes"]):
                    itens.append(rot)
            itens.sort(key=str.lower)

            canais: list[str] = []
            for g in getattr(bot, "guilds", []) or []:
                for ch in getattr(g, "text_channels", []) or []:
                    if not f_norm or f_norm in _norm_nome(ch.name):
                        canais.append(f"#{ch.name}")
            canais = list(dict.fromkeys(canais))[:15]

            partes: list[str] = []
            if itens:
                partes.append("Usuários no Discord: " + ", ".join(itens[:25]))
            if canais:
                partes.append("Canais de texto: " + ", ".join(canais))
            return "\n".join(partes) if partes else "Nenhum contato ou canal encontrado no cache do Discord ainda."

        self._coro_enviar_mensagem = _enviar_mensagem_core
        self._coro_listar_contatos = _listar_contatos_core

        # -----------------------------------------------------------------
        # CONEXÃO NA CALL, DAVE, TTS E ESCUTA DE PARTICIPANTES
        # -----------------------------------------------------------------
        async def _aguardar_dave_pronto(vc: Any, timeout: float = 5.0) -> bool:
            conn = getattr(vc, "_connection", None)
            if conn is None or getattr(conn, "dave_protocol_version", 0) == 0:
                return True
            passos = max(1, int(timeout / 0.1))
            for _ in range(passos):
                if getattr(conn, "can_encrypt", False):
                    return True
                await asyncio.sleep(0.1)
            ds = getattr(conn, "dave_session", None)
            log.warning(
                "[Discord DAVE] Timeout aguardando can_encrypt | dave_v=%s | session=%s | ready=%s | ds_can_encrypt=%s | patch=%s",
                getattr(conn, "dave_protocol_version", "?"),
                type(ds).__name__ if ds is not None else None,
                getattr(ds, "ready", None),
                getattr(ds, "can_encrypt", None),
                _PATCH_DAVE_APLICADO,
            )
            return False

        def _parar_escuta_guild(guild_id: int) -> None:
            esc = self._escutadores.pop(guild_id, None)
            if esc is not None:
                try:
                    esc.parar()
                except Exception:
                    pass
            task = self._tasks_escuta.pop(guild_id, None)
            if task is not None and not task.done():
                task.cancel()

        async def _transcrever_fala_call(bytes_pcm: bytes) -> str:
            if not bytes_pcm:
                return ""
            usar_offline = bool(self.hud.config.get("stt_offline", True))
            if usar_offline and transcrever_offline_vosk is not None:
                texto = await asyncio.to_thread(transcrever_offline_vosk, bytes_pcm, 16000)
                if texto:
                    return normalizar_frase(texto)

            # Fallback Google STT (se stt_offline estiver desligado ou Vosk não retornar texto)
            rec = self.estado.get("reconhecedor")
            if rec is not None:
                try:
                    import speech_recognition as sr

                    audio_data = sr.AudioData(bytes_pcm, 16000, 2)
                    bruto = await asyncio.to_thread(rec.recognize_google, audio_data, language="pt-BR")
                    if bruto:
                        return normalizar_frase(str(bruto))
                except Exception:
                    pass

            if not usar_offline and transcrever_offline_vosk is not None:
                texto = await asyncio.to_thread(transcrever_offline_vosk, bytes_pcm, 16000)
                if texto:
                    return normalizar_frase(texto)
            return ""

        async def _processar_fala_participante(guild: Any, user_id: int, bytes_pcm: bytes) -> None:
            modo = self._modo_escuta_guild.get(guild.id, escuta_padrao)
            if modo == "off" or self._tocando_agora.get(guild.id):
                return

            texto_ouvido = await _transcrever_fala_call(bytes_pcm)
            if not texto_ouvido or len(texto_ouvido.strip()) < 2:
                return

            member = guild.get_member(user_id) or bot.get_user(user_id)
            if member is None:
                try:
                    member = await bot.fetch_user(user_id)
                except Exception:
                    member = None
            if member is not None and getattr(member, "bot", False):
                return
            if member is not None:
                self._agenda.registrar_usuario(member)

            nome_falante = str(
                getattr(member, "display_name", "") or getattr(member, "name", f"Usuário {user_id}")
            )
            log.info("[Discord Call STT | %s] %s disse: '%s'", guild.name, nome_falante, texto_ouvido)

            agora = time.time()
            chave_janela = (guild.id, user_id)
            em_janela = agora < self._janela_dialogo_call.get(chave_janela, 0.0)

            comando_fala = texto_ouvido
            if modo == "capri":
                chamou, resto = extrair_comando_apos_nome(texto_ouvido)
                if chamou:
                    self._janela_dialogo_call[chave_janela] = agora + 14.0
                    if len(resto) < 2:
                        await _enfileirar_fala_call(guild, f"Fala, {nome_falante}!")
                        return
                    comando_fala = resto
                elif em_janela:
                    self._janela_dialogo_call[chave_janela] = agora + 14.0
                else:
                    return

            if not self.estado.get("pronto"):
                return

            eh_dono = dono_id != 0 and user_id == dono_id
            vc = guild.voice_client
            canal_voz_id = getattr(getattr(vc, "channel", None), "id", guild.id)
            hist = self._historicos_canal.setdefault(canal_voz_id, [])

            resposta = await asyncio.to_thread(
                responder_mensagem_discord,
                texto=comando_fala,
                hud=self.hud,
                client=self.estado.get("client"),
                modelos=self.estado.get("modelos", []),
                historico_canal=hist,
                autor_id=user_id,
                autor_nome=nome_falante,
                eh_dono=eh_dono,
                eh_dm=False,
                em_call_voz=True,
                bot_discord=self if eh_dono else None,
            )

            if not resposta:
                return

            await _enfileirar_fala_call(guild, resposta)

            canal_txt = self._canal_texto_voz.get(guild.id)
            if canal_txt is not None:
                try:
                    trecho_resp = resposta[:1600]
                    await canal_txt.send(
                        f"🎙️ **{nome_falante}:** {comando_fala}\n💬 **Capri:** {trecho_resp}",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except Exception:
                    pass

        async def _loop_monitor_escuta(guild: Any, escutador: Any) -> None:
            try:
                while self._rodando and escutador.ativo:
                    vc = guild.voice_client
                    if vc is None or not vc.is_connected():
                        break
                    prontas = escutador.coletar_falas_prontas()
                    for uid, pcm in prontas:
                        asyncio.create_task(_processar_fala_participante(guild, uid, pcm))
                    await asyncio.sleep(0.22)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.warning("[Discord VozRX] Loop de escuta encerrado com aviso: %s", e)

        def _iniciar_escuta_call(guild: Any, vc: Any) -> bool:
            if EscutadorVozCall is None:
                return False
            modo = self._modo_escuta_guild.get(guild.id, escuta_padrao)
            if modo == "off":
                return False

            esc_atual = self._escutadores.get(guild.id)
            if esc_atual is not None and esc_atual.ativo and esc_atual.vc is vc:
                return True
            _parar_escuta_guild(guild.id)

            limiar_cfg = int(self.hud.config.get("limiar_voz", 340) or 340)
            bot_uid = int(getattr(bot.user, "id", 0) or 0)

            def _ignorar_agora() -> bool:
                return bool(
                    self._falando_agora.get(guild.id)
                    or self._tocando_agora.get(guild.id)
                    or vc.is_playing()
                )

            escutador = EscutadorVozCall(
                vc=vc,
                bot_user_id=bot_uid,
                deve_ignorar_fn=_ignorar_agora,
                limiar_voz=limiar_cfg,
            )
            if not escutador.iniciar():
                return False

            self._escutadores[guild.id] = escutador
            self._tasks_escuta[guild.id] = asyncio.create_task(_loop_monitor_escuta(guild, escutador))
            return True

        async def _garantir_conexao_call(ctx: Any, ativar_escuta: bool = True) -> Any | None:
            if ctx.guild is None:
                await ctx.reply("Use esse comando em um canal de texto do servidor (na DM não consigo entrar em call).")
                return None
            if not ctx.author.voice or not ctx.author.voice.channel:
                await ctx.reply("Entra numa call primeiro que eu chego lá.")
                return None

            self._canal_texto_voz[ctx.guild.id] = ctx.channel
            canal_voz = ctx.author.voice.channel
            self._agenda.registrar_lote(list(getattr(canal_voz, "members", []) or []))

            async with _obter_lock_voz(ctx.guild.id):
                vc = ctx.guild.voice_client
                if vc is None or not vc.is_connected():
                    if vc is not None:
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                    log.info("[Discord] Conectando na call '%s'...", canal_voz.name)
                    vc = await canal_voz.connect(timeout=15.0, self_deaf=False)
                    log.info("[Discord] Conectado na call '%s'!", canal_voz.name)
                elif vc.channel != canal_voz:
                    await vc.move_to(canal_voz)

            await _aguardar_dave_pronto(vc)
            if ativar_escuta:
                _iniciar_escuta_call(ctx.guild, vc)
            return vc

        async def _sintetizar_tts_discord(guild_id: int, texto: str) -> str:
            """Gera MP3 com a voz da Capri (Fish Audio -> fallback Edge TTS) sem bloquear o loop."""
            texto_fala = _limpar_texto_para_call(texto)
            if not texto_fala:
                return ""

            caminho_mp3 = _proximo_caminho_tts_discord(guild_id)

            if gerar_voz_fish_audio is not None:
                try:
                    ok_fish = await asyncio.to_thread(gerar_voz_fish_audio, self.hud, texto_fala, caminho_mp3)
                    if ok_fish and os.path.exists(caminho_mp3) and os.path.getsize(caminho_mp3) > 300:
                        return caminho_mp3
                except Exception as e:
                    log.warning("[Discord TTS] Fish Audio falhou (%s) -> fallback Edge TTS.", e)

            if edge_tts is not None:
                try:
                    comunicador = edge_tts.Communicate(texto_fala, VOZ_FALLBACK, rate="+4%")
                    await comunicador.save(caminho_mp3)
                    if os.path.exists(caminho_mp3) and os.path.getsize(caminho_mp3) > 300:
                        return caminho_mp3
                except Exception as e:
                    log.warning("[Discord TTS] Edge TTS falhou: %s", e)

            _remover_arquivo_silencioso(caminho_mp3)
            return ""

        async def _tocar_proxima(guild: Any, canal_texto: Any) -> None:
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                self._tocando_agora.pop(guild.id, None)
                return

            if self._falando_agora.get(guild.id):
                return

            fila = self._filas_musica.get(guild.id)
            if not fila:
                self._tocando_agora.pop(guild.id, None)
                return

            self._canal_texto_voz[guild.id] = canal_texto
            item = fila.popleft()
            try:
                extraido_em = float(item.get("extraido_em") or 0.0)
                if item.get("stream_url") and (extraido_em == 0.0 or (time.time() - extraido_em) < 240):
                    dados = item
                else:
                    dados = await asyncio.to_thread(_extrair_faixa_youtube, item["webpage_url"])

                if not dados:
                    await canal_texto.send(f"Não consegui carregar o áudio de **{item['titulo']}**. Pulando...")
                    await _tocar_proxima(guild, canal_texto)
                    return

                fonte = discord.FFmpegPCMAudio(
                    dados["stream_url"],
                    executable=self._ffmpeg,
                    before_options=FFMPEG_BEFORE_OPTS,
                    options=FFMPEG_OPTS,
                    stderr=subprocess.DEVNULL,
                )
                self._tocando_agora[guild.id] = dados["titulo"]
                inicio_play = time.time()

                def _ao_terminar(erro: Exception | None) -> None:
                    duracao = time.time() - inicio_play
                    log.info(
                        "[Discord Áudio] Faixa '%s' encerrada após %.2fs | erro=%s",
                        dados["titulo"],
                        duracao,
                        erro,
                    )
                    if self._loop and not self._loop.is_closed():
                        asyncio.run_coroutine_threadsafe(_apos_fim_musica(guild, canal_texto), self._loop)

                vc.play(fonte, after=_ao_terminar)
                log.info("[Discord Áudio] Reproduzindo '%s' via %s", dados["titulo"], self._ffmpeg)
                await canal_texto.send(f"🎵 Tocando agora: **{dados['titulo']}**")
            except Exception as e:
                log.error("[Discord Áudio] Falha ao tocar faixa: %s", e, exc_info=True)
                await canal_texto.send(
                    f"Deu erro no FFmpeg/áudio ao tocar **{item['titulo']}**: `{type(e).__name__}: {e}`"
                )
                self._tocando_agora.pop(guild.id, None)

        async def _apos_fim_musica(guild: Any, canal_texto: Any) -> None:
            self._tocando_agora.pop(guild.id, None)
            if self._filas_fala.get(guild.id):
                await _reproduzir_proxima_fala(guild)
                return
            await _tocar_proxima(guild, canal_texto)

        async def _reproduzir_proxima_fala(guild: Any) -> bool:
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                self._falando_agora.pop(guild.id, None)
                self._filas_fala.pop(guild.id, None)
                return False

            if self._tocando_agora.get(guild.id):
                return False

            if vc.is_playing() or vc.is_paused():
                return True

            fila_fala = self._filas_fala.get(guild.id)
            if not fila_fala:
                self._falando_agora[guild.id] = False
                esc = self._escutadores.get(guild.id)
                if esc is not None:
                    esc.pausar_temporariamente(0.45)
                canal_txt = self._canal_texto_voz.get(guild.id)
                if canal_txt is not None and self._filas_musica.get(guild.id):
                    await _tocar_proxima(guild, canal_txt)
                return False

            texto_fala = fila_fala.popleft()
            self._falando_agora[guild.id] = True
            caminho_mp3 = await _sintetizar_tts_discord(guild.id, texto_fala)
            if not caminho_mp3:
                self._falando_agora[guild.id] = False
                if fila_fala:
                    return await _reproduzir_proxima_fala(guild)
                return False

            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                _remover_arquivo_silencioso(caminho_mp3)
                self._falando_agora.pop(guild.id, None)
                return False

            if vc.is_playing() or vc.is_paused():
                _remover_arquivo_silencioso(caminho_mp3)
                self._filas_fala.setdefault(guild.id, deque(maxlen=6)).appendleft(texto_fala)
                self._falando_agora[guild.id] = False
                return True

            try:
                fonte = discord.FFmpegPCMAudio(
                    caminho_mp3,
                    executable=self._ffmpeg,
                    options=FFMPEG_OPTS,
                    stderr=subprocess.DEVNULL,
                )

                def _ao_terminar_fala(erro: Exception | None) -> None:
                    _remover_arquivo_silencioso(caminho_mp3)
                    if erro:
                        log.warning("[Discord Voz] Erro durante fala na call: %s", erro)
                    if self._loop and not self._loop.is_closed():
                        asyncio.run_coroutine_threadsafe(_apos_fim_fala(guild), self._loop)

                vc.play(fonte, after=_ao_terminar_fala)
                log.info("[Discord Voz] Capri falando na call (%s): '%s'", guild.name, texto_fala[:90])
                return True
            except Exception as e:
                _remover_arquivo_silencioso(caminho_mp3)
                self._falando_agora[guild.id] = False
                log.error("[Discord Voz] Falha ao reproduzir fala TTS na call: %s", e, exc_info=True)
                return False

        async def _apos_fim_fala(guild: Any) -> None:
            self._falando_agora[guild.id] = False
            esc = self._escutadores.get(guild.id)
            if esc is not None:
                esc.pausar_temporariamente(0.45)
            await _reproduzir_proxima_fala(guild)

        async def _enfileirar_fala_call(guild: Any, texto: str) -> bool:
            texto_limpo = _limpar_texto_para_call(texto)
            if not texto_limpo:
                return False
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                return False
            if self._tocando_agora.get(guild.id):
                return False

            fila = self._filas_fala.setdefault(guild.id, deque(maxlen=6))
            fila.append(texto_limpo)
            if not self._falando_agora.get(guild.id) and not vc.is_playing() and not vc.is_paused():
                return await _reproduzir_proxima_fala(guild)
            return True

        self._coro_enfileirar_fala = _enfileirar_fala_call

        # -----------------------------------------------------------------
        # EVENTOS DO BOT
        # -----------------------------------------------------------------
        @bot.event
        async def on_ready() -> None:
            log.info(
                "Bot Discord conectado como %s (ID=%s | members_intent=%s)",
                bot.user,
                getattr(bot.user, "id", "?"),
                usar_intent_members,
            )
            todos_membros: list[Any] = []
            for g in getattr(bot, "guilds", []) or []:
                todos_membros.extend(getattr(g, "members", []) or [])
                for vc_ch in getattr(g, "voice_channels", []) or []:
                    todos_membros.extend(getattr(vc_ch, "members", []) or [])
            if todos_membros:
                self._agenda.registrar_lote(todos_membros)

        @bot.event
        async def on_voice_state_update(member: Any, before: Any, after: Any) -> None:
            self._agenda.registrar_usuario(member)
            if bot.user is not None and member.id == bot.user.id and after.channel is None:
                gid = member.guild.id
                _parar_escuta_guild(gid)
                self._filas_musica.pop(gid, None)
                self._tocando_agora.pop(gid, None)
                self._filas_fala.pop(gid, None)
                self._falando_agora.pop(gid, None)

        @bot.event
        async def on_command_error(ctx: Any, error: Exception) -> None:
            if isinstance(error, commands.CommandNotFound):
                return
            err = getattr(error, "original", error)
            log.error(
                "[Discord Cmd Erro] %s: %s: %s",
                getattr(ctx, "command", "?"),
                type(err).__name__,
                err,
                exc_info=err,
            )
            try:
                await ctx.reply(f"Deu erro no comando: `{type(err).__name__}: {err}`")
            except Exception:
                pass

        # =====================================================================
        # COMANDOS DE VOZ NA CALL (FALAR + OUVIR E RESPONDER PARTICIPANTES)
        # =====================================================================
        @bot.command(name="entrar", aliases=["join", "call", "conectar"])
        async def cmd_entrar(ctx: Any) -> None:
            vc = await _garantir_conexao_call(ctx, ativar_escuta=True)
            if vc is None:
                return
            self._voz_auto_guild[ctx.guild.id] = True
            modo_esc = self._modo_escuta_guild.get(ctx.guild.id, escuta_padrao)
            conn = getattr(vc, "_connection", None)
            dave_ok = getattr(conn, "can_encrypt", True) if getattr(conn, "dave_protocol_version", 0) > 0 else True
            if not self._tocando_agora.get(ctx.guild.id):
                await _enfileirar_fala_call(ctx.guild, "Cheguei na call. Pode chamar por Capri ou mandar bala.")
            status_e2ee = "E2EE/DAVE ativo" if dave_ok else "aguardando chave DAVE"
            desc_escuta = {
                "capri": "ouvindo a call (diga **Capri** para falar comigo)",
                "livre": "ouvindo a call em **modo livre**",
                "off": "escuta de microfone desligada",
            }.get(modo_esc, modo_esc)
            await ctx.reply(
                f"🎙️ Entrei na call **{vc.channel.name}** ({status_e2ee}) — {desc_escuta}.\n"
                f"Use `{prefixo}escutacall livre` para conversa contínua sem dizer Capri, ou `{prefixo}falar` / `{prefixo}conversar`."
            )

        @bot.command(name="escutacall", aliases=["ouvir", "escuta"])
        async def cmd_escutacall(ctx: Any, modo_arg: str = "") -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona dentro de um servidor.")
                return
            arg = (modo_arg or "").strip().lower()
            if not arg:
                modo_atual = self._modo_escuta_guild.get(ctx.guild.id, escuta_padrao)
                esc = self._escutadores.get(ctx.guild.id)
                st = esc.obter_resumo_status() if esc is not None else {"ativo": False, "pacotes_ok": 0, "usuarios_mapeados": 0}
                await ctx.reply(
                    f"🎧 Escuta na call: modo **`{modo_atual}`** | ativa=`{st['ativo']}` | "
                    f"usuários mapeados=`{st['usuarios_mapeados']}` | pacotes decodificados=`{st['pacotes_ok']}`.\n"
                    f"Opções: `{prefixo}escutacall capri`, `{prefixo}escutacall livre`, `{prefixo}escutacall off`."
                )
                return

            if arg in ("capri", "wake", "chamar", "padrao", "padrão", "on"):
                novo_modo = "capri"
            elif arg in ("livre", "todos", "all", "aberto", "open"):
                novo_modo = "livre"
            elif arg in ("off", "desligar", "parar", "desativar", "nao", "não"):
                novo_modo = "off"
            else:
                await ctx.reply(f"Modo inválido. Use: `{prefixo}escutacall capri`, `{prefixo}escutacall livre` ou `{prefixo}escutacall off`.")
                return

            self._modo_escuta_guild[ctx.guild.id] = novo_modo
            if novo_modo == "off":
                _parar_escuta_guild(ctx.guild.id)
                await ctx.reply("🔇 Escuta de voz na call **DESLIGADA**.")
                return

            vc = ctx.guild.voice_client
            if vc is None or not vc.is_connected():
                vc = await _garantir_conexao_call(ctx, ativar_escuta=True)
                if vc is None:
                    return
            else:
                self._canal_texto_voz[ctx.guild.id] = ctx.channel
                _iniciar_escuta_call(ctx.guild, vc)

            if novo_modo == "livre":
                await ctx.reply("🎧 Escuta na call em **MODO LIVRE**: vou entender e responder quem falar na call.")
            else:
                await ctx.reply("🎧 Escuta na call em **MODO CAPRI**: qualquer pessoa na call pode dizer **Capri** pra falar comigo.")

        @bot.command(name="falar", aliases=["say", "dizer", "tts"])
        async def cmd_falar(ctx: Any, *, texto: str = "") -> None:
            conteudo = (texto or "").strip()
            if not conteudo:
                await ctx.reply(f"Me diz o que você quer que eu fale na call. Ex.: `{prefixo}falar E aí galera!`")
                return
            vc = await _garantir_conexao_call(ctx)
            if vc is None:
                return
            if self._tocando_agora.get(ctx.guild.id):
                await ctx.reply(
                    f"Tô tocando música agora (**{self._tocando_agora[ctx.guild.id]}**). "
                    f"Use `{prefixo}parar` antes se quiser que eu fale na call."
                )
                return
            ok = await _enfileirar_fala_call(ctx.guild, conteudo)
            if ok:
                await ctx.reply(f"🗣️ Falando na call **{vc.channel.name}**.")
            else:
                await ctx.reply("Não consegui sintetizar o áudio para falar na call agora.")

        @bot.command(name="conversar", aliases=["perguntar", "ask", "fala"])
        async def cmd_conversar(ctx: Any, *, mensagem: str = "") -> None:
            pergunta = (mensagem or "").strip()
            if not pergunta:
                await ctx.reply(f"Manda uma pergunta pra eu responder falando na call. Ex.: `{prefixo}conversar qual a boa hoje?`")
                return
            vc = await _garantir_conexao_call(ctx)
            if vc is None:
                return
            if not self.estado.get("pronto"):
                await ctx.reply("Calma aí, tô terminando de acordar meu núcleo no PC.")
                return

            eh_dono = dono_id != 0 and ctx.author.id == dono_id
            hist = self._historicos_canal.setdefault(ctx.channel.id, [])

            async with ctx.typing():
                resposta = await asyncio.to_thread(
                    responder_mensagem_discord,
                    texto=pergunta,
                    hud=self.hud,
                    client=self.estado.get("client"),
                    modelos=self.estado.get("modelos", []),
                    historico_canal=hist,
                    autor_id=ctx.author.id,
                    autor_nome=ctx.author.display_name,
                    eh_dono=eh_dono,
                    eh_dm=False,
                    em_call_voz=True,
                )

            if not resposta:
                await ctx.reply("Não consegui montar uma resposta agora.")
                return

            if not self._tocando_agora.get(ctx.guild.id):
                await _enfileirar_fala_call(ctx.guild, resposta)

            for i in range(0, len(resposta), 1950):
                trecho = resposta[i : i + 1950]
                if i == 0:
                    await ctx.reply(trecho, mention_author=False)
                else:
                    await ctx.channel.send(trecho)

        @bot.command(name="vozcall", aliases=["voz", "modovoz"])
        async def cmd_vozcall(ctx: Any, estado_arg: str = "") -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona dentro de um servidor.")
                return
            atual = self._voz_auto_guild.get(ctx.guild.id, voz_auto_padrao)
            arg = (estado_arg or "").strip().lower()
            if arg in ("on", "ativar", "ligar", "sim", "1"):
                novo = True
            elif arg in ("off", "desativar", "desligar", "nao", "não", "0"):
                novo = False
            else:
                novo = not atual
            self._voz_auto_guild[ctx.guild.id] = novo
            status_txt = "**ATIVADA** (vou falar na call quando me mencionarem)" if novo else "**DESATIVADA** (vou responder só no chat)"
            await ctx.reply(f"🎙️ Voz automática na call {status_txt}.")

        # =====================================================================
        # COMANDOS DE MENSAGEM PARA OUTRAS PESSOAS / CANAIS
        # =====================================================================
        @bot.command(name="mandar", aliases=["dm", "enviar", "recado", "msg"])
        async def cmd_mandar(ctx: Any, destinatario: str = "", *, mensagem: str = "") -> None:
            dest = (destinatario or "").strip()
            texto_msg = (mensagem or "").strip()
            if not dest or not texto_msg:
                await ctx.reply(
                    f"Uso: `{prefixo}mandar @pessoa <mensagem>` ou `{prefixo}mandar #canal <mensagem>`.\n"
                    f"Ex.: `{prefixo}mandar @João já tô entrando na call!`"
                )
                return

            eh_dono = dono_id != 0 and ctx.author.id == dono_id
            eh_canal = dest.startswith(("<#", "#"))

            if eh_canal:
                if ctx.guild is None and not eh_dono:
                    await ctx.reply("Apenas o dono pode enviar mensagens em canais a partir de DM.")
                    return
                if not eh_dono and ctx.guild is not None:
                    perms = getattr(ctx.author, "guild_permissions", None)
                    if not (perms and (perms.administrator or perms.manage_messages)):
                        texto_msg = f"📨 **Recado de {ctx.author.display_name}:** {texto_msg}"
                ok, retorno = await _enviar_mensagem_core(
                    dest, texto_msg, tipo="canal", guild_preferida=ctx.guild
                )
                await ctx.reply(f"✅ {retorno}" if ok else f"⚠️ {retorno}")
                return

            # Mensagem direta (DM) para outra pessoa
            if not eh_dono:
                agora = time.time()
                ultimo = self._cooldown_recado.get(ctx.author.id, 0.0)
                if agora - ultimo < 10.0:
                    await ctx.reply("Calma aí, aguarda alguns segundos antes de mandar outro recado.")
                    return
                self._cooldown_recado[ctx.author.id] = agora
                origem_srv = f" do servidor **{ctx.guild.name}**" if ctx.guild is not None else ""
                texto_final = f"📨 **Recado de {ctx.author.display_name}**{origem_srv} (via Capri):\n{texto_msg}"
            else:
                texto_final = texto_msg

            ok, retorno = await _enviar_mensagem_core(
                dest, texto_final, tipo="usuario", guild_preferida=ctx.guild
            )
            await ctx.reply(f"✅ {retorno}" if ok else f"⚠️ {retorno}")

        @bot.command(name="contatos", aliases=["membros"])
        async def cmd_contatos(ctx: Any, *, filtro: str = "") -> None:
            lista = await _listar_contatos_core(filtro)
            await ctx.reply(lista[:1950])

        # =====================================================================
        # COMANDOS DE MÚSICA NA CALL (PRESERVADOS)
        # =====================================================================
        @bot.command(name="tocar", aliases=["play", "p"])
        async def cmd_tocar(ctx: Any, *, busca: str = "") -> None:
            if not YTDLP_DISPONIVEL:
                await ctx.reply("Instala o `yt-dlp` na .venv para tocar músicas do YouTube.")
                return
            if not busca.strip():
                await ctx.reply(f"Manda um link do YouTube ou o nome da música. Ex.: `{prefixo}tocar Do I Wanna Know`")
                return
            vc = await _garantir_conexao_call(ctx)
            if vc is None:
                return

            log.info("[Discord] !tocar recebido de %s: %s", ctx.author, busca)
            self._canal_texto_voz[ctx.guild.id] = ctx.channel

            log.info("[Discord] Extraindo áudio no YouTube para: %s", busca.strip())
            async with ctx.typing():
                dados = await asyncio.to_thread(_extrair_faixa_youtube, busca.strip())
            log.info("[Discord] Extração concluída: %s", dados["titulo"] if dados else None)

            if not dados:
                await ctx.reply("Não achei nada tocável no YouTube para esse pedido.")
                return

            fila = self._filas_musica.setdefault(ctx.guild.id, deque())
            fila.append(dados)

            if (
                self._tocando_agora.get(ctx.guild.id)
                or self._falando_agora.get(ctx.guild.id)
                or vc.is_playing()
                or vc.is_paused()
            ):
                await ctx.reply(f"➕ Coloquei **{dados['titulo']}** na fila (posição #{len(fila)}).")
            else:
                await _tocar_proxima(ctx.guild, ctx.channel)

        @bot.command(name="pular", aliases=["skip"])
        async def cmd_pular(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            vc = ctx.guild.voice_client
            if vc and (vc.is_playing() or vc.is_paused()):
                vc.stop()
                await ctx.reply("⏭️ Pulando áudio atual...")
            else:
                await ctx.reply("Não tem nada tocando agora.")

        @bot.command(name="pausar", aliases=["pause"])
        async def cmd_pausar(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            vc = ctx.guild.voice_client
            if vc and vc.is_playing():
                vc.pause()
                await ctx.reply("⏸️ Pausado.")
            else:
                await ctx.reply("Não tem nada tocando para pausar.")

        @bot.command(name="continuar", aliases=["resume"])
        async def cmd_continuar(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            vc = ctx.guild.voice_client
            if vc and vc.is_paused():
                vc.resume()
                await ctx.reply("▶️ Retomando o som.")
            else:
                await ctx.reply("O áudio não está pausado.")

        @bot.command(name="fila", aliases=["queue", "q"])
        async def cmd_fila(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            atual = self._tocando_agora.get(ctx.guild.id)
            fila = self._filas_musica.get(ctx.guild.id) or deque()
            linhas = []
            if atual:
                linhas.append(f"**Tocando agora:** {atual}")
            if fila:
                for i, item in enumerate(list(fila)[:10], start=1):
                    linhas.append(f"`{i}.` {item['titulo']}")
            await ctx.reply("\n".join(linhas) if linhas else "A fila está vazia.")

        @bot.command(name="parar", aliases=["stop"])
        async def cmd_parar(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            self._filas_musica.pop(ctx.guild.id, None)
            self._tocando_agora.pop(ctx.guild.id, None)
            self._filas_fala.pop(ctx.guild.id, None)
            self._falando_agora.pop(ctx.guild.id, None)
            vc = ctx.guild.voice_client
            if vc and (vc.is_playing() or vc.is_paused()):
                vc.stop()
            await ctx.reply("⏹️ Áudio parado e filas limpas.")

        @bot.command(name="sair", aliases=["leave", "dc"])
        async def cmd_sair(ctx: Any) -> None:
            if ctx.guild is None:
                await ctx.reply("Esse comando só funciona em um servidor.")
                return
            _parar_escuta_guild(ctx.guild.id)
            self._filas_musica.pop(ctx.guild.id, None)
            self._tocando_agora.pop(ctx.guild.id, None)
            self._filas_fala.pop(ctx.guild.id, None)
            self._falando_agora.pop(ctx.guild.id, None)
            vc = ctx.guild.voice_client
            if vc and vc.is_connected():
                await vc.disconnect()
                await ctx.reply("Saí da call. Qualquer coisa só chamar.")
            else:
                await ctx.reply("Eu nem tô em call.")

        # =====================================================================
        # DIAGNÓSTICO DE ÁUDIO & UTILITÁRIOS
        # =====================================================================
        @bot.command(name="testepcm")
        async def cmd_testepcm(ctx: Any) -> None:
            vc = await _garantir_conexao_call(ctx)
            if vc is None:
                return
            if vc.is_playing() or vc.is_paused():
                vc.stop()

            conn = getattr(vc, "_connection", None)
            ds = getattr(conn, "dave_session", None)
            log.info(
                "[Discord TestePCM] mode=%s | dave_v=%s | can_encrypt=%s | ds_ready=%s | patch=%s | opus=%s",
                getattr(conn, "mode", "?"),
                getattr(conn, "dave_protocol_version", "?"),
                getattr(conn, "can_encrypt", "?"),
                getattr(ds, "ready", None),
                _PATCH_DAVE_APLICADO,
                discord.opus.is_loaded(),
            )

            class _FonteBipePCM(discord.AudioSource):
                def __init__(self, segundos: float = 2.5) -> None:
                    self._restantes = int(segundos * 50)
                    self._pos = 0
                    self.quadros = 0

                def read(self) -> bytes:
                    if self._restantes <= 0:
                        return b""
                    self._restantes -= 1
                    self.quadros += 1
                    buf = array.array("h")
                    for i in range(960):
                        v = int(9000 * math.sin(2.0 * math.pi * 440.0 * (self._pos + i) / 48000.0))
                        buf.append(v)
                        buf.append(v)
                    self._pos += 960
                    return buf.tobytes()

                def is_opus(self) -> bool:
                    return False

            fonte = _FonteBipePCM(2.5)

            def _fim(err: Exception | None) -> None:
                log.info("[Discord TestePCM] Encerrado | quadros=%d | erro=%s", fonte.quadros, err)

            vc.play(fonte, after=_fim)
            await ctx.reply(
                f"🔊 Enviando bipe PCM puro (2.5s)... "
                f"`dave_v={getattr(conn, 'dave_protocol_version', '?')}` | "
                f"`can_encrypt={getattr(conn, 'can_encrypt', '?')}`"
            )

        @bot.command(name="testesom")
        async def cmd_testesom(ctx: Any) -> None:
            vc = await _garantir_conexao_call(ctx)
            if vc is None:
                return
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            fonte = discord.FFmpegPCMAudio(
                "sine=frequency=440:duration=3",
                executable=self._ffmpeg,
                before_options="-f lavfi",
                stderr=subprocess.DEVNULL,
            )
            vc.play(fonte)
            await ctx.reply("🔊 Tocando tom de teste FFmpeg (3s)...")

        @bot.command(name="afinidade")
        async def cmd_afinidade(ctx: Any) -> None:
            from ai.personalidade import PERFIL_ADAPTATIVO

            eh_dono = dono_id != 0 and ctx.author.id == dono_id
            perfil_id = "local" if eh_dono else f"discord:{ctx.author.id}"
            await ctx.reply(PERFIL_ADAPTATIVO.obter_resumo_status(user_id=perfil_id))

        @bot.command(name="ajuda", aliases=["comandos"])
        async def cmd_ajuda(ctx: Any) -> None:
            await ctx.reply(
                f"**Comandos da Capri no Discord:**\n"
                f"• Mencione `@Capri` ou mande DM para conversar\n"
                f"• `{prefixo}entrar` — entra na call ouvindo e falando com todos\n"
                f"• `{prefixo}escutacall [capri/livre/off]` — escolhe se ela responde ao ouvir 'Capri', tudo na call ou desliga a escuta\n"
                f"• `{prefixo}falar <texto>` — faz a Capri falar o texto na call\n"
                f"• `{prefixo}conversar <mensagem>` — responde no chat e fala na call\n"
                f"• `{prefixo}vozcall [on/off]` — liga/desliga fala automática na call ao mencionar `@Capri`\n"
                f"• `{prefixo}mandar <@pessoa ou #canal> <mensagem>` — manda DM/recado para outra pessoa ou canal\n"
                f"• `{prefixo}contatos [filtro]` — lista pessoas e canais conhecidos\n"
                f"• `{prefixo}tocar <link ou nome>`, `{prefixo}fila`, `{prefixo}pular`, `{prefixo}pausar`, `{prefixo}continuar`, `{prefixo}parar`, `{prefixo}sair`\n"
                f"• `{prefixo}afinidade` — mostra o humor da Capri com você"
            )

        @bot.event
        async def on_message(message: Any) -> None:
            if message.author == bot.user or message.author.bot:
                return

            self._agenda.registrar_usuario(message.author)
            if message.mentions:
                self._agenda.registrar_lote(list(message.mentions))

            if message.content.startswith(prefixo):
                log.info(
                    "[Discord] Prefixo recebido em #%s (%s): %r",
                    getattr(message.channel, "name", "DM"),
                    message.author,
                    message.content,
                )
                await bot.process_commands(message)
                return

            eh_dm = isinstance(message.channel, discord.DMChannel)
            mencionou = bot.user is not None and bot.user in message.mentions
            eh_canal_dedicado = canal_dedicado_id != 0 and message.channel.id == canal_dedicado_id

            if not (eh_dm or mencionou or eh_canal_dedicado):
                return

            texto = message.content
            if bot.user is not None:
                texto = texto.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "")
            texto = texto.strip()
            if not texto:
                return

            if not self.estado.get("pronto"):
                await message.reply("Calma aí, tô terminando de acordar meu núcleo no PC.")
                return

            eh_dono = dono_id != 0 and message.author.id == dono_id
            hist = self._historicos_canal.setdefault(message.channel.id, [])

            def _executar_cerebro() -> str:
                if eh_dono and eh_dm:
                    with self.lock_execucao:
                        return responder_mensagem_discord(
                            texto=texto,
                            hud=self.hud,
                            client=self.estado.get("client"),
                            modelos=self.estado.get("modelos", []),
                            historico_canal=hist,
                            autor_id=message.author.id,
                            autor_nome=message.author.display_name,
                            eh_dono=True,
                            eh_dm=True,
                            observador=self.estado.get("observador"),
                            agente_reigns=self.estado.get("agente_reigns"),
                            memoria=self.estado.get("memoria"),
                            bot_discord=self,
                        )
                return responder_mensagem_discord(
                    texto=texto,
                    hud=self.hud,
                    client=self.estado.get("client"),
                    modelos=self.estado.get("modelos", []),
                    historico_canal=hist,
                    autor_id=message.author.id,
                    autor_nome=message.author.display_name,
                    eh_dono=eh_dono,
                    eh_dm=eh_dm,
                )

            async with message.channel.typing():
                resposta = await asyncio.to_thread(_executar_cerebro)

            if resposta:
                guild_msg = getattr(message, "guild", None)
                if (
                    not eh_dm
                    and guild_msg is not None
                    and self._voz_auto_guild.get(guild_msg.id, voz_auto_padrao)
                    and not self._tocando_agora.get(guild_msg.id)
                ):
                    vc = guild_msg.voice_client
                    if vc is not None and vc.is_connected():
                        await _enfileirar_fala_call(guild_msg, resposta)

                for i in range(0, len(resposta), 1950):
                    trecho = resposta[i : i + 1950]
                    if i == 0:
                        await message.reply(trecho, mention_author=False)
                    else:
                        await message.channel.send(trecho)

        return bot
