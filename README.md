# Manhunt 1 FIX (Windows & Linux)

Gets the Steam version of Manhunt (2004) working on Windows 10/11, Steam Deck, Steam Machine and Linux.

![Manhunt 1 FIX on Windows](docs/screenshot-windows.png)

## Install on Windows

1. Install Manhunt from Steam.
2. Open PowerShell or Command Prompt and paste:

```bat
powershell -c "irm https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/install.ps1 | iex"
```

3. Click **Fix Manhunt**.

**That's it: from now on, just open Manhunt from Steam like any other game.** The fix stays in the game, so you don't need this app to play.

It also adds a desktop and Start menu shortcut. Nothing else needs to be installed, and it doesn't need administrator rights.

## Install on Steam Deck and Linux

1. Go to Desktop Mode.
2. Launch Manhunt once from Steam and close it (crash or black screen is fine).
3. Open Konsole and paste:

```sh
curl -fsSL https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/install.sh | bash
```

4. Click **Fix Manhunt**.

**That's it: from now on, just open Manhunt from Steam like any other game**, in Game Mode too. You don't need this app to play.

If you'd rather not use the command, download `manhunt1_fix_linux.py` and run `python3 manhunt1_fix_linux.py`.

## What it fixes

- Game not starting
- The gate glitch (gates/doors not opening, broken AI) by capping the game at 60 FPS
- Stretched picture on widescreen
- Looping sounds and music

Optional extras: HD menu textures, fixed rat/crow models, PS2 Cash texture.

## Why the Windows fixer doesn't work on Linux

ermaccer's [Manhunt.Fixer](https://github.com/ermaccer/Manhunt.Fixer) works on Windows, but on a Deck it says "patched" and the game won't boot. The main reason is the `d3d8.dll` it adds for the 60 FPS cap. Proton loads it instead of DXVK, and the game won't start with it. On top of that, Wine ignores the `ddraw.dll` loader it installs, so the widescreen and audio fixes never load anyway.

So each system gets its own FPS cap here: the `d3d8.dll` wrapper on Windows, and DXVK's limiter (`dxvk.conf`) on Linux, where the fix also tells Proton to load the mod loader from the game folder. Both use the working exe Steam ships (`testapp.exe`).

## Undo

Click **Undo fix** and the original files go back.

If Steam updates or verifies the game, it puts its own `manhunt.exe` back but leaves the mods in place, so apply the fix again afterwards.

## If it still doesn't work

Click **Troubleshooting report** in the app and post the report in an [issue](https://github.com/nefariousjosiah/Manhunt-1-FIX-Linux/issues). It's saved as `manhunt_report.txt` in Documents on Windows, or in your home folder on Linux.

On Linux, first set Manhunt's launch options in Steam to `PROTON_LOG=1 %command%` and start the game once.

## Credits

- Widescreen Fix: Fire_Head and ThirteenAG
- Ultimate ASI Loader and d3d8 wrapper: ThirteenAG
- AudioFix, model fix and PS2 texture: ermaccer

All mods are downloaded from their authors' GitHub when you click Fix. None are included here.

## License

MIT for this repo's code. The downloaded mods belong to their authors. Not affiliated with Rockstar or Valve.
