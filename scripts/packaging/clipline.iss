; Clipline one-click installer. Compiled by scripts/packaging/build_package.py:
;   ISCC /DAppVersion=... /DAppNumericVersion=... /DSourceDir=<out>\Clipline /DOutputDir=<out>
;        /DOutputName=... /DRepoRoot=<repo> clipline.iss
; Per-user install: no administrator prompt, nothing written outside the user's profile.

[Setup]
AppId={{6F2B6C0B-6A7B-4C1E-9E55-2F2A2B7C1D10}
AppName=Clipline
AppVersion={#AppVersion}
AppVerName=Clipline {#AppVersion}
AppPublisher=deutschmark
VersionInfoVersion={#AppNumericVersion}
DefaultDirName={localappdata}\Programs\Clipline
DefaultGroupName=Clipline
DisableProgramGroupPage=yes
DisableDirPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
SetupIconFile={#RepoRoot}\static\favicon.ico
UninstallDisplayIcon={app}\Clipline.exe
LicenseFile={#SourceDir}\LICENSE.txt
Compression=lzma2/max
SolidCompression=yes
LZMAUseSeparateProcess=yes
WizardStyle=modern
CloseApplications=yes
; Set by the signing step once a certificate exists (see RELEASE.md):
;   ISCC "/Ssigntool=signtool sign /fd SHA256 /tr <timestamp url> /td SHA256 /a $f" /DSignInstaller ...
#ifdef SignInstaller
SignTool=signtool
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Clipline"; Filename: "{app}\Clipline.exe"
Name: "{autodesktop}\Clipline"; Filename: "{app}\Clipline.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Clipline.exe"; Description: "{cm:LaunchProgram,Clipline}"; Flags: nowait postinstall skipifsilent
