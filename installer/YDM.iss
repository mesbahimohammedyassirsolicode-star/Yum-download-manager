; YDM installer (Inno Setup 6) — built by GitHub Actions on Windows.
#define MyAppName "YDM"
#ifndef MyAppVersion
  #define MyAppVersion "0.9"
#endif
#define MyAppPublisher "Mohammed Yassir Mesbahi"

[Setup]
AppId={{8F3B2C4A-5D6E-4A7B-9C1D-YDM000000001}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\YDM
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputBaseFilename=YDM-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\icon.ico
UninstallDisplayIcon={app}\YDM.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Files]
Source: "..\dist\YDM.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\extension\*"; DestDir: "{app}\extension"; Flags: ignoreversion recursesubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\YDM"; Filename: "{app}\YDM.exe"
Name: "{autodesktop}\YDM"; Filename: "{app}\YDM.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\YDM.exe"; Description: "Launch YDM"; Flags: nowait postinstall skipifsilent
