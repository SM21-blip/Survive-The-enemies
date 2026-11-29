# Survive-The-enemies
Survie the enemies code game ongoing project

## Virtual Folder Utility installer

On Windows, build the per-user MSI from the editable utility source:

```powershell
.\installer\build.ps1
```

Build the per-user MSI and EXE release installers:

```powershell
.\installer\build-release.ps1
```

The installers are written to `installer\bin`. Both install per-user under
`%LOCALAPPDATA%\VirtualFolderUtility` and create a desktop shortcut. They do
not require administrator access. The build compiles the applet from
`VirtualFolderUtility\Source` and packages that fresh build; it does not rely
on the archived applet binary. The utility maps Explorer namespace CLSIDs,
shows their registry locations and shell metadata, opens valid CLSIDs in
Explorer, and exports the catalog as CSV.

The MSI, EXE, and app shortcuts use the icon extracted from
`%WINDIR%\System32\moricons.dll`, resource `-16`. The build downloads WiX
Toolset 3.14.1 from its official GitHub release and verifies the archive
checksum.

Download installers from [GitHub Releases](https://github.com/SM21-blip/Survive-The-enemies/releases).

## Virtual Folder Utility 1.2.2

Build the per-user MSI and Setup EXE with WiX Toolset 7, Inno Setup, Python, and PyInstaller:

```powershell
.\installer\build-release-1.2.2.ps1 -WixPath C:\path\to\wix.exe -InnoSetupCompiler C:\path\to\ISCC.exe
```

The Python inspector is packaged with PyInstaller `--onedir`; its source and `_internal` runtime files are installed under `%LOCALAPPDATA%\Programs\Virtual Folder Utility\Python\VirtualFolderUtility`. Both installers create separate desktop shortcuts for the original Control Panel applet and the Python inspector. The payload retains the 1.2.0 README, launcher, and C# source files.

The main **Virtual Folder Utility** shortcut runs `rundll32.exe "<install path>\VirtualFolderApplet.cpl",RunUtility`; the separate `(Python)` shortcut launches the inspector. AUMIDs are scanned only when the AUMIDs tab is opened and include hidden entries for the current user only. Recent results are cached for 15 minutes while a fresh scan runs through `conhost.exe`.

The installers register the per-user `vfu://` URL protocol. For example:

```text
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/MapToNamespace
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/MapToNamespace?namespace=ThisPC
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/MapToNamespace?namespace=Desktop
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/RemoveFromNamespace
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/RemoveFromNamespace?namespace=ThisPC
vfu://CLSID/{12345678-1234-1234-1234-123456789ABC}/ComServer
```

When the namespace is omitted, the utility prompts for This PC or Desktop. Namespace changes are limited to the current user's maps and always require confirmation. `ComServer` displays registered server paths only; it does not launch them. Only already-registered CLSIDs are accepted.

The Python inspector sets its process AUMID to `SM21-blip.VirtualFolderUtility!AppV-1.2.2` on launch.

The Python source is reconstructed from the 1.2.1 PyInstaller bytecode; it is not the original pre-build source.
