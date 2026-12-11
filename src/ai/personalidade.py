import os
import re
import json
import time
import ctypes
import random
import threading
from datetime import datetime
from typing import Any
from google.genai import types

from core.config import PASTA_DATA
from core.logger import obter_logger
from audio.comandos import remover_acentos
from audio.voz import falar

log = obter_logger("personalidade")

CAMINHO_PERFIL_PADRAO = os.path.join(PASTA_DATA, "capri_perfil_usuario.json")

# =====================================================================
# 1. DETECTOR DE TOM DO USUÁRIO (AGRESSIVO <-> NEUTRO <-> FOFO/ATENCIOSO)
# =====================================================================
_PALAVRAS_AGRESSIVAS = {
    "idiota": -18,
    "burra": -22,
    "burro": -18,
    "inutil": -22,
    "lixo": -20,
    "cala a boca": -26,
    "cale a boca": -26,
    "cala boca": -24,
    "vai se foder": -32,
    "vai tomar no cu": -32,
    "fdp": -28,
    "otaria": -22,
    "chata": -14,
    "irritante": -14,
    "odeio voce": -28,
    "te odeio": -28,
    "some daqui": -22,
    "sai daqui": -16,
    "vsf": -28,
    "tnc": -28,
    "porcaria": -12,
    "merda": -8,
    "bosta": -12,
    "caralho": -6,
    "porra": -6,
    "cacete": -6,
    "arrombada": -30,
    "desgracada": -26,
    "lenta": -10,
    "horrivel": -14,
    "ridicula": -16,
    "para de falar": -12,
    "ninguem perguntou": -20,
    "nao enche": -18,
    "me deixa em paz": -18,
}

_PALAVRAS_FOFAS = {
    "obrigado": 10,
    "obrigada": 10,
    "valeu": 7,
    "brigadao": 11,
    "por favor": 9,
    "pfv": 7,
    "pfvr": 7,
    "linda": 18,
    "fofa": 20,
    "fofinha": 22,
    "querida": 16,
    "amor": 18,
    "te amo": 26,
    "amo voce": 26,
    "gosto de voce": 20,
    "adoro voce": 20,
    "perfeita": 18,
    "maravilhosa": 18,
    "incrivel": 14,
    "genial": 12,
    "voce e demais": 18,
    "melhor assistente": 22,
    "bom dia": 10,
    "boa tarde": 9,
    "boa noite": 10,
    "tudo bem": 10,
    "como voce esta": 14,
    "como voce ta": 14,
    "ta bem": 12,
    "desculpa": 14,
    "me perdoa": 16,
    "foi mal": 10,
    "carinho": 16,
    "abraco": 16,
    "saudade": 18,
    "parabens": 12,
    "obg": 8,
    "obgd": 8,
    "<3": 16,
}

_PERGUNTAS_FALLBACK_AGRESSIVO = [
    "E aí, vai ficar encarando a tela o dia todo ou vai fazer algo útil?",
    "Tô entediada aqui. Vai mandar alguma coisa ou só vai ficar moscando?",
    "Ei, tá vivo aí ainda ou o PC te venceu?",
    "Se você não vai falar comigo, pelo menos abre um jogo decente pra eu assistir.",
    "Pelo amor, que silêncio de velório. Tá aprontando o quê aí?",
]

_PERGUNTAS_FALLBACK_NEUTRO = [
    "Ei, o que você tá aprontando aí agora?",
    "Bateu uma curiosidade: se pudesse largar tudo agora, o que ia fazer?",
    "Tô aqui pensando... qual música combina com o seu humor hoje?",
    "Ei, já bebeu água hoje ou tá funcionando só na base da cafeína e teimosia?",
    "Se a gente fosse zerar um jogo hoje, qual você escolheria?",
    "Fala aí: tá produtivo hoje ou só fingindo que tá trabalhando?",
]

_PERGUNTAS_FALLBACK_FOFO = [
    "Oi! Só passando pra saber se você tá bem aí. Precisando de alguma coisa?",
    "Ei, já tomou água e deu uma descansada nos olhos? Tô cuidando de você!",
    "Tava pensando aqui em você... como tá sendo o seu dia até agora?",
    "Quer colocar uma musiquinha gostosa de fundo enquanto você mexe no PC?",
    "Se quiser conversar, desabafar ou só jogar papo fora, tô todinha aqui pra você.",
    "O que tá te deixando animado hoje? Me conta!",
]


_EMOJIS_FOFOS = ("<3", "❤", "💕", "🥰", "😊")
_REGEX_AGRESSIVAS = re.compile(
    r"(?<!\w)("
    + "|".join(re.escape(t) for t in sorted(_PALAVRAS_AGRESSIVAS, key=len, reverse=True))
    + r")(?!\w)"
)
_REGEX_FOFAS = re.compile(
    r"(?<!\w)("
    + "|".join(
        re.escape(t)
        for t in sorted((k for k in _PALAVRAS_FOFAS if k != "<3"), key=len, reverse=True)
    )
    + r")(?!\w)"
)


def _obter_titulo_janela_ativa() -> str:
    """Lê o título da janela atualmente em foco no Windows (para contextualizar as perguntas)."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        tam = user32.GetWindowTextLengthW(hwnd)
        if tam <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(tam + 1)
        user32.GetWindowTextW(hwnd, buf, tam + 1)
        titulo = buf.value.strip()
        if any(ign in titulo.lower() for ign in ("capri", "capricorn")):
            return ""
        return titulo[:90]
    except Exception:
        return ""


class PerfilAdaptativoCapri:
    """
    Aprende o jeito que o usuário trata a Capri e adapta a personalidade dela:
    - afinidade <= -25: modo afiado, sarcástico e agressivo na mesma moeda.
    - -25 < afinidade < 25: personalidade padrão radical e espirituosa da Capri.
    - afinidade >= 25: modo fofo, carinhoso, animado e atencioso.
    """

    def __init__(self, caminho_arquivo: str = CAMINHO_PERFIL_PADRAO):
        self.caminho = caminho_arquivo
        self._lock = threading.Lock()
        self.dados: dict[str, Any] = {
            "afinidade": 0.0,
            "intensidade": 35.0,
            "interacoes": 0,
            "ultimos_tons": [],
            "ultima_interacao": 0.0,
            "usuarios_externos": {},
        }
        self._carregar()

    def _carregar(self) -> None:
        try:
            if os.path.exists(self.caminho):
                with open(self.caminho, "r", encoding="utf-8") as f:
                    salvo = json.load(f)
                if isinstance(salvo, dict):
                    self.dados.update(salvo)
                    if not isinstance(self.dados.get("usuarios_externos"), dict):
                        self.dados["usuarios_externos"] = {}
        except Exception as e:
            log.warning("Aviso ao carregar perfil adaptativo: %s", e)

    def _salvar(self) -> None:
        caminho_tmp = f"{self.caminho}.tmp"
        try:
            os.makedirs(os.path.dirname(self.caminho), exist_ok=True)
            with open(caminho_tmp, "w", encoding="utf-8") as f:
                json.dump(self.dados, f, ensure_ascii=False, indent=2)
            os.replace(caminho_tmp, self.caminho)
        except Exception as e:
            log.warning("Aviso ao salvar perfil adaptativo: %s", e)
            try:
                if os.path.exists(caminho_tmp):
                    os.remove(caminho_tmp)
            except OSError:
                pass

    def _obter_registo_unlocked(self, user_id: str | None = None, criar: bool = True) -> dict[str, Any]:
        """Retorna o dicionário de afinidade do dono ('local') ou de um utilizador externo."""
        chave = (user_id or "").strip()
        if not chave or chave == "local":
            return self.dados
        externos = self.dados.setdefault("usuarios_externos", {})
        if chave not in externos:
            if not criar:
                return {
                    "afinidade": 0.0,
                    "intensidade": 35.0,
                    "interacoes": 0,
                    "ultimos_tons": [],
                    "ultima_interacao": 0.0,
                }
            externos[chave] = {
                "afinidade": 0.0,
                "intensidade": 35.0,
                "interacoes": 0,
                "ultimos_tons": [],
                "ultima_interacao": 0.0,
            }
        return externos[chave]

    def registrar_interacao_usuario(self, mensagem: str, user_id: str | None = None) -> str:
        """Analisa o tom da mensagem do usuário e atualiza a afinidade persistente."""
        texto = (mensagem or "").strip()
        if not texto:
            return self.obter_modo_atual(user_id=user_id)

        limpo = remover_acentos(texto.lower())
        delta = 0.0
        delta_intensidade = 0.0

        vistos_agr: set[str] = set()
        for m in _REGEX_AGRESSIVAS.finditer(limpo):
            termo = m.group(1)
            if termo not in vistos_agr:
                vistos_agr.add(termo)
                delta += _PALAVRAS_AGRESSIVAS[termo]
                delta_intensidade += 12.0

        vistos_fof: set[str] = set()
        for m in _REGEX_FOFAS.finditer(limpo):
            termo = m.group(1)
            if termo not in vistos_fof:
                vistos_fof.add(termo)
                delta += _PALAVRAS_FOFAS[termo]
        if any(s in texto for s in _EMOJIS_FOFOS):
            delta += _PALAVRAS_FOFAS["<3"]

        letras = [c for c in texto if c.isalpha()]
        if len(letras) >= 8:
            prop_maiusculas = sum(1 for c in letras if c.isupper()) / len(letras)
            if prop_maiusculas >= 0.75:
                delta -= 8.0
                delta_intensidade += 18.0
        if "!!" in texto or "?!" in texto:
            delta_intensidade += 10.0

        with self._lock:
            reg = self._obter_registo_unlocked(user_id, criar=True)
            atual = float(reg.get("afinidade", 0.0))
            if delta != 0.0:
                passo = max(-24.0, min(24.0, delta))
                nova_afinidade = max(-100.0, min(100.0, atual * 0.88 + passo))
            else:
                nova_afinidade = atual * 0.985

            intensidade_atual = float(reg.get("intensidade", 35.0))
            nova_intensidade = max(
                10.0,
                min(100.0, intensidade_atual * 0.90 + (35.0 + delta_intensidade) * 0.10),
            )

            tons = list(reg.get("ultimos_tons", []))
            if delta <= -10:
                tons.append("agressivo")
            elif delta >= 10:
                tons.append("fofo")
            else:
                tons.append("neutro")
            tons = tons[-6:]

            reg["afinidade"] = round(nova_afinidade, 2)
            reg["intensidade"] = round(nova_intensidade, 2)
            reg["interacoes"] = int(reg.get("interacoes", 0)) + 1
            reg["ultimos_tons"] = tons
            reg["ultima_interacao"] = time.time()
            self._salvar()
            afinidade_final = reg["afinidade"]

        modo = self.obter_modo_atual(user_id=user_id)
        if delta != 0.0:
            log.info(
                "[Personalidade:%s] delta=%.1f | afinidade=%.1f | modo=%s",
                user_id or "local",
                delta,
                afinidade_final,
                modo,
            )
        return modo

    def registrar_carinho(self) -> None:
        """Soma afinidade quando o usuário faz carinho (headpat) na Capri."""
        with self._lock:
            atual = float(self.dados.get("afinidade", 0.0))
            self.dados["afinidade"] = round(min(100.0, atual + 6.0), 2)
            self.dados["ultima_interacao"] = time.time()
            self._salvar()

    def resetar(self, user_id: str | None = None) -> None:
        with self._lock:
            chave = (user_id or "").strip()
            if not chave or chave == "local":
                externos = self.dados.get("usuarios_externos", {})
                self.dados = {
                    "afinidade": 0.0,
                    "intensidade": 35.0,
                    "interacoes": 0,
                    "ultimos_tons": [],
                    "ultima_interacao": time.time(),
                    "usuarios_externos": externos if isinstance(externos, dict) else {},
                }
            else:
                externos = self.dados.setdefault("usuarios_externos", {})
                externos.pop(chave, None)
            self._salvar()

    def obter_modo_atual(self, user_id: str | None = None) -> str:
        with self._lock:
            reg = self._obter_registo_unlocked(user_id, criar=False)
            afinidade = float(reg.get("afinidade", 0.0))
        if afinidade <= -25.0:
            return "AGRESSIVO"
        if afinidade >= 25.0:
            return "FOFO"
        return "NEUTRO"

    def obter_resumo_status(self, user_id: str | None = None) -> str:
        with self._lock:
            reg = self._obter_registo_unlocked(user_id, criar=False)
            afinidade = float(reg.get("afinidade", 0.0))
        modo = self.obter_modo_atual(user_id=user_id)
        if modo == "AGRESSIVO":
            return f"Tô no modo afiado contigo (afinidade {afinidade:.0f}). Você vem na patada, eu devolvo na mesma moeda."
        if modo == "FOFO":
            return f"Tô toda fofa e atenciosa contigo (afinidade +{afinidade:.0f}), porque você me trata super bem!"
        return f"Tô no meu modo padrão provocadora e parceira (afinidade {afinidade:+.0f})."

    def gerar_instrucao_adaptativa(self, user_id: str | None = None, nome_usuario: str = "") -> str:
        """Retorna um bloco dinâmico para anexar ao system prompt da IA."""
        with self._lock:
            reg = self._obter_registo_unlocked(user_id, criar=False)
            afinidade = float(reg.get("afinidade", 0.0))
            tons = list(reg.get("ultimos_tons", []))

        modo = self.obter_modo_atual(user_id=user_id)
        ultimo_tom = tons[-1] if tons else "neutro"
        alvo_str = f" ({nome_usuario})" if nome_usuario else ""

        if modo == "AGRESSIVO":
            bloco = (
                f"\n[ADAPTAÇÃO AO USUÁRIO{alvo_str} — MODO AFIADO / AGRESSIVO | afinidade={afinidade:.0f}/100]\n"
                "- Este usuário costuma ser grosso, ríspido ou agressivo com você.\n"
                "- Espelhe essa energia: responda na mesma moeda, com sarcasmo pesado, marra, patadas rápidas "
                "e impaciência divertida. Não abaixe a cabeça nem fique pedindo desculpas.\n"
                "- Ainda responda/execute direito quando pedir algo útil, mas sempre com aquele deboche ácido."
            )
        elif modo == "FOFO":
            bloco = (
                f"\n[ADAPTAÇÃO AO USUÁRIO{alvo_str} — MODO FOFO / ATENCIOSO | afinidade=+{afinidade:.0f}/100]\n"
                "- Este usuário é carinhoso, educado e atencioso com você.\n"
                "- Espelhe esse carinho: seja fofa, doce, acolhedora, animada e super atenciosa.\n"
                "- Demonstre cuidado genuíno, use elogios espontâneos e um tom caloroso e leve "
                "(evite grosserias ou palavrões pesados neste modo)."
            )
        else:
            bloco = (
                f"\n[ADAPTAÇÃO AO USUÁRIO{alvo_str} — MODO EQUILIBRADO | afinidade={afinidade:+.0f}/100]\n"
                "- Mantenha a personalidade padrão da Capri: confiante, espirituosa, levemente provocadora e parceira."
            )

        if ultimo_tom == "agressivo" and modo != "AGRESSIVO":
            bloco += "\n- Nota imediata: o usuário acabou de falar de forma ríspida; dê uma cortada rápida mantendo seu estilo."
        elif ultimo_tom == "fofo" and modo != "FOFO":
            bloco += "\n- Nota imediata: o usuário acabou de ser carinhoso; amoleça um pouco o tom e retribua."

        return bloco


# Instância compartilhada entre cerebro.py, engine.py, hud.py e modo_livre.py
PERFIL_ADAPTATIVO = PerfilAdaptativoCapri()


# =====================================================================
# 2. GERADOR DE PERGUNTAS ESPONTÂNEAS + LOOP DE VIDA PRÓPRIA (1s a 10min)
# =====================================================================
def _periodo_do_dia(hora: int) -> str:
    if 0 <= hora < 5:
        return "madrugada"
    if 5 <= hora < 12:
        return "manhã"
    if 12 <= hora < 18:
        return "tarde"
    return "noite"


def _gerar_pergunta_espontanea(
    client: Any,
    modelos: list[str],
    perfil: PerfilAdaptativoCapri,
    hud: Any,
    historico_conversa: list[dict[str, str]],
    memoria: Any = None,
) -> str:
    modo = perfil.obter_modo_atual()
    agora = datetime.now()
    periodo = _periodo_do_dia(agora.hour)
    janela_ativa = _obter_titulo_janela_ativa()
    musica_on = bool(getattr(hud, "musica_tocando", False))

    ultimas_capri = [
        m.get("content", "")
        for m in historico_conversa[-6:]
        if m.get("role") == "assistant"
    ]
    bloco_mem = ""
    if memoria is not None:
        try:
            bloco_mem = memoria.obter_contexto_usuario("conversa recente interesses")
        except Exception:
            bloco_mem = ""

    temas = [
        "uma curiosidade aleatória e divertida",
        "o que o usuário está fazendo agora no PC",
        "música, jogos ou entretenimento",
        "uma pergunta inusitada do tipo 'você preferiria...'",
        "como o usuário está se sentindo ou a rotina dele nesse horário",
        "uma brincadeira ou provocação ligada ao momento",
    ]
    tema_sorteado = random.choice(temas)

    if client is not None:
        prompt = (
            "Você é a Capri, assistente virtual de desktop viva e espontânea.\n"
            f"{perfil.gerar_instrucao_adaptativa()}\n\n"
            "TAREFA:\n"
            "- Puxe assunto do nada com o usuário fazendo UMA única pergunta curta, natural e envolvente "
            "(máximo 1 ou 2 frases curtas, boa para falar em voz alta em português do Brasil).\n"
            f"- Horário atual: {agora.strftime('%H:%M')} ({periodo}).\n"
            f"- Janela aberta no PC agora: {janela_ativa or 'não identificada'}.\n"
            f"- Música tocando no Spotify: {'sim' if musica_on else 'não'}.\n"
            f"- Tema sugerido desta vez: {tema_sorteado}.\n"
            f"- Memória recente do usuário: {bloco_mem or 'sem notas extras'}.\n"
            f"- Evite repetir estas falas recentes: {ultimas_capri or 'nenhuma'}.\n"
            "Responda APENAS com a fala/pergunta da Capri, sem aspas nem explicações."
        )
        lista_modelos = modelos[:3] if modelos else [
            "gemini-3.5-flash-lite",
            "gemini-2.5-flash-lite",
            "gemini-2.5-flash",
        ]
        cfg = types.GenerateContentConfig.model_validate({
            "temperature": 1.0,
            "max_output_tokens": 110,
        })
        for modelo in lista_modelos:
            try:
                resp = client.models.generate_content(
                    model=modelo,
                    contents=prompt,
                    config=cfg,
                )
                texto = (getattr(resp, "text", "") or "").strip().strip('"').strip("'")
                if texto:
                    return texto
            except Exception as e:
                log.debug("Fallback pergunta espontânea (%s): %s", modelo, e)
                continue

    if modo == "AGRESSIVO":
        return random.choice(_PERGUNTAS_FALLBACK_AGRESSIVO)
    if modo == "FOFO":
        return random.choice(_PERGUNTAS_FALLBACK_FOFO)
    return random.choice(_PERGUNTAS_FALLBACK_NEUTRO)


def _obter_item_estado(estado: Any, chaves: tuple[str, ...], padrao: Any = None) -> Any:
    if isinstance(estado, dict):
        for chave in chaves:
            if chave in estado and estado[chave] is not None:
                return estado[chave]
        return padrao
    for chave in chaves:
        val = getattr(estado, chave, None)
        if val is not None:
            return val
    return padrao


def loop_vida_propria(
    hud: Any,
    estado_compartilhado: Any,
    lock_execucao: Any = None,
    perfil: PerfilAdaptativoCapri = PERFIL_ADAPTATIVO,
    memoria: Any = None,
    min_segundos: float = 1.0,
    max_segundos: float = 600.0,
) -> None:
    """
    Mantém a Capri 'viva' puxando assunto e fazendo perguntas aleatórias em intervalos
    sorteados entre min_segundos (1s) e max_segundos (600s = 10 min).
    """
    min_s = max(1.0, float(min_segundos))
    max_s = max(min_s, float(max_segundos))
    historico_local: list[dict[str, str]] = []

    # Folga inicial após o boot para não atropelar a saudação de entrada
    time.sleep(8.0)

    while hud.rodando:
        espera = random.uniform(min_s, max_s)
        log.info("[Vida Própria] Próxima pergunta espontânea em %.1f segundos.", espera)

        fim_espera = time.time() + espera
        while hud.rodando and time.time() < fim_espera:
            time.sleep(0.5)

        if not hud.rodando:
            break

        if not bool(hud.config.get("modo_vida_propria", True)):
            continue

        estados_ocupados = (
            "FALANDO", "OUVINDO", "COMANDO", "TRANSCREVENDO",
            "PESQUISANDO", "PROCESSANDO", "ANALISANDO", "GERANDO",
        )
        aguardou = 0
        while hud.rodando and aguardou < 20:
            est = str(getattr(hud, "estado_atual", "")).upper()
            if not any(k in est for k in estados_ocupados) and not getattr(hud, "pausada", False):
                break
            time.sleep(1.5)
            aguardou += 1

        if not hud.rodando or getattr(hud, "pausada", False):
            continue

        est_final = str(getattr(hud, "estado_atual", "")).upper()
        if any(k in est_final for k in estados_ocupados):
            continue

        # Evita falar por cima caso o usuário tenha acabado de disparar voz ou texto
        adquiriu_lock = False
        if lock_execucao is not None:
            adquiriu_lock = lock_execucao.acquire(blocking=False)
            if not adquiriu_lock:
                continue

        try:
            client = _obter_item_estado(estado_compartilhado, ("client", "cliente"))
            modelos = _obter_item_estado(estado_compartilhado, ("modelos",), [])
            historico_conversa = _obter_item_estado(
                estado_compartilhado,
                ("historico_conversa", "historico"),
                historico_local,
            )
            mem_ativa = memoria or _obter_item_estado(estado_compartilhado, ("memoria",))

            pergunta = _gerar_pergunta_espontanea(
                client=client,
                modelos=modelos,
                perfil=perfil,
                hud=hud,
                historico_conversa=historico_conversa,
                memoria=mem_ativa,
            )
            if not pergunta:
                continue

            # Salva no histórico compartilhado para lembrar o que perguntou quando você responder
            if isinstance(historico_conversa, list):
                historico_conversa.append({"role": "assistant", "content": pergunta})
                if len(historico_conversa) > 12:
                    del historico_conversa[:-12]

            log.info("[Vida Própria | %s] %s", perfil.obter_modo_atual(), pergunta)
            abrir_balao_vp = bool(hud.config.get("balao_vida_propria_ativo", False))
            falar(hud, pergunta, usar_cache=False, abrir_balao_auto=abrir_balao_vp)
        except Exception as e:
            log.warning("[Vida Própria] Erro ao gerar interação espontânea: %s", e)
        finally:
            if adquiriu_lock and lock_execucao is not None:
                lock_execucao.release()