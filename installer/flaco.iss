; Instalador de FLACo. Se compila con installer\build.ps1
#define AppVer "0.3.0"

[Setup]
AppId={{7D0F5C1E-3B52-4C7A-9E64-5A1C0B7F2D11}
AppName=FLACo
AppVersion={#AppVer}
AppPublisher=domingodb0112
AppPublisherURL=https://github.com/domingodb0112/FLACo
DefaultDirName={localappdata}\Programs\FLACo
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#OutDir}
OutputBaseFilename=FLACo-Setup
SetupIconFile=..\app\flaco.ico
UninstallDisplayIcon={app}\FLACo.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "es"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#Stage}\FLACo\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Stage}\slskd\*"; DestDir: "{app}\slskd"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#WebView2}"; DestDir: "{tmp}"; DestName: "WebView2Setup.exe"; Flags: deleteafterinstall; Check: NeedsWebView2

[Icons]
Name: "{autoprograms}\FLACo"; Filename: "{app}\FLACo.exe"
Name: "{autodesktop}\FLACo"; Filename: "{app}\FLACo.exe"; Tasks: desktopicon

[Run]
Filename: "{tmp}\WebView2Setup.exe"; Parameters: "/silent /install"; StatusMsg: "Instalando Microsoft WebView2..."; Check: NeedsWebView2; AfterInstall: WarnIfNoWebView2
Filename: "{app}\FLACo.exe"; Description: "{cm:LaunchProgram,FLACo}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WV2 = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasVersion(Root: Integer; Key: String): Boolean;
var V: String;
begin
  Result := RegQueryStringValue(Root, Key, 'pv', V) and (V <> '') and (V <> '0.0.0.0');
end;

function NeedsWebView2: Boolean;
begin
  Result := not (HasVersion(HKLM, 'SOFTWARE\WOW6432Node\' + WV2) or HasVersion(HKCU, 'Software\' + WV2));
end;

procedure WarnIfNoWebView2;
begin
  if NeedsWebView2 then
    SuppressibleMsgBox('No se pudo instalar Microsoft WebView2, y FLACo lo necesita para abrir.' + #13#10 +
      'Revisa tu internet y vuelve a ejecutar este instalador.', mbError, MB_OK, IDOK);
end;
