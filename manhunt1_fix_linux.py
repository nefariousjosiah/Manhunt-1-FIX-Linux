#!/usr/bin/env python3
"""
Manhunt 1 FIX (Linux) - makes the Steam version of Manhunt (app 12130) run
properly under Proton: Steam Machine, Steam Deck and desktop Linux.

https://github.com/nefariousjosiah/Manhunt-1-FIX-Linux

Why the Windows "Manhunt.Fixer" fails under Proton
--------------------------------------------------
  * It installs a d3d8.dll wrapper in the game folder. Proton loads that ahead
    of DXVK, and the wrapper hooks every module's imports, which is fragile
    under Wine/DXVK. Result: the game doesn't boot.
  * Its ASI loader (ddraw.dll) is ignored, because Wine uses its own built-in
    ddraw unless told otherwise, so the widescreen/audio fixes never load.
  * A bug in it can leave a second copy of AudioFix.asi in the game root.

What this tool does
-------------------
  1. Moves old mod files (d3d8 wrapper, ASI loaders, *.asi plugins, leftover
     folders) into a backup, so it starts from a known state.
  2. Uses the working executable (testapp.exe -> manhunt.exe) and clears the
     ASLR/DEP header flags at the correct PE offset.
  3. Caps the game at 60 FPS with DXVK's own limiter (dxvk.conf). Above 60 FPS
     the enemy AI breaks.
  4. Installs Ultimate ASI Loader (as ddraw.dll), Widescreen Fix and AudioFix,
     downloaded from their authors' GitHub releases.
  5. Tells Wine to load that ddraw.dll, in the game's own Proton prefix (no
     Steam launch options needed).
  6. Optional extras: widescreen menu textures, fixed rat/crow models, PS2
     player texture.

Everything can be undone with "Undo all" / --restore.

Usage:
    python3 manhunt1_fix_linux.py                  # opens the app window
    python3 manhunt1_fix_linux.py --install-shortcut   # adds it to the app menu/desktop
  terminal mode:
    python3 manhunt1_fix_linux.py --cli            # full fix
    python3 manhunt1_fix_linux.py --minimal        # exe + 60 FPS cap only, no mods
    python3 manhunt1_fix_linux.py --extras frontend,models,cash
    python3 manhunt1_fix_linux.py --report         # write ~/manhunt_report.txt
    python3 manhunt1_fix_linux.py --restore        # undo everything
"""

import argparse
import base64
import datetime
import hashlib
import io
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib

APP_NAME = "Manhunt 1 FIX (Linux)"
APP_SLUG = "manhunt1-fix-linux"
REPO_URL = "https://github.com/nefariousjosiah/Manhunt-1-FIX-Linux"
APP_ID = "12130"
BACKUP_DIRNAME = "_linux_fix_backup"  # keep: earlier versions wrote this name
MANIFEST_NAME = "manifest.json"

URL_WIDESCREEN = ("https://github.com/ThirteenAG/WidescreenFixesPack/releases/"
                  "download/manhunt/Manhunt.WidescreenFix.zip")
URL_AUDIOFIX = ("https://github.com/ermaccer/Manhunt.AudioFix/releases/"
                "latest/download/AudioFix.zip")
URL_FRONTEND = ("https://github.com/ThirteenAG/WidescreenFixesPack/releases/"
                "download/manhunt/Manhunt.WidescreenFrontend.zip")
URL_GMODELS = "https://github.com/ermaccer/Manhunt.Fixer/raw/master/gmodels_fix.zip"
URL_PS2CASH = "https://github.com/ermaccer/Manhunt.Fixer/raw/master/ps2cash.zip"

# key -> (label, description, url)
EXTRAS = {
    "frontend": ("HD menu textures",
                 "Sharper 1920x1080 menu and title screens. 8 MB download.",
                 URL_FRONTEND),
    "models": ("Fixed rat and crow models",
               "Stops the animals from showing up pitch black.",
               URL_GMODELS),
    "cash": ("PS2 Cash texture",
             "The player texture from the PS2 version.",
             URL_PS2CASH),
}

DXVK_CONF = """# Written by Manhunt 1 FIX (Linux)
# Manhunt's AI and physics break above 60 FPS. DXVK (used by Proton for
# Direct3D 8) applies this cap; it replaces the old d3d8.dll wrapper.
d3d9.maxFrameRate = 60
"""

# Wine registry key (as written in user.reg) holding DLL load-order overrides.
REG_OVERRIDES = r"Software\\Wine\\DllOverrides"

# Files in the game root that come from mods/fixers, never from the game itself.
MOD_ROOT_FILES = [
    "d3d8.dll", "d3d8.ini", "d3d8.log",
    "dinput8.dll", "ddraw.dll",
    "MHP.ini", "PluginMH.ini", "Manhunt.WidescreenFix.ini",
    "dxvk.conf",
]
MOD_ROOT_DIRS = ["scripts", "temp", "Manhunt.WidescreenFrontend"]

LAUNCH_OPTIONS_FALLBACK = 'WINEDLLOVERRIDES="ddraw=n,b" %command%'
LAUNCH_OPTIONS_LOG = "PROTON_LOG=1 %command%"


class FixError(Exception):
    """A problem to show to the user (no traceback)."""


# --------------------------------------------------------------------------- #
# output: goes to the terminal, or to the app window's log
# --------------------------------------------------------------------------- #

_sink = None


def say(msg=""):
    if _sink:
        _sink(msg)
    else:
        print(msg, flush=True)


def warn(msg):
    say("  ! " + msg)


# --------------------------------------------------------------------------- #
# file helpers
# --------------------------------------------------------------------------- #


def ci_path(base, *parts):
    """Resolve base/parts case-insensitively (Linux filesystems are
    case-sensitive, Windows games are not). Returns the real path or None."""
    cur = base
    for part in parts:
        if not os.path.isdir(cur):
            return None
        # Always use the name as stored on disk, so backups/restores keep the
        # original spelling even on case-insensitive filesystems.
        entries = os.listdir(cur)
        if part in entries:
            cur = os.path.join(cur, part)
            continue
        low = part.lower()
        match = [e for e in entries if e.lower() == low]
        if not match:
            return None
        cur = os.path.join(cur, match[0])
    return cur


def remove_path(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def restore_item(src, dst):
    """Copy a backed-up file or folder back. Folders are merged, so files the
    user added in the meantime survive."""
    if os.path.isdir(src) and not os.path.islink(src):
        os.makedirs(dst, exist_ok=True)
        for name in os.listdir(src):
            restore_item(os.path.join(src, name), ci_path(dst, name) or os.path.join(dst, name))
    else:
        if os.path.lexists(dst):
            remove_path(dst)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)


def sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_with_system(target):
    """Open a file or URL with the desktop's default handler."""
    if sys.platform.startswith("win"):
        os.startfile(target)  # noqa: S606 - local testing on Windows
    else:
        subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


# --------------------------------------------------------------------------- #
# locating the game and its Proton prefix
# --------------------------------------------------------------------------- #


def steam_roots():
    home = os.path.expanduser("~")
    candidates = [
        ".local/share/Steam",
        ".steam/steam",
        ".steam/root",
        ".var/app/com.valvesoftware.Steam/.local/share/Steam",   # Flatpak Steam
        ".var/app/com.valvesoftware.Steam/data/Steam",
    ]
    roots = []
    for c in candidates:
        p = os.path.realpath(os.path.join(home, c))
        if os.path.isdir(os.path.join(p, "steamapps")) and p not in roots:
            roots.append(p)
    return roots


def vdf_unescape(s):
    return s.replace("\\\\", "\\")


def steam_libraries():
    libs = []
    for root in steam_roots():
        if root not in libs:
            libs.append(root)
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            with open(vdf, encoding="utf-8", errors="replace") as f:
                text = f.read()
            for m in re.finditer(r'"path"\s+"((?:[^"\\]|\\.)*)"', text):
                p = os.path.realpath(vdf_unescape(m.group(1)))
                if p not in libs:
                    libs.append(p)
    return libs


def find_game_dir():
    for lib in steam_libraries():
        acf = os.path.join(lib, "steamapps", "appmanifest_%s.acf" % APP_ID)
        if not os.path.isfile(acf):
            continue
        with open(acf, encoding="utf-8", errors="replace") as f:
            m = re.search(r'"installdir"\s+"((?:[^"\\]|\\.)*)"', f.read())
        if not m:
            continue
        d = os.path.join(lib, "steamapps", "common", vdf_unescape(m.group(1)))
        if os.path.isdir(d):
            return d
    return None


def find_prefix(game_dir):
    """The Proton prefix normally sits in the same library as the game."""
    candidates = []
    if game_dir:
        steamapps = os.path.dirname(os.path.dirname(os.path.abspath(game_dir)))
        candidates.append(os.path.join(steamapps, "compatdata", APP_ID, "pfx"))
    for lib in steam_libraries():
        candidates.append(os.path.join(lib, "steamapps", "compatdata", APP_ID, "pfx"))
    for p in candidates:
        if os.path.isfile(os.path.join(p, "user.reg")):
            return p
    return None


def looks_like_manhunt(game_dir):
    return bool(game_dir and ci_path(game_dir, "AUDIO", "PC", "SCRIPTED") and
                (ci_path(game_dir, "manhunt.exe") or ci_path(game_dir, "testapp.exe")))


def game_is_running():
    if not sys.platform.startswith("linux"):
        return False
    try:
        r = subprocess.run(["pgrep", "-fi", r"(manhunt|testapp)\.exe"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except FileNotFoundError:
        return False


def proton_is_open(prefix):
    """Is Manhunt's wineserver still alive? It lingers for a few seconds after the
    game quits and then writes user.reg, which would undo our edit."""
    if not prefix or not sys.platform.startswith("linux"):
        return False
    marker = ("/compatdata/" + APP_ID).encode()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/comm" % pid) as f:
                if not f.read().startswith("wineserver"):
                    continue
            with open("/proc/%s/environ" % pid, "rb") as f:
                if marker in f.read():
                    return True
        except OSError:
            continue  # the process ended, or belongs to another user
    return False


def wait_until_closed(prefix, seconds=30):
    if game_is_running():
        raise FixError("Manhunt is running. Quit the game first.")
    if proton_is_open(prefix):
        say("Waiting for Proton to close...")
        for _ in range(seconds):
            time.sleep(1)
            if not proton_is_open(prefix):
                return
        raise FixError("Proton is still running for Manhunt. Press Stop in Steam, then try again.")


def check_target(game, prefix):
    if not game:
        raise FixError("Couldn't find Manhunt in any Steam library. Is it installed? "
                       "You can also choose the game folder yourself.")
    if not looks_like_manhunt(game):
        raise FixError("%s doesn't look like a Manhunt install (no manhunt.exe / AUDIO folder)." % game)
    if prefix and not os.path.isfile(os.path.join(prefix, "user.reg")):
        raise FixError("%s is not a Proton prefix (no user.reg)." % prefix)


# --------------------------------------------------------------------------- #
# backup / manifest so everything can be undone
# --------------------------------------------------------------------------- #


class Backup:
    """Keeps the *first* version of every file this tool replaces or removes
    in <game>/_linux_fix_backup/files/, plus lists of what it added."""

    def __init__(self, game_dir):
        self.game = game_dir
        self.root = os.path.join(game_dir, BACKUP_DIRNAME)
        self.path = os.path.join(self.root, MANIFEST_NAME)
        self.data = {"moved": [], "added": [], "registry": [], "created": None}
        if os.path.isfile(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data.update(json.load(f))

    def exists(self):
        return os.path.isfile(self.path)

    def rel(self, path):
        return os.path.relpath(path, self.game).replace("\\", "/")

    def _is_known(self, rel):
        return rel in self.data["added"] or rel in self.data["moved"]

    def _store(self, rel):
        return os.path.join(self.root, "files", *rel.split("/"))

    def take(self, path, keep_copy=False):
        """Move `path` into the backup (or copy it, with keep_copy=True).
        Files we created ourselves, or that already have an original saved,
        are just deleted (unless keep_copy)."""
        if not os.path.lexists(path):
            return
        rel = self.rel(path)
        if self._is_known(rel):
            if not keep_copy:
                remove_path(path)
            return
        dest = self._store(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if keep_copy:
            shutil.copy2(path, dest)
        # listed before it moves, so a rollback knows about it whatever happens next
        self.data["moved"].append(rel)
        self.save()
        if not keep_copy:
            shutil.move(path, dest)

    def added(self, path):
        rel = self.rel(path)
        if not self._is_known(rel):
            self.data["added"].append(rel)
            self.save()

    def registry_changed(self, reg_file, section, name, old_value):
        """Remember a registry value's state before we first touched it."""
        if any(e[:3] == [reg_file, section, name] for e in self.data["registry"]):
            return
        self.data["registry"].append([reg_file, section, name, old_value])
        self.save()

    def save(self):
        os.makedirs(self.root, exist_ok=True)
        if not self.data["created"]:
            self.data["created"] = datetime.datetime.now().isoformat(timespec="seconds")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)

    def restore(self):
        # deepest paths first, so files inside folders we created go before the folder
        for rel in sorted(self.data["added"], key=lambda r: -r.count("/")):
            p = os.path.join(self.game, *rel.split("/"))
            if os.path.isdir(p) and not os.path.islink(p):
                if os.listdir(p):
                    say("  kept      %s/ (it has files you added)" % rel)
                else:
                    os.rmdir(p)
                    say("  removed   %s/" % rel)
            elif os.path.lexists(p):
                os.remove(p)
                say("  removed   " + rel)
        for rel in self.data["moved"]:
            src = self._store(rel)
            if os.path.lexists(src):
                parts = rel.split("/")
                restore_item(src, ci_path(self.game, *parts) or os.path.join(self.game, *parts))
                say("  restored  " + rel)
        for reg_file, section, name, old_value in self.data["registry"]:
            if not os.path.isfile(reg_file):
                continue
            if old_value is None:
                if reg_delete_value(reg_file, section, name):
                    say('  removed   Wine override "%s"' % name)
            else:
                reg_set_value(reg_file, section, name, old_value)
                say('  restored  Wine override "%s" = %s' % (name, old_value))
        shutil.rmtree(self.root)


# --------------------------------------------------------------------------- #
# Wine registry (user.reg) editing
# --------------------------------------------------------------------------- #

_HDR = re.compile(r"^\[(.+?)\](\s+\d+)?\s*$")


def _read_reg(path):
    with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as f:
        return f.read()


def _write_reg(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def _find_section(lines, section):
    for i, line in enumerate(lines):
        m = _HDR.match(line)
        if m and m.group(1).lower() == section.lower():
            end = i + 1
            while end < len(lines) and not lines[end].startswith("["):
                end += 1
            return i, end
    return None, None


def reg_get_value(path, section, name):
    lines = _read_reg(path).replace("\r\n", "\n").split("\n")
    start, end = _find_section(lines, section)
    if start is None:
        return None
    key = '"%s"=' % name.lower()
    for line in lines[start + 1:end]:
        if line.lower().startswith(key):
            return line[len(key):].strip().strip('"')
    return None


def reg_set_value(path, section, name, value):
    text = _read_reg(path)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    entry = '"%s"="%s"' % (name, value)
    start, end = _find_section(lines, section)
    if start is None:
        while lines and lines[-1] == "":
            lines.pop()
        lines += ["", "[%s] %d" % (section, int(time.time())), entry, ""]
    else:
        key = '"%s"=' % name.lower()
        for i in range(start + 1, end):
            if lines[i].lower().startswith(key):
                lines[i] = entry
                break
        else:
            insert = start + 1
            while insert < end and lines[insert].startswith("#"):
                insert += 1
            lines.insert(insert, entry)
    out = nl.join(lines)
    if not out.endswith(nl):
        out += nl
    _write_reg(path, out)


def reg_delete_value(path, section, name):
    text = _read_reg(path)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    start, end = _find_section(lines, section)
    if start is None:
        return False
    key = '"%s"=' % name.lower()
    hit = [i for i in range(start + 1, end) if lines[i].lower().startswith(key)]
    if not hit:
        return False
    del lines[hit[0]]
    end -= 1
    body = [l for l in lines[start + 1:end] if l.strip() and not l.startswith("#")]
    if not body:  # section is now empty: drop it along with its trailing blank line
        del lines[start:end]
    out = nl.join(lines)
    if not out.endswith(nl):
        out += nl
    _write_reg(path, out)
    return True


# --------------------------------------------------------------------------- #
# PE header handling
# --------------------------------------------------------------------------- #

DYNAMIC_BASE = 0x0040
NX_COMPAT = 0x0100


def pe_info(path):
    """Return dict with e_lfanew, offset of DllCharacteristics, flags, sections."""
    with open(path, "rb") as f:
        head = f.read(0x1000)
    if head[:2] != b"MZ":
        raise ValueError("not an MZ executable")
    e_lfanew = struct.unpack_from("<I", head, 0x3C)[0]
    if head[e_lfanew:e_lfanew + 4] != b"PE\0\0":
        raise ValueError("PE signature missing")
    machine, nsect = struct.unpack_from("<HH", head, e_lfanew + 4)
    opt_size = struct.unpack_from("<H", head, e_lfanew + 20)[0]
    opt = e_lfanew + 24
    magic = struct.unpack_from("<H", head, opt)[0]
    if machine != 0x14C or magic != 0x10B:
        raise ValueError("not a 32-bit x86 executable (machine %#x magic %#x)" % (machine, magic))
    dll_off = opt + 70
    flags = struct.unpack_from("<H", head, dll_off)[0]
    sections = []
    sec = opt + opt_size
    for i in range(nsect):
        raw = head[sec + 40 * i: sec + 40 * i + 8]
        sections.append(raw.rstrip(b"\0").decode("latin-1"))
    return {"e_lfanew": e_lfanew, "dllchar_offset": dll_off, "flags": flags,
            "sections": sections}


def pe_clear_flags(path):
    info = pe_info(path)
    new = info["flags"] & ~(DYNAMIC_BASE | NX_COMPAT)
    if new == info["flags"]:
        return False
    with open(path, "r+b") as f:
        f.seek(info["dllchar_offset"])
        f.write(struct.pack("<H", new))
    return True


# --------------------------------------------------------------------------- #
# downloads
# --------------------------------------------------------------------------- #


def fetch_zip(url, cache_dir=None):
    name = url.rsplit("/", 1)[-1]
    if cache_dir:
        cached = os.path.join(cache_dir, name)
        if os.path.isfile(cached):
            with open(cached, "rb") as f:
                return zipfile.ZipFile(io.BytesIO(f.read()))
    say("  downloading " + name + " ...")
    req = urllib.request.Request(url, headers={"User-Agent": APP_SLUG})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
    except Exception as e:  # noqa: BLE001 - show any network problem plainly
        raise FixError("Could not download %s (%s). Check the internet connection "
                       "and try again." % (name, e))
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise FixError("%s did not download as a valid zip file." % name)


def zip_member(zf, wanted):
    for info in zf.infolist():
        if info.filename.replace("\\", "/").lower() == wanted.lower():
            return zf.read(info)
    raise FixError("%s is missing from the downloaded archive; its layout may have changed." % wanted)


def place_file(game, bk, rel_path, data):
    """Write data to game/rel_path, matching existing folder/file names
    case-insensitively and backing up any file it replaces."""
    parts = rel_path.replace("\\", "/").split("/")
    cur = game
    for part in parts[:-1]:
        found = ci_path(cur, part)
        if not found:
            found = os.path.join(cur, part)
            os.makedirs(found)
            bk.added(found)
        cur = found
    target = ci_path(cur, parts[-1]) or os.path.join(cur, parts[-1])
    if os.path.lexists(target):
        bk.take(target)
    bk.added(target)
    with open(target, "wb") as f:
        f.write(data)
    return target


# --------------------------------------------------------------------------- #
# steps
# --------------------------------------------------------------------------- #


def clean_old_mods(game, bk):
    moved = []
    for name in MOD_ROOT_FILES:
        p = ci_path(game, name)
        if p and os.path.isfile(p):
            bk.take(p)
            moved.append(os.path.basename(p))
    for entry in os.listdir(game):
        if entry.lower().endswith(".asi"):
            bk.take(os.path.join(game, entry))
            moved.append(entry)
    for name in MOD_ROOT_DIRS:
        p = ci_path(game, name)
        if p and os.path.isdir(p):
            bk.take(p)
            moved.append(os.path.basename(p) + "/")
    if moved:
        say("  moved to backup: " + ", ".join(moved))
    else:
        say("  nothing to clean up")


def fix_executable(game, bk):
    exe = ci_path(game, "manhunt.exe")
    testapp = ci_path(game, "testapp.exe")
    if testapp:
        # Steam ships the working build as testapp.exe; manhunt.exe crashes.
        if exe:
            bk.take(exe)
        exe = os.path.join(game, "manhunt.exe")
        bk.added(exe)
        shutil.copy2(testapp, exe)
        say("  manhunt.exe <- testapp.exe (original manhunt.exe kept in backup)")
    elif exe:
        say("  using existing manhunt.exe (testapp.exe already swapped in earlier)")
    else:
        raise FixError("Neither manhunt.exe nor testapp.exe found in " + game)

    try:
        info = pe_info(exe)
    except ValueError as e:
        raise FixError("manhunt.exe looks damaged (%s). In Steam: Manhunt > Properties > "
                       "Installed Files > Verify integrity, then run this again." % e)
    if info["flags"] & (DYNAMIC_BASE | NX_COMPAT):
        bk.take(exe, keep_copy=True)
        pe_clear_flags(exe)
        say("  cleared ASLR/DEP flags (DllCharacteristics %#06x -> %#06x)"
            % (info["flags"], pe_info(exe)["flags"]))
    else:
        say("  ASLR/DEP flags already cleared")


def core_files(ws, af):
    """Files of the ASI loader, Widescreen Fix and AudioFix: path -> contents."""
    return {
        "ddraw.dll": zip_member(ws, "dinput8.dll"),  # Ultimate ASI Loader
        "scripts/Manhunt.WidescreenFix.asi": zip_member(ws, "scripts/Manhunt.WidescreenFix.asi"),
        "scripts/Manhunt.WidescreenFix.ini": zip_member(ws, "scripts/Manhunt.WidescreenFix.ini"),
        "scripts/AudioFix.asi": zip_member(af, "AudioFix.asi"),
    }


def extra_files(key, zf):
    """Files of one optional extra: path -> contents."""
    if key == "models":
        return {"levels/global/pak/gmodelspc.dff": zip_member(zf, "gmodels_fix.dff"),
                "levels/global/pak/gmodelspc.txd": zip_member(zf, "gmodels_fix.txd")}
    if key == "cash":
        return {"levels/global/charpak/cash_pc.txd": zip_member(zf, "ps2cash.txd")}
    prefix = "manhunt.widescreenfrontend/"
    files = {}
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if not info.is_dir() and name.lower().startswith(prefix):
            files[name[len(prefix):]] = zf.read(info)
    if not files:
        raise FixError("The menu textures archive has an unexpected layout.")
    return files


def user_scripts(game, bk):
    """Plugins and settings the user put in scripts/ after the last fix."""
    found = {}
    base = ci_path(game, "scripts")
    if not bk.exists() or not base:
        return found
    for folder, _, names in os.walk(base):
        for name in names:
            path = os.path.join(folder, name)
            if not bk._is_known(bk.rel(path)) or name.lower().endswith(".ini"):
                with open(path, "rb") as f:
                    found[bk.rel(path)] = f.read()
    return found


def write_dxvk_conf(game, bk):
    p = place_file(game, bk, "dxvk.conf", DXVK_CONF.encode())
    say("  wrote %s (60 FPS cap)" % os.path.basename(p))


def set_wine_override(prefix, bk):
    reg = os.path.join(prefix, "user.reg")
    reg_backup = os.path.join(bk.root, "user.reg.original")
    if not os.path.exists(reg_backup):
        os.makedirs(bk.root, exist_ok=True)
        shutil.copy2(reg, reg_backup)
    bk.registry_changed(reg, REG_OVERRIDES, "ddraw", reg_get_value(reg, REG_OVERRIDES, "ddraw"))
    reg_set_value(reg, REG_OVERRIDES, "ddraw", "native,builtin")
    say("  Proton prefix: ddraw = native,builtin (loads the ASI loader)")


# --------------------------------------------------------------------------- #
# top-level actions (shared by terminal and app window)
# --------------------------------------------------------------------------- #


def run_fix(game, prefix, minimal=False, extras=(), cache_dir=None):
    """Apply the fix. Returns True if the Steam launch-options fallback is needed."""
    check_target(game, prefix)
    unknown = [e for e in extras if e not in EXTRAS]
    if unknown:
        raise FixError("Unknown extra(s): %s. Choose from: %s" % (", ".join(unknown), ", ".join(EXTRAS)))
    wait_until_closed(prefix)

    say("Manhunt folder: " + game)
    say("Proton prefix:  " + (prefix or "(not created yet)"))

    # download and check everything first, so a problem there changes nothing
    say("\n[1/6] Downloading")
    mods = {}
    if not minimal:
        mods = core_files(fetch_zip(URL_WIDESCREEN, cache_dir), fetch_zip(URL_AUDIOFIX, cache_dir))
    extra_sets = {key: extra_files(key, fetch_zip(EXTRAS[key][2], cache_dir)) for key in extras}
    if not mods and not extra_sets:
        say("  nothing to download")

    previous = bk = Backup(game)
    mine = user_scripts(game, bk)
    if bk.exists():
        say("\n      Undoing the previous run first, so options can be changed")
        bk.restore()
        bk = Backup(game)

    try:
        bk.save()
        needs_launch_options = _apply(game, prefix, bk, mods, extra_sets)
        for rel, data in mine.items():
            if previous._is_known(rel) and rel not in mods:
                continue  # settings of a mod that is no longer selected
            path = os.path.join(game, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            say("  kept your " + rel)
        bk.data["options"] = {"minimal": bool(minimal), "extras": list(extras)}
        bk.data["exe_sha1"] = sha1(ci_path(game, "manhunt.exe"))
        bk.save()
    except Exception as e:  # noqa: BLE001 - never leave the game half changed
        say("\nSomething failed, putting the original files back")
        bk.restore()
        raise FixError("%s\n\nThe original game files were put back." % e) from e

    say("\nDone! Open Manhunt from Steam like any other game (Game Mode is fine).")
    say("Backup of everything changed: " + bk.root)
    say("\nIf it still doesn't boot:")
    say("  1. Try again without the widescreen and audio fix to see if a mod is the problem.")
    say("  2. Set Manhunt's Launch Options to  %s  and start the game once." % LAUNCH_OPTIONS_LOG)
    say("  3. Save a report and send ~/manhunt_report.txt.")
    return needs_launch_options


def _apply(game, prefix, bk, mods, extra_sets):
    say("\n[2/6] Cleaning up files from earlier fixers")
    clean_old_mods(game, bk)
    say("\n[3/6] Fixing the executable")
    fix_executable(game, bk)
    say("\n[4/6] Setting the 60 FPS cap")
    write_dxvk_conf(game, bk)

    needs_launch_options = False
    if not mods:
        say("\n[5/6] Skipping widescreen/audio mods")
    else:
        say("\n[5/6] Installing ASI loader, Widescreen Fix and AudioFix")
        for rel, data in mods.items():
            place_file(game, bk, rel, data)
            say("  installed " + rel)
        if prefix:
            set_wine_override(prefix, bk)
        else:
            needs_launch_options = True
            warn("No Proton prefix for Manhunt yet (the game has never been started).")
            warn("Start Manhunt once, quit, and run the fix again. Or set")
            warn("Steam > Manhunt > Properties > Launch Options to:")
            warn("    " + LAUNCH_OPTIONS_FALLBACK)

    say("\n[6/6] Installing extras")
    for key, files in extra_sets.items():
        for rel, data in files.items():
            place_file(game, bk, rel, data)
        say("  installed %s (%d files)" % (EXTRAS[key][0], len(files)))
    if not extra_sets:
        say("  none selected")
    return needs_launch_options


def run_restore(game):
    check_target(game, None)
    bk = Backup(game)
    if not bk.exists():
        raise FixError("Nothing to undo: no backup found in %s." % bk.root)
    wait_until_closed(find_prefix(game))
    say("Restoring files from " + bk.root)
    bk.restore()
    say("\nDone. The original files are back.")


def run_report(game, prefix):
    out = os.path.join(os.path.expanduser("~"), "manhunt_report.txt")
    lines = []
    w = lines.append
    w("%s report  %s" % (APP_NAME, datetime.datetime.now().isoformat(timespec="seconds")))
    w("platform: %s  python: %s" % (sys.platform, sys.version.split()[0]))
    os_release = "/etc/os-release"
    if os.path.isfile(os_release):
        with open(os_release, encoding="utf-8", errors="replace") as f:
            pretty = [l.split("=", 1)[1].strip().strip('"') for l in f if l.startswith("PRETTY_NAME=")]
        if pretty:
            w("os: " + pretty[0])
    w("game dir: %s" % game)
    w("prefix:   %s" % prefix)
    if prefix:
        ver = os.path.join(os.path.dirname(prefix), "version")
        if os.path.isfile(ver):
            with open(ver, encoding="utf-8", errors="replace") as f:
                w("proton prefix version: " + f.read().strip())
    w("game running: %s" % game_is_running())
    if game and os.path.isdir(game):
        w("")
        w("== game root ==")
        for e in sorted(os.listdir(game), key=str.lower):
            p = os.path.join(game, e)
            w("  %-40s %s" % (e + ("/" if os.path.isdir(p) else ""),
                              "" if os.path.isdir(p) else os.path.getsize(p)))
        scripts = ci_path(game, "scripts")
        if scripts:
            w("== scripts/ ==")
            for e in sorted(os.listdir(scripts), key=str.lower):
                w("  " + e)
        w("")
        w("== executables ==")
        for name in ("manhunt.exe", "testapp.exe", "manhunt.exe.backup"):
            p = ci_path(game, name)
            if not p:
                w("%s: missing" % name)
                continue
            w("%s: size %d sha1 %s" % (name, os.path.getsize(p), sha1(p)))
            try:
                info = pe_info(p)
                w("  e_lfanew %#x  DllCharacteristics @%#x = %#06x  sections %s"
                  % (info["e_lfanew"], info["dllchar_offset"], info["flags"], info["sections"]))
                if info["dllchar_offset"] != 0x8DE:
                    with open(p, "rb") as f:
                        f.seek(0x8DE)
                        w("  NOTE: the Windows Fixer writes at fixed offset 0x8de; bytes there: %s"
                          % f.read(2).hex())
            except ValueError as e:
                w("  PE problem: %s" % e)
        for name in ("dxvk.conf", "d3d8.ini", "scripts/Manhunt.WidescreenFix.ini"):
            p = ci_path(game, *name.split("/"))
            if p:
                w("")
                w("== %s ==" % name)
                with open(p, encoding="utf-8", errors="replace") as f:
                    w(f.read().rstrip())
        manifest = os.path.join(game, BACKUP_DIRNAME, MANIFEST_NAME)
        if os.path.isfile(manifest):
            w("")
            w("== backup manifest ==")
            with open(manifest, encoding="utf-8") as f:
                w(f.read())
    if prefix:
        reg = os.path.join(prefix, "user.reg")
        w("")
        w("== Wine DLL overrides (user.reg) ==")
        for dll in ("ddraw", "d3d8", "dinput8", "dinput"):
            w("  %s = %s" % (dll, reg_get_value(reg, REG_OVERRIDES, dll)))
    log = os.path.join(os.path.expanduser("~"), "steam-%s.log" % APP_ID)
    w("")
    if os.path.isfile(log):
        with open(log, encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-300:]
        w("== Proton log (last %d lines of %s) ==" % (len(tail), log))
        lines.extend(l.rstrip("\n") for l in tail)
    else:
        w("No Proton log at %s. For one: set Launch Options to  %s, start the game once, "
          "then save the report again." % (log, LAUNCH_OPTIONS_LOG))
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    say("Report written to " + out)
    if not os.path.isfile(log):
        say("No Proton log yet. Set Manhunt's Launch Options to  %s, start the game once, "
            "then save the report again." % LAUNCH_OPTIONS_LOG)
    return out


def fix_status(game, prefix=None):
    """state: none, ok, or broken (the fix ran, but something changed since)."""
    st = {"state": "none", "when": "", "why": "", "minimal": False, "extras": []}
    if not looks_like_manhunt(game):
        return st
    bk = Backup(game)
    if not bk.exists():
        return st
    st["state"] = "ok"
    st["when"] = (bk.data.get("created") or "").replace("T", " ")[:16]
    opts = bk.data.get("options")
    if not opts:  # written last, so a run that stopped early has none
        st.update(state="broken", why="The last run did not finish.")
        return st
    st["minimal"], st["extras"] = opts["minimal"], opts["extras"]

    need = ["manhunt.exe", "dxvk.conf"]
    if not st["minimal"]:
        need += ["ddraw.dll", "scripts/Manhunt.WidescreenFix.asi", "scripts/AudioFix.asi"]
    missing = [n for n in need if not ci_path(game, *n.split("/"))]
    exe_sha1 = bk.data.get("exe_sha1")  # v1.0.0 did not record it
    if missing:
        st.update(state="broken", why="Missing: %s." % ", ".join(missing))
    elif exe_sha1 and exe_sha1 != sha1(ci_path(game, "manhunt.exe")):
        st.update(state="broken", why="Steam replaced manhunt.exe (an update or file check).")
    elif prefix and bk.data["registry"] and reg_get_value(
            os.path.join(prefix, "user.reg"), REG_OVERRIDES, "ddraw") != "native,builtin":
        st.update(state="broken", why="Manhunt's Proton settings were reset.")
    return st


def launch_game():
    open_with_system("steam://rungameid/%s" % APP_ID)


def install_shortcut():
    """Copy this tool to ~/.local/share and add an app-menu + desktop entry."""
    home = os.path.expanduser("~")
    share = os.path.join(home, ".local", "share")
    app_dir = os.path.join(share, APP_SLUG)
    os.makedirs(app_dir, exist_ok=True)
    target = os.path.join(app_dir, "manhunt1_fix_linux.py")
    if os.path.abspath(__file__) != os.path.abspath(target):
        shutil.copy2(os.path.abspath(__file__), target)
    entry = ("[Desktop Entry]\nType=Application\nName=%s\n"
             "Comment=Get the Steam version of Manhunt running under Proton\n"
             'Exec=python3 "%s"\nIcon=applications-games\nTerminal=false\n'
             "Categories=Game;Utility;\n" % (APP_NAME, target))
    written = []
    for folder in (os.path.join(share, "applications"), os.path.join(home, "Desktop")):
        if folder.endswith("Desktop") and not os.path.isdir(folder):
            continue
        os.makedirs(folder, exist_ok=True)
        # remove the shortcut an earlier version ("Manhunt Linux Fix") created
        old = os.path.join(folder, "manhunt-linux-fix.desktop")
        if os.path.isfile(old):
            os.remove(old)
        path = os.path.join(folder, APP_SLUG + ".desktop")
        with open(path, "w", encoding="utf-8") as f:
            f.write(entry)
        os.chmod(path, 0o755)
        written.append(path)
    old_dir = os.path.join(share, "manhunt-linux-fix")
    if os.path.isdir(old_dir):
        shutil.rmtree(old_dir)
    say("Installed %s to %s" % (APP_NAME, target))
    for p in written:
        say("Shortcut: " + p)
    say("Find it in the application menu under Games (on the desktop it may ask you to trust it once).")


# --------------------------------------------------------------------------- #
# app window (tkinter)
# --------------------------------------------------------------------------- #


def tk_available():
    try:
        import tkinter  # noqa: F401
    except ImportError:
        return False
    return has_display()


def has_display():
    if sys.platform.startswith("win"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


# Headline lettering, drawn as thick strokes so it looks the same on every distro.
# letter -> (width, strokes) on a grid that is 4 units high
LETTERS = {
    "A": (2, [[(0, 4), (0, .5), (.5, 0), (1.5, 0), (2, .5), (2, 4)], [(0, 2.3), (2, 2.3)]]),
    "C": (2, [[(2, 1.3), (2, .5), (1.5, 0), (.5, 0), (0, .5), (0, 3.5), (.5, 4), (1.5, 4), (2, 3.5), (2, 2.7)]]),
    "D": (2, [[(0, 0), (1.4, 0), (2, .6), (2, 3.4), (1.4, 4), (0, 4), (0, 0)]]),
    "E": (1.7, [[(1.7, 0), (0, 0), (0, 4), (1.7, 4)], [(0, 2), (1.5, 2)]]),
    "F": (1.7, [[(1.7, 0), (0, 0), (0, 4)], [(0, 2), (1.5, 2)]]),
    "G": (2, [[(2, 1.2), (2, .5), (1.5, 0), (.5, 0), (0, .5), (0, 3.5), (.5, 4), (1.5, 4), (2, 3.5), (2, 2.3), (1, 2.3)]]),
    "H": (2, [[(0, 0), (0, 4)], [(2, 0), (2, 4)], [(0, 2), (2, 2)]]),
    "I": (0, [[(0, 0), (0, 4)]]),
    "J": (1.8, [[(1.8, 0), (1.8, 3.5), (1.3, 4), (.5, 4), (0, 3.5), (0, 2.9)]]),
    "L": (1.6, [[(0, 0), (0, 4), (1.6, 4)]]),
    "M": (3, [[(0, 0), (0, 4)], [(3, 0), (3, 4)], [(0, .2), (1.5, 2.8), (3, .2)]]),
    "N": (2.2, [[(0, 0), (0, 4)], [(2.2, 0), (2.2, 4)], [(0, .2), (2.2, 3.8)]]),
    "O": (2, [[(1, 0), (1.5, 0), (2, .5), (2, 3.5), (1.5, 4), (.5, 4), (0, 3.5), (0, .5), (.5, 0), (1, 0)]]),
    "P": (2, [[(0, 4), (0, 0), (1.5, 0), (2, .5), (2, 1.8), (1.5, 2.3), (0, 2.3)]]),
    "R": (2, [[(0, 4), (0, 0), (1.5, 0), (2, .5), (2, 1.6), (1.5, 2.1), (0, 2.1)], [(1.1, 2.1), (2, 4)]]),
    "S": (2, [[(2, 1.05), (2, .5), (1.5, 0), (.5, 0), (0, .5), (0, 1.5), (.5, 2), (1.5, 2), (2, 2.5), (2, 3.5),
               (1.5, 4), (.5, 4), (0, 3.5), (0, 2.95)]]),
    "T": (2, [[(0, 0), (2, 0)], [(1, 0), (1, 4)]]),
    "U": (2, [[(0, 0), (0, 3.5), (.5, 4), (1.5, 4), (2, 3.5), (2, 0)]]),
    "W": (3.2, [[(0, 0), (.7, 4)], [(.7, 4), (1.6, 1)], [(1.6, 1), (2.5, 4)], [(2.5, 4), (3.2, 0)]]),
    "X": (2, [[(0, 0), (2, 4)], [(2, 0), (0, 4)]]),
    "Y": (2, [[(0, 0), (1, 2.2)], [(2, 0), (1, 2.2)], [(1, 2.2), (1, 4)]]),
    ".": (0, []),
}

# Outline of the torn main buttons, on a 400x54 grid (same shape as on Windows).
TORN = [6, 3, 38, 1, 60, 3, 92, 2, 140, 4, 171, 1, 250, 2, 288, 0, 330, 3, 372, 1, 396, 2, 390, 7, 400, 12,
        393, 17, 398, 23, 389, 28, 397, 33, 392, 39, 399, 46, 391, 53, 352, 51, 300, 53, 262, 51, 210, 54,
        166, 52, 120, 54, 81, 51, 40, 54, 3, 51, 9, 45, 1, 40, 7, 34, 0, 28, 8, 22, 2, 16, 8, 11, 1, 7]


def make_png(width, color_type, rows):
    """A PNG (base64, as Tk wants it) from raw rows. color_type 2 is RGB, 4 is grey + alpha."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data +
                struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\0" + bytes(row) for row in rows)
    return base64.b64encode(
        b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(rows), 8, color_type, 0, 0, 0)) +
        chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def run_tk_app(cache_dir=None):
    """The app window: an old camcorder tape, like the Windows version. Everything is
    drawn on one canvas, so the scanlines and static can lie on top of it."""
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox

    global _sink
    bone, light, soft, dim = "#e8e2cf", "#ddd7c4", "#c3bda9", "#a19c88"
    red, rec_red, dark, box, edge = "#9c1c18", "#d0271f", "#26261f", "#0a0a08", "#5a5848"
    hover = {red: "#b52722", dark: "#35352b"}
    faded = {red: "#431512", dark: "#191914"}

    root = tk.Tk(className="Manhunt1PcFix")
    root.title(APP_NAME)
    root.configure(background="#0d0e0b")
    root.resizable(False, False)

    # One scale for everything: follows the desktop's DPI, but always fits the screen.
    scale = max(1.0, min(root.winfo_fpixels("1i") / 96.0, root.winfo_screenheight() * 0.86 / 700,
                         root.winfo_screenwidth() * 0.95 / 800))

    def px(v):
        return int(round(v * scale))

    width, tallest = px(800), px(1000)
    left, right = 36, 764
    mono = tkfont.nametofont("TkFixedFont").actual("family")
    fonts = {key: tkfont.Font(family=mono, size=-px(size), weight=weight) for key, size, weight in (
        ("small", 12, "normal"), ("body", 13, "normal"), ("bold", 14, "bold"), ("rec", 16, "bold"))}

    canvas = tk.Canvas(root, width=width, height=px(660), background="#0d0e0b", highlightthickness=0,
                       takefocus=True)
    canvas.pack()
    text_box = tk.Text(canvas, wrap="word", state="disabled", background=box, foreground=soft, borderwidth=0,
                       highlightthickness=0, padx=px(14), pady=px(10), font=fonts["small"])

    # --- pictures: vignette, static with scanlines, tracking bar -------------------
    def vignette():
        cols, lines = 100, 125
        rows = []
        for y in range(lines):
            row = bytearray()
            for x in range(cols):
                d = min(1.0, (((x / cols - .5) * 1.25) ** 2 + ((y / lines - .35) * 1.25) ** 2) ** .5 * 1.25)
                row += bytes((int(30 - 23 * d), int(31 - 24 * d), int(24 - 19 * d)))
            rows.append(row)
        return tk.PhotoImage(data=make_png(cols, 2, rows), format="png").zoom(int(width / cols) + 1)

    def static():
        period = px(4)
        wide = width + 128
        rows = []
        for y in range(tallest + 32 * period):
            row = bytearray(2 * wide)
            if y % period < max(1, period * 3 // 8):
                row[1::2] = b"\x38" * wide           # scanline: see-through black
            else:
                row[0::2] = os.urandom(wide)         # static: faint grey noise
                row[1::2] = b"\x10" * wide
            rows.append(row)
        return tk.PhotoImage(data=make_png(wide, 4, rows), format="png")

    def tracking():
        high = px(46)
        rows = [bytes((255, int(15 * min(y / (high * .8), (high - y) / (high * .2))))) * width for y in range(high)]
        return tk.PhotoImage(data=make_png(width, 4, rows), format="png")

    pictures = {"vignette": vignette(), "static": static(), "tracking": tracking()}
    canvas.create_image(0, 0, image=pictures["vignette"], anchor="nw")
    canvas.create_image(0, 0, image=pictures["static"], anchor="nw", tags=("wear", "static"))
    canvas.create_image(0, px(150), image=pictures["tracking"], anchor="nw", tags=("wear", "tracking"))

    log_q = queue.Queue()
    done_q = queue.Queue()  # worker thread -> UI thread (Tk calls must stay on the UI thread)
    _sink = log_q.put
    state = {"game": find_game_dir(), "prefix": None, "busy": False, "steps": False, "progress": 0.0,
             "fix": {"state": "none"}, "log_open": False, "status": "", "hover": None, "focus": None,
             "pressed": None, "started": time.time()}
    options = [("mods", "Widescreen and audio fix",
                "Correct picture on wide screens, no endlessly looping sounds. Recommended.")]
    options += [(key, label, desc) for key, (label, desc, _) in EXTRAS.items()]
    chosen = {key: key == "mods" for key, _, _ in options}
    areas = []  # everything that can be clicked: (name, x1, y1, x2, y2, action), in real pixels

    # --- drawing -------------------------------------------------------------
    def letters_width(text, high):
        unit = high * .165
        return sum(LETTERS[c][0] * unit + high * .27 if c != " " else high * .24 for c in text) - high * .07

    def letters(x, y, text, high, color):
        thick, unit, tall = high * .2, high * .165, high * .8 / 4
        x += thick / 2
        y += thick / 2
        for c in text:
            if c == " ":
                x += high * .24
                continue
            wide, strokes = LETTERS[c]
            if c == ".":
                canvas.create_rectangle((x - thick / 2) * scale, (y + 4 * tall - thick / 2) * scale,
                                        (x + thick / 2) * scale, (y + 4 * tall + thick / 2) * scale,
                                        fill=color, width=0, tags="ui")
            for stroke in strokes:
                points = [v * scale for gx, gy in stroke for v in (x + gx * unit, y + gy * tall)]
                canvas.create_line(*points, width=thick * scale, fill=color,
                                   capstyle="butt" if c in "CGJS" else "projecting", joinstyle="miter", tags="ui")
            x += wide * unit + high * .27

    def write(x, y, text, color, font="body", wrap=None, anchor="nw", tag="ui"):
        """Draws text and returns the y where it ends."""
        item = canvas.create_text(px(x), px(y), text=text, fill=color, font=fonts[font], anchor=anchor,
                                  width=px(wrap) if wrap else 0, tags=("ui", tag))
        return canvas.bbox(item)[3] / scale

    def rect(x1, y1, x2, y2, **kw):
        kw.setdefault("width", 0)
        canvas.create_rectangle(px(x1), px(y1), px(x2), px(y2), tags="ui", **kw)

    def area(name, x1, y1, x2, y2, action, enabled=True):
        if enabled:
            areas.append((name, px(x1), px(y1), px(x2), px(y2), action))
            if state["focus"] == name:
                canvas.create_rectangle(px(x1) - 3, px(y1) - 3, px(x2) + 3, px(y2) + 3, outline=light, width=2,
                                        dash=(4, 3), tags="ui")
        return enabled and state["hover"] == name

    def torn_button(name, x1, y1, x2, y2, label, color, action, enabled):
        over = area(name, x1, y1, x2, y2, action, enabled)
        fill = faded[color] if not enabled else hover[color] if over else color
        points = [px(x1 + v * (x2 - x1) / 400) if i % 2 == 0 else px(y1 + v * (y2 - y1) / 54)
                  for i, v in enumerate(TORN)]
        canvas.create_polygon(*points, fill=fill, tags="ui")
        high = 24
        letters((x1 + x2 - letters_width(label, high)) / 2, (y1 + y2 - high) / 2, label, high,
                "#f1ecdc" if enabled else "#6b6759")

    def link(name, x, y, label, action, enabled=True):
        wide = fonts["body"].measure(label) / scale
        over = area(name, x - 4, y - 4, x + wide + 4, y + 20, action, enabled)
        write(x, y, label, "#55534a" if not enabled else bone if over else "#b3ad99")
        return x + wide + 22

    def shorten(text, font, wide):
        if fonts[font].measure(text) <= px(wide):
            return text
        while text and fonts[font].measure(text + "...") > px(wide):
            text = text[:-1]
        return text + "..."

    def describe():
        """Headline, text below it, label of the fix button, and whether Play is the next step."""
        game, fix = state["game"], state["fix"]
        if not game:
            return ("MANHUNT NOT FOUND", "It isn't in your Steam library. Install it in Steam first, or choose "
                    "the game folder.", "FIX MANHUNT", False)
        if not looks_like_manhunt(game):
            return ("WRONG FOLDER", "That folder isn't a Manhunt install. Choose the one that contains "
                    "manhunt.exe.", "FIX MANHUNT", False)
        if fix["state"] == "ok":
            return ("FIXED. READY TO PLAY.", "Installed %s. Only come back here to change an option or undo "
                    "the fix." % fix["when"], "APPLY AGAIN", True)
        if fix["state"] == "broken":
            return ("THE FIX NEEDS REPAIR", fix["why"] + " Apply the fix again to repair it.", "REPAIR FIX", False)
        if not state["prefix"]:
            return ("START MANHUNT ONCE FIRST", "Press Play, then quit the game (a crash or black screen is "
                    "fine). After that, press Fix Manhunt.", "FIX MANHUNT", True)
        return ("READY TO FIX", "Manhunt was found. Pick your options and press Fix Manhunt.", "FIX MANHUNT", False)

    def render():
        canvas.delete("ui")
        del areas[:]
        idle = not state["busy"]
        ok = looks_like_manhunt(state["game"]) and idle
        headline, sub, fix_label, play_next = describe()

        # tape header
        canvas.create_oval(px(left), px(25), px(left + 12), px(37), fill=rec_red, width=0, tags=("ui", "rec"))
        write(left + 20, 31, "REC", light, "rec", anchor="w")
        write(left + 72, 31, APP_NAME.upper(), "#b3ad99", anchor="w")
        write(right, 31, "", light, "rec", anchor="e", tag="clock")

        # headline with colour ghosts
        high = min(50, 50 * (right - left - 6) / letters_width(headline, 50))
        for dx, dy, color in ((-3, 1, "#8f1c17"), (3, -1, "#2f5c58"), (0, 0, bone)):
            letters(left + dx, 54 + dy, headline, high, color)
        y = write(left, 54 + high + 12, sub, soft, wrap=right - left) + 12

        if state["fix"]["state"] == "ok" and idle:
            top = y
            y = top + 72
            rect(left, top, right, y, fill=light)
            letters(left + 18, top + 11, "NOW JUST OPEN MANHUNT FROM STEAM", 24, "#8e1512")
            write(left + 18, top + 43, shorten("You don't need this app to play. Start it from Steam like any "
                                               "other game.", "bold", right - left - 36), "#1a1a14", "bold")
            y += 12

        # game folder
        over = area("folder", right - 130, y, right, y + 34, choose_folder, idle)
        rect(right - 130, y, right, y + 34, fill=hover[dark] if over else dark)
        write(right - 65, y + 17, "Change folder", light if idle else "#6b6759", anchor="center")
        rect(left, y, right - 142, y + 34, fill=box)
        write(left + 12, y + 17, shorten(state["game"] or "No game folder selected", "body", right - left - 166),
              "#b3ad99", anchor="w")
        y += 44

        # options, or the log in the same place
        bottom = y + 20 + 44 * len(options)
        rect(left, y, right, bottom, fill=box)
        if state["log_open"]:
            canvas.create_window(px(left), px(y), window=text_box, anchor="nw", width=px(right) - px(left),
                                 height=px(bottom) - px(y), tags="ui")
        else:
            for i, (key, label, desc) in enumerate(options):
                top = y + 12 + 44 * i
                over = area(key, left + 10, top, right - 10, top + 40, lambda k=key: toggle(k), idle)
                write(left + 18, top + 2, label, bone if idle else "#6b6759", "bold")
                write(left + 18, top + 21, shorten(desc, "small", 620), dim if idle else "#55534a", "small")
                on = chosen[key]
                fill = (red if idle else faded[red]) if on else box
                rect(right - 72, top + 7, right - 18, top + 33, fill=fill, width=1,
                     outline=light if over else red if on else edge)
                write(right - 45, top + 20, "ON" if on else "OFF", "#f1ecdc" if on and idle else dim, "body",
                      anchor="center")
        y = write(left, bottom + 8, "Always included: the working executable and a 60 FPS cap, which keeps gates "
                  "and enemy AI from breaking.", dim, "small", wrap=right - left) + 12

        # main buttons
        split = left + (right - left - 12) * 2 / 3
        torn_button("fix", left, y, split, y + 56, fix_label, dark if play_next else red, do_fix, ok)
        torn_button("play", split + 12, y, right, y + 56, "PLAY", red if play_next else dark, do_play, ok)
        y += 64

        # progress and status
        if state["busy"]:
            rect(left, y, right, y + 4, fill=dark)
            wide = right - left
            if state["steps"]:
                rect(left, y, left + wide * state["progress"] / 6, y + 4, fill="#b01e18")
            else:
                at = (time.time() - state["started"]) % 2 / 2 * wide * .8
                rect(left + at, y, left + at + wide * .2, y + 4, fill="#b01e18")
        y = max(y + 26, write(left, y + 8, state["status"], soft, wrap=right - left)) + 8

        # small print
        x = link("undo", left, y, "Undo fix", do_restore, ok and state["fix"]["state"] != "none")
        x = link("report", x, y, "Troubleshooting report", do_report, idle)
        link("log", x, y, "Hide details" if state["log_open"] else "Show details", toggle_log)
        write(right, y, "", "#b3ad99", "body", anchor="ne", tag="date")
        end = y + 44

        # viewfinder corners
        for x1, y1, dx, dy in ((12, 12, 1, 1), (788, 12, -1, 1), (12, end - 12, 1, -1), (788, end - 12, -1, -1)):
            canvas.create_line(px(x1 + 26 * dx), px(y1), px(x1), px(y1), px(x1), px(y1 + 26 * dy), fill="#8e8a76",
                               width=max(2, px(2)), tags="ui")
        canvas.tag_raise("wear")
        canvas.configure(height=min(px(end), tallest))
        stamp()

    def stamp():
        run = int(time.time() - state["started"])
        canvas.itemconfigure("clock", text="SP %d:%02d:%02d" % (run // 3600, run // 60 % 60, run % 60))
        canvas.itemconfigure("date", text=datetime.datetime.now().strftime("%b %d %Y  %H:%M").upper())

    def animate():
        stamp()
        if root.focus_displayof() is not None:  # stand still in the background, to save battery
            now = time.time() - state["started"]
            canvas.itemconfigure("rec", fill=rec_red if now % 1 < .6 else "#2d1512")
            noise = os.urandom(2)
            canvas.coords("static", -(noise[0] % 128), -(noise[1] % 32) * px(4))
            canvas.coords("tracking", 0, now * 90 * scale % (canvas.winfo_height() + px(500)) - px(46))
            if state["busy"] and not state["steps"]:
                render()
        root.after(200, animate)

    # --- mouse, touch and keyboard ---------------------------------------------
    def area_at(event):
        for item in areas:
            if item[1] <= event.x <= item[3] and item[2] <= event.y <= item[4]:
                return item
        return None

    def on_move(event):
        item = area_at(event)
        name = item[0] if item else None
        if name != state["hover"]:
            state["hover"] = name
            canvas.configure(cursor="hand2" if name else "")
            render()

    def on_press(event):
        item = area_at(event)
        state["pressed"] = item[0] if item else None

    def on_release(event):
        item = area_at(event)
        pressed, state["pressed"] = state["pressed"], None
        if item and item[0] == pressed:
            state["focus"] = None
            item[5]()

    def on_leave(_event):
        if state["hover"]:
            state["hover"] = None
            render()

    def on_tab(step):
        names = [item[0] for item in areas]
        if names:
            at = names.index(state["focus"]) + step if state["focus"] in names else (0 if step > 0 else -1)
            state["focus"] = names[at % len(names)]
            render()
        return "break"

    def on_activate(_event):
        for item in areas:
            if item[0] == state["focus"]:
                item[5]()
                break
        return "break"

    canvas.bind("<Motion>", on_move)
    canvas.bind("<Leave>", on_leave)
    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<ButtonRelease-1>", on_release)
    canvas.bind("<Tab>", lambda _e: on_tab(1))
    canvas.bind("<Shift-Tab>", lambda _e: on_tab(-1))
    if root.tk.call("tk", "windowingsystem") == "x11":
        canvas.bind("<ISO_Left_Tab>", lambda _e: on_tab(-1))
    canvas.bind("<Return>", on_activate)
    canvas.bind("<space>", on_activate)

    # --- state -------------------------------------------------------------
    def refresh(load_options=False):
        game = state["game"]
        state["prefix"] = find_prefix(game) if looks_like_manhunt(game) else None
        fix = state["fix"] = fix_status(game, state["prefix"])
        if load_options and fix["state"] != "none":
            for key in chosen:
                chosen[key] = not fix["minimal"] if key == "mods" else key in fix["extras"]
        render()

    def set_status(text):
        state["status"] = text
        render()

    def toggle(key):
        chosen[key] = not chosen[key]
        render()

    def toggle_log():
        state["log_open"] = not state["log_open"]
        render()

    # --- background work -------------------------------------------------
    def add_log(line):
        text_box.configure(state="normal")
        text_box.insert("end", line + "\n")
        text_box.see("end")
        text_box.configure(state="disabled")

    def pump():
        changed = False
        try:
            while True:
                line = log_q.get_nowait()
                add_log(line)
                step = re.match(r"\s*\[(\d)/6\]\s*(.+)", line)
                if step:
                    state["progress"], state["status"] = int(step.group(1)) - 0.5, step.group(2)
                    changed = True
                elif line.startswith("  downloading"):
                    state["status"] = line.strip()
                    changed = True
        except queue.Empty:
            pass
        if changed:
            render()
        try:
            while True:
                finish(*done_q.get_nowait())
        except queue.Empty:
            pass
        root.after(100, pump)

    def worker(busy_text, fn, done, steps=False):
        def target():
            try:
                result = fn()
                ok = True
            except FixError as e:
                result, ok = str(e), False
                log_q.put("\nERROR: " + str(e))
            except Exception as e:  # noqa: BLE001 - surface unexpected bugs in the log
                result, ok = "%s: %s" % (type(e).__name__, e), False
                log_q.put("\nUnexpected error: " + result)
            done_q.put((ok, result, done))

        text_box.configure(state="normal")
        text_box.delete("1.0", "end")
        text_box.configure(state="disabled")
        state.update(busy=True, steps=steps, progress=0.0, status=busy_text)
        render()
        threading.Thread(target=target, daemon=True).start()

    def finish(ok, result, done):
        state["busy"] = False
        if ok:
            refresh()
            done(result)
        else:
            state.update(status=result, log_open=True)
            refresh()

    # --- actions -----------------------------------------------------------
    def watch_for_prefix(tries=200):
        """After Play is pressed on a never-started game, notice when Proton is ready."""
        if find_prefix(state["game"]):
            state["status"] = "Proton is ready. Quit Manhunt if it's still open, then press Fix Manhunt."
            refresh()
        elif tries > 0:
            root.after(3000, lambda: watch_for_prefix(tries - 1))

    def do_play():
        launch_game()
        if state["prefix"]:
            set_status("Starting Manhunt...")
        else:
            set_status("Waiting for Manhunt to start for the first time...")
            watch_for_prefix()

    def do_fix():
        game, prefix = state["game"], state["prefix"]
        extras = [key for key in EXTRAS if chosen[key]]
        minimal = not chosen["mods"]
        if not prefix and not minimal:
            ans = messagebox.askyesnocancel(
                APP_NAME,
                "Manhunt hasn't been started on this device yet, so Proton isn't set up for it.\n\n"
                "Yes: start Manhunt now. Quit it once it opens (a crash or black screen is fine), "
                "then press Fix Manhunt again.\n\n"
                "No: fix anyway. You'll need to paste a Steam launch option by hand.")
            if ans is None:
                return
            if ans:
                do_play()
                return

        def done(needs_launch_options):
            set_status("All done. You can close this app and open Manhunt from Steam.")
            if needs_launch_options:
                root.clipboard_clear()
                root.clipboard_append(LAUNCH_OPTIONS_FALLBACK)
                messagebox.showinfo(
                    APP_NAME,
                    "Almost done! One manual step:\n\nIn Steam, open Manhunt > Properties > "
                    "Launch Options and paste:\n\n%s\n\n(It's already copied to the clipboard.)"
                    % LAUNCH_OPTIONS_FALLBACK)
        worker("Starting", lambda: run_fix(game, prefix, minimal=minimal, extras=extras, cache_dir=cache_dir),
               done, steps=True)

    def do_restore():
        game = state["game"]
        if messagebox.askyesno(APP_NAME, "Undo the fix and put the original files back?"):
            worker("Undoing the fix", lambda: run_restore(game),
                   lambda _: set_status("The original files are back."))

    def do_report():
        game, prefix = state["game"], state["prefix"]

        def done(path):
            set_status("Report saved to " + path)
            open_with_system(path)
        worker("Writing the report", lambda: run_report(game, prefix), done)

    def choose_folder():
        picked = filedialog.askdirectory(title="Choose the folder that contains manhunt.exe",
                                         initialdir=state["game"] or os.path.expanduser("~"))
        if picked:
            state["game"] = os.path.abspath(picked)
            state["status"] = ""
            refresh(load_options=True)

    def close():
        # closing halfway through would leave the game folder half changed
        if state["busy"]:
            set_status("Please wait for this to finish first.")
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    refresh(load_options=True)
    canvas.focus_set()
    pump()
    animate()
    root.mainloop()


# --------------------------------------------------------------------------- #
# fallback dialogs (kdialog on KDE / SteamOS desktop, zenity elsewhere)
# --------------------------------------------------------------------------- #


class Dialogs:
    def __init__(self, tool):
        self.tool = tool

    @staticmethod
    def pick():
        kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
        order = ["kdialog", "zenity"] if kde else ["zenity", "kdialog"]
        for t in order:
            if shutil.which(t):
                return Dialogs(t)
        return None

    def _run(self, args):
        r = subprocess.run([self.tool, "--title", APP_NAME] + args,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        return r.returncode, r.stdout.strip()

    def info(self, msg):
        self._run(["--msgbox", msg] if self.tool == "kdialog" else ["--info", "--width=480", "--text", msg])

    def error(self, msg):
        self._run(["--error", msg] if self.tool == "kdialog" else ["--error", "--width=480", "--text", msg])

    def yesno(self, msg):
        args = ["--yesno", msg] if self.tool == "kdialog" else ["--question", "--width=480", "--text", msg]
        return self._run(args)[0] == 0

    def choose(self, msg, items, multi=False):
        """items: list of (id, label, default_on). Returns list of ids, or None on cancel."""
        if self.tool == "kdialog":
            args = ["--separate-output", "--checklist" if multi else "--radiolist", msg]
            for i, label, on in items:
                args += [i, label, "on" if on else "off"]
        else:
            args = ["--list", "--width=620", "--height=360", "--text", msg,
                    "--checklist" if multi else "--radiolist",
                    "--column", "", "--column", "id", "--column", "",
                    "--hide-column=2", "--print-column=2", "--separator=\n"]
            for i, label, on in items:
                args += ["TRUE" if on else "FALSE", i, label]
        rc, out = self._run(args)
        if rc != 0:
            return None
        return [l.strip().strip('"') for l in out.splitlines() if l.strip()]

    def folder(self, start):
        args = (["--getexistingdirectory", start] if self.tool == "kdialog"
                else ["--file-selection", "--directory", "--filename", start + "/"])
        rc, out = self._run(args)
        return out if rc == 0 and out else None

    def show_text(self, path):
        args = (["--textbox", path, "760", "520"] if self.tool == "kdialog"
                else ["--text-info", "--width=760", "--height=520", "--filename", path])
        self._run(args)


def run_dialog_app(dlg, cache_dir=None):
    global _sink
    game = find_game_dir()
    if not looks_like_manhunt(game):
        dlg.info("Manhunt wasn't found in your Steam libraries. Choose the Manhunt folder next.")
        game = dlg.folder(os.path.expanduser("~"))
        if not game:
            return
    while True:
        prefix = find_prefix(game)
        st = fix_status(game, prefix)
        status = {"none": "Fix not installed yet.",
                  "ok": "Fix installed (%s)." % st["when"],
                  "broken": st["why"] + " Apply the fix again to repair it."}[st["state"]]
        if not prefix:
            status += ("\nManhunt hasn't been started on this device yet: launch it once and quit "
                       "before fixing.")
        action = dlg.choose("Manhunt folder:\n%s\n\n%s\n\nWhat do you want to do?" % (game, status), [
            ("fix", "Fix Manhunt (recommended)", True),
            ("minimal", "Apply basic fix only (no widescreen/audio mods)", False),
            ("restore", "Undo all changes", False),
            ("report", "Save a report for troubleshooting", False),
            ("launch", "Launch Manhunt", False),
        ])
        if not action:
            return
        action = action[0]
        if action == "launch":
            launch_game()
            return
        extras = []
        if action == "fix":
            extras = dlg.choose("Optional extras:", [(k, "%s - %s" % (v[0], v[1]), False)
                                                     for k, v in EXTRAS.items()], multi=True)
            if extras is None:
                continue
        if action == "restore" and not dlg.yesno("Undo everything this tool changed?"):
            continue

        log = []
        _sink = log.append
        try:
            if action in ("fix", "minimal"):
                needs_lo = run_fix(game, prefix, minimal=(action == "minimal"),
                                   extras=extras, cache_dir=cache_dir)
                if needs_lo:
                    log.append("\nSet Steam > Manhunt > Properties > Launch Options to:\n"
                               + LAUNCH_OPTIONS_FALLBACK)
            elif action == "restore":
                run_restore(game)
            else:
                path = run_report(game, prefix)
                _sink = None
                dlg.show_text(path)
                continue
        except FixError as e:
            log.append("\nERROR: " + str(e))
            dlg.error(str(e))
        finally:
            _sink = None
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write("\n".join(log) + "\n")
        dlg.show_text(f.name)
        os.remove(f.name)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #


def main():
    ap = argparse.ArgumentParser(description="%s: fix the Steam version of Manhunt for Proton." % APP_NAME)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--cli", action="store_true", help="apply the fix in the terminal (no window)")
    mode.add_argument("--minimal", action="store_true",
                      help="terminal: only fix the exe and cap FPS; no ASI loader or mods")
    mode.add_argument("--restore", action="store_true", help="terminal: undo everything this tool changed")
    mode.add_argument("--report", action="store_true", help="terminal: write ~/manhunt_report.txt")
    mode.add_argument("--install-shortcut", action="store_true",
                      help="add this tool to the application menu and desktop")
    ap.add_argument("--extras", default="",
                    help="comma-separated extras for --cli/--minimal: " + ",".join(EXTRAS))
    ap.add_argument("--game-dir", help="Manhunt folder (found automatically if omitted)")
    ap.add_argument("--prefix", help="Proton prefix (…/compatdata/12130/pfx)")
    ap.add_argument("--cache-dir", help=argparse.SUPPRESS)  # pre-downloaded zips, for testing
    ap.add_argument("--no-gui-fallback", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    args = ap.parse_args()

    try:
        if args.install_shortcut:
            install_shortcut()
            return

        terminal = args.cli or args.minimal or args.restore or args.report
        if not terminal:
            if tk_available():
                run_tk_app(args.cache_dir)
                return
            dlg = None if args.no_gui_fallback or not has_display() else Dialogs.pick()
            if dlg:
                run_dialog_app(dlg, args.cache_dir)
                return
            say("(No window available; running in the terminal.)")

        game = os.path.abspath(args.game_dir) if args.game_dir else find_game_dir()
        prefix = os.path.abspath(args.prefix) if args.prefix else find_prefix(game)
        if args.report:
            run_report(game, prefix)
            return
        check_target(game, prefix)
        extras = [e.strip() for e in args.extras.split(",") if e.strip()]
        if not args.yes:
            what = "restore the original files in" if args.restore else "fix"
            try:
                if input("Ready to %s %s. Continue? [Y/n] " % (what, game)).strip().lower() not in ("", "y", "yes"):
                    say("Cancelled.")
                    return
            except EOFError:
                pass
        if args.restore:
            run_restore(game)
        else:
            run_fix(game, prefix, minimal=args.minimal, extras=extras, cache_dir=args.cache_dir)
    except FixError as e:
        print("\nERROR: " + str(e), file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
