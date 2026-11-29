#define AppName "Virtual Folder Utility"
#define AppVersion "1.2.2"
#ifndef PayloadDir
  #error PayloadDir must point to the staged application payload.
#endif
#ifndef OutputDir
  #error OutputDir must point to the release output directory.
#endif

[Setup]
AppId={{90F451C2-0610-4E10-AAB1-2A09F31CB449}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=SM21-blip
DefaultDirName={localappdata}\Programs\Virtual Folder Utility
DefaultGroupName=Virtual Folder Utility
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\Python\VirtualFolderUtility\VirtualFolderUtility.exe
OutputDir={#OutputDir}
OutputBaseFilename=VirtualFolderUtilitySetup
SetupIconFile={#PayloadDir}\VirtualFolderUtility.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Registry]
Root: HKCU; Subkey: "Software\Classes\vfu"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\vfu"; ValueType: string; ValueName: ""; ValueData: "URL:Virtual Folder Utility Protocol"; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Classes\vfu\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\Python\VirtualFolderUtility\VirtualFolderUtility.exe"",0"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\vfu\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\Python\VirtualFolderUtility\VirtualFolderUtility.exe"" ""%1"""; Flags: uninsdeletekey

[Icons]
Name: "{autodesktop}\Virtual Folder Utility"; Filename: "{sys}\rundll32.exe"; Parameters: """{app}\VirtualFolderApplet.cpl"",RunUtility"; WorkingDir: "{app}"; Comment: "Launch the 1.2.0 Control Panel applet via rundll32.exe"; IconFilename: "{app}\IExpress.ico"
Name: "{autodesktop}\Virtual Folder Utility (Python)"; Filename: "{app}\Python\VirtualFolderUtility\VirtualFolderUtility.exe"; WorkingDir: "{app}\Python\VirtualFolderUtility"
Name: "{autoprograms}\Virtual Folder Utility\Virtual Folder Utility"; Filename: "{sys}\rundll32.exe"; Parameters: """{app}\VirtualFolderApplet.cpl"",RunUtility"; WorkingDir: "{app}"; Comment: "Launch the 1.2.0 Control Panel applet via rundll32.exe"; IconFilename: "{app}\IExpress.ico"
Name: "{autoprograms}\Virtual Folder Utility\Virtual Folder Utility (Python)"; Filename: "{app}\Python\VirtualFolderUtility\VirtualFolderUtility.exe"; WorkingDir: "{app}\Python\VirtualFolderUtility"
