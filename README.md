<p align="center">
  <img src="assets/logo_mirmidown.png" alt="Mirmidown IPTV" width="220" />
</p>

<h1 align="center">Mirmidown IPTV</h1>

<p align="center">
  Player IPTV desktop moderno para Windows, combinando renderização nativa <strong>libmpv</strong> com aceleração GPU e interface híbrida transparente em <strong>WebView2</strong>.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011%20(x64)-0078D6?style=for-the-badge&logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/Engine-libmpv-6D28D9?style=for-the-badge" alt="libmpv" />
  <a href="https://github.com/diegobfr07/MirmidownIPTV/releases/latest">
    <img src="https://img.shields.io/badge/Release-v2.0.0-7C3AED?style=for-the-badge" alt="Release v2.0.0" />
  </a>
  <img src="https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge" alt="MIT License" />
</p>

---

## Principais Recursos

- **Reprodução nativa com `libmpv` + aceleração GPU (`auto-safe`):** decodificação fluida para canais ao vivo (HLS/MPEG-TS), filmes e séries em alta resolução, com configuração isolada (`config=False`) para não sofrer interferência de `mpv.conf` externo.
- **Interface híbrida transparente (WebView2):** HUD moderno sobre o vídeo nativo, menus de áudio/legenda/proporção, spinner discreto de buffer com debounce de 1s e suporte completo a atalhos de teclado (`W/S`/setas para volume, `A/D`/setas para avançar/retroceder, `Espaço` para Play/Pause, `M` para mudo).
- **Suporte a M3U / M3U8 e Xtream Codes:** importação por URL, arquivo local ou colagem em lote com triagem automática, validação de disponibilidade, detecção de formato/país e priorização de listas.
- **Timeshift, PiP e Mini Player:** pausa e retorno em transmissões ao vivo com cache em disco configurável, janela flutuante PiP (com botão `—` para ocultar em segundo plano mantendo o áudio e botão `X` para parar) e modo Mini Player.
- **Busca instantânea em catálogos grandes:** coluna pré-normalizada (`search_norm`) com índice SQLite composto e `instr()`, garantindo busca sem acentos, por substring e agrupamento completo de séries em poucos milissegundos mesmo em catálogos com 150.000+ itens.
- **Cache progressivo de capas e sinopses:** miniaturas comprimidas em SSD (WebP até 320px com hash SHA-256) e sinopses automáticas via Xtream API e Wikipedia PT-BR salvas em cache local permanente.
- **Gerenciador de downloads, Booster e Telemetria:** controle de downloads simultâneos e limite de velocidade, otimização leve de processos/DNS e monitoramento de ping, jitter e perda de pacotes.
- **Segurança e privacidade auditadas:**
  - Senhas protegidas no **Windows Credential Manager** (`keyring`) e mascaradas no SQLite (`media_items` e `playback_history`), inclusive em userinfo (`user:pass@host`).
  - Sanitização automática de credenciais em logs (incluindo mensagens interpoladas e tracebacks) e limpeza segura de logs no `factory_reset()`.
  - Servidor local `127.0.0.1` com validação estrita do header `Host` (anti-DNS rebinding), bloqueio de SVG remoto em `/thumb` (com headers `X-Content-Type-Options: nosniff` e `Content-Security-Policy: sandbox`), limite de 25 MP no Pillow e proteção SSRF/redirects para loopback e link-local (preservando proxies LAN).
  - **Política TLS/SSL configurável por fonte** (*"Permitir SSL autoassinado/expirado"*) para compatibilidade total com painéis IPTV reais.

---

## Download e Instalação

Baixe a versão mais recente diretamente na aba **[Releases](https://github.com/diegobfr07/MirmidownIPTV/releases/latest)**:

| Opção | Arquivo | Descrição |
|---|---|---|
| **Instalador Windows** | `MirmidownIPTV_Setup_v2.0.0.exe` | Instala por usuário (sem exigir administrador), cria atalho no Menu Iniciar (opcional na Área de Trabalho) e adiciona desinstalador limpo no Painel de Controle. |
| **Versão Portátil** | `MirmidownIPTV_Portatil_v2.0.0.zip` | Basta extrair em qualquer pasta e abrir `MirmidownIPTV.exe`. Todos os dados ficam isolados na subpasta `Dados\` (enviada 100% vazia). |
| **Checksums** | `SHA256SUMS.txt` | Hashes SHA-256 oficiais para validar a integridade dos binários baixados. |

### Como conferir a integridade (`SHA256SUMS.txt`)

No **PowerShell**, na mesma pasta onde baixou os arquivos:

```powershell
Get-Content .\SHA256SUMS.txt
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Setup_v2.0.0.exe
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Portatil_v2.0.0.zip
```

Compare o hash exibido (sem diferenciar maiúsculas/minúsculas) com o valor correspondente em `SHA256SUMS.txt`.

> **Aviso de uso:** o Mirmidown IPTV é apenas um reprodutor de mídia e **não fornece, hospeda nem comercializa** nenhum canal, filme, série ou lista IPTV. Utilize apenas fontes próprias ou legalmente autorizadas.

---

## Como rodar em desenvolvimento

### Pré-requisitos
- Windows 10 ou 11 (x64)
- Python 3.12+
- Microsoft Edge WebView2 Runtime (nativo no Windows 11 e atualizado no Windows 10)
- `libmpv-2.dll` (x64) em `libs\mpv\libmpv-2.dll`

### Passo a passo

```powershell
# 1. Clone o repositório
git clone https://github.com/diegobfr07/MirmidownIPTV.git
cd MirmidownIPTV

# 2. Crie e ative o ambiente virtual
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. Instale as dependências (com versões fixadas)
python -m pip install --upgrade pip
pip install -r requirements-dev.txt

# 4. Execute o aplicativo
python -m app.main

# 5. Rode a suíte completa de testes
pytest -p no:faulthandler -q --tb=short
```

### Gerar build Windows e instalador

```powershell
# Gera dist\MirmidownIPTV.exe e dist\MirmidownIPTV_Portatil\ (verifica SHA-256 da libmpv-2.dll)
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1

# Compila o instalador (requer Inno Setup 6)
"C:\Program Files (x86)\Inno Setup 6\ISCC.exe" .\scripts\installer.iss
```

---

## Licença

Distribuído sob a licença **[MIT](LICENSE)**.
