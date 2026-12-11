import os
import math
import time
import random
import ctypes
from ctypes import wintypes
import tkinter as tk
from PIL import Image, ImageDraw, ImageOps, ImageTk
from core.logger import obter_logger

log = obter_logger("modo_livre")


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


CLASSES_IGNORADAS = {
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Progman",
    "WorkerW",
    "NotifyIconOverflowWindow",
    "Windows.UI.Core.CoreWindow",
    "TaskListThumbnailWnd",
}


class CapriModoLivre:
    """Modo Desktop Pet ('Fuga da Caixa'): voo livre 360° e teleporte com glitch + raios direcionais."""

    # Cor de chroma-key rara que não conflita com o preto nem com o verde/rosa neon da Capri
    CHROMA_HEX = "#010203"
    CHROMA_RGB = (1, 2, 3)

    # Quantos pixels o sprite desce sobre o topo da janela para sentar na borda
    OFFSET_SENTAR_BORDA = 54

    # Paleta Cyberpunk Edgerunners (estrias rosa/crimson + raios verde/ciano)
    CORES_GLITCH = ("#FF0055", "#FF1E6E", "#FF4D88", "#39FF14", "#00F5D4")
    _LUT_ALFA_110 = [255 if p >= 110 else 0 for p in range(256)]
    _LUT_ALFA_115 = [255 if p >= 115 else 0 for p in range(256)]

    def __init__(self, hud):
        self.hud = hud
        self.ativo = False
        self.win = None
        self.canvas = None
        self.mini_chat = None

        # Janela temporária transparente (click-through) para o rastro de raios do teleporte
        self._win_raio = None
        self._canvas_raio = None

        self.largura = 184
        self.altura = 184
        self.tamanho_sprite = 144
        self.x = 200.0
        self.y = 200.0
        self.vx = 0.0
        self.vy = 0.0
        self.olhando_esquerda = False

        # Estados: VOANDO | FLUTUANDO | EMP_JANELA | ARRASTANDO | MUSICA_CANTO | TELEPORTE
        self.estado_fisica = "FLUTUANDO"
        self.tempo_proxima_decisao = 0.0
        self.fase_voo = 0.0
        self.fase_notas = 0.0
        self.alvo_voo_x = 300.0
        self.alvo_voo_y = 220.0
        self.hwnd_alvo = None
        self.offset_x_janela = 120
        self._tick_topo = 0

        # Estado da sequência de Teleporte (Glitch + Raios Direcionais)
        self._tp_origem = (200.0, 200.0)
        self._tp_destino = (200.0, 200.0)
        self._tp_dir = (1.0, 0.0)
        self._tp_estado_final = "FLUTUANDO"
        self._tp_hwnd_final = None
        self._tp_offset_janela_final = 120
        self._tp_olhar_final = False
        self._tp_tick = 0
        self._tp_ticks_saida = 5
        self._tp_ticks_transito = 4
        self._tp_ticks_chegada = 5
        self._foto_glitch_ref = None

        # Controle de arraste e carinho
        self._drag_offset_x = 0
        self._drag_offset_y = 0
        self._clique_inicio_x = 0
        self._clique_inicio_y = 0
        self._arrastou = False

        # Caches de sprites recortados, RGBA base, quadros de música, notas musicais e renderização
        self._cache_sprites = {}
        self._cache_rgba_base = {}
        self._cache_notas_pet = []
        self._cache_musica_pet = {}
        self._area_util_cache: tuple[int, int, int, int] | None = None
        self._area_util_ts = 0.0
        self._ultima_pos_geom: tuple[int, int] | None = None
        self._id_sprite_pet: int | None = None
        self._foto_pet_ref: ImageTk.PhotoImage | None = None
        self._ids_notas_pet: list[int] = []
        self._notas_pet_visiveis = False
        self._tem_rastro_voo = False

        self._pid_atual = os.getpid()
        self._user32 = ctypes.windll.user32
        self._configurar_win32()
        try:
            self._dwmapi = ctypes.windll.dwmapi
        except Exception:
            self._dwmapi = None

    def _configurar_win32(self):
        """Tipagem explícita para chamadas 64-bit da API do Windows."""
        try:
            self._user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            self._user32.GetAncestor.restype = wintypes.HWND
            self._user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            self._user32.SetWindowPos.restype = wintypes.BOOL
            self._user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            self._user32.GetWindowLongW.restype = ctypes.c_long
            self._user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            self._user32.SetWindowLongW.restype = ctypes.c_long
        except Exception:
            pass

    def _garantir_sempre_no_topo(self, janela=None):
        """Mantém a janela permanentemente sobre todas as janelas sem roubar o foco."""
        alvo = janela or self.win
        if not (alvo and alvo.winfo_exists()):
            return
        try:
            hwnd = self._user32.GetAncestor(wintypes.HWND(alvo.winfo_id()), 2)  # GA_ROOT = 2
            if not hwnd:
                hwnd = wintypes.HWND(alvo.winfo_id())
            # HWND_TOPMOST (-1) | SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_SHOWWINDOW
            self._user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0053)
        except Exception:
            try:
                alvo.attributes("-topmost", True)
            except Exception:
                pass

    def _tornar_click_through(self, janela):
        """Impede que o overlay de raios intercepte cliques ou roube o foco de jogos/apps."""
        if not (janela and janela.winfo_exists()):
            return
        try:
            hwnd = self._user32.GetAncestor(wintypes.HWND(janela.winfo_id()), 2)
            if not hwnd:
                hwnd = wintypes.HWND(janela.winfo_id())
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_NOACTIVATE = 0x08000000
            estilo = self._user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            self._user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                estilo | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            )
        except Exception:
            pass

    # =====================================================================
    # 1. LEITURA DE MONITOR E JANELAS DO WINDOWS (NATIVO VIA CTYPES)
    # =====================================================================
    def _obter_area_util(self, forcar: bool = False) -> tuple[int, int, int, int]:
        """Retorna (left, top, right, bottom) excluindo a barra de tarefas (com cache de 2s)."""
        agora = time.time()
        if not forcar and self._area_util_cache is not None and (agora - self._area_util_ts) < 2.0:
            return self._area_util_cache
        rect = RECT()
        if self._user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            res = (rect.left, rect.top, rect.right, rect.bottom)
        else:
            res = (0, 0, self.hud.root.winfo_screenwidth(), self.hud.root.winfo_screenheight() - 48)
        self._area_util_cache = res
        self._area_util_ts = agora
        return res

    def _obter_rect_janela(self, hwnd) -> tuple[int, int, int, int] | None:
        """Obtém a borda visível real da janela (sem sombra invisível do Windows 10/11)."""
        if not hwnd or not self._user32.IsWindowVisible(hwnd) or self._user32.IsIconic(hwnd):
            return None
        rect = RECT()
        if self._dwmapi:
            res = self._dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd),
                wintypes.DWORD(9),
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            if res == 0:
                return rect.left, rect.top, rect.right, rect.bottom
        if self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return rect.left, rect.top, rect.right, rect.bottom
        return None

    def _janela_eh_valida_para_sentar(self, hwnd) -> tuple[int, int, int, int] | None:
        if not hwnd:
            return None

        pid = wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == self._pid_atual:
            return None

        buf_classe = ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(hwnd, buf_classe, 256)
        if buf_classe.value in CLASSES_IGNORADAS:
            return None

        bounds = self._obter_rect_janela(hwnd)
        if not bounds:
            return None

        left, top, right, bottom = bounds
        if (right - left) < 220 or (bottom - top) < 140 or top < 75:
            return None
        return bounds

    def _buscar_janela_ativa_valida(self):
        hwnd = self._user32.GetForegroundWindow()
        bounds = self._janela_eh_valida_para_sentar(hwnd)
        if bounds:
            return hwnd, bounds
        return None, None

    # =====================================================================
    # 2. SPRITES, NOTAS MUSICAIS, ANIMAÇÃO DE MÚSICA E EFEITO DE GLITCH
    # =====================================================================
    def _rgba_para_chroma_tk(self, rgba: Image.Image) -> ImageTk.PhotoImage:
        """Converte uma imagem RGBA para PhotoImage com fundo chroma-key limpo."""
        _, _, _, alfa = rgba.split()
        mascara = alfa.point(self._LUT_ALFA_110)
        fundo = Image.new("RGB", rgba.size, self.CHROMA_RGB)
        fundo.paste(rgba.convert("RGB"), (0, 0), mascara)
        return ImageTk.PhotoImage(fundo)

    def _obter_rgba_base_pet(
        self,
        nome_arquivo: str,
        espelhar: bool = False,
        efeito: str = "",
        inclinacao: int = 0,
    ) -> Image.Image | None:
        chave = (nome_arquivo.lower(), espelhar, efeito.lower(), int(inclinacao))
        if chave in self._cache_rgba_base:
            return self._cache_rgba_base[chave]

        caminho = self.hud.sprites.obter_caminho(nome_arquivo)
        if not caminho:
            caminho = self.hud.sprites.obter_caminho("capri-neutral.png")
        if not caminho or not os.path.exists(caminho):
            return None

        try:
            with Image.open(caminho) as raw_pet:
                rgba = raw_pet.convert("RGBA")
            bbox = rgba.getbbox()
            if bbox:
                rgba = rgba.crop(bbox)

            if efeito:
                cam_ef = self.hud.sprites.obter_caminho(efeito)
                if cam_ef and os.path.exists(cam_ef):
                    with Image.open(cam_ef) as raw_ef:
                        ef = raw_ef.convert("RGBA")
                    ef_bbox = ef.getbbox()
                    if ef_bbox:
                        ef = ef.crop(ef_bbox)
                    ef = ImageOps.contain(
                        ef,
                        (int(rgba.width * 0.40), int(rgba.height * 0.40)),
                        Image.Resampling.LANCZOS,
                    )
                    rgba.alpha_composite(ef, (rgba.width - ef.width - 6, 6))

            if espelhar:
                rgba = ImageOps.mirror(rgba)

            rgba = ImageOps.contain(
                rgba,
                (self.tamanho_sprite, self.tamanho_sprite),
                Image.Resampling.LANCZOS,
            )

            canvas_rgba = Image.new("RGBA", (self.largura, self.altura), (0, 0, 0, 0))
            px = (self.largura - rgba.width) // 2
            py = self.altura - rgba.height
            canvas_rgba.paste(rgba, (px, py))

            if inclinacao != 0:
                canvas_rgba = canvas_rgba.rotate(
                    inclinacao,
                    resample=Image.Resampling.BICUBIC,
                    center=(self.largura // 2, self.altura // 2),
                )

            self._cache_rgba_base[chave] = canvas_rgba
            return canvas_rgba
        except Exception as e:
            log.warning("Aviso Sprite Modo Livre %s: %s", nome_arquivo, e)
            return None

    def _obter_sprite_pet(
        self,
        nome_arquivo: str,
        espelhar: bool = False,
        efeito: str = "",
        inclinacao: int = 0,
    ) -> ImageTk.PhotoImage | None:
        chave = (nome_arquivo.lower(), espelhar, efeito.lower(), int(inclinacao))
        if chave in self._cache_sprites:
            return self._cache_sprites[chave]

        canvas_rgba = self._obter_rgba_base_pet(
            nome_arquivo, espelhar=espelhar, efeito=efeito, inclinacao=inclinacao
        )
        if canvas_rgba is None:
            return None

        foto = self._rgba_para_chroma_tk(canvas_rgba)
        self._cache_sprites[chave] = foto
        return foto

    def _gerar_frame_glitch_tk(
        self,
        nome_arquivo: str,
        espelhar: bool,
        intensidade: float,
        dir_x: float,
        dir_y: float,
        semente: int,
    ) -> ImageTk.PhotoImage | None:
        """Gera frame de glitch estilo Cyberpunk Edgerunners rasgado na direção do teleporte."""
        base = self._obter_rgba_base_pet(nome_arquivo, espelhar=espelhar)
        if base is None:
            return None

        rng = random.Random(semente)
        w, h = base.size
        saida = Image.new("RGBA", (w, h), (0, 0, 0, 0))

        mag = math.hypot(dir_x, dir_y) or 1.0
        ux, uy = dir_x / mag, dir_y / mag

        # 1) Fantasmas cromáticos (rosa-magenta + ciano/verde neon)
        desloc = max(4, int(round(16 * intensidade)))
        _, _, _, alfa = base.split()
        a_fant = alfa.point(lambda p: int(p * min(0.88, 0.45 + 0.43 * intensidade)))

        fant_rosa = Image.merge(
            "RGBA",
            (Image.new("L", (w, h), 255), Image.new("L", (w, h), 10), Image.new("L", (w, h), 95), a_fant),
        )
        fant_ciano = Image.merge(
            "RGBA",
            (Image.new("L", (w, h), 25), Image.new("L", (w, h), 255), Image.new("L", (w, h), 185), a_fant),
        )

        off_rx = int(round(ux * desloc)) + rng.randint(-4, 4)
        off_ry = int(round(uy * desloc)) + rng.randint(-3, 3)
        off_cx = int(round(-ux * desloc * 0.75)) + rng.randint(-4, 4)
        off_cy = int(round(-uy * desloc * 0.75)) + rng.randint(-3, 3)

        camada_c = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        camada_c.paste(fant_ciano, (off_cx, off_cy))
        saida.alpha_composite(camada_c)

        camada_r = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        camada_r.paste(fant_rosa, (off_rx, off_ry))
        saida.alpha_composite(camada_r)

        # 2) Fatias horizontais rasgadas e puxadas na direção do teleporte
        y = 0
        while y < h:
            alt_fatia = rng.randint(5, 15)
            y2 = min(h, y + alt_fatia)
            if intensidade > 0.72 and rng.random() < 0.34:
                y = y2
                continue
            fatia = base.crop((0, y, w, y2))
            empurrao_x = int(round(ux * intensidade * rng.uniform(5.0, 26.0)))
            jitter_x = rng.randint(-int(15 * intensidade) - 1, int(15 * intensidade) + 1)
            empurrao_y = int(round(uy * intensidade * rng.uniform(0.0, 12.0)))
            temp = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            temp.paste(fatia, (empurrao_x + jitter_x, y + empurrao_y))
            saida.alpha_composite(temp)
            y = y2

        # 3) Barras de ruído estático rosa/verde/ciano
        draw = ImageDraw.Draw(saida)
        for _ in range(int(7 + 12 * intensidade)):
            by = rng.randint(8, max(9, h - 10))
            bx = rng.randint(6, max(7, w - 34))
            bw = rng.randint(12, 44)
            bh = rng.randint(1, 3)
            cor = rng.choice([
                (255, 0, 85, 245),
                (255, 30, 110, 235),
                (57, 255, 20, 225),
                (0, 245, 212, 225),
            ])
            draw.rectangle((bx, by, min(w - 1, bx + bw), min(h - 1, by + bh)), fill=cor)

        return self._rgba_para_chroma_tk(saida)

    def _obter_notas_musicais_pet(self) -> list[ImageTk.PhotoImage]:
        """Carrega as notas musicais com recorte chroma-key limpo para a janela transparente."""
        if self._cache_notas_pet:
            return self._cache_notas_pet

        nomes_notas = [
            "01-eighth-cyan.png",
            "02-beamed-lime.png",
            "03-quarter-pink.png",
            "04-sixteenth-violet.png",
        ]
        for nome in nomes_notas:
            caminho = self.hud.sprites.obter_caminho(nome)
            if not caminho or not os.path.exists(caminho):
                continue
            try:
                with Image.open(caminho) as raw_nota:
                    rgba = raw_nota.convert("RGBA")
                bbox = rgba.getbbox()
                if bbox:
                    rgba = rgba.crop(bbox)
                rgba = ImageOps.contain(rgba, (22, 22), Image.Resampling.LANCZOS)
                self._cache_notas_pet.append(self._rgba_para_chroma_tk(rgba))
            except Exception as e:
                log.debug("Aviso nota musical Modo Livre (%s): %s", nome, e)
        return self._cache_notas_pet

    def _obter_quadros_musica_pet(self, espelhar: bool = False) -> list[ImageTk.PhotoImage]:
        """Gera e cacheia os quadros da música (pernas + cabeça) no chroma-key do Modo Livre."""
        chave = "esq" if espelhar else "dir"
        if chave in self._cache_musica_pet:
            return self._cache_musica_pet[chave]

        if not hasattr(self.hud.sprites, "obter_quadros_musica_rgba"):
            return []

        quadros_rgba = self.hud.sprites.obter_quadros_musica_rgba()
        fotos: list[ImageTk.PhotoImage] = []
        for q in quadros_rgba:
            rgba = ImageOps.mirror(q) if espelhar else q.copy()
            rgba = ImageOps.contain(
                rgba,
                (self.tamanho_sprite + 16, self.tamanho_sprite + 16),
                Image.Resampling.LANCZOS,
            )
            _, _, _, alfa = rgba.split()
            mascara = alfa.point(self._LUT_ALFA_115)
            fundo = Image.new("RGB", (self.largura, self.altura), self.CHROMA_RGB)
            px = (self.largura - rgba.width) // 2
            py = self.altura - rgba.height
            fundo.paste(rgba.convert("RGB"), (px, py), mascara)
            fotos.append(ImageTk.PhotoImage(fundo))

        self._cache_musica_pet[chave] = fotos
        return fotos

    def _esta_em_modo_musica(self, agora: float) -> bool:
        estado_hud = self.hud.estado_atual.upper()
        return (
            "SPOTIFY" in estado_hud
            or "MÚSICA" in estado_hud
            or agora < getattr(self.hud, "ate_quando_musica", 0.0)
            or bool(getattr(self.hud, "musica_tocando", False))
        )

    def _escolher_sprite_atual(self) -> tuple[str, str]:
        agora = time.time()
        estado_hud = self.hud.estado_atual.upper()

        if agora < self.hud.ate_quando_headpat:
            return "capri-headpat.png", "capri-effect-heart.png"

        if agora < self.hud.ate_quando_forcado and self.hud.sprite_forcado:
            return self.hud.sprite_forcado, ""

        if "FALANDO" in estado_hud:
            nv = self.hud.nivel_voz
            if nv < 0.18:
                return "capri-neutral.png", ""
            elif nv < 0.42:
                return "capri-idle-mouth_small.png", ""
            elif nv < 0.68:
                return "capri-idle-mouth_round.png", ""
            return "capri-idle-mouth_wide.png", ""

        if "OUVINDO" in estado_hud or "COMANDO" in estado_hud:
            if self.estado_fisica == "EMP_JANELA":
                return "capri-sit_edge-attentive.png", ""
            return "capri-lean_in-attentive.png", ""

        if any(k in estado_hud for k in ("TRANSCREVENDO", "PESQUISANDO", "PROCESSANDO", "ANALISANDO", "GERANDO")):
            return "capri-idle-thinking.png", ""

        if self._esta_em_modo_musica(agora) and self.estado_fisica != "TELEPORTE":
            return "capri-music-window.png", ""

        if self.hud.pausada:
            return "capri-idle-sleepy.png", ""

        if self.estado_fisica == "EMP_JANELA":
            return "capri-sit_edge-neutral.png", ""

        if self.estado_fisica == "ARRASTANDO":
            return "capri-crouch-attentive.png", ""

        return "capri-neutral.png", ""

    # =====================================================================
    # 3. SISTEMA DE TELEPORTE CYBERPUNK (GLITCH + RAIOS DIRECIONAIS)
    # =====================================================================
    def _fechar_overlay_raio(self):
        try:
            if self._win_raio and self._win_raio.winfo_exists():
                self._win_raio.destroy()
        except Exception:
            pass
        self._win_raio = None
        self._canvas_raio = None

    def _gerar_pontos_raio(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        segmentos: int = 8,
        desvio: float = 16.0,
    ) -> list[float]:
        """Gera uma polilinha em zigue-zague (raio elétrico) entre dois pontos."""
        dx = x2 - x1
        dy = y2 - y1
        dist = math.hypot(dx, dy) or 1.0
        px = -dy / dist
        py = dx / dist

        pts: list[float] = [x1, y1]
        for i in range(1, segmentos):
            t = i / segmentos
            fator = math.sin(t * math.pi)
            jitter = random.uniform(-desvio, desvio) * (0.45 + 0.55 * fator)
            pts.append(x1 + dx * t + px * jitter)
            pts.append(y1 + dy * t + py * jitter)
        pts.extend([x2, y2])
        return pts

    def _desenhar_raios_locais_canvas(
        self,
        ux: float,
        uy: float,
        intensidade: float,
        chegada: bool = False,
    ):
        """Desenha faixas de glitch e raios elétricos apontando na direção do teleporte."""
        if self.canvas is None:
            return

        cx = self.largura * 0.5
        cy = self.altura * 0.52
        dir_x = -ux if chegada else ux
        dir_y = -uy if chegada else uy
        perp_x = -dir_y
        perp_y = dir_x

        qtd_raios = int(4 + 4 * intensidade)
        for i in range(qtd_raios):
            off_lat = random.uniform(-42.0, 42.0)
            inicio_x = cx + perp_x * off_lat - dir_x * random.uniform(10.0, 32.0)
            inicio_y = cy + perp_y * off_lat - dir_y * random.uniform(10.0, 32.0)
            comp = random.uniform(46.0, 88.0) * (0.6 + 0.5 * intensidade)
            fim_x = inicio_x + dir_x * comp
            fim_y = inicio_y + dir_y * comp

            cor = random.choice(self.CORES_GLITCH)
            largura = random.choice((2, 3, 4)) if i < 3 else 2
            pts = self._gerar_pontos_raio(
                inicio_x, inicio_y, fim_x, fim_y, segmentos=5, desvio=10.0 * intensidade + 3.0
            )
            self.canvas.create_line(*pts, fill=cor, width=largura)

        for _ in range(int(5 + 6 * intensidade)):
            gx = cx + random.uniform(-68.0, 68.0)
            gy = cy + random.uniform(-68.0, 68.0)
            gw = random.uniform(8.0, 34.0)
            gh = random.uniform(2.0, 5.0)
            self.canvas.create_rectangle(
                gx, gy, gx + gw, gy + gh, fill=random.choice(self.CORES_GLITCH), outline=""
            )

    def _atualizar_overlay_raio(self, progresso: float):
        """Desenha o corredor direcional de raios + estrias rosa/neon entre origem e destino."""
        if not (self.win and self.win.winfo_exists()):
            return

        x0 = self._tp_origem[0] + self.largura * 0.5
        y0 = self._tp_origem[1] + self.altura * 0.52
        x1 = self._tp_destino[0] + self.largura * 0.5
        y1 = self._tp_destino[1] + self.altura * 0.52

        dist = math.hypot(x1 - x0, y1 - y0)
        if dist < 24:
            self._fechar_overlay_raio()
            return

        pad = 64
        min_x = int(min(x0, x1) - pad)
        min_y = int(min(y0, y1) - pad)
        max_x = int(max(x0, x1) + pad)
        max_y = int(max(y0, y1) + pad)
        ow = max(90, max_x - min_x)
        oh = max(90, max_y - min_y)

        if self._win_raio is None or not self._win_raio.winfo_exists():
            wr = tk.Toplevel(self.hud.root)
            wr.overrideredirect(True)
            wr.attributes("-topmost", True)
            wr.configure(bg=self.CHROMA_HEX)
            wr.attributes("-transparentcolor", self.CHROMA_HEX)
            wr.geometry(f"{ow}x{oh}+{min_x}+{min_y}")

            cv = tk.Canvas(wr, width=ow, height=oh, bg=self.CHROMA_HEX, highlightthickness=0)
            cv.pack(fill="both", expand=True)
            wr.update_idletasks()
            self._tornar_click_through(wr)
            self._garantir_sempre_no_topo(wr)
            self._win_raio = wr
            self._canvas_raio = cv

        if self._canvas_raio is None:
            return

        self._canvas_raio.delete("all")
        lx0, ly0 = x0 - min_x, y0 - min_y
        lx1, ly1 = x1 - min_x, y1 - min_y
        ux, uy = self._tp_dir
        px, py = -uy, ux

        t_ini = max(0.0, progresso - 0.55)
        t_fim = min(1.0, progresso + 0.38)
        sx0 = lx0 + (lx1 - lx0) * t_ini
        sy0 = ly0 + (ly1 - ly0) * t_ini
        sx1 = lx0 + (lx1 - lx0) * t_fim
        sy1 = ly0 + (ly1 - ly0) * t_fim

        # 1) Estrias grossas rosa/crimson paralelas à direção (estilo Edgerunners)
        for i in range(4):
            off = random.uniform(-34.0, 34.0)
            segs = max(5, min(14, int(dist / 70)))
            pts = self._gerar_pontos_raio(
                sx0 + px * off,
                sy0 + py * off,
                sx1 + px * off,
                sy1 + py * off,
                segmentos=segs,
                desvio=14.0,
            )
            cor = "#FF0055" if i % 2 == 0 else "#FF1E6E"
            larg = random.choice((4, 6, 8)) if i < 2 else random.choice((2, 3))
            self._canvas_raio.create_line(*pts, fill=cor, width=larg)

        # 2) Raios elétricos em verde neon, ciano e branco cortando o centro do feixe
        for cor_raio in ("#39FF14", "#00F5D4", "#FFFFFF"):
            off = random.uniform(-20.0, 20.0)
            segs = max(6, min(16, int(dist / 55)))
            pts = self._gerar_pontos_raio(
                sx0 + px * off,
                sy0 + py * off,
                sx1 + px * off,
                sy1 + py * off,
                segmentos=segs,
                desvio=22.0,
            )
            self._canvas_raio.create_line(*pts, fill=cor_raio, width=2)

        # 3) Barras/fragmentos de glitch ao longo do rastro
        for _ in range(10):
            t_g = random.uniform(t_ini, t_fim)
            gx = lx0 + (lx1 - lx0) * t_g + px * random.uniform(-42.0, 42.0)
            gy = ly0 + (ly1 - ly0) * t_g + py * random.uniform(-42.0, 42.0)
            gw = random.uniform(8.0, 36.0)
            gh = random.uniform(2.0, 6.0)
            self._canvas_raio.create_rectangle(
                gx, gy, gx + gw, gy + gh, fill=random.choice(self.CORES_GLITCH), outline=""
            )

    def _iniciar_teleporte(
        self,
        dest_x: float,
        dest_y: float,
        estado_final: str = "FLUTUANDO",
        hwnd_final=None,
        offset_janela_final: int = 120,
        olhar_final: bool | None = None,
    ):
        """Dispara teleporte direcional com glitch na saída, rastro de raios e materialização."""
        dx = dest_x - self.x
        dy = dest_y - self.y
        dist = math.hypot(dx, dy)

        if dist < 24.0:
            self.x = float(dest_x)
            self.y = float(dest_y)
            self.vx = 0.0
            self.vy = 0.0
            self.estado_fisica = estado_final
            self.hwnd_alvo = hwnd_final
            self.offset_x_janela = offset_janela_final
            if olhar_final is not None:
                self.olhando_esquerda = olhar_final
            return

        self._fechar_overlay_raio()
        self._tp_origem = (float(self.x), float(self.y))
        self._tp_destino = (float(dest_x), float(dest_y))
        self._tp_dir = (dx / dist, dy / dist)
        self._tp_estado_final = estado_final
        self._tp_hwnd_final = hwnd_final
        self._tp_offset_janela_final = offset_janela_final
        self._tp_olhar_final = (dx < 0) if olhar_final is None else bool(olhar_final)
        self.olhando_esquerda = dx < 0

        self.hwnd_alvo = None
        self.vx = 0.0
        self.vy = 0.0
        self._tp_tick = 0
        self.estado_fisica = "TELEPORTE"

    # =====================================================================
    # 4. ATIVAR / DESATIVAR MODO LIVRE
    # =====================================================================
    def ativar(self):
        if self.ativo:
            return

        try:
            self.hud.root.update_idletasks()
            self.x = float(self.hud.root.winfo_x() + 140)
            self.y = float(self.hud.root.winfo_y() + 60)
        except Exception:
            self.x, self.y = 300.0, 200.0

        self.hud.root.withdraw()

        self.win = tk.Toplevel(self.hud.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=self.CHROMA_HEX)
        self.win.attributes("-transparentcolor", self.CHROMA_HEX)
        self.win.geometry(f"{self.largura}x{self.altura}+{int(self.x)}+{int(self.y)}")

        self.canvas = tk.Canvas(
            self.win,
            width=self.largura,
            height=self.altura,
            bg=self.CHROMA_HEX,
            highlightthickness=0,
            cursor="hand2",
        )
        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<ButtonPress-1>", self._iniciar_clique)
        self.canvas.bind("<B1-Motion>", self._arrastar_pet)
        self.canvas.bind("<ButtonRelease-1>", self._soltar_pet)
        self.canvas.bind("<Double-Button-1>", lambda e: self.abrir_mini_chat())
        self.canvas.bind("<Button-3>", self._abrir_menu_contexto)

        self.win.update_idletasks()
        self._garantir_sempre_no_topo()

        self.ativo = True
        self.estado_fisica = "FLUTUANDO"
        self.vx = 0.0
        self.vy = 0.0
        self.tempo_proxima_decisao = time.time() + 2.2
        self._ultima_pos_geom = None
        self._id_sprite_pet = None
        self._foto_pet_ref = None
        self._ids_notas_pet = []
        self._notas_pet_visiveis = False
        self._tem_rastro_voo = False

        self.hud._reposicionar_balao()
        self._loop_fisica()
        log.info("[Modo Livre]: Capri escapou da caixa (voo 360° + teleporte glitch)!")

    def desativar(self):
        if not self.ativo:
            return
        self.ativo = False
        self._fechar_mini_chat()
        self._fechar_overlay_raio()

        try:
            if self.win and self.win.winfo_exists():
                self.win.destroy()
        except Exception:
            pass
        self.win = None
        self.canvas = None
        self.hwnd_alvo = None
        self._ultima_pos_geom = None
        self._id_sprite_pet = None
        self._foto_pet_ref = None
        self._ids_notas_pet = []
        self._notas_pet_visiveis = False
        self._tem_rastro_voo = False

        self.hud.root.deiconify()
        self.hud.root.lift()
        self.hud._reposicionar_balao()
        log.info("[Modo Livre]: Capri voltou para o HUD.")

    # =====================================================================
    # 5. INTERAÇÕES DO MOUSE, MENU DE CONTEXTO E MINI-CHAT FLUTUANTE
    # =====================================================================
    def _sortear_destino_tela(self) -> tuple[float, float]:
        area_l, area_t, area_r, area_b = self._obter_area_util()
        min_x = area_l + 18
        max_x = max(min_x + 10, area_r - self.largura - 18)
        min_y = area_t + 18
        max_y = max(min_y + 10, area_b - self.altura - 18)

        melhor = (random.uniform(min_x, max_x), random.uniform(min_y, max_y))
        for _ in range(4):
            cx = random.uniform(min_x, max_x)
            cy = random.uniform(min_y, max_y)
            if math.hypot(cx - self.x, cy - self.y) >= 180.0:
                return cx, cy
            melhor = (cx, cy)
        return melhor

    def _iniciar_voo_para(self, dest_x: float, dest_y: float):
        self.hwnd_alvo = None
        self.alvo_voo_x = float(dest_x)
        self.alvo_voo_y = float(dest_y)
        self.estado_fisica = "VOANDO"
        self.tempo_proxima_decisao = time.time() + random.uniform(6.0, 12.0)

    def _teletransportar_aleatorio(self):
        dest_x, dest_y = self._sortear_destino_tela()
        self._iniciar_teleporte(dest_x, dest_y, estado_final="FLUTUANDO")

    def _iniciar_clique(self, event):
        self._drag_offset_x = event.x
        self._drag_offset_y = event.y
        self._clique_inicio_x = event.x_root
        self._clique_inicio_y = event.y_root
        self._arrastou = False

    def _arrastar_pet(self, event):
        dx = abs(event.x_root - self._clique_inicio_x)
        dy = abs(event.y_root - self._clique_inicio_y)
        if dx > 5 or dy > 5:
            self._arrastou = True
            self._fechar_overlay_raio()
            self.estado_fisica = "ARRASTANDO"
            self.hwnd_alvo = None
            self.vx = 0.0
            self.vy = 0.0
            self.x = float(event.x_root - self._drag_offset_x)
            self.y = float(event.y_root - self._drag_offset_y)
            if self.win:
                pos_drag = (int(self.x), int(self.y))
                self._ultima_pos_geom = pos_drag
                self.win.geometry(f"+{pos_drag[0]}+{pos_drag[1]}")
            self.hud._reposicionar_balao()

    def _soltar_pet(self, event):
        if not self._arrastou:
            self.hud.ate_quando_headpat = time.time() + 2.2
            try:
                from ai.personalidade import PERFIL_ADAPTATIVO
                PERFIL_ADAPTATIVO.registrar_carinho()
            except Exception:
                pass
            return

        hwnd, bounds = self._buscar_janela_ativa_valida()
        if hwnd and bounds:
            left, top, right, _ = bounds
            centro_x = self.x + (self.largura / 2)
            assento_y = self.y + self.altura - self.OFFSET_SENTAR_BORDA
            if left <= centro_x <= right and abs(assento_y - top) <= 65:
                self.hwnd_alvo = hwnd
                self.offset_x_janela = int(self.x - left)
                self.y = float(top - self.altura + self.OFFSET_SENTAR_BORDA)
                self.estado_fisica = "EMP_JANELA"
                self.tempo_proxima_decisao = time.time() + random.uniform(12.0, 22.0)
                self._garantir_sempre_no_topo()
                return

        # Sem gravidade forçada: ao soltar no ar, ela estabiliza flutuando ali mesmo
        self.estado_fisica = "FLUTUANDO"
        self.vx = 0.0
        self.vy = 0.0
        self.tempo_proxima_decisao = time.time() + random.uniform(3.5, 7.5)

    def _pular_para_janela_ativa(self):
        hwnd, bounds = self._buscar_janela_ativa_valida()
        if hwnd and bounds:
            left, top, right, _ = bounds
            larg_disp = max(20, (right - left) - self.largura - 40)
            offset_x = random.randint(25, min(larg_disp, 260))
            dest_x = float(left + offset_x)
            dest_y = float(top - self.altura + self.OFFSET_SENTAR_BORDA)
            self._iniciar_teleporte(
                dest_x,
                dest_y,
                estado_final="EMP_JANELA",
                hwnd_final=hwnd,
                offset_janela_final=offset_x,
            )
        else:
            dest_x, dest_y = self._sortear_destino_tela()
            self._iniciar_voo_para(dest_x, dest_y)

    def _ir_para_canto_inferior(self):
        area_l, _, area_r, area_b = self._obter_area_util()
        canto_x = float(max(area_l, area_r - self.largura - 14))
        canto_y = float(area_b - self.altura)
        self._iniciar_teleporte(canto_x, canto_y, estado_final="FLUTUANDO", olhar_final=False)

    def _abrir_menu_contexto(self, event):
        menu = tk.Menu(
            self.win,
            tearoff=0,
            bg="#170A10",
            fg="#F1F5F9",
            activebackground="#9B72FF",
            activeforeground="#FFFFFF",
            font=("Consolas", 9, "bold"),
        )
        menu.add_command(label="⌨  Comando Rápido / Tela", command=self.abrir_mini_chat)
        menu.add_command(label="💬  Abrir / Fechar Balão", command=self.hud.alternar_balao_fala)
        menu.add_separator()
        menu.add_command(label="⚡  Teletransportar pela Tela", command=self._teletransportar_aleatorio)
        menu.add_command(label="🪟  Teletransportar p/ Janela Ativa", command=self._pular_para_janela_ativa)
        menu.add_command(label="🎵  Ir p/ Canto Inferior", command=self._ir_para_canto_inferior)
        menu.add_separator()
        menu.add_command(label="🎙  Mutar / Ativar Microfone", command=self.hud.alternar_pausa)
        menu.add_command(label="⚙  Configurações", command=self.hud.abrir_configuracoes)
        menu.add_command(label="📦  Voltar para a Caixa (HUD)", command=self.desativar)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _fechar_mini_chat(self):
        try:
            if self.mini_chat and self.mini_chat.winfo_exists():
                self.mini_chat.destroy()
        except Exception:
            pass
        self.mini_chat = None

    def abrir_mini_chat(self):
        self._fechar_mini_chat()
        if not (self.win and self.win.winfo_exists()):
            return

        mc = tk.Toplevel(self.win)
        mc.overrideredirect(True)
        mc.attributes("-topmost", True)
        mc.configure(bg=self.hud.BORDER_PINK)
        self.mini_chat = mc

        inner = tk.Frame(mc, bg=self.hud.BG_BAR, padx=8, pady=6)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        var_cmd = tk.StringVar()
        usar_tela = [False]

        entry = tk.Entry(
            inner,
            textvariable=var_cmd,
            bg=self.hud.BG_BAR,
            fg=self.hud.TEXT_WHITE,
            insertbackground=self.hud.ACCENT_CYAN,
            font=("Consolas", 10),
            relief="flat",
            width=28,
        )
        entry.pack(side="left", padx=(2, 6), ipady=3)

        btn_ver = tk.Button(
            inner,
            text="👁",
            fg=self.hud.TEXT_GRAY,
            bg="#28131E",
            font=("Consolas", 9, "bold"),
            relief="flat",
            cursor="hand2",
            padx=5,
        )
        btn_ver.pack(side="left", padx=2)

        def _toggle_ver():
            usar_tela[0] = not usar_tela[0]
            btn_ver.configure(fg=self.hud.ACCENT_CYAN if usar_tela[0] else self.hud.TEXT_GRAY)
            mc.configure(bg=self.hud.ACCENT_CYAN if usar_tela[0] else self.hud.BORDER_PINK)

        btn_ver.configure(command=_toggle_ver)

        def _enviar(event=None):
            txt = var_cmd.get().strip()
            if not txt and not usar_tela[0]:
                self._fechar_mini_chat()
                return
            if not txt and usar_tela[0]:
                txt = "o que está acontecendo na tela?"

            if txt.lower().startswith(("/tela", "/ver")):
                usar_tela[0] = True
                txt = txt.split(" ", 1)[1].strip() if " " in txt else "o que está acontecendo na tela?"

            if usar_tela[0]:
                self.hud.enviar_comando_texto(
                    f"/tela {txt}", legenda_exibicao=f'Você [TELA]: "{txt}"'
                )
            else:
                self.hud.enviar_comando_texto(txt)
            self._fechar_mini_chat()

        tk.Button(
            inner,
            text="↗",
            fg=self.hud.TEXT_PINK,
            bg="#28131E",
            font=("Consolas", 9, "bold"),
            relief="flat",
            cursor="hand2",
            padx=6,
            command=_enviar,
        ).pack(side="left", padx=2)

        tk.Button(
            inner,
            text="✕",
            fg=self.hud.TEXT_GRAY,
            bg="#28131E",
            font=("Consolas", 8, "bold"),
            relief="flat",
            cursor="hand2",
            padx=5,
            command=self._fechar_mini_chat,
        ).pack(side="left", padx=(2, 0))

        entry.bind("<Return>", _enviar)
        entry.bind("<KP_Enter>", _enviar)
        entry.bind("<Escape>", lambda e: self._fechar_mini_chat())

        mc.update_idletasks()
        tela_w = self.hud.root.winfo_screenwidth()
        mw = 340
        mh = 40
        mx = max(10, min(tela_w - mw - 10, int(self.x - 80)))
        my = max(10, int(self.y - mh - 8))
        mc.geometry(f"{mw}x{mh}+{mx}+{my}")
        entry.focus_force()

    # =====================================================================
    # 6. LOOP DE VOO 360°, TELEPORTE GLITCH E ANIMAÇÃO (30 FPS)
    # =====================================================================
    def _loop_fisica(self):
        if not self.ativo or not self.hud.rodando or not (self.win and self.win.winfo_exists()):
            self._fechar_overlay_raio()
            return

        try:
            agora = time.time()
            area_l, area_t, area_r, area_b = self._obter_area_util()
            chao_y = float(area_b - self.altura)
            canto_musica_x = float(max(area_l, area_r - self.largura - 14))
            canto_musica_y = chao_y

            # Reafirma camada TOPMOST periodicamente (~0.5s) para nunca ficar atrás de jogos ou apps
            self._tick_topo += 1
            if self._tick_topo >= 15:
                self._tick_topo = 0
                self._garantir_sempre_no_topo()

            ocupada = any(
                k in self.hud.estado_atual.upper()
                for k in ("FALANDO", "OUVINDO", "PESQUISANDO", "ANALISANDO", "GERANDO")
            )
            em_musica = self._esta_em_modo_musica(agora)
            self.fase_voo += 0.11

            # --- Gatilho de música: teletransporta com glitch + raios para o canto inferior direito ---
            if em_musica and self.estado_fisica not in ("ARRASTANDO", "MUSICA_CANTO", "TELEPORTE"):
                self._iniciar_teleporte(
                    canto_musica_x,
                    canto_musica_y,
                    estado_final="MUSICA_CANTO",
                    olhar_final=False,
                )
            elif self.estado_fisica == "MUSICA_CANTO" and not em_musica:
                # Música parou: volta a levitar e voar livremente pela tela
                self.estado_fisica = "FLUTUANDO"
                self.tempo_proxima_decisao = agora + random.uniform(2.5, 5.5)

            inclinacao_voo = 0
            flutuacao_y = 0

            if self.estado_fisica == "TELEPORTE":
                self._tp_tick += 1
                t_s = self._tp_ticks_saida
                t_t = self._tp_ticks_transito
                t_c = self._tp_ticks_chegada
                ux, uy = self._tp_dir

                if self._tp_tick <= t_s:
                    # FASE 1: Glitch + raios disparando da Capri na direção do destino
                    progresso = self._tp_tick / float(t_s)
                    self.win.geometry(f"+{int(self.x)}+{int(self.y)}")
                    if self.canvas is not None:
                        self.canvas.delete("all")
                        nome_base = "capri-music-window.png" if em_musica else "capri-neutral.png"
                        foto_g = self._gerar_frame_glitch_tk(
                            nome_base,
                            espelhar=self.olhando_esquerda,
                            intensidade=0.45 + 0.55 * progresso,
                            dir_x=ux,
                            dir_y=uy,
                            semente=int(agora * 1000) + self._tp_tick * 17,
                        )
                        self._foto_glitch_ref = foto_g
                        if foto_g is not None:
                            self.canvas.create_image(self.largura // 2, self.altura // 2, image=foto_g)
                        self._desenhar_raios_locais_canvas(ux, uy, 0.5 + 0.5 * progresso, chegada=False)
                    if progresso >= 0.55:
                        self._atualizar_overlay_raio(0.22 * progresso)

                elif self._tp_tick <= t_s + t_t:
                    # FASE 2: Feixe puro de raios + glitch cruzando a tela até o destino
                    passo = (self._tp_tick - t_s) / float(t_t)
                    if self.canvas is not None:
                        self.canvas.delete("all")
                    self._atualizar_overlay_raio(0.25 + 0.72 * passo)
                    if self._tp_tick == t_s + t_t:
                        self.x, self.y = self._tp_destino
                        self.olhando_esquerda = self._tp_olhar_final
                        self.win.geometry(f"+{int(self.x)}+{int(self.y)}")

                elif self._tp_tick <= t_s + t_t + t_c:
                    # FASE 3: Materialização no destino com glitch desacelerando
                    passo = (self._tp_tick - t_s - t_t) / float(t_c)
                    intensidade = max(0.15, 1.0 - passo)
                    self.x, self.y = self._tp_destino
                    self.win.geometry(f"+{int(self.x)}+{int(self.y)}")
                    if passo < 0.45:
                        self._atualizar_overlay_raio(0.95)
                    else:
                        self._fechar_overlay_raio()

                    if self.canvas is not None:
                        self.canvas.delete("all")
                        nome_dest = (
                            "capri-music-window.png"
                            if self._tp_estado_final == "MUSICA_CANTO"
                            else (
                                "capri-sit_edge-neutral.png"
                                if self._tp_estado_final == "EMP_JANELA"
                                else "capri-neutral.png"
                            )
                        )
                        foto_g = self._gerar_frame_glitch_tk(
                            nome_dest,
                            espelhar=self.olhando_esquerda,
                            intensidade=intensidade,
                            dir_x=-ux,
                            dir_y=-uy,
                            semente=int(agora * 1000) + self._tp_tick * 31,
                        )
                        self._foto_glitch_ref = foto_g
                        if foto_g is not None:
                            self.canvas.create_image(self.largura // 2, self.altura // 2, image=foto_g)
                        self._desenhar_raios_locais_canvas(ux, uy, intensidade, chegada=True)

                else:
                    # Fim do teleporte
                    self._fechar_overlay_raio()
                    self._foto_glitch_ref = None
                    if self.canvas is not None:
                        self.canvas.delete("all")
                    self._id_sprite_pet = None
                    self._foto_pet_ref = None
                    self._ids_notas_pet = []
                    self._notas_pet_visiveis = False
                    self._tem_rastro_voo = False
                    self._ultima_pos_geom = None
                    self.x, self.y = self._tp_destino
                    self.olhando_esquerda = self._tp_olhar_final
                    self.estado_fisica = self._tp_estado_final
                    self.hwnd_alvo = self._tp_hwnd_final
                    self.offset_x_janela = self._tp_offset_janela_final
                    self.tempo_proxima_decisao = agora + random.uniform(6.0, 14.0)
                    self._garantir_sempre_no_topo()

                if self.hud.balao_aberto:
                    self.hud._reposicionar_balao()

                if self.ativo and self.hud.rodando:
                    self.win.after(33, self._loop_fisica)
                return

            elif self.estado_fisica == "MUSICA_CANTO":
                self.hwnd_alvo = None
                self.x = canto_musica_x
                self.y = canto_musica_y
                self.vx = 0.0
                self.vy = 0.0
                self.olhando_esquerda = False

            elif self.estado_fisica == "ARRASTANDO":
                pass

            elif self.estado_fisica == "EMP_JANELA":
                bounds = self._janela_eh_valida_para_sentar(self.hwnd_alvo)
                if not bounds:
                    self.hwnd_alvo = None
                    self.estado_fisica = "FLUTUANDO"
                    self.tempo_proxima_decisao = agora + random.uniform(2.5, 5.0)
                else:
                    left, top, right, _ = bounds
                    max_off = max(10, (right - left) - self.largura - 10)
                    self.offset_x_janela = max(10, min(max_off, self.offset_x_janela))
                    self.x = float(left + self.offset_x_janela)
                    self.y = float(top - self.altura + self.OFFSET_SENTAR_BORDA)

                    if not ocupada and not self.hud.pausada and agora >= self.tempo_proxima_decisao:
                        escolha = random.random()
                        if escolha < 0.40:
                            dest_x, dest_y = self._sortear_destino_tela()
                            self._iniciar_voo_para(dest_x, dest_y)
                        elif escolha < 0.70:
                            self._teletransportar_aleatorio()
                        else:
                            self.tempo_proxima_decisao = agora + random.uniform(10.0, 18.0)

            elif self.estado_fisica == "VOANDO":
                if not ocupada and not self.hud.pausada:
                    dx = self.alvo_voo_x - self.x
                    dy = self.alvo_voo_y - self.y
                    dist = math.hypot(dx, dy)

                    if dist <= 10.0 or agora >= self.tempo_proxima_decisao:
                        self.vx *= 0.4
                        self.vy *= 0.4
                        self.estado_fisica = "FLUTUANDO"
                        self.tempo_proxima_decisao = agora + random.uniform(3.0, 7.5)
                    else:
                        # Voo suave 360° com aceleração/desaceleração contínua (sem saltinhos!)
                        vel_alvo = min(5.4, max(1.6, dist * 0.045))
                        desejada_vx = (dx / dist) * vel_alvo
                        desejada_vy = (dy / dist) * vel_alvo
                        self.vx += (desejada_vx - self.vx) * 0.14
                        self.vy += (desejada_vy - self.vy) * 0.14

                        self.x += self.vx
                        self.y += self.vy

                        self.x = max(float(area_l), min(float(area_r - self.largura), self.x))
                        self.y = max(float(area_t), min(chao_y, self.y))

                        if abs(self.vx) > 0.35:
                            self.olhando_esquerda = self.vx < 0
                        if self.vx > 1.2:
                            inclinacao_voo = -5
                        elif self.vx < -1.2:
                            inclinacao_voo = 5

                flutuacao_y = int(round(math.sin(self.fase_voo) * 3.0))

            elif self.estado_fisica == "FLUTUANDO":
                # Levitação suave no ar (sobe e desce fluido, sem quicar)
                self.vx *= 0.85
                self.vy *= 0.85
                self.x += self.vx
                self.y += self.vy
                self.x = max(float(area_l), min(float(area_r - self.largura), self.x))
                self.y = max(float(area_t), min(chao_y, self.y))
                flutuacao_y = int(round(math.sin(self.fase_voo) * 4.0))

                if not ocupada and not self.hud.pausada and agora >= self.tempo_proxima_decisao:
                    escolha = random.random()
                    if escolha < 0.50:
                        dest_x, dest_y = self._sortear_destino_tela()
                        self._iniciar_voo_para(dest_x, dest_y)
                    elif escolha < 0.80:
                        self._teletransportar_aleatorio()
                    else:
                        self._pular_para_janela_ativa()

            pos_atual = (int(self.x), int(self.y) + flutuacao_y)
            moveu = pos_atual != self._ultima_pos_geom
            if moveu:
                self._ultima_pos_geom = pos_atual
                self.win.geometry(f"+{pos_atual[0]}+{pos_atual[1]}")

            # --- Renderização persistente do sprite, partículas de voo e notas musicais ---
            nome_sprite, efeito = self._escolher_sprite_atual()
            foto = None
            if nome_sprite == "capri-music-window.png" and not efeito:
                quadros_musica = self._obter_quadros_musica_pet(espelhar=self.olhando_esquerda)
                if quadros_musica:
                    idx_q = int(self.fase_notas * 1.45) % len(quadros_musica)
                    foto = quadros_musica[idx_q]
            if foto is None:
                foto = self._obter_sprite_pet(
                    nome_sprite,
                    espelhar=self.olhando_esquerda,
                    efeito=efeito,
                    inclinacao=inclinacao_voo if self.estado_fisica == "VOANDO" else 0,
                )

            if foto and self.canvas is not None:
                # Rastro digital sutil atrás dela enquanto voa
                vel_voo = math.hypot(self.vx, self.vy) if self.estado_fisica == "VOANDO" else 0.0
                if vel_voo > 1.0:
                    self.canvas.delete("rastro_voo")
                    tx = -self.vx / vel_voo
                    ty = -self.vy / vel_voo
                    cx = self.largura * 0.5
                    cy = self.altura * 0.62
                    for p_i in range(3):
                        dist_p = 22.0 + p_i * 15.0 + random.uniform(-4.0, 4.0)
                        px_p = cx + tx * dist_p + random.uniform(-14.0, 14.0)
                        py_p = cy + ty * dist_p + random.uniform(-12.0, 12.0)
                        cor_p = ("#FF0055", "#39FF14", "#00F5D4")[p_i % 3]
                        self.canvas.create_rectangle(
                            px_p, py_p, px_p + random.randint(5, 13), py_p + 2,
                            fill=cor_p, outline="", tags="rastro_voo",
                        )
                    self.canvas.tag_lower("rastro_voo")
                    self._tem_rastro_voo = True
                elif self._tem_rastro_voo:
                    self.canvas.delete("rastro_voo")
                    self._tem_rastro_voo = False

                if self._id_sprite_pet is None:
                    self._id_sprite_pet = self.canvas.create_image(
                        self.largura // 2, self.altura // 2, image=foto, tags="sprite_pet"
                    )
                    self._foto_pet_ref = foto
                elif foto is not self._foto_pet_ref:
                    self.canvas.itemconfigure(self._id_sprite_pet, image=foto)
                    self._foto_pet_ref = foto

                if nome_sprite == "capri-music-window.png":
                    self.fase_notas += 0.16
                    notas = self._obter_notas_musicais_pet()
                    if len(self._ids_notas_pet) != len(notas):
                        self.canvas.delete("notas_pet")
                        self._ids_notas_pet = [
                            self.canvas.create_image(0, 0, image=nota_tk, tags="notas_pet")
                            for nota_tk in notas
                        ]
                    for idx, nota_id in enumerate(self._ids_notas_pet):
                        ang = self.fase_notas + idx * 1.55
                        nx = 28 + (idx * 42) + int(math.sin(ang) * 9)
                        ny = 28 + int(math.cos(ang * 0.9) * 11) + (idx % 2) * 12
                        self.canvas.coords(nota_id, nx, ny)
                        if not self._notas_pet_visiveis:
                            self.canvas.itemconfigure(nota_id, state="normal")
                    self._notas_pet_visiveis = True
                elif self._notas_pet_visiveis:
                    for nota_id in self._ids_notas_pet:
                        self.canvas.itemconfigure(nota_id, state="hidden")
                    self._notas_pet_visiveis = False

            if moveu and self.hud.balao_aberto:
                self.hud._reposicionar_balao()

        except Exception as e:
            log.warning("[Aviso Loop Modo Livre]: %s", e)

        if self.ativo and self.hud.rodando:
            self.win.after(33, self._loop_fisica)