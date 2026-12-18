# Instala FLACo-Setup.exe en una carpeta temporal, abre la app, comprueba la interfaz y desinstala.
param([Parameter(Mandatory)][string]$Setup, [Parameter(Mandatory)][string]$Work)
$ErrorActionPreference = 'Stop'
$dir = Join-Path $Work 'instalado'
$links = @((Join-Path ([Environment]::GetFolderPath('Desktop')) 'FLACo.lnk'), (Join-Path ([Environment]::GetFolderPath('Programs')) 'FLACo.lnk'))
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{7D0F5C1E-3B52-4C7A-9E64-5A1C0B7F2D11}_is1'
if ((Test-Path $dir) -or (Test-Path $key) -or ($links | Where-Object { Test-Path $_ })) { throw 'FLACo ya esta instalado; no se toca' }
$script:bad = 0
function Assert-That([string]$Name, [bool]$Ok) { if ($Ok) { "OK $Name" } else { "FALLA $Name"; $script:bad++ } }
$p = Start-Process $Setup -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/TASKS=desktopicon', "/DIR=`"$dir`"", "/LOG=`"$Work\install.log`"" -Wait -PassThru
Assert-That "instalacion (codigo $($p.ExitCode))" ($p.ExitCode -eq 0)
$exe = Join-Path $dir 'FLACo.exe'
$shell = New-Object -ComObject WScript.Shell
foreach ($l in $links) { Assert-That "acceso directo $l" ((Test-Path $l) -and ($shell.CreateShortcut($l).TargetPath -eq $exe)) }
Assert-That 'slskd y licencia incluidos' ((Test-Path "$dir\slskd\slskd.exe") -and (Test-Path "$dir\slskd\LICENSE"))
$out = Join-Path $Work 'autoprueba.txt'
$a = Start-Process $exe -ArgumentList '--autoprueba', "`"$out`"" -PassThru
$null = $a.Handle
if (-not $a.WaitForExit(60000)) { $a.Kill(); Assert-That 'la app termina' $false }
else { Assert-That "app instalada: $(if (Test-Path $out) { Get-Content $out })" ($a.ExitCode -eq 0) }
$u = Start-Process "$dir\unins000.exe" -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', "/LOG=`"$Work\uninstall.log`"" -Wait -PassThru
Assert-That 'desinstalacion limpia' (($u.ExitCode -eq 0) -and -not (Test-Path $exe) -and -not (Test-Path $key) -and -not ($links | Where-Object { Test-Path $_ }))
exit $script:bad
