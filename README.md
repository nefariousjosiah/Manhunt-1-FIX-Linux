# Manhunt 1 FIX (Linux)

**Play the Steam version of Manhunt (2004) on Steam Deck, Steam Machine and Linux.**

The well-known Windows fixer for Manhunt patches the game, but under Proton the patched game won't even boot. This tool applies the same core fixes in a way Proton actually loads, through a simple app with one big **Fix Manhunt** button.

Tested on Steam Machine and Steam Deck.

![Manhunt 1 FIX (Linux)](docs/screenshot.png)

---

## Contents

- [Quick install (one command)](#quick-install-one-command)
- [Manual install](#manual-install)
- [Using the app](#using-the-app)
- [What it fixes](#what-it-fixes)
- [Why the Windows fixer breaks on Linux](#why-the-windows-fixer-breaks-on-linux)
- [How this fix works](#how-this-fix-works)
- [Exactly what gets changed](#exactly-what-gets-changed)
- [Undoing the fix](#undoing-the-fix)
- [Troubleshooting](#troubleshooting)
- [Terminal mode](#terminal-mode)
- [FAQ](#faq)
- [Credits](#credits)
- [License](#license)

---

## Quick install (one command)

1. Switch to **Desktop Mode** (Steam button → Power → Switch to Desktop).
2. Make sure Manhunt is installed in Steam, then **start it once and quit**. This creates the game's Proton setup. If it crashes or shows a black screen, that's fine.
3. Open **Konsole** (the terminal; it's in the application menu under System), paste this and press Enter:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/install.sh | bash
   ```

4. The app opens. Click **Fix Manhunt**, then **Play Manhunt**.

The installer puts the app in `~/.local/share/manhunt1-fix-linux/` and adds **Manhunt 1 FIX (Linux)** to your application menu (under Games) and to your desktop. It doesn't need a root password and touches nothing outside your home folder.

After fixing you can go back to Game Mode and play Manhunt as normal. You only need the app again to undo, change options or re-apply after Steam updates or verifies the game files.

## Manual install

Prefer not to pipe a script into bash? Download [`manhunt1_fix_linux.py`](manhunt1_fix_linux.py) (click it, then the download button) and run:

```sh
python3 ~/Downloads/manhunt1_fix_linux.py
```

To add it to the application menu as well:

```sh
python3 ~/Downloads/manhunt1_fix_linux.py --install-shortcut
```

There's nothing to install besides the one file. It uses the Python 3 that ships with SteamOS and most Linux distributions.

## Using the app

The **Status** panel tells you what's going on:

| Status | Meaning |
|---|---|
| ✔ Manhunt found | Your Manhunt folder was detected automatically (any Steam library, including SD cards and Flatpak Steam). If not, use **Choose game folder…**. |
| ✔ Proton is set up | Manhunt has been started at least once, so its Proton prefix exists. If you see ● instead, press **Play Manhunt** once, quit the game, then come back. The app notices when it's ready. |
| ✔ Fix installed | The fix is in place. You're ready to play. |

Buttons:

- **Fix Manhunt / Re-apply fix**: applies the fix. Safe to press again, for example after Steam verifies the game files.
- **Play Manhunt**: starts the game through Steam.
- **Options**: choose the widescreen + audio fixes (on by default) and the optional extras.
- **Undo fix**: puts every file back exactly as it was.
- **Troubleshooting report**: saves a report you can share if something goes wrong.
- **Details**: shows the full log of what the app did.

If your system has no `tkinter`, the app uses simple KDE/GNOME pop-up dialogs instead (`kdialog` or `zenity`). It runs in the terminal only as a last resort.

## What it fixes

| Problem | Fixed by |
|---|---|
| **Game won't start** (the Steam `manhunt.exe` crashes) | Using the working executable Steam also ships (`testapp.exe`) and clearing its ASLR/DEP header flags |
| **Gate glitch**: gates and doors that won't open, enemies bugging out, broken physics | A **60 FPS cap**. Manhunt's game logic is tied to frame rate and breaks above 60 FPS |
| **Stretched picture** on 16:9 / 16:10 screens | Widescreen Fix by Fire_Head |
| **Sounds and music looping** forever | AudioFix by ermaccer |
| **Leftovers from the Windows fixer** that stop the game booting under Proton | Cleaned up automatically (moved to a backup, not deleted) |

Optional extras (off by default, under **Options**):

| Extra | What it does |
|---|---|
| Widescreen menu textures | Sharper 1920×1080 menu and title screens (8 MB download) |
| Fixed rat & crow models | Fixes animals that render pitch black |
| PS2 player texture | Uses the PS2 version's texture for Cash |

What it deliberately leaves out: Discord Rich Presence, PluginMH (debug menu) and MHP (renderer replacement). None of them are needed to play, and MHP hooks the renderer, which is exactly the kind of mod that misbehaves under Proton. If you install them yourself later, **Fix Manhunt** moves them into the backup so you start from a clean state.

## Why the Windows fixer breaks on Linux

[Manhunt.Fixer](https://github.com/ermaccer/Manhunt.Fixer) by ermaccer is a good tool and it's what made Manhunt playable on modern Windows. But it was built for Windows, and several things it does work against how Proton (Wine + DXVK) loads a game. Proton is the compatibility layer that runs Windows games on SteamOS. On a Steam Deck or Steam Machine the result is that **the fixer reports "patched" and the game then won't boot.**

### 1. The `d3d8.dll` wrapper replaces Proton's graphics layer (the main reason it won't boot)

Manhunt uses Direct3D 8. To cap the frame rate at 60, the Windows fixer drops ThirteenAG's `d3d8.dll` wrapper (plus `d3d8.ini` with `FPSLimit=60`) into the game folder.

On Linux, Proton translates Direct3D 8 to Vulkan with **DXVK**, and it tells Wine to use a "native" `d3d8.dll` for that. Wine looks for native DLLs **in the game folder first**. So instead of loading DXVK directly, the game loads the Windows wrapper. The wrapper then:

- hooks `LoadLibrary` and `GetProcAddress` in every module loaded into the game, and
- loads the "real" `d3d8.dll` from the system folder, which under Proton is DXVK,

so every graphics call goes through a Windows-only shim stacked on top of DXVK. That layering is what stops the game from starting. Taking the wrapper out and moving the 60 FPS cap into DXVK itself is the change that makes the game boot on Steam Deck and Steam Machine.

### 2. The widescreen and audio fixes are silently ignored

The fixer installs Ultimate ASI Loader as `ddraw.dll`, which loads `Manhunt.WidescreenFix.asi` and `AudioFix.asi`. On Windows the game picks up `ddraw.dll` from its own folder.

Wine doesn't: for `ddraw.dll` it uses its own **built-in** version unless told otherwise. So under Proton the ASI loader never runs, and neither do the widescreen or audio fixes, even when the game does boot.

### 3. Old files are never cleaned up

Before installing, the fixer is meant to delete files from earlier runs and other mods (`d3d8.dll`, old `.asi` plugins and so on). The loop that does this computes its length as `sizeof(element) / sizeof(array)` instead of the other way round, which is **0**, so it never runs. Some entries in that list are also missing commas, so they'd never match anyway. Running the fixer again, or after other mods, piles new files on top of old ones.

### 4. AudioFix ends up in the wrong place

After unzipping, the fixer means to move `AudioFix.asi` into the `scripts` folder. The check is inverted: it only moves the file if one **already exists** at the destination, and a move onto an existing file fails. So `AudioFix.asi` always stays in the game root, and repeated runs can leave copies in more than one place.

### 5. It's a Windows program

On SteamOS you have to run the fixer itself through Wine/Proton. Its "Locate Steam" button reads the Steam path from the Windows registry, which inside Wine doesn't point at your real Linux Steam library. You end up browsing to the game folder through Wine's `Z:` drive by hand.

## How this fix works

This tool runs natively on Linux (Python 3, no Wine needed) and does the same job the Proton way:

1. **Finds the game.** It reads Steam's `libraryfolders.vdf` and `appmanifest_12130.acf` from every Steam library (internal storage, SD card, Flatpak Steam), and finds Manhunt's Proton prefix in `steamapps/compatdata/12130/pfx`.
2. **Downloads first.** All mods are downloaded before anything is touched. If the internet drops, your game folder stays exactly as it was.
3. **Cleans up.** Old mod files (the `d3d8.dll` wrapper, old ASI loaders, `.asi` plugins, the fixer's `temp` folders) are **moved into a backup folder**, not deleted.
4. **Fixes the executable.** It copies Steam's working `testapp.exe` over `manhunt.exe` (the original is backed up), then clears the `DYNAMIC_BASE` (ASLR) and `NX_COMPAT` (DEP) flags. Unlike the Windows fixer, which writes to a fixed file offset, it reads the PE header to find the right spot, so it can't corrupt a different build.
5. **Caps the frame rate in DXVK.** It writes a `dxvk.conf` next to the game containing `d3d9.maxFrameRate = 60`. DXVK implements Direct3D 8 on top of its Direct3D 9 code, so this caps Manhunt at 60 FPS with no wrapper DLL. This is what fixes the gate glitch.
6. **Installs the fixes.** Ultimate ASI Loader as `ddraw.dll`, plus `scripts/Manhunt.WidescreenFix.asi`, `.ini` and `scripts/AudioFix.asi`, each downloaded from its author's GitHub release.
7. **Tells Wine to load the ASI loader.** It adds `"ddraw"="native,builtin"` to `HKCU\Software\Wine\DllOverrides` in Manhunt's own prefix (`user.reg`). Wine then loads the game folder's `ddraw.dll`. This prefix belongs only to Manhunt, so no other game is affected, and you don't need any Steam launch options.
8. **Records everything** in a manifest, so **Undo fix** can reverse it exactly.

Steam paths and file names are matched case-insensitively, because Linux filesystems care about upper/lower case and Windows games don't.

## Exactly what gets changed

In the Manhunt folder (`…/steamapps/common/Manhunt/`):

| File | Change |
|---|---|
| `manhunt.exe` | Replaced with a copy of `testapp.exe`, with ASLR/DEP flags cleared (original backed up) |
| `dxvk.conf` | Added: 60 FPS cap |
| `ddraw.dll` | Added: Ultimate ASI Loader |
| `scripts/Manhunt.WidescreenFix.asi`, `.ini` | Added: widescreen fix |
| `scripts/AudioFix.asi` | Added: audio looping fix |
| `d3d8.dll`, `d3d8.ini`, stray `*.asi`, `temp/`… | Moved into the backup (left over from other fixers) |
| `levels/…`, `pictures/…` | Only if you picked an extra (originals backed up) |
| `_linux_fix_backup/` | Backup folder and manifest used by **Undo fix** |

In Manhunt's Proton prefix (`…/steamapps/compatdata/12130/pfx/user.reg`): one DLL override, `ddraw = native,builtin`.

Nothing else on your system is touched.

## Undoing the fix

Click **Undo fix** (or run with `--restore`). Every replaced file is put back, every added file is removed, the Wine override is reverted and the backup folder is deleted. The game folder ends up byte-for-byte as it was before the first fix.

You can also reset everything through Steam: Manhunt → Properties → Installed Files → **Verify integrity of game files**.

## Troubleshooting

**The app says Manhunt wasn't found.** Install Manhunt in Steam first, or click **Choose game folder…** and pick the folder that contains `manhunt.exe` (usually `~/.local/share/Steam/steamapps/common/Manhunt`).

**"Manhunt hasn't been started on this device yet".** Press **Play Manhunt**, wait for it to open (or crash or go black, that's fine), quit it, then press **Fix Manhunt**.

**"Manhunt is running. Quit the game first."** Close the game completely. In Game Mode, use the Steam button → Exit game.

**The game still doesn't boot.**

1. Open **Options**, untick *Widescreen fix + audio looping fix*, and press **Re-apply fix**. If the game now boots, one of the mods is the problem.
2. In Steam, open Manhunt → Properties → Launch Options, enter `PROTON_LOG=1 %command%`, and start the game once. This writes a Proton log to `~/steam-12130.log`.
3. Click **Troubleshooting report**. It saves `~/manhunt_report.txt` with the game folder layout, executable details, Wine DLL overrides and the end of the Proton log. Attach it to an [issue](https://github.com/nefariousjosiah/Manhunt-1-FIX-Linux/issues).
4. Remove `PROTON_LOG=1` from the launch options again afterwards.

**Steam updated or verified Manhunt and the problems came back.** Open the app and press **Re-apply fix**.

## Terminal mode

Everything in the app is also available from the command line:

```sh
python3 manhunt1_fix_linux.py --cli                        # apply the full fix
python3 manhunt1_fix_linux.py --cli --extras models,cash   # with extras: frontend, models, cash
python3 manhunt1_fix_linux.py --minimal                    # only the exe fix + 60 FPS cap, no mods
python3 manhunt1_fix_linux.py --restore                    # undo everything
python3 manhunt1_fix_linux.py --report                     # write ~/manhunt_report.txt
python3 manhunt1_fix_linux.py --install-shortcut           # add to the application menu
```

`--game-dir PATH` and `--prefix PATH` override the automatic detection, and `-y` skips the confirmation prompt.

## FAQ

**Do I need to set Steam launch options?**
No. The DLL override is written into Manhunt's Proton prefix. The only exception is a game that's never been started (no prefix yet) when you choose to fix it anyway. The app then copies `WINEDLLOVERRIDES="ddraw=n,b" %command%` to your clipboard to paste into Launch Options.

**Which Proton version should I use?**
The default one Steam picks. The 60 FPS cap relies on DXVK handling Direct3D 8, which every current Proton version does.

**Does this work on desktop Linux, not just SteamOS?**
It should: it supports native and Flatpak Steam and any library location. It's been tested on Steam Machine and Steam Deck.

**Which version of Manhunt is supported?**
The Steam version (app 12130). Manhunt 2 is a different game and isn't covered.

**Does it include any game files or mods?**
No. Every mod is downloaded from its author's own GitHub when you press Fix. This repository contains only the fixer itself.

## Credits

The fixes come from people who did the hard work years ago:

- **[Widescreen Fix](https://github.com/ThirteenAG/WidescreenFixesPack)** and widescreen frontend: Fire_Head, ThirteenAG
- **[Ultimate ASI Loader](https://github.com/ThirteenAG/Ultimate-ASI-Loader)**: ThirteenAG
- **[AudioFix](https://github.com/ermaccer/Manhunt.AudioFix)**, fixed models and the PS2 texture: ermaccer
- **[Manhunt.Fixer](https://github.com/ermaccer/Manhunt.Fixer)** by ermaccer, the original Windows fixer, which showed what Manhunt needs. This project contains none of its code.

## License

Manhunt 1 FIX (Linux) is released under the [MIT License](LICENSE). That covers this repository's own code only. The mods it downloads are their authors' work and stay under their own terms.

Manhunt 1 FIX (Linux) is a fan project by nefariousjosiah. It isn't affiliated with Rockstar Games, Take-Two, Valve or any of the authors above. Manhunt is a trademark of its respective owners.
