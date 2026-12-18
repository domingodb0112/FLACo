# descargar.ps1 - Enciende slskd, descarga las listas en FLAC y apaga slskd al terminar.
#
# Uso (PowerShell, en esta carpeta):
#   .\descargar.ps1 ejemplo.txt
#   .\descargar.ps1 lista1.txt lista2.txt
#   .\descargar.ps1 lista1.txt --limit 20        # solo las siguientes 20 pendientes
#   .\descargar.ps1 lista1.txt --retry-missing   # reintentar las que no se encontraron
#   .\descargar.ps1 lista1.txt --solo-flac       # NO guardar MP3 ni FLAC inflados si no hay FLAC real
#   .\descargar.ps1 lista1.txt --paralelo 5      # 5 descargas a la vez (por defecto 3)
#
# Por defecto, si no hay FLAC real se guarda un FLAC inflado ("[inflado]" en el nombre) o el MP3
# de mayor bitrate; quedan listados en state\calidad_baja.txt y se mejoran con --retry-missing.
#
# Ctrl+C detiene de forma segura: el avance queda guardado y la siguiente vez continua.

param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
$py = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

if (-not $Rest) {
    Write-Host 'Uso: .\descargar.ps1 lista.txt [otra_lista.txt] [--limit N] [--retry-missing] [--solo-flac]'
    exit 2
}

if (Get-Process | Where-Object { $_.ProcessName -match 'soulseek|nicotine' }) {
    Write-Host 'Tu cliente Soulseek esta abierto. Cierralo primero: Soulseek solo permite una sesion por cuenta.' -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path '.\slskd\data\slskd.yml')) {
    & $py 'tools\make_slskd_config.py'
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$key = (Select-String -Path '.env' -Pattern '^SLSKD_API_KEY=(.*)$').Matches[0].Groups[1].Value
$headers = @{ 'X-API-Key' = $key }

$started = $false
if (-not (Get-Process slskd -ErrorAction SilentlyContinue)) {
    Write-Host 'Encendiendo slskd...'
    Start-Process -FilePath '.\slskd\slskd.exe' -ArgumentList '--app-dir', '.\slskd\data' -WindowStyle Hidden `
        -RedirectStandardOutput '.\slskd\data\stdout.log' -RedirectStandardError '.\slskd\data\stderr.log' | Out-Null
    $started = $true
}

$code = 0
try {
    $loggedIn = $false
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Seconds 2
        try {
            $app = Invoke-RestMethod -Uri 'http://127.0.0.1:5030/api/v0/application' -Headers $headers
            if ($app.server.isLoggedIn) { $loggedIn = $true; break }
        } catch { }
    }
    if (-not $loggedIn) {
        Write-Host 'slskd no pudo iniciar sesion en Soulseek. Revisa slskd\data\stdout.log' -ForegroundColor Red
        $code = 3
    } else {
        Write-Host 'slskd conectado. Empezando...' -ForegroundColor Green
        & $py -m src.main @Rest
        $code = $LASTEXITCODE
    }
} finally {
    if ($started) {
        Stop-Process -Name slskd -Force -ErrorAction SilentlyContinue
        Write-Host 'slskd apagado.'
    }
}
exit $code
