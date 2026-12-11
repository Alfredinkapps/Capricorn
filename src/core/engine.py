import os
import re
import time
import random
import threading
import pygame
import speech_recognition as sr
from google import genai

from core.config import PASTA_PROJETO, PASTA_DATA, configurar_inicializacao_windows
from core.logger import obter_logger
from ui.hud import CapriHUD
from audio.voz import falar, ouvir_microfone_com_hud, RESPOSTAS_CHAMADA
from audio.comandos import extrair_comando_apos_nome, normalizar_frase
from ai.cerebro import obter_lista_modelos_rapidos, processar_comando_usuario
from ai.visao import ObservadorTela
from ai.memoria import MemoriaCapri
from agents.reigns import AgenteReigns
from system.atalhos import GerenciadorAtalhosGlobais

log = obter_logger("engine")

_REGEX_PREFIXO_CAPRI_TEXTO = re.compile(
    r"^(?:(?:oi|olá|ola|ei|hey|fala)\s+)?capri(?:c[oó]rnio)?[\s,!.:-]+",
    re.IGNORECASE,
)


def executar_comando_seguro(
    texto_bruto: str,
    hud: CapriHUD,
    estado: dict,
    lock: threading.Lock,
    origem: str = "VOZ",
):
    """Normaliza (apenas para voz) e executa comandos sem travar o HUD em caso de erro."""
    texto_limpo = (texto_bruto or "").strip()
    if not texto_limpo:
        return

    if origem == "TEXTO":
        # Preserva o texto digitado intacto (remove apenas vocativo explícito 'Capri, ...' no início)
        sem_prefixo = _REGEX_PREFIXO_CAPRI_TEXTO.sub("", texto_limpo).strip()
        comando_final = sem_prefixo if len(sem_prefixo) >= 2 else texto_limpo
        try:
            if pygame.mixer.music.get_busy():
                pygame.mixer.music.stop()
        except Exception:
            pass
    else:
        comando_final = normalizar_frase(texto_limpo) or texto_limpo.lower()

    with lock:
        try:
            processar_comando_usuario(
                comando_final,
                hud,
                estado["reconhecedor"],
                estado["client"],
                estado["modelos"],
                estado["historico"],
                observador=estado.get("observador"),
                agente_reigns=estado.get("agente_reigns"),
                memoria=estado.get("memoria"),
                origem=origem,
                bot_discord=estado.get("bot_discord"),
            )
        except Exception as e:
            log.exception("Erro ao processar comando (%s)", origem)
            hud.atualizar_estado("ERRO", "#FF0055", f"Erro ao ler mensagem: {e}")
            time.sleep(2.5)
        finally:
            estado_pos = "MIC SILENCIADO" if hud.pausada else "EM ESPERA"
            cor_pos = getattr(hud, "BORDER_PINK", "#D45B72")
            hud.atualizar_estado(estado_pos, cor_pos)


def loop_mensagens_texto(hud: CapriHUD, estado: dict, lock: threading.Lock):
    """Lê a caixa de mensagem instantaneamente, sem depender do loop do microfone."""
    while hud.rodando:
        try:
            cmd_digitado = hud.fila_comandos_texto.get(timeout=0.2)
        except Exception:
            continue

        if not cmd_digitado or not cmd_digitado.strip():
            continue

        espera = 0
        while not estado["pronto"] and hud.rodando and espera < 50:
            time.sleep(0.1)
            espera += 1

        log.info("Caixa de mensagem: '%s'", cmd_digitado)
        executar_comando_seguro(cmd_digitado, hud, estado, lock, origem="TEXTO")


def loop_cerebro_capri(hud: CapriHUD, estado: dict, lock: threading.Lock):
    os.chdir(PASTA_PROJETO)
    configurar_inicializacao_windows(hud.config.get("iniciar_com_windows", True))
    primeira_inicializacao = True

    while hud.rodando:
        try:
            hud.reiniciar_ia = False
            estado["pronto"] = False
            chave_gemini = hud.config.get("gemini_api_key", "").strip()
            client = None
            modelos = []

            if chave_gemini:
                os.environ["GEMINI_API_KEY"] = chave_gemini
                try:
                    # Timeout de 60s evita erro 504 em chamadas multimodais (Visão, Observador e Reigns)
                    client = genai.Client(http_options={"timeout": 60000})
                    modelos = obter_lista_modelos_rapidos(client)
                except Exception as e:
                    log.warning("Falha ao inicializar cliente Gemini: %s", e)
                    client = None

            estado["client"] = client
            estado["modelos"] = modelos
            estado["pronto"] = True

            if primeira_inicializacao:
                if getattr(hud, "iniciar_em_segundo_plano", False):
                    log.info("Capri iniciada silenciosamente em segundo plano (--startup).")
                else:
                    with lock:
                        falar(
                            hud,
                            "Sistemas da Capri online. Módulos de controle e pesquisa carregados.",
                        )

                # Acompanhamento proativo de eventos citados nos últimos 20 dias
                memoria = estado.get("memoria")
                if memoria and not getattr(hud, "iniciar_em_segundo_plano", False):
                    evento_pendente = memoria.obter_evento_para_perguntar()
                    if evento_pendente:
                        time.sleep(1.5)
                        desc = evento_pendente["descricao"]
                        dias = evento_pendente["dias_atras"]
                        pergunta = f"Ei, faz uns {dias} dias que você comentou sobre {desc}. Como foi lá?"
                        with lock:
                            falar(hud, pergunta, usar_cache=False)
                        memoria.marcar_evento_como_perguntado(evento_pendente["id"])
                        memoria.registrar_conversa("[Sistema: acompanhamento proativo]", pergunta)
                primeira_inicializacao = False
            else:
                log.info("Cliente de IA recarregado após alteração nas configurações.")

            estado_inicial = "MIC SILENCIADO" if hud.pausada else "EM ESPERA"
            hud.atualizar_estado(
                estado_inicial,
                hud.BORDER_PINK,
                "Diga 'Capri' ou digite um comando na barra abaixo.",
            )

            while hud.rodando and not hud.reiniciar_ia:
                if getattr(hud, "limpar_contexto", False):
                    hud.limpar_contexto = False
                    estado["historico"].clear()

                if getattr(hud, "forcar_escuta_voz", False):
                    hud.forcar_escuta_voz = False
                    hud.atualizar_estado("OUVINDO VOCÊ...", hud.ACCENT_LIME, "Pode falar sua pergunta ou comando...")
                    cmd_voz_direto = ouvir_microfone_com_hud(hud, estado["reconhecedor"], aguardando_comando=True)
                    if cmd_voz_direto:
                        executar_comando_seguro(cmd_voz_direto, hud, estado, lock, origem="VOZ")
                    else:
                        hud.atualizar_estado("EM ESPERA", hud.BORDER_PINK, "Diga 'Capri' ou digite na barra abaixo.")
                    continue

                if hud.pausada:
                    time.sleep(0.1)
                    continue

                frase_ouvida = ouvir_microfone_com_hud(hud, estado["reconhecedor"], aguardando_comando=False)
                if not frase_ouvida or not hud.rodando or hud.pausada or hud.reiniciar_ia:
                    continue

                log.info("Voz ouvida: '%s'", frase_ouvida)
                chamou_capri, comando_embutido = extrair_comando_apos_nome(frase_ouvida)

                if chamou_capri:
                    if len(comando_embutido) < 3:
                        with lock:
                            saudacao = random.choice(RESPOSTAS_CHAMADA)
                            falar(hud, saudacao, usar_cache=True)
                        hud.atualizar_estado("OUVINDO VOCÊ...", hud.ACCENT_LIME, "Pode falar sua pergunta ou comando...")
                        comando_direto = ouvir_microfone_com_hud(hud, estado["reconhecedor"], aguardando_comando=True)
                        if comando_direto:
                            log.info("Comando de voz recebido: '%s'", comando_direto)
                            hud.atualizar_estado("COMANDO DETECTADO", hud.ACCENT_LIME, f'Você: "{comando_direto}"')
                            executar_comando_seguro(comando_direto, hud, estado, lock, origem="VOZ")
                        else:
                            hud.atualizar_estado("EM ESPERA", hud.BORDER_PINK, "Nenhum comando detectado. Diga 'Capri'...")
                    else:
                        hud.atualizar_estado("VOZ DETECTADA", hud.ACCENT_LIME, f'Você: "{comando_embutido}"')
                        executar_comando_seguro(comando_embutido, hud, estado, lock, origem="VOZ")

        except Exception:
            log.exception("Erro inesperado no loop principal")
            time.sleep(2)

def loop_monitor_spotify(hud: CapriHUD):
    """Atualiza hud.musica_tocando a cada 4s para manter o sprite de música enquanto o Spotify toca."""
    try:
        from system.spotify import esta_tocando_musica_spotify
    except Exception:
        return

    while hud.rodando:
        try:
            hud.musica_tocando = bool(esta_tocando_musica_spotify())
        except Exception:
            hud.musica_tocando = False
        time.sleep(4.0)

def iniciar_capri(iniciar_em_segundo_plano: bool = False):
    """Inicializa os subsistemas, sobe as threads de controle e abre o HUD."""
    app_hud = CapriHUD(iniciar_em_segundo_plano=iniciar_em_segundo_plano)
    estado_compartilhado = {
        "client": None,
        "modelos": [],
        "historico": [],
        "reconhecedor": sr.Recognizer(),
        "pronto": False,
    }
    lock_execucao = threading.Lock()

    memoria = MemoriaCapri(PASTA_DATA)
    estado_compartilhado["memoria"] = memoria

    observador = ObservadorTela(app_hud, estado_compartilhado, lock_execucao, falar)
    estado_compartilhado["observador"] = observador

    agente_reigns = AgenteReigns(app_hud, estado_compartilhado, lock_execucao, falar, memoria=memoria)
    estado_compartilhado["agente_reigns"] = agente_reigns

    bot_discord = None
    try:
        from system.discord_bot import GerenciadorBotDiscord
        bot_discord = GerenciadorBotDiscord(app_hud, estado_compartilhado, lock_execucao)
        estado_compartilhado["bot_discord"] = bot_discord
    except Exception as e:
        log.warning("Aviso ao carregar módulo Discord: %s", e)

    def _ativar_escuta_atalho():
        app_hud.forcar_escuta_voz = True

    def _abrir_chat_atalho():
        def _executar():
            app_hud.mostrar_da_bandeja()
            try:
                app_hud.root.focus_force()
            except Exception:
                pass
            app_hud._focar_entrada_pesquisa()

        try:
            app_hud.root.after(0, _executar)
        except Exception:
            pass

    atalhos = GerenciadorAtalhosGlobais(
        ao_pressionar_falar=_ativar_escuta_atalho,
        ao_pressionar_chat=_abrir_chat_atalho,
    )
    atalhos.iniciar()

    def _encerrar_subsistemas():
        try:
            atalhos.parar()
        except Exception:
            pass
        try:
            agente_reigns.parar()
        except Exception:
            pass
        try:
            observador.parar()
        except Exception:
            pass
        try:
            if bot_discord is not None:
                bot_discord.parar()
        except Exception:
            pass
        try:
            memoria.fechar()
        except Exception:
            pass

    app_hud.ao_encerrar = _encerrar_subsistemas

    thread_ia = threading.Thread(
        target=loop_cerebro_capri,
        args=(app_hud, estado_compartilhado, lock_execucao),
        daemon=True,
    )
    thread_texto = threading.Thread(
        target=loop_mensagens_texto,
        args=(app_hud, estado_compartilhado, lock_execucao),
        daemon=True,
    )
    thread_ia.start()
    thread_texto.start()
    thread_spotify = threading.Thread(
        target=loop_monitor_spotify,
        args=(app_hud,),
        daemon=True,
    )
    thread_spotify.start()
    try:
        from ai.personalidade import PERFIL_ADAPTATIVO, loop_vida_propria

        thread_vida = threading.Thread(
            target=loop_vida_propria,
            args=(app_hud, estado_compartilhado, lock_execucao, PERFIL_ADAPTATIVO, memoria),
            kwargs={"min_segundos": 1.0, "max_segundos": 600.0},
            daemon=True,
        )
        thread_vida.start()
    except Exception as e:
        log.warning("Aviso ao iniciar modo vida própria: %s", e)
    if bot_discord is not None:
        bot_discord.iniciar()
    try:
        app_hud.iniciar()
    finally:
        app_hud.rodando = False