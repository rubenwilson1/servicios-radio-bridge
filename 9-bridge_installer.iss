[Setup]
AppId=ServiciosRadioBridge
AppName=Servicios Radio Bridge
AppVersion=1.0
DefaultDirName={autopf}\ServiciosRadioBridge
DefaultGroupName=Servicios Radio Bridge
OutputDir=installer-output
OutputBaseFilename=ServiciosRadioBridge-Setup
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"
[Files]
Source: "dist\BridgeService\*"; DestDir: "{app}\service"; Flags: recursesubdirs ignoreversion
Source: "dist\BridgeAdmin\*"; DestDir: "{app}\admin"; Flags: recursesubdirs ignoreversion
Source: "dist\BridgeProvision\*"; DestDir: "{app}\provision"; Flags: recursesubdirs ignoreversion
Source: "dist\lego\*"; DestDir: "{app}\acme"; Flags: recursesubdirs ignoreversion
[Icons]
Name: "{group}\Administrar servidor puente"; Filename: "{app}\admin\BridgeAdmin.exe"
[Run]
Filename: "{app}\admin\BridgeAdmin.exe"; Description: "Abrir administración"; Flags: postinstall skipifsilent nowait
[UninstallRun]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -NonInteractive -Command ""$s = Get-Service ServiciosRadioBridge -ErrorAction SilentlyContinue; if ($s) {{ Stop-Service -Name ServiciosRadioBridge -ErrorAction Stop; $s.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30)) }"""; Flags: runhidden waituntilterminated
Filename: "{sys}\sc.exe"; Parameters: "delete ServiciosRadioBridge"; Flags: runhidden waituntilterminated
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Servicios Radio Bridge"""; Flags: runhidden waituntilterminated
[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\service\BridgeService.exe')) then begin
    if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -NonInteractive -Command "Stop-Service -Name ServiciosRadioBridge -ErrorAction Stop; (Get-Service ServiciosRadioBridge).WaitForStatus(''Stopped'', [TimeSpan]::FromSeconds(30))"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then
      Result := 'No se pudo detener el servicio anterior.';
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then begin
    if not Exec(ExpandConstant('{app}\provision\BridgeProvision.exe'), '"' + ExpandConstant('{app}\service\BridgeService.exe') + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
      RaiseException('No se pudo ejecutar la configuración del servicio puente.');
    if ResultCode <> 0 then
      RaiseException('La configuración del servicio puente falló. Código: ' + IntToStr(ResultCode));
  end;
end;
