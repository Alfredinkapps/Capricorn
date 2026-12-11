import os
import re
import time
import ctypes
from difflib import SequenceMatcher
from collections.abc import Callable
from typing import Any
import requests

from core.config import ARQUIVO_CONFIG, PASTA_DATA, carregar_configuracoes
from core.logger import obter_logger
from audio.comandos import (
    PADROES_MUSICA_DIRETO,
    PALAVRAS_GENERICAS_MUSICA,
    VERBOS_PEDIR_MUSICA,
    COMANDOS_MIDIA,
    normalizar_frase,
    remover_acentos,
)

log = obter_logger("spotify")

try:
    import spotipy  # type: ignore[import-not-found]
    from spotipy.oauth2 import SpotifyPKCE  # type: ignore[import-not-found]
    SPOTIPY_DISPONIVEL = True
except ImportError:
    spotipy = None
    SpotifyPKCE = None
    SPOTIPY_DISPONIVEL = False

SPOTIFY_REDIRECT_URI_PADRAO = "http://127.0.0.1:8888/callback"
SPOTIFY_SCOPES = (
    "user-read-playback-state "
    "user-modify-playback-state "
    "user-read-currently-playing "
    "user-library-modify"
)

USER32 = ctypes.windll.user32
KERNEL32 = ctypes.windll.kernel32

_CLIENTE_SPOTIFY: Any = None
_ULTIMO_CLIENT_ID = ""
_ULTIMO_REDIRECT_URI = ""
_ULTIMO_CONFIG_MTIME = -1.0
_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
_REGEX_NAO_ALNUM = re.compile(r"[^a-z0-9\s]")
_REGEX_ESPACOS = re.compile(r"\s+")
_REGEX_PARENTESES = re.compile(r"\s*[\(\[].*?[\)\]]")
_REGEX_SUFIXO_FAIXA = re.compile(
    r"\s*-\s*(?:ao vivo|live|remaster.*|acoustic|ac[uú]stic[oa]|remix|radio edit|single version).*$",
    flags=re.IGNORECASE,
)
_REGEX_PREFIXO_MUSICA = re.compile(
    r"^(?:pra\s+mim|para\s+mim|a\s+m[uú]sica|o\s+som|m[uú]sica|som)\s+",
    flags=re.IGNORECASE,
)
_REGEX_SUFIXO_PEDIDO = re.compile(
    r"\s+(?:no\s+spotify|na\s+fila(?:\s+do\s+spotify)?|pra\s+tocar|para\s+tocar|por\s+favor|pfv)$",
    flags=re.IGNORECASE,
)
_REGEX_SEPARADOR_ARTISTA = re.compile(
    r"\s+(?:do|da|dos|das|de|by)\s+|\s+-\s+", flags=re.IGNORECASE
)


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _configurar_win32_clipboard() -> None:
    """Tipagem explícita 64-bit para manipulação segura da área de transferência do Windows."""
    try:
        USER32.OpenClipboard.argtypes = [ctypes.c_void_p]
        USER32.OpenClipboard.restype = ctypes.c_bool
        USER32.CloseClipboard.argtypes = []
        USER32.CloseClipboard.restype = ctypes.c_bool
        USER32.EmptyClipboard.argtypes = []
        USER32.EmptyClipboard.restype = ctypes.c_bool
        USER32.GetClipboardData.argtypes = [ctypes.c_uint]
        USER32.GetClipboardData.restype = ctypes.c_void_p
        USER32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        USER32.SetClipboardData.restype = ctypes.c_void_p

        KERNEL32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        KERNEL32.GlobalAlloc.restype = ctypes.c_void_p
        KERNEL32.GlobalLock.argtypes = [ctypes.c_void_p]
        KERNEL32.GlobalLock.restype = ctypes.c_void_p
        KERNEL32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        KERNEL32.GlobalUnlock.restype = ctypes.c_bool
        KERNEL32.GlobalFree.argtypes = [ctypes.c_void_p]
        KERNEL32.GlobalFree.restype = ctypes.c_void_p
    except Exception:
        pass


_configurar_win32_clipboard()


def _ler_clipboard_texto() -> str | None:
    CF_UNICODETEXT = 13
    if not USER32.OpenClipboard(None):
        return None
    try:
        handle = USER32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = KERNEL32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            KERNEL32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        USER32.CloseClipboard()


def _escrever_clipboard_texto(texto: str) -> bool:
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    dados = texto.encode("utf-16-le") + b"\x00\x00"

    if not USER32.OpenClipboard(None):
        return False
    h_mem = None
    try:
        USER32.EmptyClipboard()
        h_mem = KERNEL32.GlobalAlloc(GMEM_MOVEABLE, len(dados))
        if not h_mem:
            return False
        ptr = KERNEL32.GlobalLock(h_mem)
        if not ptr:
            KERNEL32.GlobalFree(h_mem)
            return False
        try:
            ctypes.memmove(ptr, dados, len(dados))
        finally:
            KERNEL32.GlobalUnlock(h_mem)

        if not USER32.SetClipboardData(CF_UNICODETEXT, h_mem):
            KERNEL32.GlobalFree(h_mem)
            return False
        h_mem = None  # Propriedade transferida para o Windows
        return True
    except Exception as e:
        log.warning("Falha ao escrever na área de transferência: %s", e)
        if h_mem:
            KERNEL32.GlobalFree(h_mem)
        return False
    finally:
        USER32.CloseClipboard()


def _pressionar_tecla_fisica(vk: int, soltar: bool = False) -> None:
    scan = USER32.MapVirtualKeyW(vk, 0)
    USER32.keybd_event(vk, scan, 0x0002 if soltar else 0x0000, 0)


def _enviar_atalho(vk_mod: int, vk_tecla: int) -> None:
    _pressionar_tecla_fisica(vk_mod, False)
    time.sleep(0.025)
    _pressionar_tecla_fisica(vk_tecla, False)
    time.sleep(0.03)
    _pressionar_tecla_fisica(vk_tecla, True)
    time.sleep(0.025)
    _pressionar_tecla_fisica(vk_mod, True)


def _obter_executavel_janela(hwnd: int) -> str:
    pid = ctypes.c_ulong(0)
    USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    h_proc = KERNEL32.OpenProcess(0x1000, False, pid.value)
    if not h_proc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        tamanho = ctypes.c_ulong(512)
        if KERNEL32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(tamanho)):
            return os.path.basename(buf.value).lower()
    finally:
        KERNEL32.CloseHandle(h_proc)
    return ""


def encontrar_janela_spotify() -> int:
    janelas_spotify: list[int] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if hwnd and USER32.IsWindowVisible(hwnd) and USER32.GetWindowTextLengthW(hwnd) > 0:
            rect = _RECT()
            USER32.GetWindowRect(hwnd, ctypes.byref(rect))
            if (rect.right - rect.left) > 300 and (rect.bottom - rect.top) > 300:
                if _obter_executavel_janela(hwnd) == "spotify.exe":
                    janelas_spotify.append(int(hwnd))
                    return False  # Para na primeira janela principal encontrada
        return True

    USER32.EnumWindows(_WNDENUMPROC(_callback), 0)
    return janelas_spotify[0] if janelas_spotify else 0


def _forcar_foco_janela(hwnd: int) -> None:
    try:
        if USER32.IsIconic(hwnd):
            USER32.ShowWindow(hwnd, 9)
            time.sleep(0.18)

        _pressionar_tecla_fisica(0x12, False)
        USER32.BringWindowToTop(hwnd)
        USER32.SetForegroundWindow(hwnd)
        USER32.SwitchToThisWindow(hwnd, True)
        _pressionar_tecla_fisica(0x12, True)
        time.sleep(0.18)
    except Exception as e:
        log.warning("Aviso foco Spotify: %s", e)


# =====================================================================
# NÍVEL 1: SPOTIFY WEB API (SPOTIPY + OAUTH PKCE SEM CLIENT_SECRET)
# =====================================================================
def _obter_cliente_spotipy() -> Any:
    """Inicializa e reutiliza o cliente Spotipy PKCE sem reler o JSON do disco a cada polling."""
    global _CLIENTE_SPOTIFY, _ULTIMO_CLIENT_ID, _ULTIMO_REDIRECT_URI, _ULTIMO_CONFIG_MTIME

    if not SPOTIPY_DISPONIVEL or spotipy is None or SpotifyPKCE is None:
        return None

    try:
        mtime_atual = os.path.getmtime(ARQUIVO_CONFIG) if os.path.exists(ARQUIVO_CONFIG) else 0.0
    except OSError:
        mtime_atual = 0.0

    if mtime_atual == _ULTIMO_CONFIG_MTIME:
        return _CLIENTE_SPOTIFY

    _ULTIMO_CONFIG_MTIME = mtime_atual
    cfg = carregar_configuracoes()
    client_id = str(cfg.get("spotify_client_id", "")).strip()
    redirect_uri = (
        str(cfg.get("spotify_redirect_uri", SPOTIFY_REDIRECT_URI_PADRAO)).strip()
        or SPOTIFY_REDIRECT_URI_PADRAO
    )

    if not client_id:
        _CLIENTE_SPOTIFY = None
        _ULTIMO_CLIENT_ID = ""
        return None

    if (
        _CLIENTE_SPOTIFY is not None
        and client_id == _ULTIMO_CLIENT_ID
        and redirect_uri == _ULTIMO_REDIRECT_URI
    ):
        return _CLIENTE_SPOTIFY

    try:
        caminho_cache = os.path.join(PASTA_DATA, ".spotify_cache")
        auth_manager = SpotifyPKCE(
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=SPOTIFY_SCOPES,
            cache_path=caminho_cache,
            open_browser=True,
        )
        _CLIENTE_SPOTIFY = spotipy.Spotify(auth_manager=auth_manager, requests_timeout=8)
        _ULTIMO_CLIENT_ID = client_id
        _ULTIMO_REDIRECT_URI = redirect_uri
        return _CLIENTE_SPOTIFY
    except Exception as e:
        log.warning("Falha ao criar cliente Spotipy PKCE: %s", e)
        _CLIENTE_SPOTIFY = None
        return None


def _selecionar_dispositivo_spotify(sp: Any) -> dict[str, Any] | None:
    """Retorna o dispositivo ativo (ou o primeiro PC disponível, abrindo o app se necessário)."""
    def _buscar() -> dict[str, Any] | None:
        resp = sp.devices()
        lista = resp.get("devices", []) if isinstance(resp, dict) else []
        if not lista:
            return None
        for dev in lista:
            if dev.get("is_active"):
                return dev
        for dev in lista:
            if str(dev.get("type", "")).lower() == "computer":
                return dev
        return lista[0]

    dispositivo = _buscar()
    if dispositivo is not None:
        return dispositivo

    # Se o Spotify Desktop ainda não está aberto, abre e aguarda registrar o dispositivo
    if encontrar_janela_spotify() == 0:
        try:
            os.startfile("spotify:")
            for _ in range(12):
                time.sleep(0.5)
                dispositivo = _buscar()
                if dispositivo is not None:
                    return dispositivo
        except Exception:
            pass

    return None


def _norm_busca(texto: str) -> str:
    s = remover_acentos((texto or "").lower())
    s = _REGEX_NAO_ALNUM.sub(" ", s)
    return _REGEX_ESPACOS.sub(" ", s).strip()


def _limpar_titulo_faixa(nome: str) -> str:
    limpo = _REGEX_PARENTESES.sub("", nome or "")
    limpo = _REGEX_SUFIXO_FAIXA.sub("", limpo)
    return _norm_busca(limpo)


def _separar_musica_e_artista(termo: str) -> tuple[str, str]:
    limpo = (termo or "").strip(" .,!?\"'")
    limpo = _REGEX_PREFIXO_MUSICA.sub("", limpo)
    for _ in range(2):
        limpo = _REGEX_SUFIXO_PEDIDO.sub("", limpo).strip()

    matches = list(_REGEX_SEPARADOR_ARTISTA.finditer(limpo))
    if matches:
        m = matches[-1]
        musica = limpo[:m.start()].strip(" -.,!?")
        artista = limpo[m.end():].strip(" -.,!?")
        if len(musica) >= 2 and len(artista) >= 2:
            return musica, artista
    return limpo, ""


def _pontuar_faixa(
    faixa: dict[str, Any],
    musica_req: str,
    artista_req: str,
    termo_completo: str,
) -> float:
    titulo_raw = str(faixa.get("name", ""))
    titulo_norm = _norm_busca(titulo_raw)
    titulo_base = _limpar_titulo_faixa(titulo_raw)

    artistas_list = [
        str(a.get("name", "")) for a in (faixa.get("artists") or []) if a.get("name")
    ]
    artistas_norm = [_norm_busca(a) for a in artistas_list]
    artistas_juntos = " ".join(artistas_norm)
    artistas_sem_espaco = [a.replace(" ", "") for a in artistas_norm]

    m_norm = _norm_busca(musica_req)
    a_norm = _norm_busca(artista_req)
    a_sem_espaco = a_norm.replace(" ", "")

    sim_titulo = max(
        SequenceMatcher(None, m_norm, titulo_norm).ratio(),
        SequenceMatcher(None, m_norm, titulo_base).ratio(),
    )
    if m_norm and (m_norm == titulo_base or m_norm == titulo_norm):
        sim_titulo = 1.0
    elif m_norm and m_norm in titulo_base:
        sim_titulo = max(sim_titulo, 0.88)

    if a_norm:
        melhor_a = 0.0
        for an, ase in zip(artistas_norm, artistas_sem_espaco):
            if a_norm == an or a_sem_espaco == ase:
                melhor_a = 1.0
                break
            if a_norm in an or a_sem_espaco in ase or (len(an) >= 4 and an in a_norm):
                melhor_a = max(melhor_a, 0.92)
            melhor_a = max(
                melhor_a,
                SequenceMatcher(None, a_norm, an).ratio(),
                SequenceMatcher(None, a_sem_espaco, ase).ratio(),
            )
        score = (sim_titulo * 0.60) + (melhor_a * 0.35)
    else:
        t_norm = _norm_busca(termo_completo)
        sim_combo = SequenceMatcher(
            None, t_norm, f"{titulo_base} {artistas_juntos}".strip()
        ).ratio()
        score = max(sim_titulo, sim_combo) * 0.95

    termo_l = _norm_busca(termo_completo)
    for lixo in ("karaoke", "tribute", "cover", "instrumental", "8 bit", "lullaby", "made famous"):
        if (lixo in titulo_norm or lixo in artistas_juntos) and lixo not in termo_l:
            score -= 0.25

    pop = float(faixa.get("popularity", 0) or 0)
    score += min(0.05, (pop / 100.0) * 0.05)
    return score


def _buscar_melhor_faixa_spotify(
    sp: Any,
    termo: str,
    corretor_ia: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any] | None, float]:
    """Busca múltiplos candidatos sem preposições ('do'/'da') e ranqueia por título + artista."""

    def _pesquisar(q_texto: str) -> tuple[dict[str, Any] | None, float]:
        musica, artista = _separar_musica_e_artista(q_texto)
        consultas: list[str] = []
        if artista:
            consultas.append(f"{musica} {artista}")
            if " " in artista:
                consultas.append(f"{musica} {artista.replace(' ', '')}")
            consultas.append(f'track:"{musica}" artist:"{artista}"')
        else:
            consultas.append(musica)

        vistos: set[str] = set()
        melhor: dict[str, Any] | None = None
        melhor_sc = -1.0

        for q in consultas:
            try:
                res = sp.search(q=q, type="track", limit=8, market="BR")
                itens = (res.get("tracks") or {}).get("items") or []
            except Exception as e:
                log.debug("Aviso busca Spotify q='%s': %s", q, e)
                continue

            for faixa in itens:
                if not isinstance(faixa, dict) or not faixa.get("uri"):
                    continue
                uri = str(faixa["uri"])
                if uri in vistos:
                    continue
                vistos.add(uri)
                sc = _pontuar_faixa(faixa, musica, artista, q_texto)
                if sc > melhor_sc:
                    melhor_sc = sc
                    melhor = faixa

            if melhor_sc >= 0.88:
                break
        return melhor, melhor_sc

    melhor_faixa, melhor_score = _pesquisar(termo)

    if (melhor_faixa is None or melhor_score < 0.72) and corretor_ia is not None:
        try:
            termo_corrigido = (corretor_ia(termo) or "").strip()
            if termo_corrigido and _norm_busca(termo_corrigido) != _norm_busca(termo):
                faixa_ia, score_ia = _pesquisar(termo_corrigido)
                if faixa_ia is not None and score_ia > melhor_score:
                    melhor_faixa, melhor_score = faixa_ia, score_ia
        except Exception as e:
            log.debug("Aviso correção IA na busca Spotify: %s", e)

    if melhor_faixa is not None:
        art = ", ".join(a.get("name", "") for a in (melhor_faixa.get("artists") or [])[:2])
        log.info(
            "[Spotify Busca] pedido='%s' => '%s - %s' (score=%.2f)",
            termo,
            melhor_faixa.get("name", ""),
            art,
            melhor_score,
        )
    return melhor_faixa, melhor_score


def _tocar_via_web_api(
    termo: str,
    corretor_ia: Callable[[str], str] | None = None,
) -> str | None:
    """Tenta buscar e tocar via Spotify Web API. Retorna None para acionar o fallback local."""
    sp = _obter_cliente_spotipy()
    if sp is None:
        return None

    try:
        dispositivo = _selecionar_dispositivo_spotify(sp)
        if dispositivo is None:
            log.info("Spotipy sem dispositivo ativo -> usando fallback local.")
            return None

        device_id = str(dispositivo["id"])
        termo_lower = termo.lower()
        quer_playlist = any(p in termo_lower for p in ("playlist", "mix", "lo-fi", "lofi"))

        if quer_playlist:
            res_pl = sp.search(q=termo, type="playlist", limit=1, market="BR")
            itens_pl = (res_pl.get("playlists") or {}).get("items") or []
            itens_pl = [p for p in itens_pl if isinstance(p, dict) and p.get("uri")]
            if itens_pl:
                pl = itens_pl[0]
                sp.start_playback(device_id=device_id, context_uri=pl["uri"])
                nome_pl = str(pl.get("name", termo))
                log.info("[Spotify API] Tocando playlist: %s", nome_pl)
                return f"Tocando a playlist {nome_pl} no Spotify."

        faixa, _ = _buscar_melhor_faixa_spotify(sp, termo, corretor_ia=corretor_ia)
        if faixa is None:
            return f"Não encontrei nenhuma música para '{termo}' no Spotify."

        uri = str(faixa["uri"])
        titulo = str(faixa.get("name", termo))
        artistas = faixa.get("artists") or []
        artista = str(artistas[0].get("name", "")) if artistas else ""

        sp.start_playback(device_id=device_id, uris=[uri])
        log.info("[Spotify API] Tocando faixa: %s - %s", titulo, artista)
        if artista:
            return f"Tocando {titulo}, de {artista}, no Spotify."
        return f"Tocando {titulo} no Spotify."
    except Exception as e:
        log.warning("Spotify Web API falhou (%s) -> usando fallback local.", e)
        return None


# =====================================================================
# NÍVEL 2: FALLBACK LOCAL SEM PIXEL FIXO (CTRL+K + CLIPBOARD + SHIFT+ENTER)
# =====================================================================
def _garantir_spotify_aberto() -> tuple[int, bool]:
    hwnd = encontrar_janela_spotify()
    if hwnd:
        return hwnd, True

    try:
        os.startfile("spotify:")
    except Exception:
        return 0, False

    for _ in range(16):
        time.sleep(0.5)
        hwnd = encontrar_janela_spotify()
        if hwnd:
            time.sleep(1.5)
            return hwnd, False
    return 0, False


def _tocar_via_atalho_teclado(termo: str) -> str:
    """Busca e dá play usando apenas atalhos nativos do Spotify Desktop (independente de DPI/resolução)."""
    janela_anterior = int(USER32.GetForegroundWindow())
    hwnd_sp, ja_estava_aberto = _garantir_spotify_aberto()
    if not hwnd_sp:
        return "Não consegui abrir ou localizar o aplicativo do Spotify instalado."

    VK_SHIFT = 0x10
    VK_CONTROL = 0x11
    VK_RETURN = 0x0D
    VK_ESCAPE = 0x1B
    VK_A = 0x41
    VK_K = 0x4B
    VK_V = 0x56

    clipboard_backup = _ler_clipboard_texto()
    try:
        _forcar_foco_janela(hwnd_sp)
        time.sleep(0.12)

        # Abre a Busca Rápida (Ctrl+K), limpa o campo (Ctrl+A) e cola o nome da música (Ctrl+V)
        _enviar_atalho(VK_CONTROL, VK_K)
        time.sleep(0.32)

        if not _escrever_clipboard_texto(termo):
            return "Não consegui enviar o nome da música para a busca do Spotify."

        _enviar_atalho(VK_CONTROL, VK_A)
        time.sleep(0.05)
        _enviar_atalho(VK_CONTROL, VK_V)
        time.sleep(0.85)

        # Shift+Enter reproduz imediatamente o primeiro resultado na busca rápida do Spotify
        _enviar_atalho(VK_SHIFT, VK_RETURN)
        time.sleep(0.18)
        _pressionar_tecla_fisica(VK_ESCAPE, False)
        _pressionar_tecla_fisica(VK_ESCAPE, True)

        if janela_anterior and janela_anterior != hwnd_sp:
            time.sleep(0.10)
            _forcar_foco_janela(janela_anterior)

        log.info("[Spotify Fallback Ctrl+K] Busca enviada: '%s'", termo)
        return (
            f"Trocando para {termo} no Spotify."
            if ja_estava_aberto
            else f"Colocando {termo} para tocar no Spotify."
        )
    except Exception as e:
        log.warning("Aviso no fallback Ctrl+K do Spotify: %s", e)
        return f"Tive um problema ao controlar o Spotify: {e}"
    finally:
        if clipboard_backup is not None:
            _escrever_clipboard_texto(clipboard_backup)


# =====================================================================
# API PÚBLICA DO MÓDULO
# =====================================================================
def tocar_musica_spotify(
    nome_musica: str,
    corretor_ia: Callable[[str], str] | None = None,
) -> str:
    limpo = (nome_musica or "").strip()
    if not limpo:
        return "Qual música você quer que eu coloque no Spotify?"

    # Nível 1: Web API (segundo plano, sem tirar o foco de jogos/VS Code)
    resposta_api = _tocar_via_web_api(limpo, corretor_ia=corretor_ia)
    if resposta_api is not None:
        return resposta_api

    # Nível 2: Atalhos de teclado (zero coordenada fixa)
    return _tocar_via_atalho_teclado(limpo)


def _obter_token_acesso_spotipy(sp: Any) -> str:
    """Obtém o access token OAuth válido do auth_manager do Spotipy."""
    auth_manager = getattr(sp, "auth_manager", None)
    if auth_manager is None:
        return ""
    try:
        token = auth_manager.get_access_token(as_dict=False)
        return str(token or "").strip()
    except TypeError:
        info = auth_manager.get_access_token()
        if isinstance(info, dict):
            return str(info.get("access_token", "")).strip()
        return str(info or "").strip()
    except Exception as e:
        log.warning("Falha ao obter token de acesso do Spotify: %s", e)
        return ""


def obter_musica_atual_spotify() -> str:
    """Retorna o nome da música e artista que estão tocando agora no Spotify."""
    sp = _obter_cliente_spotipy()
    if sp is None:
        return (
            "A Spotify Web API não está configurada. "
            "Coloque seu Spotify Client ID em CONFIG para eu consultar a música atual."
        )

    try:
        atual = sp.current_user_playing_track()
        if not atual or not atual.get("item"):
            playback = sp.current_playback()
            atual = playback if isinstance(playback, dict) else None

        if not atual or not atual.get("item"):
            return "Não tem nenhuma música tocando no seu Spotify agora."

        item = atual["item"]
        tocando = bool(atual.get("is_playing", False))
        tipo = str(item.get("type", "track"))
        titulo = str(item.get("name", "Faixa desconhecida"))

        if tipo == "episode":
            show = (item.get("show") or {}).get("name", "")
            prefixo = "Está tocando o episódio" if tocando else "O Spotify está pausado no episódio"
            return f"{prefixo} {titulo}, de {show}." if show else f"{prefixo} {titulo}."

        artistas = [str(a.get("name", "")) for a in (item.get("artists") or []) if a.get("name")]
        artista_str = ", ".join(artistas[:2])
        album = str((item.get("album") or {}).get("name", ""))

        prefixo = "Está tocando" if tocando else "O Spotify está pausado em"
        if artista_str and album and album.lower() != titulo.lower():
            return f"{prefixo} {titulo}, de {artista_str}, do álbum {album}."
        if artista_str:
            return f"{prefixo} {titulo}, de {artista_str}."
        return f"{prefixo} {titulo}."
    except Exception as e:
        log.warning("Erro ao consultar música atual no Spotify: %s", e)
        return "Não consegui consultar o que está tocando no Spotify agora."


def adicionar_musica_fila_spotify(
    nome_musica: str,
    corretor_ia: Callable[[str], str] | None = None,
) -> str:
    """Busca uma faixa no Spotify e adiciona na fila de reprodução sem interromper a atual."""
    termo = (nome_musica or "").strip()
    if not termo:
        return "Qual música você quer colocar na fila do Spotify?"

    sp = _obter_cliente_spotipy()
    if sp is None:
        return (
            "Para adicionar músicas na fila, configure seu Spotify Client ID em CONFIG "
            "para ativar a Spotify Web API."
        )

    try:
        dispositivo = _selecionar_dispositivo_spotify(sp)
        if dispositivo is None:
            return "Não encontrei nenhum dispositivo ativo do Spotify. Abra o Spotify primeiro."

        faixa, _ = _buscar_melhor_faixa_spotify(sp, termo, corretor_ia=corretor_ia)
        if faixa is None:
            return f"Não encontrei nenhuma música para '{termo}' no Spotify."

        uri = str(faixa["uri"])
        titulo = str(faixa.get("name", termo))
        artistas = faixa.get("artists") or []
        artista = str(artistas[0].get("name", "")) if artistas else ""

        sp.add_to_queue(uri=uri, device_id=str(dispositivo["id"]))
        log.info("[Spotify API] Adicionada à fila: %s - %s", titulo, artista)
        if artista:
            return f"Adicionei {titulo}, de {artista}, à fila do Spotify."
        return f"Adicionei {titulo} à fila do Spotify."
    except Exception as e:
        log.warning("Erro ao adicionar música na fila do Spotify: %s", e)
        return "Não consegui adicionar essa música na fila do Spotify agora."


def curtir_musica_atual_spotify() -> str:
    """Salva a música atual nas Músicas Curtidas usando o endpoint PUT /me/library."""
    sp = _obter_cliente_spotipy()
    if sp is None:
        return (
            "Para curtir músicas pelo comando, configure seu Spotify Client ID em CONFIG "
            "para ativar a Spotify Web API."
        )

    try:
        atual = sp.current_user_playing_track()
        if not atual or not atual.get("item"):
            return "Não tem nenhuma música tocando no Spotify agora para curtir."

        item = atual["item"]
        uri = str(item.get("uri", "")).strip()
        track_id = str(item.get("id", "")).strip()
        titulo = str(item.get("name", "essa faixa"))
        artistas = item.get("artists") or []
        artista = str(artistas[0].get("name", "")) if artistas else ""

        if not uri:
            return "Essa faixa atual não possui URI válida do Spotify para salvar."

        token = _obter_token_acesso_spotipy(sp)
        if not token:
            return "Não consegui validar sua sessão do Spotify. Tente autorizar novamente."

        resp = requests.put(
            "https://api.spotify.com/v1/me/library",
            params={"uris": uri},
            headers={"Authorization": f"Bearer {token}"},
            timeout=8,
        )

        if resp.status_code in (200, 201, 204):
            log.info("[Spotify API] Música curtida via PUT /me/library: %s - %s", titulo, artista)
            if artista:
                return f"Curti {titulo}, de {artista}, e salvei na sua biblioteca."
            return f"Curti {titulo} e salvei na sua biblioteca."

        if resp.status_code == 403:
            log.warning("[Spotify API] 403 ao curtir (permissão user-library-modify ausente): %s", resp.text)
            return (
                "Falta permissão para editar sua biblioteca do Spotify. "
                "Apague o arquivo data/.spotify_cache e autorize a conta novamente."
            )

        if resp.status_code == 404 and track_id:
            sp.current_user_saved_tracks_add([track_id])
            log.info("[Spotify API] Música curtida via fallback /me/tracks: %s", titulo)
            return f"Curti {titulo} no Spotify."

        log.warning("[Spotify API] Erro HTTP %d ao curtir: %s", resp.status_code, resp.text)
        return f"O Spotify recusou o pedido de curtir (erro {resp.status_code})."
    except Exception as e:
        log.warning("Erro ao curtir música atual no Spotify: %s", e)
        return "Não consegui curtir a música atual no Spotify agora."


def ajustar_volume_spotify(acao: str, nivel_porcentagem: int = -1) -> str:
    # Nível 1: Volume exato em segundo plano via Web API
    sp = _obter_cliente_spotipy()
    if sp is not None:
        try:
            dispositivo = _selecionar_dispositivo_spotify(sp)
            if dispositivo is not None:
                device_id = str(dispositivo["id"])
                vol_atual = int(dispositivo.get("volume_percent") or 50)
                if nivel_porcentagem >= 0:
                    alvo = max(0, min(100, int(nivel_porcentagem)))
                elif acao == "aumentar":
                    alvo = min(100, vol_atual + 15)
                else:
                    alvo = max(0, vol_atual - 15)
                sp.volume(alvo, device_id=device_id)
                log.info("[Spotify API] Volume definido para %d%%", alvo)
                return f"Volume do Spotify em {alvo} por cento."
        except Exception as e:
            log.warning("Volume via Spotify API falhou (%s) -> fallback local.", e)

    # Nível 2: Atalhos Ctrl+Seta no Spotify Desktop
    janela_anterior = int(USER32.GetForegroundWindow())
    hwnd_sp = encontrar_janela_spotify()
    VK_CONTROL, VK_UP, VK_DOWN = 0x11, 0x26, 0x28

    if hwnd_sp:
        try:
            _forcar_foco_janela(hwnd_sp)
            if nivel_porcentagem >= 0:
                nivel = max(0, min(100, nivel_porcentagem))
                for _ in range(18):
                    _enviar_atalho(VK_CONTROL, VK_DOWN)
                    time.sleep(0.012)
                for _ in range(round((nivel / 100.0) * 16)):
                    _enviar_atalho(VK_CONTROL, VK_UP)
                    time.sleep(0.012)
                msg = f"Volume do Spotify em {nivel} por cento."
            elif acao == "aumentar":
                for _ in range(5):
                    _enviar_atalho(VK_CONTROL, VK_UP)
                    time.sleep(0.015)
                msg = "Aumentando o volume do Spotify."
            else:
                for _ in range(5):
                    _enviar_atalho(VK_CONTROL, VK_DOWN)
                    time.sleep(0.015)
                msg = "Abaixando o volume do Spotify."

            if janela_anterior and janela_anterior != hwnd_sp:
                time.sleep(0.06)
                _forcar_foco_janela(janela_anterior)
            return msg
        except Exception as e:
            log.warning("Aviso volume Spotify: %s", e)

    tecla_win = 0xAF if acao == "aumentar" else 0xAE
    for _ in range(5):
        USER32.keybd_event(tecla_win, 0, 1, 0)
        USER32.keybd_event(tecla_win, 0, 3, 0)
    return "Volume ajustado."


def controlar_midia_windows(acao: str) -> str:
    acao_limpa = (acao or "").lower().strip()

    # Nível 1: Controle direto via Web API se configurado e ativo
    sp = _obter_cliente_spotipy()
    if sp is not None:
        try:
            dispositivo = _selecionar_dispositivo_spotify(sp)
            if dispositivo is not None:
                device_id = str(dispositivo["id"])
                if acao_limpa == "pausar":
                    sp.pause_playback(device_id=device_id)
                    return "Reprodução pausada no Spotify."
                if acao_limpa == "continuar":
                    sp.start_playback(device_id=device_id)
                    return "Retomando a música no Spotify."
                if acao_limpa == "proxima":
                    sp.next_track(device_id=device_id)
                    return "Próxima faixa no Spotify."
                if acao_limpa == "anterior":
                    sp.previous_track(device_id=device_id)
                    return "Faixa anterior no Spotify."
        except Exception as e:
            log.debug("Fallback mídia Web API -> teclas Windows: %s", e)

    # Nível 2: Teclas multimídia globais do Windows
    mapa = {
        "pausar": (0xB3, "Reprodução pausada."),
        "continuar": (0xB3, "Retomando a música."),
        "proxima": (0xB0, "Próxima faixa."),
        "anterior": (0xB1, "Faixa anterior."),
    }
    if acao_limpa not in mapa:
        return "Comando de mídia não reconhecido."
    tecla_vk, msg = mapa[acao_limpa]
    USER32.keybd_event(tecla_vk, 0, 1, 0)
    USER32.keybd_event(tecla_vk, 0, 3, 0)
    return msg

def _titulo_janela_spotify() -> str:
    """Lê o título da janela principal do Spotify Desktop (funciona mesmo minimizado)."""
    titulos: list[str] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if hwnd and USER32.IsWindowVisible(hwnd):
            tamanho = USER32.GetWindowTextLengthW(hwnd)
            if tamanho > 0 and _obter_executavel_janela(hwnd) == "spotify.exe":
                buf = ctypes.create_unicode_buffer(tamanho + 1)
                USER32.GetWindowTextW(hwnd, buf, tamanho + 1)
                texto = buf.value.strip()
                if texto:
                    titulos.append(texto)
                    return False  # Para imediatamente ao encontrar a janela do Spotify
        return True

    try:
        USER32.EnumWindows(_WNDENUMPROC(_callback), 0)
    except Exception:
        return ""
    return titulos[0] if titulos else ""


def esta_tocando_musica_spotify() -> bool:
    """Retorna True enquanto houver música tocando no Spotify (via Web API ou título da janela)."""
    caminho_cache = os.path.join(PASTA_DATA, ".spotify_cache")
    if os.path.exists(caminho_cache):
        sp = _obter_cliente_spotipy()
        if sp is not None:
            try:
                atual = sp.current_user_playing_track()
                if isinstance(atual, dict):
                    return bool(atual.get("is_playing", False))
                return False
            except Exception as e:
                log.debug("Monitor Spotify API falhou (%s) -> checando janela local.", e)

    titulo = _titulo_janela_spotify()
    if not titulo:
        return False
    if titulo.lower() in ("spotify", "spotify free", "spotify premium"):
        return False
    return " - " in titulo or " – " in titulo

def detectar_pedido_musica(comando: str) -> tuple[bool, str]:
    cmd = normalizar_frase(comando)

    # Ignora se for comando de pausar, continuar, pular, voltar ou volume
    for lista_midia in COMANDOS_MIDIA.values():
        if any(f in cmd for f in lista_midia):
            return False, ""
    if "volume" in cmd:
        return False, ""
    cmd_sem_acento = remover_acentos(cmd)
    if any(
        termo in cmd_sem_acento
        for termo in (
            "na fila", "a fila", "que musica", "qual musica", "musica atual",
            "curtir", "curte", "curta", "favoritar", "favorita", "curtidas",
            "no youtube", "do youtube", "pelo youtube", "no yt",
        )
    ):
        return False, ""

    gatilhos_busca = ("música", "musica", "som", "spotify") + VERBOS_PEDIR_MUSICA
    if any(p in cmd for p in gatilhos_busca):
        for regex in PADROES_MUSICA_DIRETO:
            m = regex.search(cmd)
            if m:
                nome = m.group(1).strip(" .,!?")
                if nome and nome not in PALAVRAS_GENERICAS_MUSICA:
                    return True, nome

    if any(p in cmd for p in ("música", "musica", "som")) and any(
        v in cmd for v in VERBOS_PEDIR_MUSICA
    ):
        return True, ""

    return False, ""