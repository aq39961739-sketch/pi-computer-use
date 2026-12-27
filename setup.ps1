[CmdletBinding()]
param([string]$Python = 'python', [switch]$DesktopOnly, [switch]$Register)
$ErrorActionPreference = 'Stop'
function Run([string]$Exe, [string[]]$Argv) {
    & $Exe @Argv
    if ($LASTEXITCODE -ne 0) { throw "$Exe returned $LASTEXITCODE" }
}
Push-Location -LiteralPath $PSScriptRoot
try {
    Run $Python @('-c', 'import sys,struct,tkinter; assert sys.platform==''win32'' and struct.calcsize(''P'')==8 and (3,10)<=sys.version_info[:2]<=(3,12), ''Install CPython 3.12 x64 with Tcl/Tk''')
    $venv = Join-Path $PSScriptRoot '.venv'
    $py = Join-Path $venv 'Scripts\python.exe'
    if (!(Test-Path -LiteralPath $py)) { Run $Python @('-m','venv',$venv) }
    Run $py @('-m','pip','install','--disable-pip-version-check','-r','requirements.txt')
    Run $py @('-c','import pyautogui, PIL, numpy, winsdk, uiautomation, playwright, tkinter')
    if (!$DesktopOnly) {
        $channel = & $py -c "import sys;sys.path.insert(0,'src');from browser import browser_channel;print(browser_channel() or 'chromium')"
        if ($LASTEXITCODE -ne 0) { throw 'Browser detection failed' }
        if ($channel -eq 'chromium') {
            $previous = $env:PLAYWRIGHT_SKIP_BROWSER_GC
            try {
                $env:PLAYWRIGHT_SKIP_BROWSER_GC = '1'
                Run $py @('-m','playwright','install','chromium')
            } finally { $env:PLAYWRIGHT_SKIP_BROWSER_GC = $previous }
        }
    }
    Run $py @('src/gui.py','ping')
    if ($Register) { Run 'pi' @('install',$PSScriptRoot) }
    Write-Host 'Ready. To run only this extension without changing your Pi configuration:'
    Write-Host ('pi -ne -e "' + $PSScriptRoot + '"')
    Write-Host 'Then use /computer status and /computer panel.'
} finally { Pop-Location }
