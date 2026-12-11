"""
Abertura de sites e pesquisas no navegador padrão do Windows.

Fluxo de resolução:
1. Catálogo rápido de sites populares (latência zero, ex.: YouTube, Google, GitHub, Twitch).
2. Domínios explícitos digitados ou falados (ex.: "kabum.com.br", "g1 ponto com").
3. Busca real da página oficial para sites/páginas não catalogados (via DuckDuckGo HTML,
   com cache em RAM e fallback automático para busca no Google no navegador padrão).
4. Somente URLs http/https com host válido são abertas (nunca arquivos locais ou comandos).
"""
from __future__ import annotations

import os
import re
import html
import unicodedata
import webbrowser
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlparse

import requests

from core.logger import obter_logger

log = obter_logger("navegador")

_SESSAO_HTTP = requests.Session()
_HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.7",
}
_CACHE_URLS_RESOLVIDAS: OrderedDict[str, str] = OrderedDict()
_MAX_CACHE_URLS = 64


# =====================================================================
# 1. CATÁLOGO DE SITES CONHECIDOS
# =====================================================================
@dataclass(frozen=True)
class Site:
    nome: str
    url: str
    apelidos: tuple[str, ...]
    url_busca: str = ""  # Template com {q} (query string) ou {p} (segmento de caminho)
    artigo: str = "o"    # "o" -> "no YouTube" | "a" -> "na Amazon"

    @property
    def preposicao(self) -> str:
        return "na" if self.artigo == "a" else "no"


SITES_CONHECIDOS: tuple[Site, ...] = (
    Site("YouTube", "https://www.youtube.com",
         ("youtube", "yt", "you tube", "iutube", "iutubi", "youtubi", "io tube"),
         "https://www.youtube.com/results?search_query={q}"),
    Site("YouTube Music", "https://music.youtube.com",
         ("youtube music", "yt music"), "https://music.youtube.com/search?q={q}"),
    Site("Google", "https://www.google.com",
         ("google", "gugou", "gugo"), "https://www.google.com/search?q={q}"),
    Site("Google Imagens", "https://images.google.com",
         ("google imagens", "imagens do google", "google images"),
         "https://www.google.com/search?tbm=isch&q={q}"),
    Site("Google Maps", "https://www.google.com/maps",
         ("google maps", "maps", "mapa", "mapas"), "https://www.google.com/maps/search/{p}"),
    Site("Gmail", "https://mail.google.com",
         ("gmail", "g mail", "email", "e-mail", "meu email", "meu e-mail", "meus emails"),
         "https://mail.google.com/mail/u/0/#search/{p}"),
    Site("Google Drive", "https://drive.google.com",
         ("google drive", "drive"), "https://drive.google.com/drive/search?q={q}"),
    Site("Google Docs", "https://docs.google.com",
         ("google docs", "google documentos")),
    Site("Google Agenda", "https://calendar.google.com",
         ("google agenda", "google calendar"), artigo="a"),
    Site("Google Tradutor", "https://translate.google.com",
         ("google tradutor", "tradutor", "google translate"),
         "https://translate.google.com/?sl=auto&tl=pt&text={q}"),
    Site("Gemini", "https://gemini.google.com", ("gemini",)),
    Site("ChatGPT", "https://chatgpt.com", ("chatgpt", "chat gpt")),
    Site("Claude", "https://claude.ai", ("claude",)),
    Site("GitHub", "https://github.com", ("github", "git hub"), "https://github.com/search?q={q}"),
    Site("GitLab", "https://gitlab.com", ("gitlab", "git lab"), "https://gitlab.com/search?search={q}"),
    Site("Stack Overflow", "https://stackoverflow.com",
         ("stack overflow", "stackoverflow"), "https://stackoverflow.com/search?q={q}"),
    Site("Wikipédia", "https://pt.wikipedia.org",
         ("wikipedia", "wiki"), "https://pt.wikipedia.org/w/index.php?search={q}", artigo="a"),
    Site("Twitch", "https://www.twitch.tv",
         ("twitch", "tuite tv"), "https://www.twitch.tv/search?term={q}", artigo="a"),
    Site("Netflix", "https://www.netflix.com",
         ("netflix",), "https://www.netflix.com/search?q={q}", artigo="a"),
    Site("Prime Video", "https://www.primevideo.com", ("prime video", "amazon prime video")),
    Site("Disney+", "https://www.disneyplus.com", ("disney plus", "disney+")),
    Site("Max", "https://www.max.com", ("hbo max", "max streaming")),
    Site("Crunchyroll", "https://www.crunchyroll.com",
         ("crunchyroll",), "https://www.crunchyroll.com/search?q={q}"),
    Site("Globoplay", "https://globoplay.globo.com",
         ("globoplay", "globo play"), "https://globoplay.globo.com/busca/?q={q}"),
    Site("Instagram", "https://www.instagram.com", ("instagram", "insta")),
    Site("X (Twitter)", "https://x.com", ("twitter", "x.com"), "https://x.com/search?q={q}"),
    Site("Facebook", "https://www.facebook.com",
         ("facebook", "face"), "https://www.facebook.com/search/top?q={q}"),
    Site("Reddit", "https://www.reddit.com", ("reddit",), "https://www.reddit.com/search/?q={q}"),
    Site("LinkedIn", "https://www.linkedin.com",
         ("linkedin", "linkedim"), "https://www.linkedin.com/search/results/all/?keywords={q}"),
    Site("TikTok", "https://www.tiktok.com",
         ("tiktok", "tik tok"), "https://www.tiktok.com/search?q={q}"),
    Site("Pinterest", "https://br.pinterest.com",
         ("pinterest",), "https://br.pinterest.com/search/pins/?q={q}"),
    Site("WhatsApp Web", "https://web.whatsapp.com", ("whatsapp web", "zap web")),
    Site("Discord Web", "https://discord.com/app", ("discord web",)),
    Site("Telegram Web", "https://web.telegram.org", ("telegram web",)),
    Site("Spotify Web", "https://open.spotify.com",
         ("spotify web",), "https://open.spotify.com/search/{p}"),
    Site("Amazon", "https://www.amazon.com.br",
         ("amazon",), "https://www.amazon.com.br/s?k={q}", artigo="a"),
    Site("Mercado Livre", "https://www.mercadolivre.com.br",
         ("mercado livre", "mercadolivre"), "https://lista.mercadolivre.com.br/{p}"),
    Site("Shopee", "https://shopee.com.br",
         ("shopee",), "https://shopee.com.br/search?keyword={q}", artigo="a"),
    Site("AliExpress", "https://pt.aliexpress.com",
         ("aliexpress", "ali express"), "https://pt.aliexpress.com/wholesale?SearchText={q}"),
    Site("KaBuM!", "https://www.kabum.com.br",
         ("kabum", "kabum!"), "https://www.kabum.com.br/busca/{p}", artigo="a"),
    Site("Pichau", "https://www.pichau.com.br",
         ("pichau",), "https://www.pichau.com.br/search?q={q}", artigo="a"),
    Site("Terabyte", "https://www.terabyteshop.com.br",
         ("terabyte", "terabyteshop"), "https://www.terabyteshop.com.br/busca?str={q}", artigo="a"),
    Site("Magazine Luiza", "https://www.magazineluiza.com.br",
         ("magalu", "magazine luiza"), "https://www.magazineluiza.com.br/busca/{p}/", artigo="a"),
    Site("G1", "https://g1.globo.com", ("g1", "g1 noticias")),
    Site("Globo Esporte", "https://ge.globo.com", ("ge", "globo esporte", "globoesporte")),
    Site("UOL", "https://www.uol.com.br", ("uol",)),
    Site("Steam (loja)", "https://store.steampowered.com",
         ("steam store", "loja da steam", "loja steam"),
         "https://store.steampowered.com/search/?term={q}", artigo="a"),
    Site("Epic Games Store", "https://store.epicgames.com",
         ("epic store", "loja da epic", "epic games store"),
         "https://store.epicgames.com/pt-BR/browse?q={q}", artigo="a"),
    Site("Canva Web", "https://www.canva.com", ("canva web",)),
    Site("Notion Web", "https://www.notion.so", ("notion web",)),
    Site("Outlook", "https://outlook.live.com", ("outlook", "hotmail")),
    Site("Gov.br", "https://www.gov.br", ("gov br", "gov.br")),
)

# Navegadores aceitos em "abre o youtube no chrome" (App Paths registrados pelo Windows)
NAVEGADORES_EXECUTAVEIS: dict[str, str] = {
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "firefox": "firefox.exe",
    "brave": "brave.exe",
    "opera": "opera.exe",
    "opera gx": "opera.exe",
}


def _normalizar(texto: str) -> str:
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"\s+", " ", sem_acento.lower()).strip(" .,!?;:\"'")


_INDICE_SITES: dict[str, Site] = {}
for _site in SITES_CONHECIDOS:
    for _apelido in (_site.nome, *_site.apelidos):
        _INDICE_SITES.setdefault(_normalizar(_apelido), _site)

_ALT_SITES = "|".join(
    re.escape(a) for a in sorted(_INDICE_SITES, key=len, reverse=True)
)
_ALT_NAVEGADORES = "|".join(
    re.escape(n) for n in sorted(NAVEGADORES_EXECUTAVEIS, key=len, reverse=True)
)


# =====================================================================
# 2. RESOLUÇÃO DE SITES, DOMÍNIOS, BUSCA DE PÁGINA OFICIAL E URLS
# =====================================================================
_REGEX_PONTO_FALADO = (
    (re.compile(r"\s*\bponto\s+com\s+ponto\s+br\b"), ".com.br"),
    (re.compile(r"\s*\bponto\s+(com|br|net|org|io|dev|gg|tv|app|me|ai|gov|edu)\b"), r".\1"),
    (re.compile(r"\s*\bponto\s*"), "."),
)
# Whitelist de TLDs evita confundir arquivos locais (relatorio.pdf, main.py, setup.exe) com sites
_TLDS_ACEITOS = (
    "com|br|net|org|io|dev|gg|tv|app|me|ai|co|info|xyz|gov|edu|uk|us|pt|de|fr|es|it|jp|"
    "ca|au|ar|mx|cl|ly|sh|to|fm|live|store|online|site|tech|games|news|blog|wiki|link|art|top"
)
_REGEX_DOMINIO = re.compile(
    r"^(?:https?://)?(?:www\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    rf"(?:\.[a-z0-9-]+)*\.(?:{_TLDS_ACEITOS})(?:[/?#]\S*)?$"
)
_REGEX_ARTIGO_INICIAL = re.compile(
    r"^(?:(?:o|a|os|as|um|uma)\s+)?(?:(?:site|pagina|portal|link|endereco)\s+"
    r"(?:oficial\s+)?(?:do|da|de|dos|das)?\s*)?"
)
_REGEX_LINK_DDG = re.compile(
    r'<a[^>]+class="[^"]*\bresult__a\b[^"]*"[^>]+href="([^"]+)"',
    re.IGNORECASE,
)


def _como_dominio(texto_normalizado: str) -> str:
    """Converte 'g1 ponto com' / 'kabum.com.br' em URL https; retorna '' se não parecer domínio."""
    candidato = texto_normalizado
    for regex, sub in _REGEX_PONTO_FALADO:
        candidato = regex.sub(sub, candidato)
    candidato = candidato.replace(" ", "")
    if not _REGEX_DOMINIO.match(candidato):
        return ""
    return candidato if candidato.startswith(("http://", "https://")) else f"https://{candidato}"


def buscar_site_conhecido(nome: str) -> Site | None:
    alvo = _REGEX_ARTIGO_INICIAL.sub("", _normalizar(nome)).strip()
    return _INDICE_SITES.get(alvo)


def resolver_site(nome: str) -> tuple[str, str] | None:
    """Retorna (nome_exibicao, url) para um site conhecido ou domínio explícito."""
    alvo = _REGEX_ARTIGO_INICIAL.sub("", _normalizar(nome)).strip()
    if not alvo:
        return None
    site = _INDICE_SITES.get(alvo)
    if site is not None:
        return site.nome, site.url
    url = _como_dominio(alvo)
    if url:
        return urlparse(url).netloc or alvo, url
    return None


def _extrair_url_real_ddg(href: str) -> str:
    """Extrai a URL final de um link retornado pelo HTML do DuckDuckGo."""
    bruto = html.unescape((href or "").strip())
    if not bruto:
        return ""
    if bruto.startswith("//"):
        bruto = "https:" + bruto
    parsed = urlparse(bruto)
    if "duckduckgo.com" in parsed.netloc.lower():
        if parsed.path.startswith("/y.js") or "ad_domain=" in parsed.query:
            return ""
        qs = parse_qs(parsed.query)
        destino = qs.get("uddg", [""])[0]
        if destino:
            bruto = unquote(destino)
        else:
            return ""
    final_parsed = urlparse(bruto)
    if final_parsed.scheme in ("http", "https") and final_parsed.netloc:
        return bruto
    return ""


def buscar_url_pagina(consulta: str, timeout: float = 3.5) -> str:
    """
    Pesquisa na web o endereço oficial de uma página/site pelo nome e retorna a primeira URL
    orgânica encontrada (ou '' em caso de falha/offline). Usa cache LRU em memória.
    """
    termo = (consulta or "").strip()
    if not termo:
        return ""

    chave_cache = _normalizar(termo)
    if chave_cache in _CACHE_URLS_RESOLVIDAS:
        _CACHE_URLS_RESOLVIDAS.move_to_end(chave_cache)
        return _CACHE_URLS_RESOLVIDAS[chave_cache]

    try:
        resp = _SESSAO_HTTP.get(
            "https://html.duckduckgo.com/html/",
            params={"q": termo},
            headers=_HEADERS_HTTP,
            timeout=timeout,
        )
        if resp.status_code == 200 and resp.text:
            for m in _REGEX_LINK_DDG.finditer(resp.text):
                url_real = _extrair_url_real_ddg(m.group(1))
                if url_real:
                    _CACHE_URLS_RESOLVIDAS[chave_cache] = url_real
                    if len(_CACHE_URLS_RESOLVIDAS) > _MAX_CACHE_URLS:
                        _CACHE_URLS_RESOLVIDAS.popitem(last=False)
                    log.info("Página resolvida via busca: '%s' -> %s", termo, url_real)
                    return url_real
    except Exception as e:
        log.debug("Busca direta de URL falhou para '%s': %s", termo, e)

    return ""


def url_busca_google(termo: str) -> str:
    return "https://www.google.com/search?q=" + quote_plus((termo or "").strip())


def montar_url_busca(termo: str, site_nome: str = "google") -> tuple[str, str, str]:
    """Retorna (nome_exibicao, preposicao, url) da busca do termo no site indicado."""
    termo_limpo = (termo or "").strip()
    site = buscar_site_conhecido(site_nome or "google")

    if site is not None and site.url_busca:
        url = site.url_busca.replace("{q}", quote_plus(termo_limpo)).replace("{p}", quote(termo_limpo))
        return site.nome, site.preposicao, url

    # Site sem busca própria ou domínio digitado -> Google restrito ao domínio
    dominio = ""
    if site is not None:
        dominio = urlparse(site.url).netloc
    else:
        url_dom = _como_dominio(_normalizar(site_nome))
        dominio = urlparse(url_dom).netloc if url_dom else ""

    if dominio:
        nome_exib = site.nome if site is not None else dominio
        prep = site.preposicao if site is not None else "no"
        return nome_exib, prep, url_busca_google(f"site:{dominio} {termo_limpo}")

    site_limpo = _REGEX_ARTIGO_INICIAL.sub("", _normalizar(site_nome)).strip()
    if site_limpo and site_limpo not in ("google", "navegador", "browser"):
        url_site = buscar_url_pagina(site_limpo)
        if url_site:
            dom_achado = urlparse(url_site).netloc
            if dom_achado:
                return site_nome.strip(), "em", url_busca_google(f"site:{dom_achado} {termo_limpo}")
        return "Google", "no", url_busca_google(f"{site_nome.strip()} {termo_limpo}")

    return "Google", "no", url_busca_google(termo_limpo)


# =====================================================================
# 3. ABERTURA SEGURA NO NAVEGADOR
# =====================================================================
def abrir_url(url: str, navegador: str = "") -> bool:
    """Abre a URL no navegador padrão (ou no navegador pedido, se registrado no Windows)."""
    url = (url or "").strip().replace(" ", "%20")
    if not url or any(ch in url for ch in ('"', "\n", "\r", "\t")):
        log.warning("URL recusada (caracteres inválidos): %s", url)
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        log.warning("URL recusada (somente http/https com host válido): %s", url)
        return False

    exe = NAVEGADORES_EXECUTAVEIS.get(_normalizar(navegador), "") if navegador else ""
    if exe:
        try:
            os.startfile(exe, "open", f'"{url}"')  # Resolve App Paths do Windows (chrome.exe, msedge.exe...)
            log.info("Navegador '%s' -> %s", exe, url)
            return True
        except Exception as e:
            log.warning("Navegador '%s' indisponível (%s); usando o padrão.", exe, e)

    try:
        if webbrowser.open(url, new=2):
            log.info("Navegador padrão -> %s", url)
            return True
    except Exception as e:
        log.warning("webbrowser falhou (%s); tentando os.startfile.", e)

    try:
        os.startfile(url)
        log.info("os.startfile -> %s", url)
        return True
    except Exception as e:
        log.error("Não foi possível abrir a URL %s: %s", url, e)
        return False


_REGEX_VIDEO_RENDERER = re.compile(r'"videoRenderer":\{"videoId":"([A-Za-z0-9_-]{11})"')
_REGEX_VIDEO_ID = re.compile(r'"videoId":"([A-Za-z0-9_-]{11})"')


def obter_primeiro_video_youtube(termo: str, timeout: float = 4.0) -> str:
    """Retorna a URL do primeiro vídeo da busca do YouTube (ou '' se não conseguir)."""
    if not (termo or "").strip():
        return ""
    try:
        resp = _SESSAO_HTTP.get(
            "https://www.youtube.com/results",
            params={"search_query": termo.strip()},
            headers=_HEADERS_HTTP,
            cookies={"CONSENT": "YES+1"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return ""
        m = _REGEX_VIDEO_RENDERER.search(resp.text) or _REGEX_VIDEO_ID.search(resp.text)
        return f"https://www.youtube.com/watch?v={m.group(1)}" if m else ""
    except Exception as e:
        log.warning("Falha ao buscar primeiro vídeo do YouTube: %s", e)
        return ""


# =====================================================================
# 4. AÇÕES DE ALTO NÍVEL (USADAS PELO CÉREBRO E PELAS FERRAMENTAS DA IA)
# =====================================================================
def acao_abrir_site(
    nome_site: str,
    navegador: str = "",
    permitir_desconhecido: bool = True,
) -> tuple[bool, str]:
    nome = (nome_site or "").strip()
    if not nome:
        return False, "Qual site você quer que eu abra?"

    resolvido = resolver_site(nome)
    if resolvido is not None:
        nome_exib, url = resolvido
        if abrir_url(url, navegador=navegador):
            return True, f"Abrindo {nome_exib}."
        return False, f"Não consegui abrir {nome_exib} no navegador."

    if not permitir_desconhecido:
        return False, f"Não reconheci o site '{nome}'."

    # Site não catalogado: pesquisa a URL oficial e abre direto (com fallback para Google)
    url_encontrada = buscar_url_pagina(nome)
    if url_encontrada:
        if abrir_url(url_encontrada, navegador=navegador):
            dominio = urlparse(url_encontrada).netloc.removeprefix("www.")
            return True, f"Achei e abri {nome} ({dominio})."
        return False, f"Achei {nome}, mas não consegui abrir no navegador."

    url_fallback = url_busca_google(nome)
    if abrir_url(url_fallback, navegador=navegador):
        return True, f"Pesquisando {nome} no navegador."
    return False, f"Não consegui abrir {nome} no navegador."


def acao_pesquisar(termo: str, site: str = "google", navegador: str = "") -> tuple[bool, str]:
    termo_limpo = (termo or "").strip()
    if not termo_limpo:
        return acao_abrir_site(site or "google", navegador=navegador)

    nome_exib, prep, url = montar_url_busca(termo_limpo, site or "google")
    if abrir_url(url, navegador=navegador):
        return True, f"Pesquisando \"{termo_limpo}\" {prep} {nome_exib}."
    return False, f"Não consegui abrir a pesquisa {prep} {nome_exib}."


def acao_tocar_youtube(termo: str, navegador: str = "") -> tuple[bool, str]:
    termo_limpo = (termo or "").strip()
    if not termo_limpo:
        return acao_abrir_site("youtube", navegador=navegador)

    url_video = obter_primeiro_video_youtube(termo_limpo)
    if url_video and abrir_url(url_video, navegador=navegador):
        return True, f"Soltando \"{termo_limpo}\" no YouTube."

    ok, _ = acao_pesquisar(termo_limpo, "youtube", navegador=navegador)
    if ok:
        return True, f"Não achei o vídeo direto, então abri a busca de \"{termo_limpo}\" no YouTube."
    return False, "Não consegui abrir o YouTube agora."


# =====================================================================
# 5. INTERPRETADOR LOCAL DE PEDIDOS (SEM IA, LATÊNCIA ZERO)
# =====================================================================
@dataclass(frozen=True)
class PedidoNavegador:
    acao: str           # "abrir" | "pesquisar" | "tocar_youtube"
    site: str = ""
    termo: str = ""
    navegador: str = ""
    permitir_desconhecido: bool = False

    @property
    def legenda(self) -> str:
        if self.acao == "abrir":
            return f"Abrindo {self.site}..."
        if self.acao == "tocar_youtube":
            return f"YouTube: {self.termo}"
        return f"Pesquisando: {self.termo} ({self.site or 'google'})"


def executar_pedido(pedido: PedidoNavegador) -> tuple[bool, str]:
    if pedido.acao == "abrir":
        return acao_abrir_site(
            pedido.site, navegador=pedido.navegador, permitir_desconhecido=pedido.permitir_desconhecido
        )
    if pedido.acao == "tocar_youtube":
        return acao_tocar_youtube(pedido.termo, navegador=pedido.navegador)
    return acao_pesquisar(pedido.termo, pedido.site, navegador=pedido.navegador)


_PREFIXO = (
    r"^(?:(?:capri|cap|ei|oi|ola|por favor|pfv|entao|pode|voce pode|vc pode|consegue|"
    r"da pra|quero que voce|quero|me)\s+)*"
)
_SUFIXO = r"(?:\s+(?:por favor|pfv|pra mim|para mim|ai|agora|rapidinho|rapido))*$"
_V_ABRIR = (
    r"(?:abr(?:e|ir|a|i)|acess(?:a|ar|e)|entr(?:a|ar|e)\s+(?:no|na|em)|"
    r"(?:vai|va|ir)\s+(?:no|na|pro|pra|para\s+o|para\s+a)|carreg(?:a|ar|ue))"
)
_V_BUSCA = r"(?:pesquis\w*|procur\w*|busc\w*|googl\w*)"
_ART = r"(?:(?:o|a|um|uma)\s+)?"
_MARCADOR = r"(?P<marc>(?:site|pagina|portal|link|endereco)\s+(?:oficial\s+)?(?:do|da|de|dos|das)?\s*)?"
_NAVEG = rf"(?:\s+(?:no|na|pelo|pela|em)\s+(?:meu\s+)?(?P<nav>navegador|browser|{_ALT_NAVEGADORES}))?"
_CONECTOR_SEQ = r"\s+(?:e|e\s+ja|e\s+depois|e\s+entao|depois|ai)\s+"

_RX_ABRIR_E_BUSCAR = re.compile(
    rf"{_PREFIXO}{_V_ABRIR}\s+{_ART}{_MARCADOR}(?P<site>.+?){_NAVEG}{_CONECTOR_SEQ}"
    rf"(?:{_V_BUSCA}|digit\w*)(?:\s+(?:por|sobre|pelo|pela))?\s+(?P<termo>.+?){_SUFIXO}"
)
_RX_TOCAR_YOUTUBE = re.compile(
    rf"{_PREFIXO}(?:(?:toc\w*|assist\w*|ver|ve|coloc\w*|bot\w*|poe|ponha|reproduz\w*|solt\w*)\s+"
    r"(?:(?:o|a|um|uma)\s+)?(?:(?:video|videos|clipe|musica)\s+)?(?:(?:de|do|da)\s+)?|"
    r"abr(?:e|ir|a)\s+(?:(?:o|a|um|uma)\s+)?(?:video|videos|clipe|musica)\s+(?:(?:de|do|da)\s+)?)"
    rf"(?P<termo>.+?)\s+(?:no|do|pelo)\s+(?:youtube|yt|you tube|iutube|iutubi|youtubi|io tube){_NAVEG}{_SUFIXO}"
)
_RX_ABRIR = re.compile(
    rf"{_PREFIXO}{_V_ABRIR}\s+{_ART}{_MARCADOR}(?P<site>.+?){_NAVEG}{_SUFIXO}"
)
_RX_BUSCAR_NO_SITE_INICIO = re.compile(
    rf"{_PREFIXO}{_V_BUSCA}\s+(?:no|na|em|pelo|pela)\s+{_ART}{_MARCADOR}"
    rf"(?P<site>navegador|browser|{_ALT_NAVEGADORES}|{_ALT_SITES})\b"
    rf"(?:\s+(?:por|sobre))?\s+(?P<termo>.+?){_NAVEG}{_SUFIXO}"
)
_RX_BUSCAR_PREFIXO = re.compile(
    rf"{_PREFIXO}(?P<verbo>{_V_BUSCA}|{_V_ABRIR})(?:\s+(?:por|sobre))?\s+(?P<resto>.+?){_NAVEG}{_SUFIXO}"
)
_RX_VERBO_BUSCA_ONLY = re.compile(rf"^{_V_BUSCA}$")
_RX_SEPARADOR_SITE = re.compile(r"\s+(?:no|na|em|pelo|pela)\s+")
_RX_GOOGLAR = re.compile(
    rf"{_PREFIXO}(?:da|de|dar)\s+(?:um|uma)\s+(?:google|googlada|pesquisada|busca)\s+"
    rf"(?:em|sobre|de|no|na|por)?\s*(?P<termo>.+?){_NAVEG}{_SUFIXO}"
)
_RX_ATALHO_BARRA = re.compile(r"^/(?:abrir|site|url|nav)\s+(?P<alvo>.+)$", re.IGNORECASE)

_TERMOS_VAZIOS = {"", "isso", "algo", "alguma coisa", "ai", "la", "aqui", "coisa", "coisas"}


def _preparar_textos(texto: str) -> tuple[str, str]:
    """Retorna (original_preservado, normalizado) com o MESMO comprimento para fatiar termos."""
    original = unicodedata.normalize("NFC", (texto or "").strip())
    original = re.sub(r"[,;!?]+", " ", original)
    original = re.sub(r"\s+", " ", original).strip(" .:")
    normal = "".join(
        c for c in unicodedata.normalize("NFD", original) if unicodedata.category(c) != "Mn"
    ).lower()
    return original, normal


def _fatia(original: str, normal: str, ini: int, fim: int) -> str:
    """Recupera o trecho com acentos/maiúsculas originais quando os índices são compatíveis."""
    if len(original) == len(normal):
        return original[ini:fim].strip(" .,!?;:\"'")
    return normal[ini:fim].strip(" .,!?;:\"'")


def _termo_valido(termo: str) -> bool:
    return _normalizar(termo) not in _TERMOS_VAZIOS


def _extrair_nav(m: re.Match[str]) -> str:
    nav = m.groupdict().get("nav") or ""
    return "" if nav in ("navegador", "browser") else nav


def interpretar_pedido_navegador(texto: str) -> PedidoNavegador | None:
    """Reconhece pedidos de abrir/pesquisar páginas. Retorna None se não for claramente um pedido web."""
    bruto = (texto or "").strip()
    m_barra = _RX_ATALHO_BARRA.match(bruto)
    if m_barra:
        alvo = m_barra.group("alvo").strip()
        if _termo_valido(alvo):
            return PedidoNavegador("abrir", site=alvo, permitir_desconhecido=True)

    original, normal = _preparar_textos(bruto)
    if len(normal) < 4:
        return None

    # A) "abre o youtube e pesquisa lofi" / "abre o navegador e pesquisa python" / "abre o chrome e pesquisa python"
    m = _RX_ABRIR_E_BUSCAR.match(normal)
    if m:
        site_txt = m.group("site").strip()
        site_norm = _normalizar(site_txt)
        termo = _fatia(original, normal, *m.span("termo"))
        if _termo_valido(termo):
            if site_norm in ("navegador", "browser"):
                return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=_extrair_nav(m))
            if site_norm in NAVEGADORES_EXECUTAVEIS:
                return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=site_norm)
            if resolver_site(site_txt) is not None or m.group("marc"):
                return PedidoNavegador("pesquisar", site=site_txt, termo=termo, navegador=_extrair_nav(m))

    # B) "toca never gonna give you up no youtube" / "abre um video de python no youtube"
    m = _RX_TOCAR_YOUTUBE.match(normal)
    if m:
        termo = _fatia(original, normal, *m.span("termo"))
        if _termo_valido(termo) and buscar_site_conhecido(termo) is None:
            return PedidoNavegador("tocar_youtube", site="youtube", termo=termo, navegador=_extrair_nav(m))

    # C) "abre o youtube" / "entra no g1 ponto com" / "abre o youtube no chrome"
    m_abrir = _RX_ABRIR.match(normal)
    if m_abrir and resolver_site(m_abrir.group("site").strip()) is not None:
        return PedidoNavegador("abrir", site=m_abrir.group("site").strip(), navegador=_extrair_nav(m_abrir))

    # D) "pesquisa no youtube receita de bolo" / "pesquisa no navegador receita de bolo"
    m = _RX_BUSCAR_NO_SITE_INICIO.match(normal)
    if m:
        termo = _fatia(original, normal, *m.span("termo"))
        if _termo_valido(termo):
            site_m = _normalizar(m.group("site"))
            if site_m in ("navegador", "browser"):
                return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=_extrair_nav(m))
            if site_m in NAVEGADORES_EXECUTAVEIS:
                return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=site_m)
            return PedidoNavegador("pesquisar", site=site_m, termo=termo, navegador=_extrair_nav(m))

    # E) "pesquisa receita de bolo no google" / "pesquisa receita de bolo no navegador"
    m = _RX_BUSCAR_PREFIXO.match(normal)
    if m:
        ini_resto, fim_resto = m.span("resto")
        resto = normal[ini_resto:fim_resto]
        separadores = list(_RX_SEPARADOR_SITE.finditer(resto))
        for sep in reversed(separadores):
            site_txt = resto[sep.end():]
            if buscar_site_conhecido(site_txt) is None and not _como_dominio(_normalizar(site_txt)):
                continue
            termo = _fatia(original, normal, ini_resto, ini_resto + sep.start())
            if _termo_valido(termo):
                return PedidoNavegador("pesquisar", site=site_txt, termo=termo, navegador=_extrair_nav(m))
            break

        # "pesquisa receita de bolo no navegador" ou "pesquisa receita de bolo no chrome"
        nav_bruto = m.groupdict().get("nav") or ""
        if nav_bruto and _RX_VERBO_BUSCA_ONLY.match(m.group("verbo")):
            termo = _fatia(original, normal, ini_resto, fim_resto)
            if _termo_valido(termo):
                return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=_extrair_nav(m))

    # F) "dá um google em placa de vídeo barata"
    m = _RX_GOOGLAR.match(normal)
    if m:
        termo = _fatia(original, normal, *m.span("termo"))
        if _termo_valido(termo):
            return PedidoNavegador("pesquisar", site="google", termo=termo, navegador=_extrair_nav(m))

    # G) Site desconhecido, mas o pedido deixa claro que é web: "abre o site da pichau" / "abre tabnews no navegador"
    if m_abrir:
        site_txt = m_abrir.group("site").strip()
        explicito = bool(m_abrir.group("marc")) or bool(m_abrir.groupdict().get("nav"))
        if explicito and _termo_valido(site_txt) and len(site_txt.split()) <= 6:
            return PedidoNavegador(
                "abrir",
                site=_fatia(original, normal, *m_abrir.span("site")),
                navegador=_extrair_nav(m_abrir),
                permitir_desconhecido=True,
            )

    return None
