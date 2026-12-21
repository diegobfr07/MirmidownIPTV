# Política de Segurança

A segurança e a privacidade dos usuários são prioridades no **Mirmidown IPTV**.

## Versões Suportadas

| Versão | Suportada |
|---|---|
| `2.0.x` | Sim |
| `< 2.0` | Não |

Recomendamos sempre utilizar a versão mais recente publicada na aba **[Releases](https://github.com/diegobfr07/MirmidownIPTV/releases/latest)**.

## Como Reportar uma Vulnerabilidade

**Não abra uma Issue pública** para relatar falhas de segurança.

Em vez disso, utilize um dos canais privados abaixo:

1. **GitHub Security Advisories (preferencial):** acesse a aba **Security** -> **Advisories** -> **Report a vulnerability** neste repositório.
2. **E-mail do mantenedor:** `diegobfr92@gmail.com` (assunto: `[SECURITY] Mirmidown IPTV`).

Inclua, sempre que possível:
- Versão do aplicativo (`2.0.0`, portátil ou instalador) e versão do Windows.
- Descrição objetiva do problema e impacto potencial.
- Passos mínimos para reproduzir (remova qualquer credencial real ou URL privada antes de enviar).

Responderemos assim que possível com a confirmação de recebimento e a previsão de correção.

## Verificação de Integridade dos Downloads (`SHA256SUMS.txt`)

Todo release oficial acompanha o arquivo `SHA256SUMS.txt` contendo os hashes SHA-256 do instalador e do pacote portátil. Antes de executar, valide no **PowerShell**:

```powershell
Get-Content .\SHA256SUMS.txt
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Setup_v2.0.0.exe
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Portatil_v2.0.0.zip
```

Os valores calculados (independentemente de maiúsculas/minúsculas) devem coincidir exatamente com os registrados em `SHA256SUMS.txt` e com o digest exibido pelo próprio GitHub na página da Release.

## Proteções Nativas do Aplicativo

- **Zero telemetria externa:** o aplicativo não envia dados de uso, listas, histórico ou estatísticas para servidores do autor ou de terceiros.
- **Proteção de credenciais:** senhas de listas são armazenadas no **Windows Credential Manager** (`keyring`) e mascaradas antes de serem salvas no SQLite (`media_items` e `playback_history`), incluindo URLs no formato `user:pass@host`.
- **Sanitização de logs e reset seguro:** URLs e credenciais são mascaradas automaticamente nos logs (inclusive mensagens interpoladas e tracebacks), e o `factory_reset()` trunca/remove os logs com segurança.
- **Servidor local blindado:** o `LocalAssetServer` escuta apenas em `127.0.0.1` com validação estrita do header `Host` (anti-DNS rebinding), bloqueio de SVG remoto em `/thumb`, headers `X-Content-Type-Options: nosniff` e `Content-Security-Policy: sandbox`, cache negativo anti-loop e limite de `25 MP` no Pillow.
- **Proteção SSRF contextual:** bloqueio de loopback e link-local (incluindo redirects) em `/thumb`, caches de imagem e consultas públicas à Wikipedia (`verify=True`), preservando proxies LAN e streams IPTV legítimos.
- **Política TLS/SSL por fonte:** opção explícita *"Permitir SSL autoassinado/expirado"* por lista (compatibilidade com painéis IPTV reais).
- **Integridade do motor e dependências:** validação automática do SHA-256 de `libs\mpv\libmpv-2.dll` no script de build, `config=False` no `libmpv`, dependências fixadas em `requirements*.txt` e auditoria `pip-audit` sem vulnerabilidades conhecidas.
