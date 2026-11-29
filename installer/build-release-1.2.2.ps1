param(
    [string]$PythonPath = 'python',
    [string]$WixPath = 'wix',
    [string]$InnoSetupCompiler = 'ISCC.exe'
)

$ErrorActionPreference = 'Stop'

function Resolve-ToolPath {
    param([string]$Path)

    if (Test-Path -LiteralPath $Path -PathType Leaf) {
        return (Resolve-Path -LiteralPath $Path).Path
    }

    $command = Get-Command $Path -ErrorAction Stop
    return $command.Source
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$utilityDirectory = Join-Path $repoRoot 'VirtualFolderUtility'
$legacyDirectory = Join-Path $utilityDirectory 'LegacyRelease\1.2.0'
$pythonSource = Join-Path $utilityDirectory 'Python\VirtualFolderInspector.py'
$iconPath = Join-Path $PSScriptRoot 'VirtualFolderUtility.ico'
$iexpressPath = Join-Path $env:WINDIR 'System32\iexpress.exe'
$wixSource = Join-Path $PSScriptRoot 'VirtualFolderUtility-1.2.2.wxs'
$innoSource = Join-Path $PSScriptRoot 'VirtualFolderUtility.iss'
$stageRoot = Join-Path $PSScriptRoot 'obj\release-1.2.2'
$payloadDirectory = Join-Path $stageRoot 'payload'
$pythonDirectory = Join-Path $payloadDirectory 'Python'
$outputDirectory = Join-Path $PSScriptRoot 'bin\1.2.2'
$msiPath = Join-Path $outputDirectory 'VirtualFolderUtility.msi'

$python = Resolve-ToolPath $PythonPath
$wix = Resolve-ToolPath $WixPath
$iscc = Resolve-ToolPath $InnoSetupCompiler
foreach ($requiredFile in @(
        (Join-Path $utilityDirectory 'VirtualFolderApplet.cpl'),
        $pythonSource,
        $iconPath,
        $wixSource,
        $innoSource,
        (Join-Path $legacyDirectory 'README.md'),
        (Join-Path $legacyDirectory 'Run Virtual Folder Utility.bat'),
        (Join-Path $legacyDirectory 'Source\CplEntryPoint.cs'),
        (Join-Path $legacyDirectory 'Source\NativeMethods.cs'),
        (Join-Path $legacyDirectory 'Source\UtilityWindow.cs'),
        (Join-Path $legacyDirectory 'Source\VirtualFolderApplet.csproj')
    )) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Required release file not found: $requiredFile"
    }
}

if (Test-Path -LiteralPath $stageRoot) {
    Remove-Item -LiteralPath $stageRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $payloadDirectory, $pythonDirectory, $outputDirectory -Force | Out-Null

if (-not (Test-Path -LiteralPath $iexpressPath -PathType Leaf)) {
    throw "IExpress executable not found: $iexpressPath"
}
Add-Type -AssemblyName System.Drawing
$iexpressIconPath = Join-Path $payloadDirectory 'IExpress.ico'
$iexpressIcon = [System.Drawing.Icon]::ExtractAssociatedIcon($iexpressPath)
if ($null -eq $iexpressIcon) {
    throw "Could not extract the IExpress icon from $iexpressPath"
}
try {
    $iconStream = [System.IO.File]::Open($iexpressIconPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $iexpressIcon.Save($iconStream)
    }
    finally {
        $iconStream.Dispose()
    }
}
finally {
    $iexpressIcon.Dispose()
}

Copy-Item -LiteralPath (Join-Path $legacyDirectory 'README.md') -Destination $payloadDirectory
Copy-Item -LiteralPath (Join-Path $legacyDirectory 'Run Virtual Folder Utility.bat') -Destination $payloadDirectory
Copy-Item -LiteralPath (Join-Path $utilityDirectory 'VirtualFolderApplet.cpl') -Destination $payloadDirectory
Copy-Item -LiteralPath $iconPath -Destination $payloadDirectory
Copy-Item -LiteralPath (Join-Path $legacyDirectory 'Source') -Destination $payloadDirectory -Recurse
Copy-Item -LiteralPath $pythonSource -Destination $pythonDirectory

& $python -m PyInstaller `
    --clean `
    --noconfirm `
    --onedir `
    --noconsole `
    --name VirtualFolderUtility `
    --icon $iconPath `
    --specpath $stageRoot `
    --distpath $pythonDirectory `
    --workpath (Join-Path $stageRoot 'pyinstaller-work') `
    $pythonSource
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed (exit code $LASTEXITCODE)."
}

$pythonAppDirectory = Join-Path $pythonDirectory 'VirtualFolderUtility'
$internalDirectory = Join-Path $pythonAppDirectory '_internal'
if (-not (Test-Path -LiteralPath $internalDirectory -PathType Container)) {
    throw "PyInstaller onedir payload is missing _internal: $internalDirectory"
}
Copy-Item -LiteralPath $pythonSource -Destination (Join-Path $pythonAppDirectory 'VirtualFolderInspector.py')

& $wix build -arch x64 -d "PayloadDir=$payloadDirectory" -o $msiPath $wixSource
if ($LASTEXITCODE -ne 0) {
    throw "WiX failed to build the MSI (exit code $LASTEXITCODE)."
}

& $iscc "/DPayloadDir=$payloadDirectory" "/DOutputDir=$outputDirectory" $innoSource
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup failed to build the Setup EXE (exit code $LASTEXITCODE)."
}

Write-Output "Created $msiPath"
Write-Output "Created $(Join-Path $outputDirectory 'VirtualFolderUtilitySetup.exe')"
