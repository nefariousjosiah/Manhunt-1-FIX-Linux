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
    "frontend": ("Widescreen menu textures",
                 "Sharper 1920x1080 menu and title screens (8 MB download).",
                 URL_FRONTEND),
    "models": ("Fixed rat & crow models",
               "Fixes animals that render pitch black.",
               URL_GMODELS),
    "cash": ("PS2 player texture",
             "Uses the PS2 version's texture for Cash.",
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
        else:
            shutil.move(path, dest)
        self.data["moved"].append(rel)
        self.save()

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
            if os.path.lexists(p):
                remove_path(p)
                say("  removed   " + rel)
        for rel in self.data["moved"]:
            src = self._store(rel)
            dst = os.path.join(self.game, *rel.split("/"))
            if os.path.lexists(src):
                if os.path.lexists(dst):
                    remove_path(dst)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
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
    with open(target, "wb") as f:
        f.write(data)
    bk.added(target)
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
        shutil.copy2(testapp, exe)
        bk.added(exe)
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


def install_core_mods(game, bk, ws, af):
    scripts = os.path.join(game, "scripts")
    os.makedirs(scripts, exist_ok=True)
    bk.added(scripts)
    files = {
        "ddraw.dll": zip_member(ws, "dinput8.dll"),  # Ultimate ASI Loader
        "scripts/Manhunt.WidescreenFix.asi": zip_member(ws, "scripts/Manhunt.WidescreenFix.asi"),
        "scripts/Manhunt.WidescreenFix.ini": zip_member(ws, "scripts/Manhunt.WidescreenFix.ini"),
        "scripts/AudioFix.asi": zip_member(af, "AudioFix.asi"),
    }
    for rel, data in files.items():
        place_file(game, bk, rel, data)
        say("  installed " + rel)


def install_extra(game, bk, key, zf):
    if key == "frontend":
        prefix = "manhunt.widescreenfrontend/"
        count = 0
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if info.is_dir() or not name.lower().startswith(prefix):
                continue
            place_file(game, bk, name[len(prefix):], zf.read(info))
            count += 1
        say("  installed widescreen menu textures (%d files)" % count)
    elif key == "models":
        place_file(game, bk, "levels/global/pak/gmodelspc.dff", zip_member(zf, "gmodels_fix.dff"))
        place_file(game, bk, "levels/global/pak/gmodelspc.txd", zip_member(zf, "gmodels_fix.txd"))
        say("  installed fixed rat & crow models")
    elif key == "cash":
        place_file(game, bk, "levels/global/charpak/cash_pc.txd", zip_member(zf, "ps2cash.txd"))
        say("  installed PS2 player texture")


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
    if game_is_running():
        raise FixError("Manhunt is running. Quit the game first.")
    unknown = [e for e in extras if e not in EXTRAS]
    if unknown:
        raise FixError("Unknown extra(s): %s. Choose from: %s" % (", ".join(unknown), ", ".join(EXTRAS)))

    say("Manhunt folder: " + game)
    say("Proton prefix:  " + (prefix or "(not created yet)"))

    # download everything first, so a network problem changes nothing
    say("\n[1/6] Downloading")
    zips = {}
    if not minimal:
        zips["ws"] = fetch_zip(URL_WIDESCREEN, cache_dir)
        zips["af"] = fetch_zip(URL_AUDIOFIX, cache_dir)
    for key in extras:
        zips[key] = fetch_zip(EXTRAS[key][2], cache_dir)
    if not zips:
        say("  nothing to download")

    bk = Backup(game)
    if bk.exists():
        say("\n      Undoing the previous run first, so options can be changed")
        bk.restore()
        bk = Backup(game)

    say("\n[2/6] Cleaning up files from earlier fixers")
    clean_old_mods(game, bk)
    say("\n[3/6] Fixing the executable")
    fix_executable(game, bk)
    say("\n[4/6] 60 FPS cap")
    write_dxvk_conf(game, bk)

    needs_launch_options = False
    if minimal:
        say("\n[5/6] Skipping widescreen/audio mods (minimal mode)")
    else:
        say("\n[5/6] Installing ASI loader, Widescreen Fix and AudioFix")
        install_core_mods(game, bk, zips["ws"], zips["af"])
        if prefix:
            set_wine_override(prefix, bk)
        else:
            needs_launch_options = True
            warn("No Proton prefix for Manhunt yet (the game has never been started).")
            warn("Start Manhunt once, quit, and run the fix again. Or set")
            warn("Steam > Manhunt > Properties > Launch Options to:")
            warn("    " + LAUNCH_OPTIONS_FALLBACK)

    say("\n[6/6] Extras")
    if extras:
        for key in extras:
            install_extra(game, bk, key, zips[key])
    else:
        say("  none selected")

    bk.data["options"] = {"minimal": bool(minimal), "extras": list(extras)}
    bk.save()
    say("\nDone! Start Manhunt from Steam (Game Mode is fine).")
    say("Backup of everything changed: " + bk.root)
    say("\nIf it still doesn't boot:")
    say("  1. Try again with only the basic fixes (minimal mode) to see if a mod is the problem.")
    say("  2. Set Manhunt's Launch Options to  %s  and start the game once." % LAUNCH_OPTIONS_LOG)
    say("  3. Save a report and send ~/manhunt_report.txt.")
    return needs_launch_options


def run_restore(game):
    check_target(game, None)
    if game_is_running():
        raise FixError("Manhunt is running. Quit the game first.")
    bk = Backup(game)
    if not bk.exists():
        raise FixError("Nothing to undo: no backup found in %s." % bk.root)
    say("Restoring files from " + bk.root)
    bk.restore()
    say("\nDone. The game folder is back the way it was before this tool ran.")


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


def fix_status(game):
    """Is the fix installed in `game`, and with which options?"""
    if not looks_like_manhunt(game):
        return {"installed": False}
    bk = Backup(game)
    if not bk.exists():
        return {"installed": False}
    opts = bk.data.get("options") or {}
    return {
        "installed": True,
        "when": (bk.data.get("created") or "").replace("T", " ")[:16],
        # manifests from older versions have no options: infer from the files
        "minimal": opts.get("minimal", not ci_path(game, "ddraw.dll")),
        "extras": opts.get("extras", []),
    }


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


def run_tk_app(cache_dir=None):
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, ttk

    global _sink
    root = tk.Tk()
    root.title(APP_NAME)
    root.minsize(780, 520)

    # Bigger, TV/handheld-friendly text and buttons.
    base = tkfont.nametofont("TkDefaultFont")
    family = base.cget("family")
    size = max(11, abs(int(base.cget("size"))) + 2)
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        try:
            tkfont.nametofont(name).configure(size=size)
        except tk.TclError:
            pass
    style = ttk.Style(root)
    style.configure("TButton", padding=(12, 6))
    style.configure("Big.TButton", font=(family, size + 3, "bold"), padding=(28, 12))
    style.configure("Title.TLabel", font=(family, size + 10, "bold"))
    style.configure("Sub.TLabel", foreground="#555555")
    style.configure("Good.TLabel", foreground="#1a7f37", font=(family, size + 2, "bold"))
    style.configure("Bad.TLabel", foreground="#c62828", font=(family, size + 2, "bold"))
    style.configure("Todo.TLabel", foreground="#b26a00", font=(family, size + 2, "bold"))

    log_q = queue.Queue()
    done_q = queue.Queue()  # worker thread -> UI thread (Tk calls must stay on the UI thread)
    _sink = log_q.put
    state = {"game": find_game_dir(), "prefix": None, "busy": False,
             "installed": False, "opts_open": False, "log_open": False}

    outer = ttk.Frame(root, padding=18)
    outer.pack(fill="both", expand=True)
    ttk.Label(outer, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
    ttk.Label(outer, text="Get the Steam version of Manhunt running on Steam Machine, "
                          "Steam Deck and Linux.", style="Sub.TLabel").pack(anchor="w", pady=(0, 12))

    # --- status card -----------------------------------------------------
    card = ttk.LabelFrame(outer, text=" Status ", padding=12)
    card.pack(fill="x")
    rows = {}
    for key in ("game", "proton", "fix"):
        f = ttk.Frame(card)
        f.pack(fill="x", pady=3)
        icon = ttk.Label(f, width=2)
        icon.pack(side="left", anchor="n")
        txt = ttk.Label(f, wraplength=660, justify="left")
        txt.pack(side="left", fill="x")
        rows[key] = (icon, txt)

    def set_row(key, kind, message):
        icon, txt = rows[key]
        glyph, style_name = {"good": ("✔", "Good.TLabel"), "bad": ("✖", "Bad.TLabel"),
                             "todo": ("●", "Todo.TLabel")}[kind]
        icon.configure(text=glyph, style=style_name)
        txt.configure(text=message)

    # --- big buttons -----------------------------------------------------
    actions = ttk.Frame(outer)
    actions.pack(fill="x", pady=(16, 6))
    fix_btn = ttk.Button(actions, text="Fix Manhunt", style="Big.TButton")
    fix_btn.pack(side="left")
    play_btn = ttk.Button(actions, text="▶  Play Manhunt", style="Big.TButton", command=launch_game)
    play_btn.pack(side="left", padx=12)

    status_var = tk.StringVar(value="")
    ttk.Label(outer, textvariable=status_var, style="Sub.TLabel").pack(anchor="w", pady=(6, 0))
    # the bar is only shown while something is running (an idle indeterminate
    # bar leaves a stray block behind)
    progbox = ttk.Frame(outer, height=14)
    progbox.pack(fill="x", pady=(2, 10))
    progbox.pack_propagate(False)
    prog = ttk.Progressbar(progbox, mode="indeterminate")

    # --- options (hidden until asked for) -----------------------------------
    opt_btn = ttk.Button(outer, text="▸  Options")
    opt_btn.pack(anchor="w")
    opts = ttk.Frame(outer, padding=(22, 4, 0, 6))
    mods_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(opts, text="Widescreen fix + audio looping fix (recommended)",
                    variable=mods_var).pack(anchor="w", pady=2)
    ttk.Label(opts, text="Extras:", style="Sub.TLabel").pack(anchor="w", pady=(8, 0))
    extra_vars = {}
    for key, (label, desc, _) in EXTRAS.items():
        v = tk.BooleanVar(value=False)
        extra_vars[key] = v
        ttk.Checkbutton(opts, text="%s  -  %s" % (label, desc), variable=v).pack(anchor="w", pady=1)
    ttk.Label(opts, text="Changes here take effect when you press Fix / Re-apply fix.",
              style="Sub.TLabel").pack(anchor="w", pady=(6, 0))

    def toggle_opts():
        state["opts_open"] = not state["opts_open"]
        if state["opts_open"]:
            opts.pack(fill="x", after=opt_btn)
            opt_btn.configure(text="▾  Options")
        else:
            opts.pack_forget()
            opt_btn.configure(text="▸  Options")
    opt_btn.configure(command=toggle_opts)

    # --- tools row ---------------------------------------------------------
    tools = ttk.Frame(outer)
    tools.pack(fill="x", pady=(10, 0))
    folder_btn = ttk.Button(tools, text="Choose game folder…")
    undo_btn = ttk.Button(tools, text="Undo fix")
    report_btn = ttk.Button(tools, text="Troubleshooting report")
    log_btn = ttk.Button(tools, text="▸  Details")
    for b in (folder_btn, undo_btn, report_btn, log_btn):
        b.pack(side="left", padx=(0, 8))

    logf = ttk.Frame(outer)
    text = tk.Text(logf, height=12, wrap="word", state="disabled")
    sb = ttk.Scrollbar(logf, command=text.yview)
    text.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    text.pack(side="left", fill="both", expand=True)

    def show_log(show=None):
        state["log_open"] = (not state["log_open"]) if show is None else show
        if state["log_open"]:
            logf.pack(fill="both", expand=True, pady=(10, 0), after=tools)
            log_btn.configure(text="▾  Details")
        else:
            logf.pack_forget()
            log_btn.configure(text="▸  Details")
    log_btn.configure(command=show_log)

    # --- state -------------------------------------------------------------
    def refresh(load_options=False):
        g = state["game"]
        ok = looks_like_manhunt(g)
        if ok:
            set_row("game", "good", "Manhunt found:  " + g)
        elif g:
            set_row("game", "bad", "That folder isn't a Manhunt install:  %s\n"
                                   "Click \"Choose game folder…\" and pick the Manhunt folder." % g)
        else:
            set_row("game", "bad", "Manhunt wasn't found in your Steam library. Install it in Steam "
                                   "first, or click \"Choose game folder…\".")
        state["prefix"] = find_prefix(g) if ok else None
        if state["prefix"]:
            set_row("proton", "good", "Proton is set up for Manhunt.")
        else:
            set_row("proton", "todo", "Manhunt hasn't been started on this device yet. Press Play once, "
                                      "quit the game (a crash or black screen is fine), then press Fix.")
        st = fix_status(g)
        state["installed"] = st["installed"]
        if st["installed"]:
            set_row("fix", "good", "Fix installed (%s). You're ready to play!" % st["when"])
            fix_btn.configure(text="Re-apply fix")
            if load_options:
                mods_var.set(not st["minimal"])
                for k, v in extra_vars.items():
                    v.set(k in st["extras"])
        else:
            set_row("fix", "todo", "Fix not installed yet. Press \"Fix Manhunt\".")
            fix_btn.configure(text="Fix Manhunt")
        set_buttons()

    def set_buttons():
        ok = looks_like_manhunt(state["game"]) and not state["busy"]
        for b, enabled in ((fix_btn, ok), (undo_btn, ok and state["installed"]),
                           (folder_btn, not state["busy"]), (report_btn, not state["busy"]),
                           (play_btn, not state["busy"])):
            b.state(["!disabled"] if enabled else ["disabled"])

    # --- background work -------------------------------------------------
    def pump():
        try:
            while True:
                line = log_q.get_nowait()
                if line.lstrip().startswith("[") or line.startswith("  downloading"):
                    status_var.set(line.strip())
                text.configure(state="normal")
                text.insert("end", line + "\n")
                text.see("end")
                text.configure(state="disabled")
        except queue.Empty:
            pass
        try:
            while True:
                finish(*done_q.get_nowait())
        except queue.Empty:
            pass
        root.after(100, pump)

    def worker(busy_text, fn, done=None):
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

        state["busy"] = True
        set_buttons()
        status_var.set(busy_text)
        prog.pack(fill="both", expand=True)
        prog.start(12)
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.configure(state="disabled")
        threading.Thread(target=target, daemon=True).start()

    def finish(ok, result, done):
        state["busy"] = False
        prog.stop()
        prog.pack_forget()
        refresh()
        if not ok:
            status_var.set("Something went wrong. Details are shown below.")
            show_log(True)
            messagebox.showerror(APP_NAME, result)
        else:
            status_var.set("")
            if done:
                done(result)

    # --- actions -----------------------------------------------------------
    def watch_for_prefix(tries=200):
        """After Play is pressed on a never-started game, notice when Proton is ready."""
        if find_prefix(state["game"]):
            refresh()
            status_var.set("Proton is ready. Quit Manhunt if it's still open, then press Fix Manhunt.")
        elif tries > 0:
            root.after(3000, lambda: watch_for_prefix(tries - 1))

    def do_fix():
        if state["busy"] or not looks_like_manhunt(state["game"]):
            return
        # read every Tk variable here, on the UI thread, before the worker starts
        g, p = state["game"], state["prefix"]
        extras = [k for k, v in extra_vars.items() if v.get()]
        minimal = not mods_var.get()
        if not p and not minimal:
            ans = messagebox.askyesnocancel(
                APP_NAME,
                "Manhunt hasn't been started on this device yet, so Proton isn't set up for it.\n\n"
                "Yes: start Manhunt now. Quit it once it opens (a crash or black screen is fine), "
                "then press Fix Manhunt again.\n\n"
                "No: fix anyway. You'll need to paste a Steam launch option by hand.")
            if ans is None:
                return
            if ans:
                launch_game()
                status_var.set("Waiting for Manhunt to start for the first time…")
                watch_for_prefix()
                return

        def done(needs_lo):
            if needs_lo:
                root.clipboard_clear()
                root.clipboard_append(LAUNCH_OPTIONS_FALLBACK)
                messagebox.showinfo(
                    APP_NAME,
                    "Almost done! One manual step:\n\nIn Steam, open Manhunt > Properties > "
                    "Launch Options and paste:\n\n%s\n\n(It's already copied to the clipboard.)"
                    % LAUNCH_OPTIONS_FALLBACK)
            elif messagebox.askyesno(APP_NAME, "Manhunt is fixed!\n\nPlay it now?"):
                launch_game()
        worker("Fixing Manhunt…",
               lambda: run_fix(g, p, minimal=minimal, extras=extras, cache_dir=cache_dir), done)

    def do_restore():
        g = state["game"]
        if messagebox.askyesno(APP_NAME, "Undo the fix and put the game folder back the way it was?"):
            worker("Undoing the fix…", lambda: run_restore(g),
                   lambda _: messagebox.showinfo(APP_NAME, "Done. The original files are back."))

    def do_report():
        g, p = state["game"], state["prefix"]

        def done(path):
            has_log = os.path.isfile(os.path.join(os.path.expanduser("~"), "steam-%s.log" % APP_ID))
            msg = "Report saved to:\n%s\n\n" % path
            if not has_log:
                msg += ("Tip: for a more useful report, set Manhunt's Launch Options in Steam to\n"
                        "%s\nstart the game once, then make the report again.\n\n" % LAUNCH_OPTIONS_LOG)
            if messagebox.askyesno(APP_NAME, msg + "Open the report now?"):
                open_with_system(path)
        worker("Writing report…", lambda: run_report(g, p), done)

    def choose_folder():
        d = filedialog.askdirectory(title="Choose the Manhunt folder",
                                    initialdir=state["game"] or os.path.expanduser("~"))
        if d:
            state["game"] = os.path.abspath(d)
            refresh(load_options=True)

    def do_play():
        launch_game()
        if looks_like_manhunt(state["game"]) and not state["prefix"]:
            status_var.set("Waiting for Manhunt to start for the first time…")
            watch_for_prefix()

    play_btn.configure(command=do_play)
    fix_btn.configure(command=do_fix)
    undo_btn.configure(command=do_restore)
    report_btn.configure(command=do_report)
    folder_btn.configure(command=choose_folder)
    root.bind("<Return>", lambda _e: do_fix())

    refresh(load_options=True)
    pump()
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
        st = fix_status(game)
        status = ("Fix installed (%s)." % st["when"]) if st["installed"] else "Fix not installed yet."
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
