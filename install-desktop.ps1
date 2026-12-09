# Create a Windows Desktop shortcut for the standalone always-on Otter Vivado Console.
param(
    [int]$Port = 18765
)
$ErrorActionPreference = 'Stop'
if ($Port -lt 1 -or $Port -gt 65535) { throw 'Port must be between 1 and 65535.' }
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not $desktop) { throw 'No desktop directory found for current user.' }
$suffix = -join [char[]]@(0x63A7, 0x5236, 0x53F0)
$shortcutPath = Join-Path $desktop ("Otter Vivado $suffix.lnk")
$launcher = Join-Path $PSScriptRoot 'console.pyw'
$pythonw = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw "Missing venv pythonw.exe at $pythonw"
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '-B "' + $launcher + '"'
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.Description = "Otter Vivado Console - standalone local FPGA monitor (127.0.0.1:$Port)"
$shortcut.WindowStyle = 1
$iconPath = Join-Path $PSScriptRoot 'src\vivado_mcp\web\favicon.ico'
if (Test-Path -LiteralPath $iconPath -PathType Leaf) {
    $shortcut.IconLocation = "$iconPath,0"
}
$shortcut.Save()
try {
    if (-not ('OtterShellNotify' -as [type])) {
        Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public static class OtterShellNotify { [DllImport("shell32.dll")] public static extern void SHChangeNotify(int wEventId, uint uFlags, IntPtr dwItem1, IntPtr dwItem2); }'
    }
    [OtterShellNotify]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
} catch {
}
Write-Output $shortcutPath
