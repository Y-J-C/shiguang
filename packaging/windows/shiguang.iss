; Shiguang (拾光) Windows 64-bit Inno Setup Script
; Compiled via packaging/windows/build-release.ps1

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif
#ifndef Variant
  #define Variant "cpu"
#endif
#ifndef VariantLabel
  #define VariantLabel "通用 CPU 版"
#endif
#ifndef StageDir
  #error "StageDir must be defined via /DStageDir=..."
#endif
#ifndef OutputDir
  #error "OutputDir must be defined via /DOutputDir=..."
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "Shiguang-v" + AppVersion + "-win64-" + Variant + "-Setup"
#endif
#ifndef IconFile
  #define IconFile "..\..\apps\desktop-tauri\icons\icon.ico"
#endif

[Setup]
AppId={{A7D8B62E-84C3-4F2D-9C61-5E2B7A9E41C0}
AppName=拾光 Shiguang
AppVersion={#AppVersion}
AppVerName=拾光 Shiguang v{#AppVersion} ({#VariantLabel})
AppPublisher=拾光 Shiguang
AppPublisherURL=https://github.com/Y-J-C/shiguang
AppSupportURL=https://github.com/Y-J-C/shiguang/issues
DefaultDirName={localappdata}\Programs\Shiguang
DefaultGroupName=拾光 Shiguang
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\shiguang-desktop.exe
UninstallDisplayName=拾光 Shiguang
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=shiguang-desktop.exe,shiguang-mcp-bridge.exe
RestartApplications=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\拾光 Shiguang"; Filename: "{app}\shiguang-desktop.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\拾光 Shiguang"; Filename: "{app}\shiguang-desktop.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\shiguang-desktop.exe"; Description: "立即启动 拾光 Shiguang"; Flags: nowait postinstall skipifsilent
