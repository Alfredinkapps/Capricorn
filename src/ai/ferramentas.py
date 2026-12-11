import os
import ctypes
import subprocess
from datetime import datetime
from collections.abc import Callable
from typing import Any

from google.genai import types

from audio.comandos import remover_acentos
from core.logger import obter_logger

log = obter_logger("ferramentas")

MODELOS_BUSCA_WEB_FALLBACK = [
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

try:
    from ai.visao import analisar_tela_sob_demanda
except Exception as e:
    log.warning("Visão indisponível para ferramentas: %s", e)
    analisar_tela_sob_demanda = None

try:
    from system import spotify as spotify_control
except Exception as e:
    log.warning("Spotify indisponível para ferramentas: %s", e)
    spotify_control = None

try:
    from system import navegador as navegador_control
except Exception as e:
    log.warning("Navegador indisponível para ferramentas: %s", e)
    navegador_control = None


def pesquisar_web_gemini(
    client: Any,
    consulta: str,
    modelos: list[str] | None = None,
    contexto_memoria: str = "",
) -> str:
    """
    Executa busca na web em tempo real usando Google Search Grounding do Gemini.
    Retorna resposta direta em português do Brasil pronta para HUD e voz (sem URLs longas).
    """
    if client is None:
        return "Configure sua chave da API do Gemini antes de pesquisar na web."

    pergunta = (consulta or "").strip()
    if not pergunta:
        return "Informe o que você deseja pesquisar na web."

    hoje = datetime.now().strftime("%d/%m/%Y (%H:%M)")
    instrucao = (
        f"Você é a Capri, assistente virtual cyberpunk. Data/hora atual: {hoje}. "
        "Use a pesquisa do Google para responder com dados atualizados e verificados. "
        "Responda em português do Brasil em 1 a 3 frases curtas e diretas (sem URLs nem links crus, "
        "pois o texto será lido em voz alta). Cite valores, placares, datas ou versões exatas quando aplicável."
    )

    prompt = (
        f"Contexto recente do usuário:\n{contexto_memoria}\n\nPergunta atual: {pergunta}"
        if contexto_memoria
        else pergunta
    )

    lista_modelos = list(dict.fromkeys((modelos or []) + MODELOS_BUSCA_WEB_FALLBACK))
    config_busca = types.GenerateContentConfig.model_validate(
        {
            "system_instruction": instrucao,
            "tools": [types.Tool(google_search=types.GoogleSearch())],
        }
    )

    ultimo_erro = ""
    for modelo in lista_modelos:
        try:
            resp = client.models.generate_content(
                model=modelo,
                contents=prompt,
                config=config_busca,
            )
            texto = (getattr(resp, "text", "") or "").strip()
            if texto:
                log.info("Busca Web Grounding OK -> %s | consulta='%s'", modelo, pergunta[:60])
                return texto
        except Exception as e:
            ultimo_erro = str(e)
            log.warning("Aviso Busca Web (%s): %s", modelo, e)
            continue

    log.error("Falha na Busca Web Grounding: %s", ultimo_erro)
    return ""


def _pressionar_vk(vk_code: int, vezes: int = 1) -> None:
    for _ in range(vezes):
        ctypes.windll.user32.keybd_event(vk_code, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk_code, 0, 2, 0)


def _buscar_app_config(
    apps: dict[str, dict[str, Any]], nome_busca: str
) -> tuple[str, dict[str, Any]] | None:
    """Localiza um aplicativo ativo no dicionário de configuração por chave, nome ou apelido."""
    alvo = remover_acentos((nome_busca or "").strip().lower())
    if not alvo:
        return None

    correspondencia_parcial: tuple[str, dict[str, Any]] | None = None
    for chave, info in apps.items():
        if not info.get("ativo", True):
            continue
        candidatos = [
            remover_acentos(chave.lower()),
            remover_acentos(str(info.get("nome", "")).lower()),
        ] + [remover_acentos(str(a).lower()) for a in info.get("apelidos", [])]
        if alvo in candidatos:
            return chave, info
        if correspondencia_parcial is None:
            for cand in candidatos:
                if cand and (cand in alvo or alvo in cand):
                    correspondencia_parcial = (chave, info)
                    break

    return correspondencia_parcial


def criar_ferramentas_capri(
    hud: Any,
    client: Any,
    modelos: list[str] | None = None,
    observador: Any = None,
    agente_reigns: Any = None,
    memoria: Any = None,
    bot_discord: Any = None,
) -> list[Callable[..., str]]:
    """
    Cria a lista de ferramentas tipadas para Function Calling no Gemini.
    Cada função captura o contexto da Capri por closure e expõe apenas parâmetros simples ao modelo.
    """

    def abrir_aplicativo(nome_app: str) -> str:
        """Abre um aplicativo ou jogo configurado no PC do usuário (ex: 'vscode', 'discord', 'spotify', 'chrome', 'valorant')."""
        apps = hud.config.get("apps", {})
        encontrado = _buscar_app_config(apps, nome_app)
        if encontrado is None:
            return f"Aplicativo '{nome_app}' não encontrado ou desativado nas configurações."

        chave, info = encontrado
        caminho = str(info.get("caminho_abrir", "")).strip()
        nome = str(info.get("nome", chave))
        if not caminho:
            return f"Caminho de abertura não configurado para {nome}."

        try:
            hud.atualizar_estado("EXECUTANDO AÇÃO...", "#A3E635", f"Abrindo {nome}...")
            os.startfile(caminho)
            log.info("[Tool] abrir_aplicativo -> %s", nome)
            return f"{nome} aberto com sucesso."
        except Exception as e:
            log.warning("[Tool] Erro ao abrir %s: %s", nome, e)
            return f"Falha ao abrir {nome}: {e}"

    def fechar_aplicativo(nome_app: str) -> str:
        """Fecha/encerra um aplicativo ou jogo em execução no Windows (ex: 'discord', 'chrome', 'spotify')."""
        apps = hud.config.get("apps", {})
        encontrado = _buscar_app_config(apps, nome_app)
        if encontrado is None:
            return f"Aplicativo '{nome_app}' não encontrado nas configurações."

        chave, info = encontrado
        exe = str(info.get("executavel", "")).strip()
        nome = str(info.get("nome", chave))
        if not exe:
            return f"Não há nome de executável (.exe) cadastrado para fechar {nome}."

        try:
            hud.atualizar_estado("EXECUTANDO AÇÃO...", "#A3E635", f"Fechando {nome}...")
            subprocess.run(
                ["taskkill", "/F", "/IM", exe, "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            log.info("[Tool] fechar_aplicativo -> %s (%s)", nome, exe)
            return f"{nome} encerrado."
        except Exception as e:
            log.warning("[Tool] Erro ao fechar %s: %s", nome, e)
            return f"Falha ao fechar {nome}: {e}"

    def listar_aplicativos_disponiveis() -> str:
        """Lista os nomes dos aplicativos ativos que a Capri pode abrir ou fechar neste PC."""
        apps = hud.config.get("apps", {})
        ativos = sorted(
            str(info.get("nome", chave))
            for chave, info in apps.items()
            if info.get("ativo", True)
        )
        if not ativos:
            return "Nenhum aplicativo ativo configurado."
        return "Aplicativos disponíveis: " + ", ".join(ativos[:30])

    def tocar_musica_spotify(busca: str) -> str:
        """Busca e coloca uma música, artista ou playlist para tocar no Spotify Desktop."""
        if spotify_control is None:
            return "Módulo de controle do Spotify não está disponível."
        termo = (busca or "").strip()
        if not termo:
            return "Informe o nome da música ou artista para buscar no Spotify."
        try:
            hud.atualizar_estado("SPOTIFY", "#A3E635", f"Buscando: {termo}")
            resultado = spotify_control.tocar_musica_spotify(termo)
            log.info("[Tool] tocar_musica_spotify -> '%s'", termo)
            return str(resultado)
        except Exception as e:
            log.warning("[Tool] Erro Spotify: %s", e)
            return f"Não consegui tocar '{termo}' no Spotify: {e}"

    def adicionar_musica_fila_spotify(busca: str) -> str:
        """Busca uma música no Spotify e adiciona na fila de reprodução sem interromper a faixa atual."""
        if spotify_control is None:
            return "Módulo de controle do Spotify não está disponível."
        termo = (busca or "").strip()
        if not termo:
            return "Informe o nome da música ou artista para adicionar à fila do Spotify."
        try:
            hud.atualizar_estado("SPOTIFY", "#A3E635", f"Na fila: {termo}")
            resultado = spotify_control.adicionar_musica_fila_spotify(termo)
            log.info("[Tool] adicionar_musica_fila_spotify -> '%s'", termo)
            return str(resultado)
        except Exception as e:
            log.warning("[Tool] Erro fila Spotify: %s", e)
            return f"Não consegui colocar '{termo}' na fila do Spotify: {e}"

    def obter_musica_atual_spotify() -> str:
        """Consulta qual música, artista e álbum estão tocando agora no Spotify do usuário."""
        if spotify_control is None:
            return "Módulo de controle do Spotify não está disponível."
        try:
            hud.atualizar_estado("SPOTIFY", "#A3E635", "Consultando música atual...")
            resultado = spotify_control.obter_musica_atual_spotify()
            log.info("[Tool] obter_musica_atual_spotify")
            return str(resultado)
        except Exception as e:
            log.warning("[Tool] Erro música atual Spotify: %s", e)
            return f"Não consegui consultar a música atual no Spotify: {e}"

    def curtir_musica_atual_spotify() -> str:
        """Curte e salva a música que está tocando agora nas Músicas Curtidas do Spotify."""
        if spotify_control is None:
            return "Módulo de controle do Spotify não está disponível."
        try:
            hud.atualizar_estado("SPOTIFY", "#A3E635", "Curtindo música atual...")
            resultado = spotify_control.curtir_musica_atual_spotify()
            log.info("[Tool] curtir_musica_atual_spotify")
            return str(resultado)
        except Exception as e:
            log.warning("[Tool] Erro ao curtir no Spotify: %s", e)
            return f"Não consegui curtir a música atual no Spotify: {e}"

    def controlar_midia(acao: str) -> str:
        """Controla a reprodução de mídia do Windows. Valores aceitos para acao: 'pausar', 'continuar', 'proxima', 'anterior'."""
        acao_limpa = remover_acentos((acao or "").strip().lower())
        hud.atualizar_estado("SPOTIFY", "#A3E635", f"Mídia: {acao_limpa}...")
        if spotify_control is not None and hasattr(spotify_control, "controlar_midia_windows"):
            res = str(spotify_control.controlar_midia_windows(acao_limpa))
            log.info("[Tool] controlar_midia -> %s", acao_limpa)
            return res

        mapa_vk = {
            "pausar": (0xB3, "Reprodução pausada."),
            "continuar": (0xB3, "Reprodução retomada."),
            "proxima": (0xB0, "Próxima faixa."),
            "anterior": (0xB1, "Faixa anterior."),
        }
        if acao_limpa not in mapa_vk:
            return "Ação de mídia inválida. Use: pausar, continuar, proxima ou anterior."
        vk, msg = mapa_vk[acao_limpa]
        _pressionar_vk(vk)
        log.info("[Tool] controlar_midia (VK) -> %s", acao_limpa)
        return msg

    def ajustar_volume(acao: str, porcentagem: int = -1, alvo: str = "pc") -> str:
        """
        Ajusta o volume do PC ou do Spotify.
        acao: 'aumentar', 'diminuir', 'mutar' ou 'definir'.
        porcentagem: de 0 a 100 (usado quando alvo='spotify' e acao='definir'); use -1 caso contrário.
        alvo: 'pc' (padrão) ou 'spotify'.
        """
        acao_limpa = remover_acentos((acao or "").strip().lower())
        alvo_limpo = remover_acentos((alvo or "pc").strip().lower())
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#A3E635", f"Ajustando volume ({alvo_limpo})...")

        if alvo_limpo == "spotify" and spotify_control is not None and acao_limpa != "mutar":
            nivel = porcentagem if (acao_limpa == "definir" or porcentagem >= 0) else -1
            acao_sp = "aumentar" if acao_limpa == "aumentar" else "diminuir"
            res = str(spotify_control.ajustar_volume_spotify(acao_sp, nivel_porcentagem=nivel))
            log.info("[Tool] ajustar_volume (spotify) -> acao=%s, pct=%d", acao_limpa, nivel)
            return res

        if acao_limpa == "aumentar":
            _pressionar_vk(0xAF, vezes=5)
            return "Volume do PC aumentado."
        if acao_limpa == "diminuir":
            _pressionar_vk(0xAE, vezes=5)
            return "Volume do PC reduzido."
        if acao_limpa == "mutar":
            _pressionar_vk(0xAD, vezes=1)
            return "Áudio do PC alternado (mudo/ativo)."
        return "Ação de volume não reconhecida. Use aumentar, diminuir, mutar ou definir."

    def analisar_tela_atual(pedido: str, foco_janela: bool = False) -> str:
        """
        Captura e analisa o que está aparecendo na tela ou na janela ativa do usuário.
        Use quando o usuário pedir para olhar a tela, ler um erro, revisar código aberto ou ver o que está acontecendo.
        foco_janela: True para recortar apenas a janela ativa (melhor para código/terminal), False para modo automático.
        """
        if analisar_tela_sob_demanda is None:
            return "O módulo de visão de tela não está disponível."
        hud.atualizar_estado("ANALISANDO TELA...", "#54F2F2", "Capturando tela via ferramenta...")
        monitor_visao = int(hud.config.get("monitor_visao", 1) or 1)
        modo_padrao = str(hud.config.get("modo_captura_visao", "auto") or "auto")
        modo_final = "janela_ativa" if foco_janela else modo_padrao
        log.info("[Tool] analisar_tela_atual -> pedido='%s' (modo=%s)", pedido, modo_final)
        return str(
            analisar_tela_sob_demanda(
                client,
                pedido,
                monitor_idx=monitor_visao,
                modo_captura=modo_final,
            )
        )

    def pesquisar_web(consulta: str) -> str:
        """
        Pesquisa informações atualizadas na internet em tempo real via Google Search.
        Use para notícias recentes, placares de jogos, classificação de campeonatos, previsão do tempo,
        cotação de moedas, lançamentos, preços atuais ou versões recentes de bibliotecas/softwares.
        """
        if not bool(hud.config.get("busca_web_ativa", True)):
            return "A pesquisa web em tempo real está desativada nas configurações."
        termo = (consulta or "").strip()
        if not termo:
            return "Informe o assunto para pesquisar na web."
        hud.atualizar_estado("PESQUISANDO WEB...", "#54F2F2", f"Google Search: {termo}")
        log.info("[Tool] pesquisar_web -> '%s'", termo)
        resultado = pesquisar_web_gemini(client, termo, modelos=modelos)
        return resultado or "Não consegui obter resultados atualizados da web agora."

    def salvar_lembrete(descricao: str, dias_para_perguntar: int = 2) -> str:
        """
        Salva um lembrete, prova, compromisso ou evento importante na memória de longo prazo da Capri.
        dias_para_perguntar: quantos dias até a Capri perguntar proativamente como foi (entre 1 e 14).
        """
        if memoria is None:
            return "Banco de memória indisponível."
        desc = (descricao or "").strip()
        if not desc:
            return "Descrição do lembrete vazia."
        dias = max(1, min(14, int(dias_para_perguntar)))
        salvou = memoria.salvar_evento_manual(desc, dias)
        if salvou:
            log.info("[Tool] salvar_lembrete -> '%s' (%d dia(s))", desc, dias)
            return f"Lembrete salvo: '{desc}'. Vou te perguntar sobre isso em {dias} dia(s)."
        return f"Esse lembrete ('{desc}') já estava salvo na memória."

    def alternar_modo_capri(modo: str, ativar: bool = True) -> str:
        """
        Ativa ou desativa modos especiais da Capri.
        modo: 'observador' (co-piloto de jogos), 'modo_livre' (pet andando na tela) ou 'reigns' (agente que joga Reigns).
        ativar: True para ligar, False para desligar.
        """
        m = remover_acentos((modo or "").strip().lower())
        if m == "observador":
            if observador is None:
                return "Modo observador não conectado."
            if ativar:
                observador.iniciar()
                return "Modo observador ativado."
            observador.parar()
            return "Modo observador desativado."

        if m in ("modo_livre", "livre", "pet"):
            if ativar and hasattr(hud, "ativar_modo_livre"):
                hud.ativar_modo_livre()
                return "Modo livre ativado (Capri solta na área de trabalho)."
            if not ativar and hasattr(hud, "desativar_modo_livre"):
                hud.desativar_modo_livre()
                return "Modo livre desativado (HUD restaurado)."
            return "Controle de modo livre indisponível."

        if m == "reigns":
            if agente_reigns is None:
                return "Agente do Reigns não conectado."
            if ativar:
                agente_reigns.iniciar()
                return "Agente do Reigns ativado. Foque a janela do jogo e segure ESC para parar."
            agente_reigns.parar()
            return "Agente do Reigns parado."

        return f"Modo '{modo}' desconhecido. Opções: observador, modo_livre ou reigns."

    def abrir_pagina_web(alvo: str, navegador: str = "") -> str:
        """
        Abre um site ou página da web no navegador padrão do usuário (ou navegador específico).
        Aceita nome de site/serviço (ex: 'youtube', 'github', 'kabum', 'globo esporte', 'tabnews')
        ou URL/domínio direto (ex: 'https://docs.python.org', 'g1.globo.com').
        Se o site não estiver no catálogo local, pesquisa a página oficial e abre no navegador padrão.
        """
        if navegador_control is None:
            return "Módulo de navegador indisponível."
        destino = (alvo or "").strip()
        if not destino:
            return "Informe o site ou endereço que deseja abrir."
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#54F2F2", f"Abrindo {destino} no navegador...")
        _, msg = navegador_control.acao_abrir_site(destino, navegador=navegador, permitir_desconhecido=True)
        log.info("[Tool] abrir_pagina_web -> '%s' (nav=%s)", destino, navegador or "padrao")
        return msg

    def pesquisar_no_navegador(termo: str, site: str = "google", navegador: str = "") -> str:
        """
        Abre o navegador padrão pesquisando um termo em um site (ex: 'google', 'youtube', 'wikipedia',
        'github', 'amazon', 'mercado livre', 'reddit', 'kabum').
        Use quando o usuário quiser ABRIR a página de resultados no navegador (diferente de pesquisar_web,
        que apenas lê a resposta por voz).
        """
        if navegador_control is None:
            return "Módulo de navegador indisponível."
        consulta = (termo or "").strip()
        if not consulta:
            return abrir_pagina_web(site or "google", navegador=navegador)
        hud.atualizar_estado("PESQUISANDO WEB...", "#54F2F2", f"Navegador ({site or 'google'}): {consulta}")
        _, msg = navegador_control.acao_pesquisar(consulta, site=site or "google", navegador=navegador)
        log.info("[Tool] pesquisar_no_navegador -> termo='%s', site='%s'", consulta, site or "google")
        return msg

    def tocar_video_youtube(busca: str, navegador: str = "") -> str:
        """Busca um vídeo ou música no YouTube e abre o primeiro resultado direto no navegador padrão."""
        if navegador_control is None:
            return "Módulo de navegador indisponível."
        consulta = (busca or "").strip()
        if not consulta:
            return abrir_pagina_web("youtube", navegador=navegador)
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#54F2F2", f"YouTube: {consulta}")
        _, msg = navegador_control.acao_tocar_youtube(consulta, navegador=navegador)
        log.info("[Tool] tocar_video_youtube -> '%s'", consulta)
        return msg

    def controlar_energia_pc(acao: str, segundos: int = 30) -> str:
        """
        Controla a energia do computador Windows do usuário (desligar, reiniciar, bloquear, suspender ou cancelar desligamento).
        acao: 'desligar', 'reiniciar', 'cancelar', 'bloquear' ou 'suspender'.
        segundos: tempo de espera em segundos antes de desligar/reiniciar (padrão 30; use 5 para imediato).
        """
        acao_limpa = remover_acentos((acao or "").strip().lower())
        tempo = max(0, min(86400, int(segundos)))
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#FF0055", f"Energia do PC: {acao_limpa}...")

        if acao_limpa in ("cancelar", "abortar", "cancelar_desligamento"):
            subprocess.run(
                ["shutdown", "/a"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            log.info("[Tool] controlar_energia_pc -> cancelar")
            return "Desligamento ou reinicialização agendada cancelada."

        if acao_limpa in ("bloquear", "trancar", "lock"):
            log.info("[Tool] controlar_energia_pc -> bloquear")
            ctypes.windll.user32.LockWorkStation()
            return "Tela do computador bloqueada."

        if acao_limpa in ("suspender", "hibernar", "dormir"):
            log.info("[Tool] controlar_energia_pc -> suspender")
            ctypes.windll.powrprof.SetSuspendState(False, True, False)
            return "Computador colocado em suspensão."

        if acao_limpa in ("desligar", "shutdown"):
            subprocess.run(
                ["shutdown", "/s", "/t", str(tempo)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            log.info("[Tool] controlar_energia_pc -> desligar (%ds)", tempo)
            return (
                f"Desligamento agendado para daqui a {tempo} segundos. "
                "Diga 'cancelar desligamento' se mudar de ideia."
            )

        if acao_limpa in ("reiniciar", "restart", "reboot"):
            subprocess.run(
                ["shutdown", "/r", "/t", str(tempo)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            log.info("[Tool] controlar_energia_pc -> reiniciar (%ds)", tempo)
            return (
                f"Reinicialização agendada para daqui a {tempo} segundos. "
                "Diga 'cancelar desligamento' para abortar."
            )

        return "Ação de energia inválida. Use: desligar, reiniciar, cancelar, bloquear ou suspender."

    def enviar_mensagem_discord(
        destinatario: str,
        mensagem: str,
        tipo: str = "usuario",
    ) -> str:
        """
        Envia uma mensagem pelo bot do Discord para outra pessoa (DM) ou para um canal de texto.
        destinatario: nome, apelido, @username, ID do usuário ou #nome do canal.
        mensagem: texto que deve ser enviado (sem frases extras tipo 'mande dizer que').
        tipo: 'usuario' (padrão, envia DM) ou 'canal' (envia em um canal de texto do servidor).
        """
        if bot_discord is None or not hasattr(bot_discord, "enviar_mensagem_para_destino"):
            return "O bot do Discord não está ativo."
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#9B72FF", f"Discord -> {destinatario}...")
        _, retorno = bot_discord.enviar_mensagem_para_destino(destinatario, mensagem, tipo=tipo)
        log.info("[Tool] enviar_mensagem_discord -> dest='%s' tipo=%s", destinatario, tipo)
        return str(retorno)

    def listar_contatos_discord(filtro: str = "") -> str:
        """Lista os usuários e canais de texto disponíveis no Discord para enviar mensagens."""
        if bot_discord is None or not hasattr(bot_discord, "listar_contatos"):
            return "O bot do Discord não está ativo."
        log.info("[Tool] listar_contatos_discord -> filtro='%s'", filtro)
        return str(bot_discord.listar_contatos(filtro))

    def falar_na_call_discord(texto: str) -> str:
        """Faz a Capri falar uma frase em voz alta dentro da call ativa do Discord."""
        if bot_discord is None or not hasattr(bot_discord, "falar_na_call"):
            return "O bot do Discord não está ativo."
        hud.atualizar_estado("EXECUTANDO AÇÃO...", "#9B72FF", "Falando na call do Discord...")
        _, retorno = bot_discord.falar_na_call(texto)
        log.info("[Tool] falar_na_call_discord -> '%s'", (texto or "")[:60])
        return str(retorno)

    def obter_data_hora_atual() -> str:
        """Retorna a data e a hora atuais do computador do usuário."""
        agora = datetime.now()
        return agora.strftime("Hoje é %d/%m/%Y e agora são %H:%M.")

    ferramentas: list[Callable[..., str]] = [
        abrir_aplicativo,
        fechar_aplicativo,
        listar_aplicativos_disponiveis,
        abrir_pagina_web,
        pesquisar_no_navegador,
        tocar_video_youtube,
        tocar_musica_spotify,
        adicionar_musica_fila_spotify,
        obter_musica_atual_spotify,
        curtir_musica_atual_spotify,
        controlar_midia,
        ajustar_volume,
        analisar_tela_atual,
        salvar_lembrete,
        alternar_modo_capri,
        controlar_energia_pc,
        obter_data_hora_atual,
    ]
    if bot_discord is not None:
        ferramentas.extend([
            enviar_mensagem_discord,
            listar_contatos_discord,
            falar_na_call_discord,
        ])
    if bool(hud.config.get("busca_web_ativa", True)):
        ferramentas.append(pesquisar_web)

    return ferramentas