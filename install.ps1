# Manhunt 1 PC FIX (Windows) - one-command installer. Works from PowerShell and Command Prompt:
#
#   powershell -c "irm https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/install.ps1 | iex"
#
# Puts the app in %LOCALAPPDATA%\manhunt1-fix, adds Start menu and desktop
# shortcuts, then opens it. No administrator rights needed.

function Install-Manhunt1Fix([string]$LocalCopy) {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol =
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $url = 'https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/manhunt1_fix_windows.ps1'
    $dest = Join-Path $env:LOCALAPPDATA 'manhunt1-fix'
    $app = Join-Path $dest 'manhunt1_fix_windows.ps1'

    Write-Host '== Manhunt 1 PC FIX (Windows) installer =='
    [void][IO.Directory]::CreateDirectory($dest)
    if ($LocalCopy) {
        Write-Host "Copying from $LocalCopy"
        Copy-Item -LiteralPath $LocalCopy -Destination $app -Force
    } else {
        Write-Host 'Downloading...'
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile "$app.new" -TimeoutSec 120
        Move-Item -LiteralPath "$app.new" -Destination $app -Force
    }

    $exe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    & $exe -NoProfile -ExecutionPolicy Bypass -File $app -InstallShortcut
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the shortcuts.' }

    Write-Host 'Opening Manhunt 1 PC FIX...'
    Start-Process $exe -WindowStyle Hidden -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$app`""
}

# Run from a downloaded copy of the repo, it installs that copy instead of the online one.
$copy = $null
if ($PSScriptRoot -and (Test-Path -LiteralPath "$PSScriptRoot\manhunt1_fix_windows.ps1")) {
    $copy = "$PSScriptRoot\manhunt1_fix_windows.ps1"
}
try { Install-Manhunt1Fix $copy }
catch { Write-Host "Install failed: $($_.Exception.Message)" -ForegroundColor Red }
