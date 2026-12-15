; Connor-Setup-<version>.exe. Built by scripts\dev\release.py, which stages the files and calls ISCC:
;   ISCC /DAppVer=0.9.5 /DStageDir=<staged Connor folder> /DOutDir=<folder for the .exe> [/DTestBuild] [/DExtraDiskMB=0] connor.iss
; The staged folder is the release zip's file set plus the Electron runtime (app\node_modules\electron), runtime\uv.exe,
; runtime\install-core.cmd and runtime\connor.ico. No Python packages are inside: Setup downloads them with uv.
; TestBuild is for the installer's own check: another AppId, name, folder and shortcut, so it never touches a real install.

#ifndef AppVer
  #error Build with scripts\dev\release.py: it passes /DAppVer, /DStageDir and /DOutDir.
#endif
#ifdef TestBuild
  #define AppGuid "{{9A31D7E4-52B8-4C6F-8E0A-7B14F6C2D3A9}"
  #define AppTitle "Connor installer test"
  #define AppDirName "Connor-installer-test"
  #define OutName "Connor-Setup-" + AppVer + "-test"
#else
  #define AppGuid "{{4F0C2B7A-6D1E-4A93-9B58-C3E7A1D25F60}"
  #define AppTitle "Connor"
  #define AppDirName "Connor"
  #define OutName "Connor-Setup-" + AppVer
#endif
#ifndef ExtraDiskMB
  #define ExtraDiskMB 6000
#endif
#define ElectronExe "{app}\app\node_modules\electron\dist\electron.exe"

[Setup]
; AppId never changes, so a newer Setup finds the old install and upgrades it in place.
AppId={#AppGuid}
AppName={#AppTitle}
AppVersion={#AppVer}
AppPublisher=Connor
DefaultDirName={localappdata}\Programs\{#AppDirName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename={#OutName}
#ifdef TestBuild
Compression=lzma2/fast
#else
Compression=lzma2/max
#endif
SolidCompression=yes
WizardStyle=modern
SetupIconFile={#StageDir}\runtime\connor.ico
UninstallDisplayIcon={app}\runtime\connor.ico
UninstallDisplayName={#AppTitle}
; Room for the Python packages Setup downloads afterwards (about 2.7 GB, about 6 GB at the peak while its cache exists).
ExtraDiskSpaceRequired={#ExtraDiskMB}000000
CloseApplications=yes
RestartApplications=no
; Inno Setup 6.6 and later (the compiler here is 6.7.3). Setup's RedirectionGuard blocks following junctions made by a
; non-elevated process, and every program Setup starts inherits that. uv makes a junction for the Python it installs
; (and Connor, started from the last page, runs uv for MCP installs), so with it on, uv fails with "untrusted mount
; point" (os error 448). This is a per-user install into the user's own folder: nothing here runs as admin.
RedirectionGuard=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Dirs]
; Your settings, voices, memory and models live in these. Uninstall keeps them unless you say otherwise.
Name: "{app}\data"; Flags: uninsneveruninstall
Name: "{app}\models"; Flags: uninsneveruninstall

[InstallDelete]
; An upgrade replaces the program's own folders whole, so a file removed in the new version doesn't linger.
; data, models, tools, modules, core\.venv and runtime\python are never listed here.
Type: filesandordirs; Name: "{app}\core\connor"
Type: filesandordirs; Name: "{app}\app\main"
Type: filesandordirs; Name: "{app}\app\renderer"
Type: filesandordirs; Name: "{app}\app\overlay"
Type: filesandordirs; Name: "{app}\app\vrpanel"
Type: filesandordirs; Name: "{app}\app\dev"
Type: filesandordirs; Name: "{app}\scripts"
Type: filesandordirs; Name: "{app}\docs"
Type: filesandordirs; Name: "{app}\vr"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
; The same command as scripts\start-connor.cmd.
Name: "{autoprograms}\{#AppTitle}"; Filename: "{#ElectronExe}"; Parameters: """{app}\app"""; WorkingDir: "{app}"; IconFilename: "{app}\runtime\connor.ico"
Name: "{autodesktop}\{#AppTitle}"; Filename: "{#ElectronExe}"; Parameters: """{app}\app"""; WorkingDir: "{app}"; IconFilename: "{app}\runtime\connor.ico"; Tasks: desktopicon

[Run]
Filename: "{#ElectronExe}"; Parameters: """{app}\app"""; WorkingDir: "{app}"; Description: "Start {#AppTitle}"; Flags: nowait postinstall skipifsilent

[Code]
var
  CoreFailed: Boolean;

function IsKept(const Name: string): Boolean;
begin
  { Where your things live: settings, voices and memory (data), models, engines and MCP servers you installed (tools),
    and modules you made or installed (modules, modules-dev). Uninstall asks before deleting these, one by one. }
  Result := (CompareText(Name, 'data') = 0) or (CompareText(Name, 'models') = 0) or (CompareText(Name, 'tools') = 0) or
            (CompareText(Name, 'modules') = 0) or (CompareText(Name, 'modules-dev') = 0);
end;

{ Setup and Uninstall only ever touch what is Connor's own, so a folder that holds anything else is refused up front.
  A folder counts as Connor's when it has Connor's uninstaller (unins000.exe alone is any Inno-installed app's, so it
  counts only with runtime\install-core.cmd beside it), the program (core\connor, as in the zip), or holds nothing
  but the things an uninstall that kept your data leaves behind (data, models, tools, modules, modules-dev, install.log).
  Returns '' when the folder is fine, otherwise what to tell the user. }
function FolderProblem(const Dir: string): string;
var
  R: TFindRec;
  Others: Boolean;
begin
  Result := '';
  if not DirExists(Dir) then
    exit;
  if (FileExists(Dir + '\unins000.exe') and FileExists(Dir + '\runtime\install-core.cmd')) or
     FileExists(Dir + '\core\connor\__init__.py') then
    exit;
  Others := False;
  if FindFirst(Dir + '\*', R) then
  try
    repeat
      if (R.Name <> '.') and (R.Name <> '..') and not IsKept(R.Name) and (CompareText(R.Name, 'install.log') <> 0) then
        Others := True;
    until Others or not FindNext(R);
  finally
    FindClose(R);
  end;
  if Others then
    Result := 'The folder ' + Dir + ' already holds files that are not Connor''s.'#13#10#13#10 +
      'Connor needs a folder of its own, because uninstalling removes Connor''s folders there. Pick a new or empty folder (for example a "Connor" folder inside this one).';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: string;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Problem := FolderProblem(WizardDirValue);
    if Problem <> '' then
    begin
      MsgBox(Problem, mbError, MB_OK);
      Result := False;
    end;
  end;
end;

{ A silent install (/DIR=...) never shows the folder page, and Inno shows an error from PrepareToInstall in a box even
  under /VERYSILENT /SUPPRESSMSGBOXES. So a silent install is checked here, before anything is on screen: the problem
  goes to Setup's log (and to <the /LOG file>.refused.txt when /LOG is given) and Setup exits with a non-zero code.
  No box is ever shown when it is silent. }
function InitializeSetup: Boolean;
var
  Dir, Problem, LogFile: string;
begin
  Result := True;
  if not WizardSilent then
    exit;
  Dir := ExpandConstant('{param:DIR|}');
  if Dir = '' then
    Dir := ExpandConstant('{localappdata}\Programs\{#AppDirName}');
  Problem := FolderProblem(Dir);
  if Problem <> '' then
  begin
    Log('Setup refused the folder: ' + Problem);
    LogFile := ExpandConstant('{param:LOG|}');
    if LogFile <> '' then
      SaveStringToFile(LogFile + '.refused.txt', Problem, False);
    Result := False;
  end;
end;

procedure InitializeWizard;
begin
  CreateOutputMsgPage(wpWelcome, 'Before you install',
    'What this Setup does',
    'Setup copies Connor to your user folder. It needs no administrator rights and changes nothing outside that folder and your Start menu.'#13#10#13#10 +
    'Then it downloads Python 3.11 and Connor''s Python packages, about 2.7 GB, so it needs an internet connection and takes a few minutes. ' +
    'If the download fails, run this Setup again: it carries on and keeps everything already installed.'#13#10#13#10 +
    'Updating keeps your settings, voices, memory and models.');
end;

{ One step of runtime\install-core.cmd, hidden, waited for (Setup keeps answering its window meanwhile). The script
  writes its own output to install.log. Returns the script's exit code, 0 when it worked. }
function RunCoreStep(const Step, Caption: string): Integer;
var
  AppDir, Script: string;
begin
  AppDir := ExpandConstant('{app}');
  Script := AppDir + '\runtime\install-core.cmd';
  WizardForm.StatusLabel.Caption := Caption;
  WizardForm.FilenameLabel.Caption := 'This can take several minutes. What it does is written to install.log in the Connor folder.';
  Result := 99;
  if not Exec(ExpandConstant('{cmd}'), '/C ""' + Script + '" ' + Step + '"', AppDir, SW_HIDE, ewWaitUntilTerminated, Result) then
  begin
    Log('could not start ' + Script);
    Result := 99;
  end;
  Log('install-core.cmd ' + Step + ' finished with ' + IntToStr(Result));
end;

function RunCoreSetup: Integer;
begin
  WizardForm.ProgressGauge.Style := npbstMarquee;
  Result := RunCoreStep('python', 'Step 1 of 3: downloading Python 3.11 (about 30 MB)');
  if Result = 0 then
    Result := RunCoreStep('venv', 'Step 2 of 3: making Connor''s Python environment');
  if Result = 0 then
    Result := RunCoreStep('packages', 'Step 3 of 3: downloading and installing Connor''s Python packages (about 2.7 GB)');
  if Result = 0 then
    Result := RunCoreStep('finish', 'Finishing');
  WizardForm.ProgressGauge.Style := npbstNormal;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Rc: Integer;
  What: string;
begin
  if CurStep = ssPostInstall then
  begin
    Rc := RunCoreSetup;
    Log('Python setup finished with ' + IntToStr(Rc));
    if Rc <> 0 then
    begin
      CoreFailed := True;
      case Rc of
        11: What := 'Python 3.11 could not be downloaded.';
        12: What := 'Connor''s Python environment could not be made.';
        13: What := 'Connor''s Python packages could not be downloaded or installed.';
      else
        What := 'Connor''s Python could not be set up (code ' + IntToStr(Rc) + ').';
      end;
      Log('Python setup failed: ' + What);
      { A silent Setup shows no box at all: the failure is in the log and in install.log. }
      if not WizardSilent then
        SuppressibleMsgBox('Connor''s files are installed, but Connor can''t start yet.'#13#10#13#10 + What + #13#10#13#10 +
          'Check the internet connection and the free space on this drive, then run this Setup again. It carries on where it stopped and keeps what is already installed.'#13#10#13#10 +
          'Details: ' + ExpandConstant('{app}') + '\install.log', mbError, MB_OK, IDOK);
    end;
  end;
end;

{ ---- uninstall: the program goes; your data stays unless you say otherwise ---- }

function HasSwitch(const Name: string): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), Name) = 0 then
      Result := True;
end;

{ Deletes one folder of Connor's, by name: never a wildcard over the install folder, because a user can have put it
  into a folder that holds other things. }
procedure DelOwn(const AppDir, Name: string);
var
  Path: string;
  Rc: Integer;
begin
  Path := AppDir + '\' + Name;
  if DirExists(Path) then
    DelTree(Path, True, True, True);
  { DelTree can't remove paths over 260 characters (deep ones in Python's packages, in a long install path):
    cmd's rmdir with the \\?\ prefix can. }
  if DirExists(Path) then
    Exec(ExpandConstant('{cmd}'), '/C rmdir /S /Q "\\?\' + Path + '"', '', SW_HIDE, ewWaitUntilTerminated, Rc);
end;

{ What Setup and the program made and the uninstaller's own log doesn't cover: the Python environment (core\.venv),
  Python and uv (runtime), the log, and anything left of the program's folders. Not data, models, tools or modules. }
procedure RemoveProgram(const AppDir: string);
begin
  DelOwn(AppDir, 'core');
  DelOwn(AppDir, 'runtime');
  DelOwn(AppDir, 'app');
  DelOwn(AppDir, 'scripts');
  DelOwn(AppDir, 'docs');
  DelOwn(AppDir, 'vr');
  DeleteFile(AppDir + '\install.log');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir: string;
  Everything: Boolean;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    AppDir := ExpandConstant('{app}');
    if UninstallSilent then
      Everything := HasSwitch('/DELETEDATA')
    else
      Everything := MsgBox('Also delete your settings, voices, memory and models?'#13#10#13#10 +
        'Choose No to keep them: they stay in ' + AppDir + ' and a later install finds them again.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
    { Setup's own downloads (the Python environment, packages, Python itself, the log) go either way. }
    RemoveProgram(AppDir);
    if Everything then
    begin
      DelOwn(AppDir, 'data');
      DelOwn(AppDir, 'models');
      DelOwn(AppDir, 'tools');
      DelOwn(AppDir, 'modules');
      DelOwn(AppDir, 'modules-dev');
    end;
    { Removes the folder only when nothing is left in it: anything of yours stays. }
    RemoveDir(AppDir);
  end;
end;
