; Setup program for Vinex Stock on Windows (Inno Setup 6), built by .github/workflows/windows-exe.yml:
;   iscc /DAppVersion=1.2.3 installer\VinexStock.iss      ->  dist\VinexStock-Setup.exe
; Installs dist\VinexStock.exe for the current user (no administrator rights needed) or, when run as
; administrator and chosen, for everyone. Data (stock.db, backups) goes to %LOCALAPPDATA%\VinexStock and is
; never removed by the uninstaller.

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6F1C5A2E-3D7B-4B8E-9C41-2A7E5D0B9F13}
AppName=Vinex Stock
AppVersion={#AppVersion}
AppVerName=Vinex Stock {#AppVersion}
AppPublisher=Vinex Fasteners
DefaultDirName={autopf}\Vinex Stock
DefaultGroupName=Vinex Stock
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=VinexStock-Setup
SetupIconFile=vinex.ico
UninstallDisplayIcon={app}\VinexStock.exe
UninstallDisplayName=Vinex Stock
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "sq"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
sq.TaskDesktop=Ikonë në tryezë (desktop)
sq.TaskAutostart=Nise Vinex Stock kur hapet Windows (telefonat punojnë pa e hapur dikush)
sq.TaskLan=Telefonat dhe kompjuterët e tjerë në rrjetin e fabrikës mund ta hapin
sq.Group=Opsione:
sq.Launch=Hap Vinex Stock tani

[Tasks]
Name: "desktopicon"; Description: "{cm:TaskDesktop}"; GroupDescription: "{cm:Group}"
Name: "autostart"; Description: "{cm:TaskAutostart}"; GroupDescription: "{cm:Group}"; Flags: unchecked
Name: "lan"; Description: "{cm:TaskLan}"; GroupDescription: "{cm:Group}"; Flags: unchecked

[Files]
Source: "..\dist\VinexStock.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Vinex Stock"; Filename: "{app}\VinexStock.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\Vinex Stock"; Filename: "{app}\VinexStock.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
; per user, also for an all-users install: the Run key of the user who installs
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "VinexStock"; \
  ValueData: """{app}\VinexStock.exe"" --no-browser"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
; firewall rule for phones, only possible when installed as administrator (otherwise Windows asks on first use)
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Vinex Stock"" dir=in action=allow program=""{app}\VinexStock.exe"" profile=private,domain enable=yes"; \
  Flags: runhidden; Tasks: lan; Check: IsAdminInstallMode
Filename: "{app}\VinexStock.exe"; Description: "{cm:Launch}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM VinexStock.exe /F"; Flags: runhidden; RunOnceId: "StopApp"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Vinex Stock"""; Flags: runhidden; RunOnceId: "Firewall"; Check: IsAdminInstallMode

[UninstallDelete]
; the window's Edge profile and the launcher's own files; stock.db and backups stay
Type: filesandordirs; Name: "{localappdata}\VinexStock\window"

[Code]
const DataDir = '{localappdata}\VinexStock';

procedure CurStepChanged(CurStep: TSetupStep);
var
  Dir, Cfg: String;
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('lan') then
  begin
    Dir := ExpandConstant(DataDir);
    ForceDirectories(Dir);
    Cfg := Dir + '\desktop.json';
    if not FileExists(Cfg) then
      SaveStringToFile(Cfg, '{"lan": true}', False);
  end;
end;

function InitializeSetup(): Boolean;
var
  Code: Integer;
begin
  { an older copy running from the tray holds the .exe: stop it so it can be replaced }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM VinexStock.exe /F', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { "Start with Windows" may also have been turned on from the tray menu }
  if CurUninstallStep = usPostUninstall then
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'VinexStock');
end;
