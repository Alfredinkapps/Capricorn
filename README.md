# CAPRI (Capricorn) — v0.4.0

> **Sua assistente virtual cyberpunk com vida própria, voz natural, visão de tela e personalidade adaptativa.**

---

## Novidades da v0.4.0

* **Personalidade Adaptativa (`src/ai/personalidade.py`):** analisa o tom das suas mensagens em tempo real (afinidade persistente de `-100` a `+100` em `data/capri_perfil_usuario.json`). Espelha você: devolve sarcasmo e patada se você for grosso, ou fica doce, animada e carinhosa se você for atencioso (fazer carinho nela também sobe a afinidade).
* **Modo Vida Própria (Reatividade):** timer aleatório entre **1 segundo e 10 minutos** para puxar papo espontaneamente com base no horário, na janela ativa do PC, se há música tocando e no humor atual — mantendo a pergunta no histórico para continuar a conversa quando você responder.
* **Modo Livre 2.0 (Voo 360° & Teleporte Glitch):** fim dos saltinhos no chão. Agora a Capri levita e voa em qualquer direção da tela com rastro neon e se teletransporta com **glitch cromático + raios direcionais** (ao mudar de lugar, sentar na janela ativa ou ir para o canto inferior quando uma música começa).
* **Spotify Web API Avançada (PKCE):** busca inteligente com ranqueamento (ignora *"do/da"*, evita covers/karaokês e usa correção fonética via Gemini para nomes em inglês ou juntos como *ANAVITÓRIA*), além de **adicionar à fila**, **consultar música atual** e **curtir música** (`PUT /me/library`).
* **Animação Musical Procedural:** monitora o Spotify a cada 4 segundos e mantém o sprite musical ativo enquanto a faixa toca — com **pernas balançando**, ***head bob* na batida** e **notas flutuantes** tanto no HUD quanto parada no canto no Modo Livre.

---

## O que a Capri pode fazer

| Recurso | Como funciona |
| :--- | :--- |
| **Voz & Escuta Offline** | Reconhecimento local em RAM via **Vosk** (fallback Google Speech) e síntese neural via **Fish Audio** (fallback gratuito **Edge TTS** com cache). |
| **IA Multimodal & Ações** | Suporte a **Gemini** (com *Function Calling* para comandos compostos), **Claude** e **DeepSeek**, mais modo dedicado de código copiável. |
| **Personalidade Viva** | Adapta o jeito de falar ao seu comportamento e puxa assunto sozinha em intervalos aleatórios. |
| **HUD & Modo Livre** | Interface cyberpunk na bandeja do sistema ou solta na área de trabalho voando em 360°, sentando em janelas e teletransportando com glitch. |
| **Spotify Integrado** | Toca faixas/playlists, ajusta volume (0–100%), consulta o que está tocando, adiciona à fila e curte músicas em segundo plano sem roubar foco. |
| **Visão de Tela & Jogos** | Analisa a tela sob demanda (*"olha minha tela"*) ou ativa o **Modo Observador** para comentar seu jogo em tempo real. |
| **Busca Web & Memória** | Pesquisa informações ao vivo na internet e mantém banco SQLite local com lembretes e contexto dos últimos **20 dias**. |
| **Controle do Windows** | Abre/fecha apps, controla mídia e gerencia energia (**desligar**, **reiniciar**, **suspender**, **bloquear** e **cancelar**). |
| **Agente Autônomo (*Reigns*)** | Módulo experimental que lê a tela e joga *Reigns* sozinho (segure `ESC` para parar). |

---

## Instalação Rápida (Windows)

### Opção 1: Executável (Recomendada — sem instalar Python)
1. Baixe **`Capricorn-v0.4.0-Windows.zip`** na aba [**Releases**](../../releases) e extraia (ex.: `C:\Capri\`).
2. Execute **`Capri.exe`**, clique em **CONFIG** (engrenagem) e insira suas chaves.
3. *(Opcional)* Em **CONFIG → SISTEMA**, marque **"Iniciar com o Windows"** para arranque silencioso direto na bandeja (`--startup`, sem terminal nem fala no boot).

### Opção 2: Pelo Código-Fonte (Python 3.11+)
```powershell
git clone https://github.com/SEU_USUARIO/SEU_REPOSITORIO.git
cd Capricorn
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install google-genai pygame pystray pillow vosk SpeechRecognition sounddevice edge-tts requests mss pyautogui pytweening spotipy pyinstaller

# Executar normalmente (com HUD)
python src/main.py

# Ou silenciosamente em segundo plano (sem terminal)
Start-Process .\.venv\Scripts\pythonw.exe -ArgumentList 'src/main.py', '--startup'
```

---

## Como conseguir e configurar as API Keys

Todas as chaves são inseridas diretamente no botão **CONFIG** do HUD e salvas apenas localmente na pasta `data/`. **Apenas uma IA é necessária** (Gemini é a recomendada por liberar ferramentas, visão e busca web); todas as demais são opcionais.

### 1. Google Gemini *(Principal / Recomendada)*
1. Acesse [aistudio.google.com](https://aistudio.google.com/) com sua conta Google.
2. Clique em **Get API key** → **Create API key** e copie a chave gerada.
3. Cole no campo **Gemini API Key** em **CONFIG**.

### 2. Claude *(Opcional — IA alternativa)*
1. Acesse [console.anthropic.com](https://console.anthropic.com/), vá em **API Keys** → **Create Key**.
2. Cole em **Claude API Key** no painel **CONFIG** e troque o provedor para **Claude** quando quiser usar.

### 3. DeepSeek *(Opcional — IA alternativa)*
1. Acesse [platform.deepseek.com](https://platform.deepseek.com/), vá em **API keys** → **Create new API key**.
2. Cole em **DeepSeek API Key** no painel **CONFIG** e selecione o provedor **DeepSeek**.

### 4. Fish Audio *(Opcional — Voz Neural Customizada)*
> *Sem esta chave, a Capri usa automaticamente a voz gratuita do **Edge TTS**.*
1. Crie uma conta em [fish.audio](https://fish.audio/), abra a área **API** e gere sua chave.
2. Escolha uma voz na biblioteca e copie o **Reference ID** (ID do modelo de voz).
3. Cole a chave e o ID em **CONFIG**.

### 5. Spotify Client ID *(Opcional — Controle em Segundo Plano)*
> *Sem esta chave (ou sem Spotify Premium), a Capri usa automaticamente atalhos locais no Spotify Desktop.*
1. Acesse [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) e clique em **Create app**.
2. Preencha nome/descrição, marque **Web API** e adicione **exatamente** esta URL em **Redirect URIs**:
   ```text
   http://127.0.0.1:8888/callback
   ```
   *(Use `http://`, sem `/` no final e nunca use `localhost`.)*
3. Clique em **Add** e depois em **Save** no final da página.
4. Em **Settings**, copie apenas o **Client ID** *(não precisa do Client Secret — a Capri usa OAuth PKCE)* e cole em **CONFIG**.
5. Peça uma música à Capri; o navegador abrirá uma única vez para você clicar em **Concordar**.

---

## Atalhos e Comandos Rápidos

| Ação | Atalho ou Exemplo de Comando |
| :--- | :--- |
| **Push-to-Talk (falar direto)** | `Alt + Espaço` |
| **Trazer HUD e focar chat** | `Alt + C` |
| **Chamar por voz** | *"Capri, ..."* / *"Cap, ..."* / *"Capricórnio, ..."* |
| **Spotify completo** | *"Toca [música]"*, *"Coloca [música] na fila"*, *"Que música tá tocando?"*, *"Curte essa música"* |
| **Personalidade** | *"Como você tá comigo?"*, *"Resetar personalidade"* |
| **Modo Livre** | *"Sair da caixa"* / *"Voltar pra caixa"* *(botão direito nela abre teleporte e ações)* |
| **Visão & Web** | *"Olha minha tela"*, *"Ativar modo observador"*, *"Pesquisa na internet..."* |
| **Energia & Apps** | *"Desligar o PC em 10 minutos"*, *"Cancelar desligamento"*, *"Bloquear tela"*, *"Abre o Discord"* |
| **Encerrar assistente** | *"Encerrar Capri"* |

---

## Estrutura Resumida

```text
Capricorn/
├── src/
│   ├── main.py              # Entrada principal (flag --startup)
│   ├── core/                # config.py, engine.py (threads + monitor Spotify + vida própria), logger.py
│   ├── ai/                  # cerebro.py, ferramentas.py, memoria.py, visao.py, personalidade.py
│   ├── audio/               # comandos.py, voz.py (Vosk + Fish Audio + Edge TTS)
│   ├── system/              # apps.py, atalhos.py, spotify.py (PKCE + busca ranqueada + curtir/fila)
│   ├── ui/                  # hud.py (HUD + animação musical) e modo_livre.py (voo 360° + teleporte glitch)
│   └── agents/              # reigns.py
├── assets/                  # Sprites, ícones e notas musicais
├── bin/                     # Modelo Vosk PT-BR offline
└── data/                    # Chaves, cache Spotify, afinidade, memória SQLite e logs (local / ignorado no Git)
```

---

## Privacidade

Todas as suas API keys, cache OAuth do Spotify, perfil de afinidade, histórico de 20 dias e logs ficam salvos **exclusivamente na pasta local `data/`** da sua máquina (ignorada pelo Git e fora dos pacotes de release).