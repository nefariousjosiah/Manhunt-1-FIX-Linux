<#
Manhunt 1 FIX (Windows) - gets the Steam version of Manhunt (app 12130) running
properly on Windows 10 and 11. Uses only what Windows already includes.

https://github.com/nefariousjosiah/Manhunt-1-FIX-Linux

What it does
  1. Moves files from earlier fixers/mods into a backup.
  2. Uses the working executable (testapp.exe -> manhunt.exe) and clears its
     ASLR/DEP header flags.
  3. Caps the game at 60 FPS with ThirteenAG's d3d8 wrapper. Above 60 FPS the
     enemy AI and the gates break.
  4. Installs Ultimate ASI Loader (as ddraw.dll), Widescreen Fix and AudioFix.
  5. Optional extras: HD menu textures, fixed rat/crow models, PS2 Cash texture.

Everything can be undone with "Undo fix" / -Restore.

Usage
  manhunt1_fix_windows.ps1                    opens the app window
  manhunt1_fix_windows.ps1 -Cli               full fix in the terminal
  manhunt1_fix_windows.ps1 -Cli -Minimal      exe + 60 FPS cap only
  manhunt1_fix_windows.ps1 -Cli -Extras frontend,models,cash
  manhunt1_fix_windows.ps1 -Restore           undo everything
  manhunt1_fix_windows.ps1 -Report            write manhunt_report.txt

Keep this file plain ASCII: Windows PowerShell 5.1 misreads UTF-8 without a BOM.
#>
param(
    [switch]$Cli,
    [switch]$Minimal,
    [switch]$Restore,
    [switch]$Report,
    [switch]$InstallShortcut,
    [string[]]$Extras = @(),
    [string]$GameDir,
    [string]$CacheDir,      # folder with already downloaded zips, for testing
    [switch]$LibraryOnly    # only load the functions
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # the progress bar makes 5.1 downloads crawl
Add-Type -AssemblyName System.IO.Compression
[Net.ServicePointManager]::SecurityProtocol =
    [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$script:AppFile = $PSCommandPath
$script:AppName = 'Manhunt 1 FIX'
$script:AppId = '12130'
$script:BackupName = '_manhunt_fix_backup'
$script:Sink = $null

$script:Urls = @{
    d3d8       = 'https://github.com/ThirteenAG/d3d8-wrapper/releases/latest/download/d3d8.zip'
    widescreen = 'https://github.com/ThirteenAG/WidescreenFixesPack/releases/download/manhunt/Manhunt.WidescreenFix.zip'
    audio      = 'https://github.com/ermaccer/Manhunt.AudioFix/releases/latest/download/AudioFix.zip'
    frontend   = 'https://github.com/ThirteenAG/WidescreenFixesPack/releases/download/manhunt/Manhunt.WidescreenFrontend.zip'
    models     = 'https://github.com/ermaccer/Manhunt.Fixer/raw/master/gmodels_fix.zip'
    cash       = 'https://github.com/ermaccer/Manhunt.Fixer/raw/master/ps2cash.zip'
}
$script:ExtraKeys = @('frontend', 'models', 'cash')

# Files and folders in the game root that come from mods/fixers, never from the game.
$script:ModFiles = @('d3d8.dll', 'd3d8.ini', 'd3d8.log', 'dinput8.dll', 'ddraw.dll', 'MHP.ini',
    'PluginMH.ini', 'Manhunt.WidescreenFix.ini', 'dxvk.conf')
$script:ModDirs = @('scripts', 'temp', 'Manhunt.WidescreenFrontend')

$script:D3d8Ini = @'
[MAIN]
FPSLimit = 60
FPSLimitMode = 2
FullScreenRefreshRateInHz = 0
DisplayFPSCounter = 0
ForceWindowedMode = 0
Direct3D8DisableMaximizedWindowedModeShim = 0

[FORCEWINDOWED]
UsePrimaryMonitor = 0
CenterWindow = 1
BorderlessFullscreen = 0
AlwaysOnTop = 0
DoNotNotifyOnTaskSwitch = 0
'@

function Say([string]$Message) {
    if ($script:Sink) { $script:Sink.Enqueue($Message) } else { Write-Host $Message }
}

# ---------------------------------------------------------------------------
# finding the game
# ---------------------------------------------------------------------------

function Get-SteamLibraries {
    $roots = @()
    foreach ($entry in @(
            @('HKCU:\Software\Valve\Steam', 'SteamPath'),
            @('HKLM:\SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'))) {
        $key = Get-ItemProperty -Path $entry[0] -ErrorAction SilentlyContinue
        if ($key -and $key.($entry[1])) { $roots += $key.($entry[1]).Replace('/', '\') }
    }
    $libs = @()
    foreach ($root in $roots) {
        $libs += $root
        $vdf = Join-Path $root 'steamapps\libraryfolders.vdf'
        if (Test-Path -LiteralPath $vdf) {
            $text = [IO.File]::ReadAllText($vdf)
            foreach ($m in [regex]::Matches($text, '"path"\s+"((?:[^"\\]|\\.)*)"')) {
                $libs += $m.Groups[1].Value.Replace('\\', '\')
            }
        }
    }
    $libs | ForEach-Object { $_.TrimEnd('\') } | Sort-Object -Unique
}

function Find-GameDir {
    foreach ($lib in Get-SteamLibraries) {
        $acf = "$lib\steamapps\appmanifest_$($script:AppId).acf"
        if (-not (Test-Path -LiteralPath $acf)) { continue }
        $m = [regex]::Match([IO.File]::ReadAllText($acf), '"installdir"\s+"([^"]+)"')
        if ($m.Success) {
            $dir = "$lib\steamapps\common\$($m.Groups[1].Value)"
            if (Test-Path -LiteralPath $dir) { return $dir }
        }
    }
    return $null
}

function Test-GameDir([string]$Game) {
    if (-not $Game) { return $false }
    (Test-Path -LiteralPath "$Game\AUDIO\PC\SCRIPTED") -and
    ((Test-Path -LiteralPath "$Game\manhunt.exe") -or (Test-Path -LiteralPath "$Game\testapp.exe"))
}

function Assert-Ready([string]$Game) {
    if (-not $Game) {
        throw "Couldn't find Manhunt in any Steam library. Is it installed? You can also choose the game folder yourself."
    }
    if (-not (Test-GameDir $Game)) {
        throw "$Game doesn't look like a Manhunt install (no manhunt.exe / AUDIO folder)."
    }
    if (Get-Process -Name manhunt, testapp -ErrorAction SilentlyContinue) {
        throw 'Manhunt is running. Quit the game first.'
    }
}

function Start-Game([string]$Game) {
    if ($Game -and $Game -notmatch '\\steamapps\\common\\') {
        Start-Process -FilePath "$Game\manhunt.exe" -WorkingDirectory $Game
    } else {
        Start-Process "steam://rungameid/$($script:AppId)"
    }
}

# ---------------------------------------------------------------------------
# backup: keeps the first version of everything that is replaced or removed
# ---------------------------------------------------------------------------

function Open-Backup([string]$Game) {
    $bk = @{
        Game = $Game; Root = "$Game\$($script:BackupName)"; Exists = $false; Created = $null
        Moved = New-Object System.Collections.Generic.List[string]
        Added = New-Object System.Collections.Generic.List[string]
        Options = $null; ExeHash = $null
    }
    $file = "$($bk.Root)\manifest.json"
    if (Test-Path -LiteralPath $file) {
        $data = [IO.File]::ReadAllText($file) | ConvertFrom-Json
        $bk.Exists = $true
        $bk.Created = $data.created
        foreach ($x in $data.moved) { $bk.Moved.Add($x) }
        foreach ($x in $data.added) { $bk.Added.Add($x) }
        $bk.Options = $data.options
        $bk.ExeHash = $data.exe_sha1
    }
    return $bk
}

function Save-Backup($bk) {
    if (-not $bk.Created) { $bk.Created = (Get-Date).ToString('yyyy-MM-dd HH:mm') }
    [void][IO.Directory]::CreateDirectory($bk.Root)
    $data = [ordered]@{
        created = $bk.Created; moved = @($bk.Moved); added = @($bk.Added)
        options = $bk.Options; exe_sha1 = $bk.ExeHash
    }
    [IO.File]::WriteAllText("$($bk.Root)\manifest.json", (ConvertTo-Json $data -Depth 5))
    $bk.Exists = $true
}

function Test-Known($bk, [string]$Rel) { ($bk.Moved -contains $Rel) -or ($bk.Added -contains $Rel) }

# Move (or copy) an original file/folder into the backup. Files this tool made are just deleted.
function Backup-Item($bk, [string]$Rel, [switch]$Copy) {
    $path = "$($bk.Game)\$Rel"
    if (-not (Test-Path -LiteralPath $path)) { return }
    if (Test-Known $bk $Rel) {
        if (-not $Copy) { Remove-Item -LiteralPath $path -Recurse -Force }
        return
    }
    $dest = "$($bk.Root)\files\$Rel"
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $dest))
    if ($Copy) { Copy-Item -LiteralPath $path -Destination $dest -Force }
    # Listed before it moves, so Undo knows about it whatever happens next.
    $bk.Moved.Add($Rel)
    Save-Backup $bk
    if (-not $Copy) { Move-Item -LiteralPath $path -Destination $dest -Force }
}

function Add-Known($bk, [string]$Rel) {
    if (-not (Test-Known $bk $Rel)) { $bk.Added.Add($Rel); Save-Backup $bk }
}

function Write-GameFile($bk, [string]$Rel, [byte[]]$Bytes) {
    $parts = $Rel.Split('\')
    for ($i = 1; $i -lt $parts.Count; $i++) {
        $dir = $parts[0..($i - 1)] -join '\'
        if (-not (Test-Path -LiteralPath "$($bk.Game)\$dir")) {
            Add-Known $bk $dir
            [void][IO.Directory]::CreateDirectory("$($bk.Game)\$dir")
        }
    }
    Backup-Item $bk $Rel
    Add-Known $bk $Rel
    [IO.File]::WriteAllBytes("$($bk.Game)\$Rel", $Bytes)
}

# Put a backed-up item back. Folders are merged, so files the user added meanwhile survive.
function Restore-Item([string]$Source, [string]$Target) {
    if (Test-Path -LiteralPath $Source -PathType Container) {
        [void][IO.Directory]::CreateDirectory($Target)
        foreach ($child in Get-ChildItem -LiteralPath $Source -Force) {
            Restore-Item $child.FullName (Join-Path $Target $child.Name)
        }
    } else {
        [void][IO.Directory]::CreateDirectory((Split-Path -Parent $Target))
        Copy-Item -LiteralPath $Source -Destination $Target -Force
    }
}

function Restore-Backup($bk) {
    foreach ($rel in ($bk.Added | Sort-Object { $_.Split('\').Count } -Descending)) {
        $path = "$($bk.Game)\$rel"
        if (Test-Path -LiteralPath $path -PathType Container) {
            if (Get-ChildItem -LiteralPath $path -Force | Select-Object -First 1) {
                Say "  kept      $rel\ (it has files you added)"
            } else { Remove-Item -LiteralPath $path -Force; Say "  removed   $rel\" }
        } elseif (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path -Force; Say "  removed   $rel"
        }
    }
    foreach ($rel in $bk.Moved) {
        $src = "$($bk.Root)\files\$rel"
        if (Test-Path -LiteralPath $src) { Restore-Item $src "$($bk.Game)\$rel"; Say "  restored  $rel" }
    }
    # Only reached when every file is back in place.
    Remove-Item -LiteralPath $bk.Root -Recurse -Force
}

# ---------------------------------------------------------------------------
# executable header
# ---------------------------------------------------------------------------

function Get-PeFlags([byte[]]$b) {
    $bad = 'manhunt.exe looks damaged. In Steam: Manhunt > Properties > Installed Files > Verify integrity, then run this again.'
    if ($b.Length -lt 0x200 -or $b[0] -ne 0x4D -or $b[1] -ne 0x5A) { throw $bad }
    $pe = [BitConverter]::ToInt32($b, 0x3C)
    if ($pe -lt 0 -or $pe + 96 -gt $b.Length) { throw $bad }
    if ([BitConverter]::ToUInt32($b, $pe) -ne 0x4550 -or [BitConverter]::ToUInt16($b, $pe + 4) -ne 0x14C -or
        [BitConverter]::ToUInt16($b, $pe + 24) -ne 0x10B) { throw $bad }
    @{ Offset = $pe + 94; Flags = [int][BitConverter]::ToUInt16($b, $pe + 94) }
}

function Repair-Executable($bk) {
    $game = $bk.Game
    if (Test-Path -LiteralPath "$game\testapp.exe") {
        # Steam ships the working build as testapp.exe; manhunt.exe crashes.
        Write-GameFile $bk 'manhunt.exe' ([IO.File]::ReadAllBytes("$game\testapp.exe"))
        Say '  manhunt.exe <- testapp.exe (original kept in backup)'
    } else {
        Backup-Item $bk 'manhunt.exe' -Copy
        Say '  using the existing manhunt.exe'
    }
    $bytes = [IO.File]::ReadAllBytes("$game\manhunt.exe")
    $info = Get-PeFlags $bytes
    $new = $info.Flags -band (-bnot 0x0140)      # DYNAMIC_BASE | NX_COMPAT
    if ($new -ne $info.Flags) {
        $two = [BitConverter]::GetBytes([uint16]$new)
        $bytes[$info.Offset] = $two[0]; $bytes[$info.Offset + 1] = $two[1]
        [IO.File]::WriteAllBytes("$game\manhunt.exe", $bytes)
        Say '  cleared ASLR/DEP flags'
    } else { Say '  ASLR/DEP flags already cleared' }
    $bk.ExeHash = (Get-FileHash -LiteralPath "$game\manhunt.exe" -Algorithm SHA1).Hash
}

# ---------------------------------------------------------------------------
# downloads
# ---------------------------------------------------------------------------

# Returns a hashtable: path inside the zip (backslashes) -> bytes
function Get-Archive([string]$Key, [string]$Cache) {
    $url = $script:Urls[$Key]
    $name = $url.Split('/')[-1]
    $temp = $null
    if ($Cache -and (Test-Path -LiteralPath "$Cache\$name")) { $file = "$Cache\$name" }
    else {
        Say "  downloading $name"
        $file = $temp = [IO.Path]::GetTempFileName()
        try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $temp -TimeoutSec 120 }
        catch {
            Remove-Item -LiteralPath $temp -Force
            throw "Could not download $name ($($_.Exception.Message)). Check the internet connection and try again."
        }
    }
    $files = @{}
    try {
        $stream = [IO.File]::OpenRead($file)
        try {
            $zip = New-Object IO.Compression.ZipArchive($stream)
            foreach ($entry in $zip.Entries) {
                $path = $entry.FullName.Replace('/', '\')
                if ($path.EndsWith('\')) { continue }
                if ([IO.Path]::IsPathRooted($path) -or ($path.Split('\') -contains '..')) { throw 'unsafe path' }
                $ms = New-Object IO.MemoryStream
                $in = $entry.Open(); $in.CopyTo($ms); $in.Dispose()
                $files[$path] = $ms.ToArray()
            }
        } finally { $stream.Dispose() }
    } catch { throw "$name did not download as a valid zip file." }
    finally { if ($temp) { Remove-Item -LiteralPath $temp -Force } }
    return $files
}

function Get-Member2($Archive, [string]$Name) {
    if (-not $Archive.ContainsKey($Name)) {
        throw "$Name is missing from the downloaded archive; its layout may have changed. Nothing was modified."
    }
    return , $Archive[$Name]
}

# Everything that will be written to the game folder, downloaded and checked up front.
function Get-FilePlan([bool]$Basic, [string[]]$Chosen, [string]$Cache) {
    $plan = [ordered]@{}
    $d3d8 = Get-Archive 'd3d8' $Cache
    $plan['d3d8.dll'] = Get-Member2 $d3d8 'd3d8.dll'
    $plan['d3d8.ini'] = [Text.Encoding]::ASCII.GetBytes($script:D3d8Ini)
    if (-not $Basic) {
        $ws = Get-Archive 'widescreen' $Cache
        $af = Get-Archive 'audio' $Cache
        $plan['ddraw.dll'] = Get-Member2 $ws 'dinput8.dll'      # Ultimate ASI Loader
        $plan['scripts\Manhunt.WidescreenFix.asi'] = Get-Member2 $ws 'scripts\Manhunt.WidescreenFix.asi'
        $plan['scripts\Manhunt.WidescreenFix.ini'] = Get-Member2 $ws 'scripts\Manhunt.WidescreenFix.ini'
        $plan['scripts\AudioFix.asi'] = Get-Member2 $af 'AudioFix.asi'
    }
    if ($Chosen -contains 'frontend') {
        $zip = Get-Archive 'frontend' $Cache
        $prefix = 'Manhunt.WidescreenFrontend\'
        $names = @($zip.Keys | Where-Object { $_.StartsWith($prefix, 'OrdinalIgnoreCase') } | Sort-Object)
        if (-not $names) { throw 'The menu textures archive has an unexpected layout. Nothing was modified.' }
        foreach ($n in $names) { $plan[$n.Substring($prefix.Length)] = $zip[$n] }
    }
    if ($Chosen -contains 'models') {
        $zip = Get-Archive 'models' $Cache
        $plan['levels\global\pak\gmodelspc.dff'] = Get-Member2 $zip 'gmodels_fix.dff'
        $plan['levels\global\pak\gmodelspc.txd'] = Get-Member2 $zip 'gmodels_fix.txd'
    }
    if ($Chosen -contains 'cash') {
        $plan['levels\global\charpak\cash_pc.txd'] = Get-Member2 (Get-Archive 'cash' $Cache) 'ps2cash.txd'
    }
    return $plan
}

# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------

function Clear-OldMods($bk) {
    $names = @($script:ModFiles | Where-Object { Test-Path -LiteralPath "$($bk.Game)\$_" -PathType Leaf })
    $names += @(Get-ChildItem -LiteralPath $bk.Game -File -Force | Where-Object { $_.Extension -eq '.asi' } |
            ForEach-Object { $_.Name })
    $names += @($script:ModDirs | Where-Object { Test-Path -LiteralPath "$($bk.Game)\$_" -PathType Container })
    foreach ($n in $names) { Backup-Item $bk $n }
    if ($names) { Say ('  moved to backup: ' + ($names -join ', ')) } else { Say '  nothing to clean up' }
}

# Plugins and settings the user put in scripts\ after the last fix (relative path -> bytes).
function Get-UserScripts($bk) {
    $found = @{}
    $dir = "$($bk.Game)\scripts"
    if (-not $bk.Exists -or -not (Test-Path -LiteralPath $dir)) { return $found }
    foreach ($f in Get-ChildItem -LiteralPath $dir -Recurse -File -Force) {
        $rel = $f.FullName.Substring($bk.Game.Length + 1)
        if (-not (Test-Known $bk $rel) -or $f.Extension -eq '.ini') {
            $found[$rel] = [IO.File]::ReadAllBytes($f.FullName)
        }
    }
    return $found
}

function Invoke-Fix([string]$Game, [bool]$Basic, [string[]]$Chosen, [string]$Cache) {
    $Game = $Game.TrimEnd('\')
    Assert-Ready $Game
    $unknown = @($Chosen | Where-Object { $_ -and $script:ExtraKeys -notcontains $_ })
    if ($unknown) { throw "Unknown extra(s): $($unknown -join ', '). Choose from: $($script:ExtraKeys -join ', ')" }

    Say "Manhunt folder: $Game"
    Say "`n[1/5] Downloading"
    $plan = Get-FilePlan $Basic $Chosen $Cache      # a network problem changes nothing

    $previous = $bk = Open-Backup $Game
    $mine = Get-UserScripts $bk
    if ($bk.Exists) {
        Say "`n      Undoing the previous run first, so options can be changed"
        Restore-Backup $bk
        $bk = Open-Backup $Game
    }
    try {
        Say "`n[2/5] Cleaning up files from earlier fixers"
        Save-Backup $bk
        Clear-OldMods $bk
        Say "`n[3/5] Fixing the executable"
        Repair-Executable $bk
        Say "`n[4/5] Installing the 60 FPS cap and mods"
        foreach ($rel in $plan.Keys) { Write-GameFile $bk $rel $plan[$rel] }
        Say "  installed $($plan.Count) files"
        foreach ($rel in $mine.Keys) {
            # settings of a mod that is no longer selected
            if ((Test-Known $previous $rel) -and -not $plan.Contains($rel)) { continue }
            [void][IO.Directory]::CreateDirectory((Split-Path -Parent "$Game\$rel"))
            [IO.File]::WriteAllBytes("$Game\$rel", $mine[$rel])
            Say "  kept your $rel"
        }
        Say "`n[5/5] Finishing"
        $bk.Options = [ordered]@{ minimal = $Basic; extras = @($Chosen | Where-Object { $_ }) }
        Save-Backup $bk
    } catch {
        $why = $_.Exception.Message
        if ($_.Exception -is [UnauthorizedAccessException] -or $_.Exception.InnerException -is [UnauthorizedAccessException]) {
            $why = "Windows wouldn't allow changes in $Game. Antivirus may have blocked a file, or the folder needs administrator rights."
        }
        Say "`nSomething failed, putting the original files back"
        Restore-Backup $bk
        throw "$why`n`nThe original game files were put back."
    }
    Say "`nDone! Start Manhunt from Steam."
}

function Invoke-Undo([string]$Game) {
    $Game = $Game.TrimEnd('\')
    Assert-Ready $Game
    $bk = Open-Backup $Game
    if (-not $bk.Exists) { throw "Nothing to undo: no backup found in $($bk.Root)." }
    Say "Restoring files from $($bk.Root)"
    Restore-Backup $bk
    Say "`nDone. The original files are back."
}

# State: none | ok | broken (the fix ran, but something changed since)
function Get-FixStatus([string]$Game) {
    $st = @{ State = 'none'; When = ''; Minimal = $false; Extras = @(); Why = '' }
    if (-not (Test-GameDir $Game)) { return $st }
    $bk = Open-Backup $Game.TrimEnd('\')
    if (-not $bk.Exists) { return $st }
    $st.State = 'ok'
    $st.When = $bk.Created
    if (-not $bk.Options) { $st.State = 'broken'; $st.Why = 'The last run did not finish.'; return $st }
    $st.Minimal = [bool]$bk.Options.minimal
    $st.Extras = @($bk.Options.extras)
    $need = @('manhunt.exe', 'd3d8.dll', 'd3d8.ini')
    if (-not $st.Minimal) { $need += 'ddraw.dll', 'scripts\Manhunt.WidescreenFix.asi', 'scripts\AudioFix.asi' }
    $missing = @($need | Where-Object { -not (Test-Path -LiteralPath "$Game\$_") })
    if ($missing) { $st.State = 'broken'; $st.Why = 'Missing: ' + ($missing -join ', ') + '.' }
    elseif ($bk.ExeHash -ne (Get-FileHash -LiteralPath "$Game\manhunt.exe" -Algorithm SHA1).Hash) {
        $st.State = 'broken'; $st.Why = 'Steam replaced manhunt.exe (an update or file check).'
    }
    return $st
}

function Write-Report([string]$Game) {
    $out = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'manhunt_report.txt'
    $l = New-Object System.Collections.Generic.List[string]
    $l.Add("$($script:AppName) (Windows) report  $(Get-Date -Format s)")
    $os = Get-CimInstance Win32_OperatingSystem
    $l.Add("os: $($os.Caption) $($os.Version)")
    foreach ($g in Get-CimInstance Win32_VideoController) { $l.Add("gpu: $($g.Name) $($g.DriverVersion)") }
    $l.Add("game dir: $Game")
    if (Test-GameDir $Game) {
        $st = Get-FixStatus $Game
        $l.Add("fix: $($st.State) $($st.Why)")
        $l.Add("`n== game root ==")
        foreach ($f in Get-ChildItem -LiteralPath $Game -Force) { $l.Add(('  {0,-40} {1}' -f $f.Name, $f.Length)) }
        if (Test-Path -LiteralPath "$Game\scripts") {
            $l.Add('== scripts ==')
            foreach ($f in Get-ChildItem -LiteralPath "$Game\scripts" -Force) { $l.Add(('  {0,-40} {1}' -f $f.Name, $f.Length)) }
        }
        $l.Add("`n== executables ==")
        foreach ($n in 'manhunt.exe', 'testapp.exe', 'manhunt.exe.backup') {
            if (-not (Test-Path -LiteralPath "$Game\$n")) { $l.Add("${n}: missing"); continue }
            $l.Add("${n}: sha1 $((Get-FileHash -LiteralPath "$Game\$n" -Algorithm SHA1).Hash)")
            try { $l.Add(('  DllCharacteristics = 0x{0:x4}' -f (Get-PeFlags ([IO.File]::ReadAllBytes("$Game\$n"))).Flags)) }
            catch { $l.Add("  $($_.Exception.Message)") }
        }
        foreach ($n in 'd3d8.ini', 'scripts\Manhunt.WidescreenFix.ini', "$($script:BackupName)\manifest.json") {
            if (Test-Path -LiteralPath "$Game\$n") { $l.Add("`n== $n =="); $l.Add([IO.File]::ReadAllText("$Game\$n")) }
        }
    }
    [IO.File]::WriteAllLines($out, $l)
    Say "Report written to $out"
    return $out
}

# ---------------------------------------------------------------------------
# icon + shortcuts
# ---------------------------------------------------------------------------

function New-IconFile([string]$Path) {
    Add-Type -AssemblyName System.Drawing
    $bmp = New-Object Drawing.Bitmap 256, 256
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = 'AntiAlias'
    $g.Clear([Drawing.Color]::FromArgb(18, 18, 20))
    $red = [Drawing.Color]::FromArgb(200, 38, 38)
    $g.DrawEllipse((New-Object Drawing.Pen $red, 20), 52, 52, 152, 152)
    $cross = New-Object Drawing.Pen $red, 14
    foreach ($q in @(@(128, 20, 128, 92), @(128, 164, 128, 236), @(20, 128, 92, 128), @(164, 128, 236, 128))) {
        $g.DrawLine($cross, $q[0], $q[1], $q[2], $q[3])
    }
    $g.FillEllipse([Drawing.Brushes]::White, 116, 116, 24, 24)
    $ms = New-Object IO.MemoryStream
    $bmp.Save($ms, [Drawing.Imaging.ImageFormat]::Png)
    $g.Dispose(); $bmp.Dispose()
    $png = $ms.ToArray()
    # An .ico holding one 256x256 PNG
    [byte[]]$head = 0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 1, 0, 32, 0
    [IO.File]::WriteAllBytes($Path, [byte[]]($head + [BitConverter]::GetBytes([int]$png.Length) + [BitConverter]::GetBytes([int]22) + $png))
}

function Install-Shortcuts {
    $icon = Join-Path (Split-Path -Parent $script:AppFile) 'manhunt1-fix.ico'
    New-IconFile $icon
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in 'Programs', 'DesktopDirectory') {
        $link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($folder)) "$($script:AppName).lnk"))
        $link.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        $link.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$($script:AppFile)`""
        $link.WindowStyle = 7
        $link.IconLocation = $icon
        $link.Description = 'Get the Steam version of Manhunt running on Windows'
        $link.Save()
        Say "Shortcut: $($link.FullName)"
    }
}

# ---------------------------------------------------------------------------
# app window (WPF)
# ---------------------------------------------------------------------------

$script:Xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Manhunt 1 FIX" Width="780" SizeToContent="Height" ResizeMode="CanMinimize"
        WindowStartupLocation="CenterScreen" WindowStyle="None" Background="#121214"
        BorderBrush="#34343A" BorderThickness="1" FontFamily="Segoe UI" FontSize="14"
        Foreground="#ECECEE" UseLayoutRounding="True">
  <WindowChrome.WindowChrome>
    <WindowChrome CaptionHeight="44" ResizeBorderThickness="0" GlassFrameThickness="0" CornerRadius="0"/>
  </WindowChrome.WindowChrome>
  <Window.Resources>
    <Style x:Key="Focus"><Setter Property="Control.Template"><Setter.Value><ControlTemplate>
      <Rectangle Stroke="#FFFFFF" StrokeThickness="2" Margin="-3"/>
    </ControlTemplate></Setter.Value></Setter></Style>
    <Style TargetType="Button">
      <Setter Property="Background" Value="#232328"/>
      <Setter Property="Foreground" Value="#ECECEE"/>
      <Setter Property="Padding" Value="14,8"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="FocusVisualStyle" Value="{StaticResource Focus}"/>
      <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="Button">
        <Border x:Name="b" Background="{TemplateBinding Background}" CornerRadius="3" Padding="{TemplateBinding Padding}">
          <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
        </Border>
        <ControlTemplate.Triggers>
          <Trigger Property="IsMouseOver" Value="True"><Setter TargetName="b" Property="Opacity" Value="0.85"/></Trigger>
          <Trigger Property="IsPressed" Value="True"><Setter TargetName="b" Property="Opacity" Value="0.7"/></Trigger>
          <Trigger Property="IsEnabled" Value="False"><Setter TargetName="b" Property="Opacity" Value="0.35"/></Trigger>
        </ControlTemplate.Triggers>
      </ControlTemplate></Setter.Value></Setter>
    </Style>
    <Style x:Key="Flat" TargetType="Button" BasedOn="{StaticResource {x:Type Button}}">
      <Setter Property="Background" Value="Transparent"/>
      <Setter Property="Foreground" Value="#B4B4BC"/>
      <Setter Property="Padding" Value="8,6"/>
      <Setter Property="FontSize" Value="13"/>
    </Style>
    <Style TargetType="CheckBox">
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Margin" Value="0,0,0,12"/>
      <Setter Property="FocusVisualStyle" Value="{StaticResource Focus}"/>
      <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="CheckBox">
        <Grid Background="Transparent">
          <Grid.ColumnDefinitions><ColumnDefinition/><ColumnDefinition Width="Auto"/></Grid.ColumnDefinitions>
          <StackPanel>
            <TextBlock Text="{TemplateBinding Content}" Foreground="#ECECEE"/>
            <TextBlock Text="{TemplateBinding Tag}" Foreground="#9A9AA3" FontSize="12.5"/>
          </StackPanel>
          <Border x:Name="track" Grid.Column="1" Width="42" Height="22" CornerRadius="11" Background="#3A3A41" VerticalAlignment="Center">
            <Ellipse x:Name="knob" Width="16" Height="16" Fill="#ECECEE" HorizontalAlignment="Left" Margin="3,0"/>
          </Border>
        </Grid>
        <ControlTemplate.Triggers>
          <Trigger Property="IsChecked" Value="True">
            <Setter TargetName="track" Property="Background" Value="#C82626"/>
            <Setter TargetName="knob" Property="HorizontalAlignment" Value="Right"/>
          </Trigger>
          <Trigger Property="IsEnabled" Value="False"><Setter Property="Opacity" Value="0.45"/></Trigger>
        </ControlTemplate.Triggers>
      </ControlTemplate></Setter.Value></Setter>
    </Style>
  </Window.Resources>
  <StackPanel>
    <DockPanel Height="44" LastChildFill="False">
      <TextBlock Text="Manhunt 1 FIX" Margin="28,0,0,0" VerticalAlignment="Center" Foreground="#B4B4BC"/>
      <Button x:Name="CloseBtn" DockPanel.Dock="Right" Style="{StaticResource Flat}" Width="46" FontFamily="Segoe MDL2 Assets" FontSize="10"
              Content="&#xE8BB;" AutomationProperties.Name="Close" WindowChrome.IsHitTestVisibleInChrome="True"/>
      <Button x:Name="MinBtn" DockPanel.Dock="Right" Style="{StaticResource Flat}" Width="46" FontFamily="Segoe MDL2 Assets" FontSize="10"
              Content="&#xE921;" AutomationProperties.Name="Minimize" WindowChrome.IsHitTestVisibleInChrome="True"/>
    </DockPanel>

    <StackPanel Margin="28,12,28,20">
      <TextBlock x:Name="Headline" FontSize="34" FontWeight="SemiBold" TextWrapping="Wrap"/>
      <TextBlock x:Name="SubText" Foreground="#B4B4BC" FontSize="15" TextWrapping="Wrap" Margin="0,4,0,0"/>

      <DockPanel Margin="0,20,0,0">
        <Button x:Name="FolderBtn" DockPanel.Dock="Right" Content="Change folder" Margin="12,0,0,0"/>
        <Border Background="#1B1B1F" CornerRadius="3" Padding="12,8">
          <TextBlock x:Name="PathText" Foreground="#B4B4BC" TextTrimming="CharacterEllipsis" VerticalAlignment="Center"/>
        </Border>
      </DockPanel>

      <Border Background="#1B1B1F" CornerRadius="3" Padding="18,16,18,4" Margin="0,12,0,0">
        <StackPanel x:Name="OptionsPanel">
          <CheckBox x:Name="ModsChk" IsChecked="True" Content="Widescreen and audio fix" Tag="Correct picture on wide screens, no endlessly looping sounds. Recommended."/>
          <CheckBox x:Name="FrontendChk" Content="HD menu textures" Tag="Sharper 1920x1080 menu and title screens. 8 MB download."/>
          <CheckBox x:Name="ModelsChk" Content="Fixed rat and crow models" Tag="Stops the animals from showing up pitch black."/>
          <CheckBox x:Name="CashChk" Content="PS2 Cash texture" Tag="The player texture from the PS2 version."/>
        </StackPanel>
      </Border>
      <TextBlock Foreground="#9A9AA3" FontSize="12.5" Margin="0,10,0,0" TextWrapping="Wrap"
                 Text="Always included: the working executable and a 60 FPS cap, which keeps gates and enemy AI from breaking."/>

      <Grid Margin="0,20,0,0">
        <Grid.ColumnDefinitions><ColumnDefinition Width="2*"/><ColumnDefinition Width="12"/><ColumnDefinition/></Grid.ColumnDefinitions>
        <Button x:Name="FixBtn" Background="#C82626" Foreground="White" FontSize="18" FontWeight="SemiBold" Height="54" IsDefault="True"/>
        <Button x:Name="PlayBtn" Grid.Column="2" FontSize="18" FontWeight="SemiBold" Height="54" Content="Play"/>
      </Grid>
      <ProgressBar x:Name="Bar" Height="4" Maximum="5" Margin="0,12,0,0" Background="#232328" Foreground="#C82626" BorderThickness="0" Visibility="Hidden"/>
      <TextBlock x:Name="StepText" Foreground="#B4B4BC" FontSize="13" Margin="0,6,0,0" MinHeight="18" TextWrapping="Wrap"/>

      <StackPanel Orientation="Horizontal" Margin="-8,6,0,0">
        <Button x:Name="UndoBtn" Style="{StaticResource Flat}" Content="Undo fix"/>
        <Button x:Name="ReportBtn" Style="{StaticResource Flat}" Content="Troubleshooting report"/>
        <Button x:Name="LogBtn" Style="{StaticResource Flat}" Content="Show details"/>
      </StackPanel>
      <TextBox x:Name="LogBox" Visibility="Collapsed" Height="170" Margin="0,8,0,0" Padding="10" IsReadOnly="True" TextWrapping="Wrap"
               VerticalScrollBarVisibility="Auto" Background="#0C0C0E" Foreground="#C8C8CE" BorderThickness="0" FontFamily="Consolas" FontSize="12.5"/>
    </StackPanel>
  </StackPanel>
</Window>
'@

function Update-Window([switch]$LoadOptions) {
    $ui = $script:Ui
    $ok = Test-GameDir $script:Game
    $st = Get-FixStatus $script:Game
    $script:Installed = $st.State -ne 'none'
    if ($script:Game) { $ui.PathText.Text = $script:Game } else { $ui.PathText.Text = 'No game folder selected' }
    $ui.PathText.ToolTip = $ui.PathText.Text
    $ui.FixBtn.Content = 'Fix Manhunt'
    if (-not $script:Game) {
        $ui.Headline.Text = 'Manhunt not found'
        $ui.SubText.Text = "It isn't in your Steam library on this PC. Install it in Steam first, or choose the game folder."
    } elseif (-not $ok) {
        $ui.Headline.Text = 'Wrong folder'
        $ui.SubText.Text = "That folder isn't a Manhunt install. Choose the one that contains manhunt.exe."
    } elseif ($st.State -eq 'ok') {
        $ui.Headline.Text = 'Fixed. Ready to play.'
        $ui.SubText.Text = "Installed $($st.When). Changed an option? Apply the fix again."
        $ui.FixBtn.Content = 'Apply again'
    } elseif ($st.State -eq 'broken') {
        $ui.Headline.Text = 'The fix needs repairing'
        $ui.SubText.Text = "$($st.Why) Apply the fix again to repair it."
        $ui.FixBtn.Content = 'Repair fix'
    } else {
        $ui.Headline.Text = 'Ready to fix'
        $ui.SubText.Text = 'Manhunt was found. Pick your options and press Fix Manhunt.'
    }
    if ($LoadOptions -and $script:Installed) {
        $ui.ModsChk.IsChecked = -not $st.Minimal
        $ui.FrontendChk.IsChecked = $st.Extras -contains 'frontend'
        $ui.ModelsChk.IsChecked = $st.Extras -contains 'models'
        $ui.CashChk.IsChecked = $st.Extras -contains 'cash'
    }
    # the red button is whatever comes next
    if ($st.State -eq 'ok') { $ui.PlayBtn.Background = '#C82626'; $ui.FixBtn.Background = '#232328' }
    else { $ui.PlayBtn.Background = '#232328'; $ui.FixBtn.Background = '#C82626' }
    $idle = -not $script:Job
    $ui.FixBtn.IsEnabled = $ok -and $idle
    $ui.PlayBtn.IsEnabled = $ok -and $idle
    $ui.UndoBtn.IsEnabled = $ok -and $idle -and $script:Installed
    $ui.FolderBtn.IsEnabled = $idle
    $ui.ReportBtn.IsEnabled = $idle
    $ui.OptionsPanel.IsEnabled = $idle
}

function Show-Log([bool]$Open) {
    if ($Open) { $script:Ui.LogBox.Visibility = 'Visible'; $script:Ui.LogBtn.Content = 'Hide details' }
    else { $script:Ui.LogBox.Visibility = 'Collapsed'; $script:Ui.LogBtn.Content = 'Show details' }
}

# Runs one of the actions above on a background thread, so the window stays responsive.
function Start-Work([string]$Text, [string]$Action, [object[]]$Arguments, [string]$DoneText) {
    $queue = New-Object System.Collections.Concurrent.ConcurrentQueue[string]
    $ps = [PowerShell]::Create()
    [void]$ps.AddScript({
            param($File, $Queue, $Action, $Arguments)
            . $File -LibraryOnly
            $script:Sink = $Queue
            & $Action @Arguments
        }).AddArgument($script:AppFile).AddArgument($queue).AddArgument($Action).AddArgument($Arguments)
    $script:Job = @{ Shell = $ps; Handle = $ps.BeginInvoke(); Queue = $queue; Action = $Action; Done = $DoneText }
    $script:Ui.LogBox.Clear()
    $script:Ui.StepText.Text = $Text
    $script:Ui.Bar.Value = 0
    $script:Ui.Bar.IsIndeterminate = $Action -ne 'Invoke-Fix'
    $script:Ui.Bar.Visibility = 'Visible'
    Update-Window
}

function Step-Work {
    $job = $script:Job
    if (-not $job) { return }
    $finished = $job.Handle.IsCompleted     # read first, so no line is lost
    $line = $null
    while ($job.Queue.TryDequeue([ref]$line)) {
        $script:Ui.LogBox.AppendText("$line`r`n")
        $m = [regex]::Match($line, '^\s*\[(\d)/5\]\s*(.+)$')
        if ($m.Success) {
            $script:Ui.Bar.Value = [int]$m.Groups[1].Value - 0.5
            $script:Ui.StepText.Text = $m.Groups[2].Value
        } elseif ($line.StartsWith('  downloading')) { $script:Ui.StepText.Text = $line.Trim() }
    }
    $script:Ui.LogBox.ScrollToEnd()
    if (-not $finished) { return }

    $script:Job = $null
    $script:Ui.Bar.IsIndeterminate = $false
    $script:Ui.Bar.Visibility = 'Hidden'
    $problem = $null
    $result = $null
    try { $result = @($job.Shell.EndInvoke($job.Handle))[-1] }
    catch {
        $e = $_.Exception
        while ($e.InnerException) { $e = $e.InnerException }
        $problem = $e.Message
    }
    $job.Shell.Dispose()
    Update-Window
    if ($problem) {
        $script:Ui.LogBox.AppendText("`r`nERROR: $problem`r`n")
        $script:Ui.StepText.Text = $problem
        Show-Log $true
    } else {
        $script:Ui.StepText.Text = $job.Done
        if ($job.Action -eq 'Write-Report') {
            $script:Ui.StepText.Text = "Report saved to $result"
            Start-Process notepad.exe -ArgumentList "`"$result`""
        }
    }
}

function New-Window([string]$StartDir, [string]$Cache) {
    Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase, System.Windows.Forms
    $win = [Windows.Markup.XamlReader]::Parse($script:Xaml)
    $script:Ui = @{ Window = $win }
    foreach ($n in 'Headline', 'SubText', 'PathText', 'FolderBtn', 'OptionsPanel', 'ModsChk', 'FrontendChk', 'ModelsChk',
        'CashChk', 'FixBtn', 'PlayBtn', 'Bar', 'StepText', 'UndoBtn', 'ReportBtn', 'LogBtn', 'LogBox', 'CloseBtn', 'MinBtn') {
        $script:Ui[$n] = $win.FindName($n)
    }
    $script:Job = $null
    $script:Cache = $Cache
    if ($StartDir) { $script:Game = $StartDir } else { $script:Game = Find-GameDir }
    $icon = Join-Path (Split-Path -Parent $script:AppFile) 'manhunt1-fix.ico'
    if (Test-Path -LiteralPath $icon) { $win.Icon = [Windows.Media.Imaging.BitmapFrame]::Create([Uri]$icon) }

    $script:Ui.FixBtn.Add_Click({
            $chosen = @()
            if ($script:Ui.FrontendChk.IsChecked) { $chosen += 'frontend' }
            if ($script:Ui.ModelsChk.IsChecked) { $chosen += 'models' }
            if ($script:Ui.CashChk.IsChecked) { $chosen += 'cash' }
            $basic = -not $script:Ui.ModsChk.IsChecked
            Start-Work 'Starting' 'Invoke-Fix' @($script:Game, $basic, $chosen, $script:Cache) 'All done. Press Play to start Manhunt.'
        })
    $script:Ui.PlayBtn.Add_Click({
            try { Start-Game $script:Game; $script:Ui.StepText.Text = 'Starting Manhunt...' }
            catch { $script:Ui.StepText.Text = "Couldn't start the game: $($_.Exception.Message)" }
        })
    $script:Ui.UndoBtn.Add_Click({
            $answer = [Windows.MessageBox]::Show($script:Ui.Window, 'Undo the fix and put the original files back?', $script:AppName, 'YesNo', 'Question')
            if ($answer -eq 'Yes') { Start-Work 'Undoing the fix' 'Invoke-Undo' @($script:Game) 'The original files are back.' }
        })
    $script:Ui.ReportBtn.Add_Click({ Start-Work 'Writing the report' 'Write-Report' @($script:Game) '' })
    $script:Ui.LogBtn.Add_Click({ Show-Log ($script:Ui.LogBox.Visibility -ne 'Visible') })
    $script:Ui.FolderBtn.Add_Click({
            $dlg = New-Object Windows.Forms.FolderBrowserDialog
            $dlg.Description = 'Choose the folder that contains manhunt.exe'
            if ($script:Game) { $dlg.SelectedPath = $script:Game }
            if ($dlg.ShowDialog() -eq 'OK') { 
                $script:Game = $dlg.SelectedPath
                $script:Ui.StepText.Text = ''
                Update-Window -LoadOptions
            }
        })
    $script:Ui.MinBtn.Add_Click({ $script:Ui.Window.WindowState = 'Minimized' })
    $script:Ui.CloseBtn.Add_Click({ $script:Ui.Window.Close() })
    $win.Add_Closing({
            # Closing halfway through would leave the game folder half changed.
            if ($script:Job) { $_.Cancel = $true; $script:Ui.StepText.Text = 'Please wait for this to finish first.' }
        })
    $script:Timer = New-Object Windows.Threading.DispatcherTimer
    $script:Timer.Interval = [TimeSpan]::FromMilliseconds(100)
    $script:Timer.Add_Tick({ Step-Work })
    $script:Timer.Start()
    Update-Window -LoadOptions
    return $win
}

# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

if ($LibraryOnly) { return }

# "-File script.ps1 -Extras a,b" arrives as one string
$Extras = @($Extras | ForEach-Object { $_.Split(',') } | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ })

if (-not ($Cli -or $Minimal -or $Restore -or $Report -or $InstallShortcut)) {
    [void](New-Window $GameDir $CacheDir).ShowDialog()
    return
}
try {
    if ($InstallShortcut) { Install-Shortcuts; return }
    if (-not $GameDir) { $GameDir = Find-GameDir }
    if ($Report) { [void](Write-Report $GameDir) }
    elseif ($Restore) { Invoke-Undo $GameDir }
    else { Invoke-Fix $GameDir ([bool]$Minimal) $Extras $CacheDir }
} catch {
    Write-Host "`nERROR: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
