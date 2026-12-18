# Construye dist\FLACo-Setup.exe
# Requiere: Python con installer\requirements-build.txt, Inno Setup 6, el zip oficial de slskd
# y el instalador de WebView2 (https://go.microsoft.com/fwlink/p/?LinkId=2124703).
param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$Iscc,
    [Parameter(Mandatory)][string]$SlskdZip,
    [Parameter(Mandatory)][string]$WebView2,
    [Parameter(Mandatory)][string]$Work
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$slskdSha = 'ffe186ecbedce15bf19b6a690c6213c669f34acc793ef53aa92390a5cd9c48f0'  # 0.26.2 win-x64

if ((Get-FileHash $SlskdZip -Algorithm SHA256).Hash -ne $slskdSha) { throw 'El zip de slskd no coincide con el hash esperado' }
$sig = Get-AuthenticodeSignature $WebView2
if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') { throw 'WebView2 sin firma valida de Microsoft' }

$stage = Join-Path $Work 'stage'
if (Test-Path $stage) { throw "Ya existe $stage; usa una carpeta de trabajo nueva" }
New-Item -ItemType Directory $stage | Out-Null

& $Python -m PyInstaller --noconfirm --noupx --log-level WARN --windowed --name FLACo --paths $root `
    --icon "$root\app\flaco.ico" --add-data "$root\app\ui;ui" `
    --distpath $stage --workpath "$Work\pyi" --specpath "$Work\pyi" "$root\app\flaco.py"
if ($LASTEXITCODE) { throw 'Fallo PyInstaller' }

# slskd sale siempre del zip oficial, nunca de la carpeta local slskd\ (ahi hay credenciales).
Expand-Archive $SlskdZip "$stage\slskd"
Set-Content "$stage\slskd\ORIGEN.txt" -Encoding ascii -Value 'slskd 0.26.2, sin modificar. Licencia AGPL-3.0 (ver LICENSE). Codigo fuente: https://github.com/slskd/slskd/tree/0.26.2'

& $Iscc /Qp "/DStage=$stage" "/DWebView2=$WebView2" "/DOutDir=$root\dist" "$PSScriptRoot\flaco.iss"
if ($LASTEXITCODE) { throw 'Fallo Inno Setup' }
Get-Item "$root\dist\FLACo-Setup.exe" | Select-Object FullName, Length
