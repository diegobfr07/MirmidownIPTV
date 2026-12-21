[CmdletBinding()]
param(
    [switch]$SignLocalTest
)

# Gera MirmidownIPTV_2.0.0.0_x64.msix (SEM assinatura) para envio ao Partner Center.
# Com -SignLocalTest, cria tambem uma copia *_localtest.msix assinada com certificado autoassinado temporario.
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$PublisherSubject = "CN=DC67F7B2-0849-4A35-9F1D-62BF6B96F7F0"
$MsixName = "MirmidownIPTV_2.0.0.0_x64.msix"

Write-Host "=== Empacotamento MSIX - Mirmidown IPTV ===" -ForegroundColor Magenta

function Find-SdkTool([string]$ToolName) {
    $kitsBin = "C:\Program Files (x86)\Windows Kits\10\bin"
    if (-not (Test-Path $kitsBin)) { return $null }
    $found = Get-ChildItem -Path $kitsBin -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' } |
        Sort-Object { [version]$_.Name } -Descending |
        ForEach-Object { Join-Path $_.FullName "x64\$ToolName" } |
        Where-Object { Test-Path $_ } |
        Select-Object -First 1
    return $found
}

$MakeAppx = Find-SdkTool "makeappx.exe"
if (-not $MakeAppx) {
    throw ("MakeAppx.exe nao encontrado em 'C:\Program Files (x86)\Windows Kits\10\bin\*\x64\'. " +
        "Instale o Windows SDK oficial da Microsoft (componente 'Windows SDK Signing Tools for Desktop Apps' / 'MSIX Packaging Tools'): " +
        "https://developer.microsoft.com/windows/downloads/windows-sdk/ ou verifique com: winget search ""Windows SDK"" " +
        "(ex.: winget install --id Microsoft.WindowsSDK.10.0.26100). Nenhuma ferramenta de terceiros e baixada por este script.")
}
Write-Host "MakeAppx: $MakeAppx" -ForegroundColor DarkGray

# Executavel onefile gerado por scripts\build_windows.ps1 (mesmo binario do GitHub Releases)
$Exe = Join-Path $ProjectRoot "dist\MirmidownIPTV.exe"
if (-not (Test-Path $Exe)) {
    throw "dist\MirmidownIPTV.exe nao encontrado. Execute antes: powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1"
}

$MsixSrc = Join-Path $ProjectRoot "msix"
foreach ($asset in "StoreLogo.png", "Square44x44Logo.png", "Square150x150Logo.png", "Wide310x150Logo.png") {
    if (-not (Test-Path (Join-Path $MsixSrc "Assets\$asset"))) { throw "Asset ausente: msix\Assets\$asset" }
}

# Staging limpo (somente executavel, manifesto e icones; sem Dados/, logs, cache ou arquivos de dev)
$Staging = Join-Path $ProjectRoot "build\msix_staging"
if (Test-Path $Staging) { Remove-Item -Recurse -Force $Staging }
New-Item -ItemType Directory -Path (Join-Path $Staging "Assets") -Force | Out-Null
Copy-Item $Exe (Join-Path $Staging "MirmidownIPTV.exe") -Force
Copy-Item (Join-Path $MsixSrc "AppxManifest.xml") (Join-Path $Staging "AppxManifest.xml") -Force
Copy-Item (Join-Path $MsixSrc "Assets\*.png") (Join-Path $Staging "Assets") -Force

$Unexpected = Get-ChildItem -Path $Staging -Recurse -Force |
    Where-Object { $_.Name -match '^(Dados|MirmidownData)$|\.(db|sqlite\w*|log|m3u8?)$' }
if ($Unexpected) { throw "Staging contem arquivos de dados/dev inesperados: $($Unexpected.FullName -join ', ')" }

$OutDir = Join-Path $ProjectRoot "dist"
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
$MsixPath = Join-Path $OutDir $MsixName
if (Test-Path $MsixPath) { Remove-Item -Force $MsixPath }

& $MakeAppx pack /d $Staging /p $MsixPath /o
if ($LASTEXITCODE -ne 0) { throw "MakeAppx falhou (exit code $LASTEXITCODE)" }

$SizeMB = [Math]::Round((Get-Item $MsixPath).Length / 1MB, 2)
Write-Host "MSIX SEM ASSINATURA (envie ao Partner Center): $MsixPath ($SizeMB MB)" -ForegroundColor Green

if ($SignLocalTest) {
    $SignTool = Find-SdkTool "signtool.exe"
    if (-not $SignTool) {
        throw "signtool.exe nao encontrado no Windows SDK. Instale o componente 'Windows SDK Signing Tools for Desktop Apps'."
    }
    $TestMsix = Join-Path $OutDir "MirmidownIPTV_2.0.0.0_x64_localtest.msix"
    Copy-Item $MsixPath $TestMsix -Force

    $Cert = New-SelfSignedCertificate -Type Custom -Subject $PublisherSubject `
        -KeyUsage DigitalSignature -FriendlyName "Mirmidown IPTV (teste local MSIX)" `
        -CertStoreLocation "Cert:\CurrentUser\My" `
        -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3", "2.5.29.19={text}")

    $PfxPassword = ConvertTo-SecureString -String ([guid]::NewGuid().ToString("N")) -AsPlainText -Force
    $PfxPath = Join-Path $env:TEMP "mirmidown_msix_localtest.pfx"
    $CerPath = Join-Path $OutDir "MirmidownIPTV_localtest.cer"
    try {
        Export-PfxCertificate -Cert $Cert -FilePath $PfxPath -Password $PfxPassword | Out-Null
        Export-Certificate -Cert $Cert -FilePath $CerPath | Out-Null
        $PlainPwd = [System.Net.NetworkCredential]::new("", $PfxPassword).Password
        & $SignTool sign /fd SHA256 /f $PfxPath /p $PlainPwd $TestMsix
        if ($LASTEXITCODE -ne 0) { throw "signtool falhou (exit code $LASTEXITCODE)" }
    }
    finally {
        if (Test-Path $PfxPath) { Remove-Item -Force $PfxPath }
    }
    Write-Host "MSIX de TESTE LOCAL assinado: $TestMsix" -ForegroundColor Yellow
    Write-Host "Para testar: importe $CerPath em 'Cert:\LocalMachine\TrustedPeople' (PowerShell como administrador) e rode Add-AppxPackage '$TestMsix'." -ForegroundColor Yellow
    Write-Host "Remova o certificado de teste depois: Get-ChildItem Cert:\CurrentUser\My | Where-Object Thumbprint -eq '$($Cert.Thumbprint)' | Remove-Item" -ForegroundColor DarkGray
}
