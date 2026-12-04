#ifndef AppVersion
#define AppVersion "1.0.0"
#endif
#ifndef SetupName
#define SetupName "ServiciosRadioBroadcaster_Setup"
#endif
[Setup]
AppId=ServiciosRadioBroadcaster
AppName=Servicios Radio Broadcaster
AppVersion={#AppVersion}
VersionInfoProductTextVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\ServiciosRadioBroadcaster
DefaultGroupName=Servicios Radio Broadcaster
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=installer-output
OutputBaseFilename={#SetupName}
Compression=lzma2
SolidCompression=yes
CloseApplications=force
RestartApplications=no
UninstallDisplayIcon={app}\ServiciosRadioBroadcaster.exe
[Languages]
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"
[Tasks]
Name: "desktopicon"; Description: "Crear acceso directo en el escritorio"
[Files]
Source: "dist\ServiciosRadioBroadcaster\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
[Icons]
Name: "{group}\Servicios Radio Broadcaster"; Filename: "{app}\ServiciosRadioBroadcaster.exe"
Name: "{userdesktop}\Servicios Radio Broadcaster"; Filename: "{app}\ServiciosRadioBroadcaster.exe"; Tasks: desktopicon
[Run]
Filename: "{app}\ServiciosRadioBroadcaster.exe"; Description: "Iniciar Servicios Radio Broadcaster"; Flags: nowait postinstall skipifsilent
