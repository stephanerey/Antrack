#ifndef PayloadDir
  #error "Set PayloadDir to the complete Antrack onedir distribution."
#endif
#ifndef OutputDirectory
  #error "Set OutputDirectory for the generated installer."
#endif
#ifndef AppVersion
  #error "Set AppVersion to the version in pyproject.toml."
#endif
#define AppExe "Antrack.exe"
#ifdef Validation
  #define AppName "Antrack Installer Validation"
  #define AppIdentifier "{{C8A808DD-381B-4E10-AA47-71FC9C22255F}"
  #define AppDirectory "{localappdata}\Temp\Antrack Installer Validation"
  #define StartupValue "Antrack.SetupValidation"
  #define SetupFilename "Setup-validation"
  #define DesktopFolder "{app}\Desktop"
#else
  #define AppName "Antrack"
  #define AppIdentifier "{{EDE9ACE0-7E86-4C0B-A233-CF5D6045DB2B}"
  #define AppDirectory "{localappdata}\Programs\Antrack"
  #define StartupValue "Antrack.TimeSync"
  #define SetupFilename "Setup"
  #define DesktopFolder "{userdesktop}"
#endif
#define AntrackIcon PayloadDir + "\_internal\antrack\assets\antrack.ico"

[Setup]
AppId={#AppIdentifier}
AppName={#AppName}
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
DefaultDirName={#AppDirectory}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
UsePreviousTasks=no
OutputDir={#OutputDirectory}
OutputBaseFilename={#SetupFilename}
Compression=lzma2
SolidCompression=yes
TimeStampsInUTC=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
UninstallDisplayIcon={app}\{#AppExe}
#if FileExists(AntrackIcon)
SetupIconFile={#AntrackIcon}
#endif
CloseApplicationsFilter=Antrack.exe,*.dll,*.pyd
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

; Only the prepared application payload is managed by Setup and Uninstall.
[Files]
Source: "{#PayloadDir}\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion notimestamp
Source: "{#PayloadDir}\_internal\*"; DestDir: "{app}\_internal"; Excludes: "\antrack_resources\data\*"; Flags: ignoreversion recursesubdirs createallsubdirs sortfilesbyname notimestamp
; Catalog freshness relies on the original timestamp.
Source: "{#PayloadDir}\_internal\antrack_resources\data\*"; DestDir: "{app}\_internal\antrack_resources\data"; Flags: ignoreversion recursesubdirs createallsubdirs sortfilesbyname skipifsourcedoesntexist

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"

[Icons]
Name: "{#DesktopFolder}\Antrack"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"; Tasks: desktopicon; AppUserModelID: "Antrack.Antrack"
#ifndef Validation
Name: "{group}\Antrack"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExe}"; AppUserModelID: "Antrack.Antrack"

[Run]
Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Description: "Launch Antrack"; Flags: postinstall unchecked nowait skipifsilent
#endif

[Code]
const
#ifdef Validation
  StartupKey = 'Software\Antrack Installer Validation';
#else
  StartupKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
#endif

function CanonicalDirectory(const DirectoryName: String): String;
begin
  Result := Lowercase(AddBackslash(ExpandFileName(DirectoryName)));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  InstallDir, DataDir: String;
#ifdef Validation
  ValidationRoot: String;
#endif
begin
  Result := '';
  InstallDir := CanonicalDirectory(WizardDirValue);
  DataDir := GetEnv('ANTRACK_USER_DATA_DIR');
  if DataDir = '' then
    DataDir := ExpandConstant('{localappdata}\Antrack');
  DataDir := CanonicalDirectory(DataDir);
  if (Pos(DataDir, InstallDir) = 1) or (Pos(InstallDir, DataDir) = 1) then
  begin
    Result := 'Choose an application folder separate from the Antrack data folder.';
    Exit;
  end;
#ifdef Validation
  ValidationRoot := GetEnv('ANTRACK_SETUP_VALIDATION_ROOT');
  if ValidationRoot <> '' then
    ValidationRoot := CanonicalDirectory(ValidationRoot);
  if (ValidationRoot = '') or (InstallDir = ValidationRoot) or (Pos(ValidationRoot, InstallDir) <> 1) then
    Result := 'Choose a folder inside ANTRACK_SETUP_VALIDATION_ROOT for the installer test.';
#endif
end;

function UsesThisExecutable(const Command, ExePath: String): Boolean;
var
  Text, Exe, QuotedExe: String;
begin
  Text := Lowercase(Trim(Command));
  Exe := Lowercase(ExePath);
  QuotedExe := '"' + Exe + '"';
  Result := (Text = Exe) or (Text = QuotedExe) or
    (Pos(Exe + ' ', Text) = 1) or (Pos(Exe + #9, Text) = 1) or
    (Pos(QuotedExe + ' ', Text) = 1) or (Pos(QuotedExe + #9, Text) = 1);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command: String;
begin
  if CurUninstallStep = usUninstall then
    if RegQueryStringValue(HKCU, StartupKey, '{#StartupValue}', Command) then
      if UsesThisExecutable(Command, ExpandConstant('{app}\{#AppExe}')) then
        if not RegDeleteValue(HKCU, StartupKey, '{#StartupValue}') then
          Log('Could not remove the Windows sign-in entry for this Antrack installation.');
end;
