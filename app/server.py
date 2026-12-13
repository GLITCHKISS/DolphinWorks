"""DolphinWorks: the development hub (prototype).

    Run app\\DolphinWorks.exe (or: python app/server.py)

A local web app in its own window: this file serves the interface (app/ui) on 127.0.0.1 and does
the work behind it -- finding the projects (every Octave project, .octp, under C:\\DolphinWorks\\Projects
and the folders added in Settings), building them with Octave (the toolchain chosen, devkitPro's or
gekko-toolchain), running the disc image in Dolphin (Fast or Accurate), opening the editor,
copying the disc image to an SD card, and watching for a USB Gecko and SD cards. DolphinWorks.exe
runs it with --no-window and shows it in its own window (WebView2), ending it when that closes; run
directly, it opens Microsoft Edge in app mode, with a profile of its own, and closing that stops it.

Only Python's standard library: nothing to install.
"""
import base64
import ctypes
import hashlib
import io
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import disc
import luaapi

HERE = Path(__file__).resolve().parent
UI = HERE / 'ui'
STATE = HERE / '.state.json'                       # the user's choices (not in git)
DOCUMENTS = Path.home() / 'Documents'
DW_ROOT = Path(r'C:\DolphinWorks')                 # where dolphinworks.bat installs
NO_WINDOW, LOW_PRIORITY = 0x08000000, 0x4000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000          # (out of DolphinWorks.exe's job: outlives its window)
VERSION = '0.3.5 (prototype)'
BUILD_OUTPUT = re.compile(r'\\(Packaged|Intermediate)\\', re.I)   # a build's copy of the project: never listed


# --- state ----------------------------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(**changes):
    state = load_state()
    state.update(changes)
    STATE.write_text(json.dumps(state, indent=1))
    return state


# --- what's on this PC ----------------------------------------------------------------------------

def toolchain_path(candidate):
    if not candidate:
        return None
    if candidate.startswith('/') and len(candidate) > 2 and candidate[2] == '/':
        candidate = f'{candidate[1].upper()}:{candidate[2:]}'
    elif candidate.startswith('/opt/devkitpro'):
        candidate = r'C:\devkitPro'
    path = Path(candidate)
    return path if (path / 'devkitPPC' / 'bin' / 'powerpc-eabi-gcc.exe').exists() else None


def toolchain_label(path):
    kind = 'gekko-toolchain' if (path / 'VERSIONS.txt').exists() else 'devkitPro'
    version = ''
    try:
        version = next(l.split()[1].split('-')[0] for l in (path / 'VERSIONS.txt').read_text().splitlines()
                       if l.startswith('devkitPPC '))
    except (OSError, StopIteration, IndexError):
        db = path / 'msys2' / 'var' / 'lib' / 'pacman' / 'local'
        found = sorted(m.group(1) for d in (db.iterdir() if db.is_dir() else ())
                       for m in [re.match(r'devkitPPC-(r[0-9.]+)-', d.name)] if m)
        version = found[-1] if found else ''
    return f'{kind} {version}'.strip()


def find_toolchains():
    found = []
    for candidate in (os.environ.get('DEVKITPRO'), r'C:\devkitPro', r'C:\gekko-toolchain',
                      str(DW_ROOT / 'gekko-toolchain'), *load_state().get('toolchain_folders', [])):
        path = toolchain_path(candidate)
        if path and all(path.resolve() != p.resolve() for p in found):
            found.append(path)
    return found


def octave_version(folder):
    """The engine's release: as setup installed it, else its git tag ("v2.2", or "v2.2+3" three commits on)."""
    try:
        key = ('octave', str(folder).lower(), (folder / 'Octave.exe').stat().st_mtime)
    except OSError:
        return None
    if key not in VERSIONS:
        version = None
        try:
            version = (folder / '.dolphinworks-release').read_text().strip()
        except OSError:
            try:
                out = subprocess.run(['git', '-C', str(folder), 'describe', '--tags', '--match', 'v*'], capture_output=True,
                                     text=True, timeout=10, creationflags=NO_WINDOW).stdout.strip()
                m = re.match(r'(v[0-9.]+)(?:-([0-9]+)-g[0-9a-f]+)?$', out)
                version = m and m.group(1) + (f'+{m.group(2)}' if m.group(2) else '')
            except (OSError, subprocess.SubprocessError):
                pass
        VERSIONS[key] = version
    return VERSIONS[key]


def find_octave():
    for path in (load_state().get('octave'), DW_ROOT / 'Octave-libogc', DOCUMENTS / 'octave-libogc'):
        if path and (Path(path) / 'Octave.exe').exists():
            return Path(path)
    return None


def find_dolphins():
    """Every Dolphin on this PC: DolphinWorks' own, the usual places, and the ones set in Settings."""
    found = []
    st = load_state()
    for path in (st.get('dolphin'), DW_ROOT / 'Dolphin', DOCUMENTS / 'octave-libogc' / 'Dolphin-x64',
                 DOCUMENTS / 'Dolphin-x64', Path.home() / 'Downloads' / 'Dolphin-x64', *st.get('dolphin_folders', [])):
        if path and (Path(path) / 'Dolphin.exe').exists() and all(Path(path).resolve() != p.resolve() for p in found):
            found.append(Path(path))
    return found


def find_dolphin():
    """(folder, has DolphinWorks' Fast and Accurate profiles): the one chosen, else the first found."""
    found = find_dolphins()
    if not found:
        return None, False
    return found[0], (found[0] / 'User-Accurate').is_dir()


VERSIONS = {}                                      # (the exe, its time) -> its version: read once


def dolphin_version(folder):
    try:
        key = (str(folder).lower(), (folder / 'Dolphin.exe').stat().st_mtime)
    except OSError:
        return 'installed'
    if key not in VERSIONS:
        VERSIONS[key] = read_dolphin_version(folder)
    return VERSIONS[key]


def read_dolphin_version(folder):
    try:
        return (folder / '.dolphinworks-release').read_text().strip()
    except OSError:
        try:
            data = (folder / 'Dolphin.exe').read_bytes()
            # its user agent, "Dolphin/2609" or "Dolphin/2609-1"; else the bare version string
            m = (re.search(rb'Dolphin/(2[0-9]{3}(?:-[0-9]+)?)\x00', data) or re.search(rb'\x00(2[0-9]{3}-[0-9]+)\x00', data)
                 or re.search(rb'\x00(2[0-9]{3})\x00[0-9a-f]{40}\x00', data))
            return m.group(1).decode() if m else 'installed'
        except OSError:
            return 'installed'


def usb_gecko():
    """The COM port of an FTDI serial device (the USB Gecko's chip), or None."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\SERIALCOMM') as key:
            i = 0
            while True:
                name, value, _ = winreg.EnumValue(key, i)
                if 'VCP' in name.upper():
                    return value
                i += 1
    except OSError:
        return None


def sd_cards():
    """Removable drives: [{'drive': 'F:', 'label': ..., 'free_gb': ...}]."""
    k32 = ctypes.windll.kernel32
    mask, out = k32.GetLogicalDrives(), []
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f'{chr(65 + i)}:\\'
        if k32.GetDriveTypeW(root) != 2:                # DRIVE_REMOVABLE
            continue
        label = ctypes.create_unicode_buffer(64)
        if not k32.GetVolumeInformationW(root, label, 64, None, None, None, None, 0):
            continue                                     # (a reader with no card)
        free = ctypes.c_ulonglong()
        k32.GetDiskFreeSpaceExW(root, None, None, ctypes.byref(free))
        out.append({'drive': root[:2], 'label': label.value or 'SD card', 'free_gb': round(free.value / 2**30, 1)})
    return out


# --- projects -------------------------------------------------------------------------------------

def project_name(octp):
    try:
        for line in octp.read_text(errors='replace').splitlines():
            if line.startswith('name='):
                return line[5:].strip()
    except OSError:
        pass
    return octp.stem


def repo_root(octp):
    """The project's repository: the nearest folder above the .octp holding .git or a README."""
    for folder in (octp.parent, *octp.parent.parents):
        if (folder / '.git').exists() or (folder / 'README.md').exists():
            return folder
        if folder == DOCUMENTS or len(folder.parts) <= 2:
            break
    return octp.parent


def find_art(root):
    """(banner, screenshot) paths for a project: its own banner.png (the one chosen on its page, the art up top) first,
    else its README's first image or one of its docs'; the screenshot, the README's next image."""
    banner = screenshot = None
    if (root / 'banner.png').exists():
        banner = root / 'banner.png'
    readme = root / 'README.md'
    if readme.exists():
        for m in re.finditer(r'!\[[^\]]*\]\(([^)\s]+)\)|<img[^>]*src="([^"]+)"', readme.read_text(errors='replace')):
            path = root / (m.group(1) or m.group(2))
            if path.exists() and path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
                if banner is None:
                    banner = path
                elif screenshot is None and 'builder' not in path.name.lower():
                    screenshot = path
    for name in ('docs/header.png', 'art/readme.png', 'docs/banner.png'):
        if banner is None and (root / name).exists():
            banner = root / name
    return banner, screenshot


DEFAULT_ROOTS = [DW_ROOT / 'Projects']             # more are added in Settings


def project_roots():
    """The folders searched for projects: the defaults (unless removed), then the user's own."""
    st = load_state()
    hidden = [h.lower() for h in st.get('hidden_roots', [])]
    return [p for p in DEFAULT_ROOTS if str(p).lower() not in hidden] + [Path(p) for p in st.get('project_roots', [])]


def pick_folder(title='Choose a folder with Octave projects'):
    """Windows' folder picker (Tk's, in a process of its own so it never blocks the server)."""
    code = ('import sys, tkinter, tkinter.filedialog as fd; r = tkinter.Tk(); r.withdraw(); '
            'r.attributes("-topmost", True); '
            'print(fd.askdirectory(parent=r, title=sys.argv[1], mustexist=True) or "")')
    out = subprocess.run([sys.executable, '-c', code, title], capture_output=True, text=True, creationflags=NO_WINDOW)
    return out.stdout.strip() or None


# the paths set in Settings: (title of the picker, what the folder must hold)
PATHS = {
    'toolchain': ('Choose the toolchain folder (devkitPro or gekko-toolchain)', r'devkitPPC\bin\powerpc-eabi-gcc.exe'),
    'octave': ('Choose the Octave-libogc folder', 'Octave.exe'),
    'dolphin': ('Choose the Dolphin folder', 'Dolphin.exe'),
}


def set_path(kind, folder=None):
    """Sets the toolchain, engine or Dolphin folder: (ok, message)."""
    title, needs = PATHS[kind]
    folder = folder or pick_folder(title)
    if not folder:
        return False, None
    folder = Path(folder).resolve()
    if not (folder / needs).exists():
        return False, f'{folder} has no {needs}.'
    if kind in ('toolchain', 'dolphin'):                        # kept in the Quick Settings list too
        extra = load_state().get(f'{kind}_folders', [])
        if str(folder).lower() not in [e.lower() for e in extra]:
            save_state(**{f'{kind}_folders': extra + [str(folder)]})
    save_state(**{kind: str(folder)})
    return True, str(folder)


def disc_image(octp, name):
    """The project's disc image: where Octave packages it (Packaged\\GameCube), or beside the project
    (where some projects keep theirs); the newer if both. Not built yet: the Packaged path."""
    packaged = octp.parent / 'Packaged' / 'GameCube' / f'{name}.iso'
    found = [p for p in (packaged, octp.parent / f'{name}.iso') if p.exists()]
    return max(found, key=lambda p: p.stat().st_mtime) if found else packaged


def gamecube_disc_name(iso):
    """The name in a GameCube disc image's header, or None if it isn't one (no GameCube magic)."""
    try:
        with open(iso, 'rb') as f:
            head = f.read(0x60)
    except OSError:
        return None
    if len(head) < 0x60 or head[0x1C:0x20] != b'\xc2\x33\x9f\x3d':
        return None
    return head[0x20:0x60].split(b'\0', 1)[0].decode('latin-1').strip() or iso.stem


def scan_disc_images(roots, projects):
    """GameCube disc images that aren't a project's own (homebrew, tests): listed to run in Dolphin or put on
    an SD card; no Build, no editor."""
    inside = [Path(p['root']).resolve() for p in projects]
    seen, found = set(), []
    for base in roots:
        if not base.is_dir():
            continue
        for depth in ('*.iso', '*/*.iso', '*/*/*.iso'):
            for iso in base.glob(depth):
                key = str(iso.resolve()).lower()
                if key in seen or BUILD_OUTPUT.search(str(iso)) or any(iso.resolve().is_relative_to(r) for r in inside):
                    continue
                seen.add(key)
                title = gamecube_disc_name(iso)
                if not title:
                    continue
                stat = iso.stat()
                found.append({
                    'id': '', 'name': iso.stem, 'title': title, 'octp': None, 'kind': 'disc',
                    'root': str(iso.parent), 'iso': str(iso), 'built': True,
                    'last_build': time.strftime('%Y-%m-%d %H:%M', time.localtime(stat.st_mtime)),
                    'size_mb': round(stat.st_size / 2**20, 1), 'screenshot': None,
                    # its pictures, if it has them beside it: banner.png (the art up top), icon.png (the list's)
                    'banner': str(iso.parent / 'banner.png') if (iso.parent / 'banner.png').exists() else None,
                    'icon': str(iso.parent / 'icon.png') if (iso.parent / 'icon.png').exists() else None,
                    'builder': None, 'engine': 'Disc image', 'modified': stat.st_mtime,
                    'elf': str(iso.with_suffix('.elf')) if iso.with_suffix('.elf').exists() else None,
                })
    return found


def disc_details(p, octave):
    """What the disc says about itself -- its header, its banner (opening.bnr: the picture, title, maker and
    description Swiss and Dolphin show) -- and what the memory card shows for its saves (title, description,
    icon, banner). The Project Details, Banner and Memory Card cards show them, and edit them in place."""
    info = disc.read_disc(p['iso']) if p['built'] else None
    folder = Path(p['octp']).parent if p['octp'] else None
    own = folder / 'opening.bnr' if folder else None            # an Octave project's own: what its builds put on the disc
    own_bnr = disc.read_bnr(own, 0, own.stat().st_size) if own and own.exists() else None
    p['disc'] = {k: v for k, v in info.items() if k not in ('bnr', 'card_icon', 'card_banner')} if info else None
    p['bnr'] = (info and info['bnr']) or own_bnr                # (what the disc shows; before a build, the project's)
    p['bnr_places'] = [b for b in ((info or {}).get('bnr'), own_bnr) if b]
    p['bnr_file'] = str(own) if own else None
    p['bnr_default'] = str(octave / 'Standalone' / 'Tools' / 'opening.bnr') if octave else None
    p['card'] = disc.read_card(folder, info)
    p['saves'] = bool(p['card']) or (disc.game_saves(folder) if folder else None)   # (None: can't tell, a disc alone)


def edit_banners(project):
    """The banners an edit goes into: the disc's, and an Octave project's own (made if it has none, so the
    next build keeps the edit)."""
    places = list(project['bnr_places'])
    if project['bnr_file'] and not Path(project['bnr_file']).exists():
        disc_bnr = places[0] if places else None
        places.append(disc.make_bnr(project['bnr_file'], disc_bnr, project['bnr_default']))
    if not places:
        raise ValueError('This disc has no banner (opening.bnr): adding one means rebuilding the disc.')
    return places


def edit_text(project, field, value):
    if field in ('game_id', 'name'):
        if not project['disc']:
            raise ValueError('Build it first: there is no disc image yet.')
        disc.write_header(project['iso'], field, value)
    elif field in disc.BNR_TEXT:
        for bnr in edit_banners(project):
            disc.write_bnr(bnr, field, value)
    elif field in ('card_title', 'card_description'):
        disc.set_card_text(project['card'], field[len('card_'):], value)
    else:
        raise ValueError(f'Not a field: {field}')


def edit_picture(project, which, frames):
    """A new picture (RGBA frames: more than one only for the memory card's icon, which animates). A note, or None."""
    if which == 'banner':
        if len(frames) != 1:
            raise ValueError("The disc's banner is one picture: only the memory card's icon animates.")
        disc.set_bnr_picture(edit_banners(project), frames[0])
    elif which in ('card_icon', 'card_banner'):
        return disc.set_card_picture(project['card'], which[len('card_'):], frames)
    else:
        raise ValueError(f'Not a picture: {which}')


PROJECT_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_]{0,31}$')
GITIGNORE = 'Packaged/\nBuild/\nIntermediate/\nGenerated/\n'


def new_project(name, kind, where):
    """A new Octave game, made in code (no editor), from Octave's own Template: <where>/<name>/ with <name>.octp,
    Config.ini, Assets/, Scripts/ (with an engine that runs Lua) -- and for Lua, Scripts/Startup.lua and Game.lua
    (the game); for C++, Source/Main.cpp and Makefile_GCN (the engine found through OCTAVE, else this Octave's path),
    as the engine's Template has them (a Lua-less engine's Main.cpp sets no embedded scripts). It builds and runs as
    it is: "Hello, GameCube!", and A counts. Returns the .octp."""
    octave = find_octave()
    template = octave / 'Template' if octave else None
    has_lua = engine_has_lua(octave)
    if kind not in ('lua', 'cpp'):
        raise ValueError('Lua or C++?')
    if kind == 'lua' and has_lua is False:
        raise ValueError(NO_LUA)
    # (what each kind is made from: an engine without Lua has no Lua game in its Template, Scripts/ and all)
    needs = template and template / ('Scripts/Startup.lua' if kind == 'lua' else 'Source/Main.cpp')
    if not needs or not needs.exists():
        raise ValueError("This Octave's Template is older than DolphinWorks' New project: update it (Engine page).")
    if not PROJECT_NAME.match(name or ''):
        raise ValueError('A name is a letter, then letters, digits or _ (up to 32): it names the disc and its files.')
    where = Path(where)
    if not where.is_dir():
        raise ValueError(f'Not a folder: {where}')
    root = where / name
    if root.exists():
        raise ValueError(f'{root} is there already.')
    named = lambda text: text.replace('OctTemplate', name)
    (root / 'Assets').mkdir(parents=True)
    if has_lua is not False:                       # (scripts beside the game: only with an engine that runs them)
        (root / 'Scripts').mkdir()
    (root / f'{name}.octp').write_text(f'name={name}\nassets=Assets\n', newline='\n')
    (root / 'Config.ini').write_text(named((template / 'Config.ini').read_text()), newline='\n')
    if kind == 'lua':
        for f in ('Startup.lua', 'Game.lua'):
            shutil.copy2(template / 'Scripts' / f, root / 'Scripts' / f)
    else:
        shutil.copytree(template / 'Source', root / 'Source')
        makefile = named((template / 'Makefile_GCN').read_text())
        makefile = makefile.replace('$(abspath $(CURDIR)/../octave-libogc)', octave.as_posix())   # (where it is here)
        (root / 'Makefile_GCN').write_text(makefile, newline='\n')
    (root / '.gitignore').write_text(GITIGNORE, newline='\n')
    (root / 'README.md').write_text(
        f'# {name}\n\nA GameCube game made with Octave-libogc, in {"Lua" if kind == "lua" else "C++"}: '
        + ('`Scripts/Startup.lua` starts it, and `Scripts/Game.lua` is the game.' if kind == 'lua' else
           '`Source/Main.cpp` is the game (the engine calls its hooks).')
        + '\n\nBuild it with DolphinWorks, or `Octave.exe -headless -project ' + f'{name}.octp -build GameCube`.\n',
        newline='\n')
    # its folder searched for projects, if it isn't already
    st = load_state()
    roots = st.get('project_roots', [])
    if not any(where.resolve() == r.resolve() or where.resolve().is_relative_to(r.resolve()) for r in project_roots()):
        save_state(project_roots=roots + [str(where.resolve())])
    return root / f'{name}.octp'


# --- the Content page: a game's files, its assets (Octave's octkit) and its code -----------------------

CONTENT_SKIP = {'Packaged', 'Build', 'Intermediate', 'Generated', 'Saves', '.git', '.vs', '__pycache__'}
TEXT_FILES = {'.lua', '.cpp', '.c', '.h', '.hpp', '.inl', '.ini', '.md', '.json', '.py', '.txt', '.octp', '.glsl', '.bat'}
MEDIA = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.bmp': 'image/bmp', '.webp': 'image/webp',
         '.wav': 'audio/wav', '.ogg': 'audio/ogg', '.mp3': 'audio/mpeg', '.flac': 'audio/flac',
         '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime', '.ttf': 'font/ttf'}
LUA_API = {'key': None, 'api': None}


def project_folder(project):
    if not project or not project.get('octp'):
        raise ValueError('A disc image on its own has no project files.')
    return Path(project['octp']).parent


def project_file(project, rel):
    """A path inside the project folder (never outside it)."""
    folder = project_folder(project).resolve()
    path = (folder / str(rel)).resolve()
    if path != folder and folder not in path.parents:
        raise ValueError('Not in the project.')
    return path


def octkit(octave):
    tool = octave / 'Tools' / 'octkit.py' if octave else None
    return tool if tool and tool.exists() else None


def content(project):
    """The project's files as a tree (build output left out), and octkit's view of Raw/: each source's asset."""
    folder = project_folder(project)

    def walk(d):
        out = []
        for e in sorted(d.iterdir(), key=lambda e: (e.is_file(), e.name.lower())):
            if e.name in CONTENT_SKIP or e.name.startswith('.') and e.is_dir():
                continue
            rel = e.relative_to(folder).as_posix()
            if e.is_dir():
                out.append({'name': e.name, 'path': rel, 'dir': True, 'children': walk(e)})
            else:
                st = e.stat()
                out.append({'name': e.name, 'path': rel, 'size': st.st_size, 'time': st.st_mtime})
        return out
    tool = octkit(find_octave())
    assets = []
    if tool and (folder / 'Raw').is_dir():
        try:
            out = subprocess.run([sys.executable, str(tool), 'status', str(folder)], capture_output=True, timeout=120,
                                 creationflags=NO_WINDOW).stdout
            assets = json.loads(out.decode('utf-8', 'replace').strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            assets = []
    for a in assets:
        a['path'] = Path(a['path']).relative_to(folder).as_posix() if a.get('path') else None
    return {'root': str(folder), 'tree': walk(folder), 'assets': assets, 'octkit': bool(tool),
            'kind': 'cpp' if (folder / 'Makefile_GCN').exists() else 'lua'}


def lua_api():
    octave = find_octave()
    folder = octave / 'Engine' / 'Source' / 'LuaBindings' if octave else None
    key = (str(folder), max((f.stat().st_mtime for f in folder.glob('*_Lua.cpp')), default=0)) if folder and folder.is_dir() else None
    if key and LUA_API['key'] != key:
        LUA_API.update(key=key, api=luaapi.read_api(octave))
    return LUA_API['api'] or {'classes': {}, 'tables': {}, 'enums': {}, 'globals': {}}


def convert_assets(project, everything=False):
    """octkit, for the project's Raw/: its new and changed files into Assets/. True if nothing failed."""
    folder = project_folder(project)
    tool = octkit(find_octave())
    if not (folder / 'Raw').is_dir():
        return True
    if not tool:
        JOBS.emit('line', text="This Octave has no octkit (Tools/octkit.py): update it (Engine page).", level='error')
        return False
    JOBS.emit('progress', step='converting assets')
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    proc = subprocess.Popen([sys.executable, str(tool), 'convert', str(folder)] + (['--all'] if everything else []),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            startupinfo=startup, creationflags=NO_WINDOW | LOW_PRIORITY)
    result = None
    for raw in proc.stdout:
        try:
            e = json.loads(raw.decode('utf-8', 'replace'))
        except ValueError:
            text = raw.decode('utf-8', 'replace').rstrip()
            if text:
                JOBS.emit('line', text=text, level=level_of(text))
            continue
        if e.get('kind') == 'line':
            JOBS.emit('line', text=e['text'], level=e.get('level', 'info'))
        elif e.get('kind') == 'done':
            result = e
    proc.wait()
    if result is None:
        JOBS.emit('line', text='octkit stopped without finishing: the lines above say why.', level='error')
        return False
    if result['made'] or result['failed']:
        JOBS.emit('line', text=f'Assets: {result["made"]} converted' + (f', {result["failed"]} failed' if result['failed'] else '')
                  + f' ({result["seconds"]} s)', level='error' if result['failed'] else 'success')
    else:
        JOBS.emit('line', text='Assets: up to date', level='info')
    return not result['failed']


def raw_moved(project, old_rel, new_rel):
    """A file (or folder) in Raw/ moved or renamed: its asset settings follow it (Raw/assets.json, by its path in
    Raw/), and what was made of it is removed, to be made again where it now is (Assets/ mirrors Raw/)."""
    folder = project_folder(project)
    old_raw, new_raw = old_rel.split('/', 1)[1] if '/' in old_rel else '', new_rel.split('/', 1)[1] if '/' in new_rel else ''
    under = lambda key, base: key == base or key.startswith(base + '/')
    settings_file, made_file = folder / 'Raw' / 'assets.json', folder / 'Intermediate' / 'octkit.json'
    try:
        data = json.loads(settings_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    assets = data.get('assets', {})
    for key in [k for k in assets if under(k, old_raw)]:
        assets[new_raw + key[len(old_raw):]] = assets.pop(key)
    if assets:
        settings_file.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    try:
        made = json.loads(made_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        made = {}
    for key in [k for k in made if under(k.split('#')[0], old_raw)]:
        value = made.pop(key)
        for path in ([value] if key.endswith('#path') else value if key.endswith('#paths') else []):
            try:
                Path(path).unlink()
            except OSError:
                pass
    if made_file.exists():
        made_file.write_text(json.dumps(made, indent=1, sort_keys=True), encoding='utf-8')


def to_recycle_bin(path):
    """A file or folder into Windows' Recycle Bin (not gone for good)."""
    kind = 'DeleteDirectory' if Path(path).is_dir() else 'DeleteFile'
    script = (f"Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::{kind}("
              f"'{str(path)}', 'OnlyErrorDialogs', 'SendToRecycleBin')")
    run = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True, text=True, timeout=60,
                         creationflags=NO_WINDOW)
    if Path(path).exists():
        raise ValueError(f'Not deleted: {run.stderr.strip()[:200] or "it may be in use"}')


def update_asset_settings(project, source, settings):
    folder = project_folder(project)
    path = folder / 'Raw' / 'assets.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    entry = data.setdefault('assets', {}).setdefault(source, {})
    allowed = {'name', 'filter', 'wrap', 'mipmaps', 'force_hq', 'downsample', 'mode', 'rate', 'volume', 'pitch',
               'max_instances', 'quality', 'scale', 'lit', 'cull', 'preset', 'width', 'height', 'fps', 'audio_channels', 'sample_rate',
               'native_resolution', 'native_fps', 'native_audio'}
    for k, v in settings.items():
        if k in allowed:
            entry[k] = v
    if 'name' in entry and not re.match(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$', str(entry['name'])):
        raise ValueError('An asset name is letters, digits and _ (it names its file, and LoadAsset finds it by it).')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + '\n', encoding='utf-8')


SCRIPT_TEMPLATE = """-- {name}: a node script. Put it on a node (node:SetScriptFile("{name}.lua")): Create runs once, Tick every frame.
{name} = {{}}

function {name}:Create()
end

function {name}:Tick(deltaTime)
end
"""


def run_build_py(project):
    """The project's own build step, build.py, if it has one: Python, with octkit importable. True if it passed."""
    folder = project_folder(project)
    script = folder / 'build.py'
    if not script.exists():
        return True
    octave = find_octave()
    JOBS.emit('progress', step='build.py')
    JOBS.emit('line', text='Running build.py', level='info')
    env = dict(os.environ, PROJECT=str(folder), OCTAVE=str(octave or ''), PYTHONUNBUFFERED='1',
               PYTHONPATH=os.pathsep.join(filter(None, [str(octave / 'Tools') if octave else '', os.environ.get('PYTHONPATH', '')])))
    python = Path(sys.executable)
    if python.name.lower() == 'pythonw.exe' and (python.parent / 'python.exe').exists():
        python = python.parent / 'python.exe'                       # (output to read)
    ok = run_logged([str(python), str(script)], folder, env)
    if not ok:
        JOBS.emit('line', text='build.py failed: the lines above say why. The build stopped.', level='error')
    return ok


def find_blender():
    for root in (Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Blender Foundation',
                 Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Blender Foundation'):
        found = sorted(root.glob('*/blender.exe')) if root.is_dir() else []
        if found:
            return found[-1]
    return None


def find_visual_studio():
    """devenv.exe of the newest Visual Studio, or None."""
    vs = visual_studio()
    if vs and vs[1]:
        devenv = Path(vs[1]) / 'Common7' / 'IDE' / 'devenv.exe'
        return devenv if devenv.exists() else None
    return None


def write_code_settings(project):
    """What an editor needs to know about an Octave game's code: for C++, where Octave's and libogc's headers
    are and the GameCube's defines -- Visual Studio's CppProperties.json, VS Code's .vscode/c_cpp_properties.json;
    for Lua (VS Code), Octave's API as annotations (.vscode/octave_api.lua) for its Lua extension."""
    folder = project_folder(project)
    octave = find_octave()
    dkp = chosen_toolchain()
    includes = ['${workspaceRoot}/Source']
    if octave:
        includes += [(octave / x).as_posix() for x in ('Engine/Source', 'Engine/Source/Engine', 'External', 'External/Bullet')]
    if dkp:
        includes += [(dkp / x).as_posix() for x in ('libogc/include', 'devkitPPC/powerpc-eabi/include')]
    has_lua = engine_has_lua(octave) is not False
    defines = ['PLATFORM_GAMECUBE=1', 'PLATFORM_DOLPHIN=1', 'API_GX=1', 'GEKKO=1'] + (['LUA_ENABLED=1'] if has_lua else [])
    if (folder / 'Source').is_dir():
        (folder / 'CppProperties.json').write_text(json.dumps({'configurations': [
            {'name': 'GameCube', 'includePath': includes, 'defines': defines, 'intelliSenseMode': 'linux-gcc-x86'}]}, indent=2) + '\n')
    vscode = folder / '.vscode'
    vscode.mkdir(exist_ok=True)
    (vscode / 'c_cpp_properties.json').write_text(json.dumps({'version': 4, 'configurations': [
        {'name': 'GameCube', 'includePath': [i.replace('${workspaceRoot}', '${workspaceFolder}') for i in includes],
         'defines': defines, 'cStandard': 'c11', 'cppStandard': 'gnu++20', 'intelliSenseMode': 'linux-gcc-x86'}]}, indent=2) + '\n')
    if not has_lua:                                # (an engine without Lua: no Lua API to give the editor)
        return
    api = lua_api()
    lines = ['---@meta', '-- Octave\'s Lua API, read from the installed engine by DolphinWorks (made again each time it opens the code).']
    for name, values in api['enums'].items():
        lines.append(f'{name} = {{ ' + ', '.join(f'{v} = 0' for v in values) + ' }')
    for name, funcs in api['tables'].items():
        lines.append(f'{name} = {{}}')
        for f, info in funcs.items():
            args = [a.rstrip('?') for a in info['args']]
            if info.get('doc'):
                lines.append('--- ' + info['doc'][:300])
            lines.append(f'function {name}.{f}({", ".join(args)}) end')
    for cls, c in api['classes'].items():
        lines.append(f'---@class {cls}' + (f' : {c["parent"]}' if c.get('parent') else ''))
        lines.append(f'{cls} = {{}}')
        for f, info in c['methods'].items():
            lines.append(f'function {cls}:{f}({", ".join(a.rstrip("?") for a in info["args"])}) end')
    for f, info in api['globals'].items():
        lines.append(f'function {f}({", ".join(a.rstrip("?") for a in info["args"])}) end')
    (vscode / 'octave_api.lua').write_text('\n'.join(lines) + '\n')
    settings_file = vscode / 'settings.json'
    try:
        settings = json.loads(settings_file.read_text())
    except (OSError, ValueError):
        settings = {}
    settings.setdefault('Lua.workspace.library', ['.vscode/octave_api.lua'])
    settings.setdefault('Lua.runtime.version', 'Lua 5.4')
    settings.setdefault('Lua.diagnostics.globals', ['self'])
    settings_file.write_text(json.dumps(settings, indent=2) + '\n')


def find_cursor():
    """Cursor (an editor built on VS Code): its command-line launcher, or None."""
    candidate = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'cursor' / 'resources' / 'app' / 'bin' / 'cursor.cmd'
    if candidate.exists():
        return candidate
    found = shutil.which('cursor')
    return Path(found) if found else None


IDES = ('Cursor', 'VS Code', 'Visual Studio')


def find_ides():
    """{name: its launcher} of the code editors installed."""
    found = {'Cursor': find_cursor(), 'VS Code': find_vscode(), 'Visual Studio': find_visual_studio()}
    return {k: v for k, v in found.items() if v}


def find_vscode():
    for candidate in (Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Microsoft VS Code' / 'bin' / 'code.cmd',
                      Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Microsoft VS Code' / 'bin' / 'code.cmd'):
        if candidate.exists():
            return candidate
    found = shutil.which('code')
    return Path(found) if found else None


def scan_projects():
    seen, projects = set(), []
    roots = project_roots()
    extra = [Path(p) for p in load_state().get('projects', [])]
    candidates = list(extra)
    for base in roots:
        if not base.is_dir():
            continue
        for depth in ('*.octp', '*/*.octp', '*/*/*.octp', '*/*/*/*.octp'):
            candidates.extend(base.glob(depth))
    for octp in candidates:
        if not octp.exists():
            continue
        # the copy a build makes (Packaged\GameCube\<name>.octp) isn't a project of its own
        if BUILD_OUTPUT.search(str(octp)):
            continue
        key = str(octp.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        root = repo_root(octp)
        name = project_name(octp)
        iso = disc_image(octp, name)
        banner, screenshot = find_art(root)
        builders = sorted(root.glob('Build *.bat'))
        projects.append({
            'id': str(len(projects)), 'name': name, 'title': nice_title(root, name), 'octp': str(octp),
            'root': str(root), 'iso': str(iso), 'built': iso.exists(),
            'last_build': time.strftime('%Y-%m-%d %H:%M', time.localtime(iso.stat().st_mtime)) if iso.exists() else None,
            'size_mb': round(iso.stat().st_size / 2**20, 1) if iso.exists() else None,
            'banner': str(banner) if banner else None, 'screenshot': str(screenshot) if screenshot else None,
            'builder': str(builders[0]) if builders else None,
            'elf': str(elf) if (elf := octp.parent / 'Build' / 'GCN' / f'{name}.elf').exists() else None,   # (for GDB)
            'engine': 'Octave Engine' + (' + custom code' if (octp.parent / 'Source').is_dir() else ''),
            # (a Lua game: scripts and no code of its own, which an engine without Lua can't build)
            'own_code': own_code(octp.parent), 'lua_scripts': lua_scripts(octp.parent),
            'modified': max(octp.stat().st_mtime, iso.stat().st_mtime if iso.exists() else 0),
        })
    projects.extend(scan_disc_images(roots, projects))
    # names given in DolphinWorks (Rename): its own, the project's files untouched
    names = load_state().get('names', {})
    for p in projects:
        p['key'] = (p['octp'] or p['iso']).lower()
        p['own_title'] = p['title']
        if names.get(p['key']):
            p['title'] = names[p['key']]
    projects.sort(key=lambda p: -p['modified'])
    # the same title twice (a clone, the PC version): each told apart by its folder
    titles = [p['title'] for p in projects]
    for p in projects:
        p['folder'] = Path(p['root']).name if titles.count(p['title']) > 1 else ''
    octave = find_octave()
    for p in projects:
        p['id'] = hashlib.sha1(p['key'].encode()).hexdigest()[:12]     # (its own: an edit re-sorts the list)
        disc_details(p, octave)
    return projects


def nice_title(root, name):
    readme = root / 'README.md'
    if readme.exists():
        for line in readme.read_text(errors='replace').splitlines():
            if line.startswith('# '):
                return re.sub(r'\s*\(GameCube\)\s*$', '', line[2:].strip())
    return re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name)


# --- jobs: one at a time, their output streamed to the window -----------------------------------

class Jobs:
    def __init__(self):
        self.listeners, self.busy, self.history = [], None, []
        self.lock = threading.Lock()

    def emit(self, kind, **data):
        event = {'kind': kind, 'time': time.strftime('%H:%M:%S'), **data}
        with self.lock:
            if kind == 'line':
                self.history = (self.history + [event])[-2000:]
            for q in list(self.listeners):
                q.put(event)

    def start(self, title, work):
        with self.lock:
            if self.busy:
                return False
            self.busy = title
        self.emit('start', title=title)

        def run():
            ok = False
            try:
                ok = work()
            except Exception as e:  # noqa: BLE001 (say what went wrong)
                self.emit('line', text=f'{title} failed: {e}', level='error')
            with self.lock:
                self.busy = None
            self.emit('done', title=title, ok=bool(ok))
        threading.Thread(target=run, daemon=True).start()
        return True


JOBS = Jobs()


# --- the USB Gecko console (the Debug page) --------------------------------------------------------

class GeckoConsole:
    """COM port <-> the page: a thread reads what the GameCube sends (each line to the page as a 'gecko' event),
    send() writes to it. One program at a time can have the port: disconnect() frees it (for GDB, say)."""

    class _Timeouts(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulong) for n in ('ReadIntervalTimeout', 'ReadTotalTimeoutMultiplier',
                    'ReadTotalTimeoutConstant', 'WriteTotalTimeoutMultiplier', 'WriteTotalTimeoutConstant')]

    def __init__(self):
        self.lock = threading.Lock()
        self.handle, self.port, self.error = None, None, None
        self.rx = self.tx = 0
        self.history = []                    # the latest lines, for a page opened later
        self.k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self.k32.CreateFileW.restype = ctypes.c_void_p

    def status(self):
        return {'connected': self.handle is not None, 'port': self.port, 'rx': self.rx, 'tx': self.tx, 'error': self.error,
                'dolphin': DOLPHIN_GECKO.status()}       # (Dolphin's Gecko, over TCP: the same console)

    def _line(self, text, source):
        event = {'text': text, 'source': source}             # source: 'cube' (the GameCube), 'pc' (sent), 'info'
        with self.lock:
            self.history = (self.history + [dict(event, time=time.strftime('%H:%M:%S'))])[-3000:]
        JOBS.emit('gecko', **event)

    def connect(self, port=None):
        port = port or usb_gecko()
        if not port:
            return False, 'No USB Gecko: plug it in (and tick Load VCP for it in Device Manager).'
        if self.handle is not None:
            return True, f'Already connected on {self.port}'
        handle = self.k32.CreateFileW(rf'\\.\{port}', 0x80000000 | 0x40000000, 0, None, 3, 0, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            err = ctypes.get_last_error()
            return False, f'{port} is in use by another program.' if err == 5 else f'Could not open {port} (error {err}).'
        self.k32.SetCommTimeouts(ctypes.c_void_p(handle), ctypes.byref(self._Timeouts(1, 0, 100, 0, 500)))
        self.k32.PurgeComm(ctypes.c_void_p(handle), 0x000F)
        self.handle, self.port, self.error, self.rx, self.tx = handle, port, None, 0, 0
        self._line(f'Connected to the USB Gecko on {port}', 'info')
        threading.Thread(target=self._read, args=(handle,), daemon=True).start()
        JOBS.emit('gecko_status', **self.status())
        return True, f'Connected on {port}'

    def disconnect(self, reason=None):
        handle, self.handle = self.handle, None
        if handle is not None:
            self.k32.CloseHandle(ctypes.c_void_p(handle))
            self.error = reason
            self._line(reason or f'Disconnected from {self.port}', 'info')
            JOBS.emit('gecko_status', **self.status())

    def send(self, text):
        handle = self.handle
        if handle is None:
            return False
        data = (text.rstrip('\r\n') + '\n').encode('latin-1', 'replace')
        done = ctypes.c_ulong()
        ok = self.k32.WriteFile(ctypes.c_void_p(handle), data, len(data), ctypes.byref(done), None)
        if ok and done.value:
            self.tx += done.value
            self._line(text.rstrip('\r\n'), 'pc')
            return True
        return False

    def _read(self, handle):
        buf, got, pending = ctypes.create_string_buffer(4096), ctypes.c_ulong(), b''
        while self.handle == handle:
            if not self.k32.ReadFile(ctypes.c_void_p(handle), buf, 4096, ctypes.byref(got), None):
                if self.handle == handle:                 # (not a disconnect of ours: the Gecko went away)
                    self.disconnect(f'Lost the USB Gecko on {self.port} (unplugged?)')
                return
            if got.value:
                self.rx += got.value
                pending += buf.raw[:got.value]
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    self._line(line.decode('latin-1').rstrip('\r'), 'cube')
                if len(pending) > 4096:                   # (a very long line with no end: show it anyway)
                    self._line(pending.decode('latin-1'), 'cube')
                    pending = b''


GECKO = GeckoConsole()


# --- Dolphin's Gecko: the same console, from a game running in Dolphin ---------------------------------
# Dolphin emulates a USB Gecko (DolphinWorks' profiles put one in slot B) and serves what the game sends on TCP:
# 127.0.0.1 port 55020, or the next free one up to 55023 if one is held (another Dolphin). It keeps the log until a
# client connects, and serves one client at a time: a second one is let in but hears nothing until the first leaves.
# So DolphinWorks connects only while the console is listening, and never to a port another program is reading
# (Tools/gecko_dolphin_log.py in a game's project, say); if one turns up while DolphinWorks has it, it lets go.

DOLPHIN_PORTS = (55020, 55021, 55022, 55023)
DOLPHIN_SILENCE = 20.0                             # s without a byte: the link taken as dead, and made again
LOGS = HERE.parent / 'logs'                        # (each session's log, a file: in the DolphinWorks folder)


def tcp_table():
    """This PC's IPv4 TCP sockets, with the program each is in: [(state, local port, remote port, pid)]. State 2 is
    listening, 5 connected (Windows' GetExtendedTcpTable, TCP_TABLE_OWNER_PID_ALL)."""
    iphlpapi = ctypes.windll.iphlpapi
    size = ctypes.c_ulong(0)
    for _ in range(4):                                       # (the table can grow between asking its size and reading it)
        buf = ctypes.create_string_buffer(max(size.value, 4))
        result = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0)   # AF_INET, OWNER_PID_ALL
        if result == 0:
            break
        if result != 122:                                    # ERROR_INSUFFICIENT_BUFFER: again, bigger
            return []
    else:
        return []
    rows = []
    for i in range(int.from_bytes(buf.raw[:4], 'little')):
        state, _, lport, _, rport, pid = (int.from_bytes(buf.raw[4 + i * 24 + k * 4:8 + i * 24 + k * 4], 'little') for k in range(6))
        rows.append((state, socket.ntohs(lport & 0xFFFF), socket.ntohs(rport & 0xFFFF), pid))
    return rows


def program_name(pid):
    """A running program's file name (python.exe), by its process id; else 'pid N'."""
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x1000, False, pid)             # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return f'pid {pid}'
    try:
        name, size = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
        if k32.QueryFullProcessImageNameW(ctypes.c_void_p(handle), 0, name, ctypes.byref(size)):
            return f'{Path(name.value).name} (pid {pid})'
        return f'pid {pid}'
    finally:
        k32.CloseHandle(ctypes.c_void_p(handle))


class DolphinGecko:
    """Dolphin's Gecko port <-> the console: while listening, a thread waits for Dolphin's port, reads the game's log
    into the console (as the USB Gecko's lines are), and writes each session -- a run of the game, until Dolphin
    closes the link -- to logs/gecko-dolphin-<date>-<time>.txt, each line with the time it came."""

    def __init__(self):
        self.lock = threading.Lock()
        self.wanted, self.sock, self.port, self.note = False, None, None, None
        self.rx = self.tx = 0
        self.session, self.file = None, None                 # (the session's file: made at its first line)

    def status(self):
        return {'listening': self.wanted, 'connected': self.sock is not None, 'port': self.port, 'rx': self.rx,
                'tx': self.tx, 'note': self.note, 'file': str(self.file) if self.file else None}

    def _changed(self, note=None):
        self.note = note
        JOBS.emit('gecko_status', **GECKO.status())

    def start(self):
        with self.lock:
            if self.wanted:
                return
            self.wanted, self.rx, self.tx = True, 0, 0
        GECKO._line(f"Listening for Dolphin's Gecko (TCP {DOLPHIN_PORTS[0]}-{DOLPHIN_PORTS[-1]}): run a game built with "
                    'Gecko log output', 'info')
        threading.Thread(target=self._run, daemon=True).start()
        self._changed('Waiting for Dolphin')

    def stop(self, reason=None):
        with self.lock:
            if not self.wanted:
                return
            self.wanted = False
            sock, self.sock, self.port = self.sock, None, None
        if sock:
            try:
                sock.close()                                 # (the thread's read ends with it)
            except OSError:
                pass
        GECKO._line(reason or "Stopped listening for Dolphin's Gecko", 'info')
        self._changed()

    def send(self, text):
        sock = self.sock
        if sock is None:
            return False
        data = (text.rstrip('\r\n') + '\n').encode('latin-1', 'replace')
        try:
            sock.sendall(data)
        except OSError:
            return False
        self.tx += len(data)
        GECKO._line(text.rstrip('\r\n'), 'pc')
        return True

    def _find(self):
        """(port, Dolphin's pid, None) of a Dolphin Gecko port no other program is reading; else (None, None, why)."""
        rows = tcp_table()
        listening = {lport: pid for state, lport, _, pid in rows if state == 2 and lport in DOLPHIN_PORTS}
        why = f'Waiting for Dolphin (ports {DOLPHIN_PORTS[0]}-{DOLPHIN_PORTS[-1]})'
        for port in sorted(listening):
            other = self._reader(rows, port, listening[port])
            if other:
                why = f"{program_name(other)} is reading Dolphin's Gecko log on port {port}: left to it"
                continue
            return port, listening[port], None
        return None, None, why

    @staticmethod
    def _reader(rows, port, dolphin):
        """Another program connected to Dolphin's port (its pid), or None."""
        return next((pid for state, _, rport, pid in rows
                     if state == 5 and rport == port and pid not in (os.getpid(), dolphin, 0)), None)

    def _run(self):
        while self.wanted:
            port, dolphin, why = self._find()
            if port is None:
                self._end_session()                          # (Dolphin's port gone: that run of the game is over)
                if why != self.note:
                    self._changed(why)
                time.sleep(1)
                continue
            if self.session and (self.session['port'], self.session['pid']) != (port, dolphin):
                self._end_session()
            try:
                sock = socket.create_connection(('127.0.0.1', port), timeout=2)
            except OSError:
                time.sleep(1)
                continue
            sock.settimeout(1.0)
            with self.lock:
                if not self.wanted:
                    sock.close()
                    break
                self.sock, self.port = sock, port
            if not self.session:
                self.session = {'port': port, 'pid': dolphin, 'lines': 0, 'out': None, 'quiet': False}
                GECKO._line(f"Connected to Dolphin's Gecko on port {port}", 'info')
            self._changed(f'Connected to Dolphin on port {port}' + ('; nothing from the game yet (built with Gecko log '
                                                                   'output?)' if self.session['quiet'] else ''))
            self._read(sock, port, dolphin)
            with self.lock:
                if self.sock is sock:
                    self.sock, self.port = None, None
            try:
                sock.close()
            except OSError:
                pass
            self._changed(self.note)
            time.sleep(0.5)
        self._end_session()
        self.port = None

    def _read(self, sock, port, dolphin):
        pending, heard, checked, got = b'', time.time(), time.time(), False
        while self.wanted and self.sock is sock:
            try:
                data = sock.recv(4096)
            except socket.timeout:
                data = None
            except OSError:
                data = b''
            now = time.time()
            if data == b'':                                  # Dolphin closed it: the emulation stopped, or Dolphin closed
                if self.sock is sock:
                    self._end_session('Dolphin closed the connection (emulation stopped or Dolphin closed)')
                return
            if data is None and now - heard > DOLPHIN_SILENCE:
                # (said in the console only once something came: a game without the log would say it every 20 s)
                if self.session and not self.session['lines']:
                    self.session['quiet'] = True
                if got:
                    GECKO._line(f'Nothing from Dolphin for {DOLPHIN_SILENCE:.0f} s: connecting again', 'info')
                return
            if now - checked > 2:                            # (another reader turned up: it's let have the port)
                checked = now
                other = self._reader(tcp_table(), port, dolphin)
                if other:
                    self.note = f"{program_name(other)} is reading Dolphin's Gecko log on port {port}: left to it"
                    self._end_session(f"Let go of Dolphin's Gecko: {program_name(other)} is reading it")
                    return
            if not data:
                continue
            heard, got = now, True
            self.rx += len(data)
            pending += data
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                self._log(line.decode('latin-1').rstrip('\r'))
            if len(pending) > 8192:                          # (a very long line with no end: shown anyway)
                self._log(pending.decode('latin-1'))
                pending = b''

    def _log(self, text):
        session = self.session
        if session is None:
            return
        if session['out'] is None:                           # (the session's file: made at its first line)
            LOGS.mkdir(parents=True, exist_ok=True)
            self.file = LOGS / time.strftime('gecko-dolphin-%Y-%m-%d-%H-%M-%S.txt')
            session['out'] = open(self.file, 'w', encoding='utf-8', newline='\n')
            session['out'].write(f'-- {time.strftime("%Y-%m-%d %H:%M:%S")} Dolphin Gecko log (port {session["port"]})\n')
            JOBS.emit('gecko_status', **GECKO.status())
        session['out'].write(f'{time.strftime("%H:%M:%S")} {text}\n')
        session['out'].flush()
        session['lines'] += 1
        GECKO._line(text, 'cube')

    def _end_session(self, why=None):
        session, self.session = self.session, None
        if not session:
            return
        if session['out']:
            session['out'].write(f'-- {time.strftime("%Y-%m-%d %H:%M:%S")} {why or "Stopped listening"}\n')
            session['out'].close()
            GECKO._line(f'{why + ". " if why else ""}Saved {session["lines"]} lines: {self.file}', 'info')
        elif why:
            GECKO._line(why, 'info')
        JOBS.emit('gecko_status', **GECKO.status())


DOLPHIN_GECKO = DolphinGecko()


def find_gdb():
    """powerpc-eabi-gdb: the chosen toolchain's, else any installed."""
    for base in [chosen_toolchain(), *find_toolchains()]:
        if base and (base / 'devkitPPC' / 'bin' / 'powerpc-eabi-gdb.exe').exists():
            return base / 'devkitPPC' / 'bin' / 'powerpc-eabi-gdb.exe'
    return None


def start_gdb(project):
    """GDB in a window of its own, on the project's .elf, connected to the USB Gecko (the console lets go of
    the port first: one program at a time can have it). The game must be running, built with the debug stub."""
    port, gdb = usb_gecko(), find_gdb()
    elf = Path(project['elf']) if project.get('elf') else None
    if not elf:
        return {'ok': False, 'message': 'No .elf for this project: build it first (GDB needs its symbols).'}
    if not port:
        return {'ok': False, 'message': 'No USB Gecko plugged in.'}
    if not gdb:
        return {'ok': False, 'message': 'No powerpc-eabi-gdb: install gekko-toolchain or devkitPro.'}
    GECKO.disconnect(f'Disconnected: GDB has {port} now')
    start_apart([str(gdb), '-q', '-ex', f'directory {(elf.parent / "source").as_posix()}',   # (forward slashes: GDB eats backslashes)
                      '-ex', 'set remotetimeout 10',
                      '-ex', rf'target remote \\.\{port}',
                      # (a reminder of the usual commands, as DolphinWorks' Debug page lists them)
                      '-ex', r'echo \nCommands: continue (c) | Ctrl+C pauses | bt | break <function> | print <variable> | '
                             r'next | step | finish | info locals | quit\n',
                      str(elf)], elf.parent, 0x00000010)                    # CREATE_NEW_CONSOLE: its own window
    JOBS.emit('line', text=f'GDB on {port}: {elf.name}', level='info')
    return {'ok': True, 'message': f'GDB started on {port}', **GECKO.status()}
SOURCE_LINE = re.compile(r'^\s*[\w.+-]+\.(?:cpp|c)$')


def msys(path):
    p = Path(path).as_posix()
    return f'/{p[0].lower()}{p[2:]}' if len(p) > 1 and p[1] == ':' else p


# Octave's packaging chatter: never an error, even where it says so.
NOISE = re.compile(r'stream failed|failed to open file|_mkdir error|cannot be copied onto itself|'
                   r'cannot find the file specified|cannot unload asset', re.I)


def level_of(text):
    low = text.lower()
    if NOISE.search(low):
        return 'info'
    if re.search(r'\berror\b|failed|undefined reference', low):
        return 'error'
    if 'warning' in low:
        return 'warning'
    if text.startswith(('GCN ISO written', 'GameCube disc image ready', 'Finished packaging')):
        return 'success'
    return 'info'


def run_logged(args, cwd, env):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, startupinfo=startup, creationflags=NO_WINDOW | LOW_PRIORITY)
    compiled = 0
    for raw in proc.stdout:
        text = raw.decode('utf-8', 'replace').rstrip('\r\n').split('\r')[-1].rstrip()
        if not text:
            continue
        if SOURCE_LINE.match(text):
            compiled += 1
            JOBS.emit('progress', step=f'compiling ({compiled} files)')
        elif text.startswith('linking'):
            JOBS.emit('progress', step='linking')
        elif text.startswith('GCN ISO'):
            JOBS.emit('progress', step='writing the disc image')
        JOBS.emit('line', text=text, level=level_of(text))
    return proc.wait() == 0


# --- the engine's parts a game puts in or leaves out (Engine/OctFeatures.mk) ---------------------------
# Octave-libogc lists them in Engine/OctFeatures.mk (NAME:tag:default; an older one NAME:tag, every part in), and a
# build reads OCT_<NAME>=0/1 from the environment. The engine library for a set other than the defaults is built in
# its own folder (Engine/Build/GCN_nonav..., beside the default one), so nothing on the engine's side needs clearing.

FEATURES_CACHE = {'key': None, 'features': None}
FEATURE_LABELS = {'UI_EXTRAS': 'UI extras', 'TEXT3D': '3D text', 'LUA': 'Lua'}


def feature_notes(header):
    """Each part's first sentence from EngineFeatures.h's comment ("//   OCT_PHYSICS     Bullet: collision ...")."""
    notes, name = {}, None
    try:
        lines = header.read_text(errors='replace').splitlines()
    except OSError:
        return notes
    for line in lines:
        m = re.match(r'//\s+OCT_([A-Z0-9_]+)\s+(\S.*)$', line)
        if m:
            name = m.group(1)
            notes[name] = m.group(2).strip()
        elif name and (m := re.match(r'//\s{6,}(\S.*)$', line)):   # (its next lines, indented under it)
            notes[name] += ' ' + m.group(1).strip()
        else:
            name = None
    return {k: (re.match(r'(.+?\.)(?:\s|$)', v) or re.match(r'(.+)', v)).group(1) for k, v in notes.items()}


def engine_features(octave=None):
    """The engine's parts: [{'name', 'tag', 'default', 'label', 'about'}] in OctFeatures.mk's order; None for an
    engine without OctFeatures.mk (its parts can't be chosen). Read again when either file changes."""
    octave = octave or find_octave()
    if not octave:
        return None
    mk, header = octave / 'Engine' / 'OctFeatures.mk', octave / 'Engine' / 'Source' / 'Engine' / 'EngineFeatures.h'
    try:
        key = (str(mk), mk.stat().st_mtime, header.stat().st_mtime if header.exists() else 0)
    except OSError:
        return None
    if FEATURES_CACHE['key'] != key:
        text = mk.read_text(errors='replace').replace('\\\n', ' ')       # (the list goes on over several lines)
        m = re.search(r'^OCT_FEATURES\s*:?=\s*(.*)$', text, re.M)
        notes = feature_notes(header)
        features = []
        for entry in (m.group(1).split() if m else []):
            bits = entry.split(':')
            if len(bits) < 2 or not re.match(r'^[A-Z0-9_]+$', bits[0]):
                continue
            features.append({'name': bits[0], 'tag': bits[1], 'default': int(bits[2] == '1') if len(bits) > 2 else 1,
                             'label': FEATURE_LABELS.get(bits[0], bits[0].replace('_', ' ').capitalize()),
                             'about': notes.get(bits[0], ''), 'listed_default': len(bits) > 2})
        FEATURES_CACHE.update(key=key, features=features or None)
    return FEATURES_CACHE['features']


def engine_has_lua(octave=None):
    """Whether the engine runs Lua: Octave-libogc's main is GameCube-only, C++ games only (no Lua VM, no bindings);
    its lua branch keeps Lua. An engine without Lua has neither Engine/Source/LuaBindings nor External/Lua, or lists
    its parts with their defaults (OctFeatures.mk's NAME:tag:default, which came after the LUA part) without LUA.
    None without an engine."""
    octave = octave or find_octave()
    if not octave:
        return None
    if not ((octave / 'Engine' / 'Source' / 'LuaBindings').is_dir() or (octave / 'External' / 'Lua').is_dir()):
        return False
    features = engine_features(octave) or []
    return not (features and features[0]['listed_default'] and not any(f['name'] == 'LUA' for f in features))


NO_LUA = ("This engine (Octave-libogc's main) has no Lua: it builds C++ games only. Octave-libogc's lua branch keeps "
          "Lua: set the Engine to a checkout of it (Settings) for Lua games.")


def lua_scripts(folder):
    """Whether a project has Lua scripts (Scripts/, any depth)."""
    scripts = Path(folder) / 'Scripts'
    return scripts.is_dir() and next(scripts.rglob('*.lua'), None) is not None


def project_parts(project, features):
    """The parts this project sets other than the engine's defaults: {NAME: 0 or 1}, only parts this engine has."""
    chosen = load_state().get('engine_parts', {}).get(project['octp']) or {}
    return {f['name']: int(chosen[f['name']]) for f in features or []
            if f['name'] in chosen and int(chosen[f['name']]) != f['default']}


def parts_variant(features, chosen):
    """The engine library's folder suffix for a set (OctFeatures.mk's OCT_VARIANT): '' for the defaults."""
    return ''.join(('_no' if chosen[f['name']] == 0 else '_with') + f['tag'] for f in features if f['name'] in chosen)


def own_code(folder):
    """Whether a project carries its own game code (Source/ and Makefile_GCN): Octave compiles it in its folder. One
    without is compiled as Octave's Standalone program, in the engine's Standalone/ (shared by all such projects)."""
    return (Path(folder) / 'Source').is_dir() and (Path(folder) / 'Makefile_GCN').exists()


def build(project, options):
    octave, dkp = find_octave(), chosen_toolchain()
    if not octave:
        JOBS.emit('line', text='No Octave-libogc: install it with dolphinworks.bat.', level='error')
        return False
    if not dkp:
        JOBS.emit('line', text='No GameCube toolchain: install gekko-toolchain or devkitPro.', level='error')
        return False
    iso = Path(project['octp']).parent / 'Packaged' / 'GameCube' / f'{project["name"]}.iso'   # where Octave writes it
    env = dict(os.environ)
    env['PATH'] = os.pathsep.join([str(dkp / 'devkitPPC' / 'bin'), str(dkp / 'tools' / 'bin'),
                                   str(dkp / 'msys2' / 'usr' / 'bin'), env.get('PATH', '')])
    env['DEVKITPRO'], env['DEVKITPPC'] = msys(dkp), msys(dkp / 'devkitPPC')
    env['OCTAVE'] = octave.as_posix()
    env['SDLOG'] = '1' if options.get('sd_log') else ''
    env['GDB'] = '1' if options.get('build_type') == 'Debug (GDB)' else ''          # (the debug stub: waits for GDB)
    env['GECKOLOG'] = '1' if options.get('gecko_log') and not env['GDB'] else ''    # (GDB has the Gecko to itself)
    env['DIAG'] = '1' if options.get('build_type') == 'Diagnostic' else ''
    # the engine's parts this project sets other than their defaults (the project's page: Engine parts); the rest
    # at the engine's defaults, whatever this PC's own environment says
    features = engine_features(octave) or []
    parts = project_parts(project, features)
    for f in features:
        env.pop(f'OCT_{f["name"]}', None)
    for name, on in parts.items():
        env[f'OCT_{name}'] = str(on)
    # A game in Lua (its scripts, no code of its own) needs an engine with Lua: said plainly here, rather than a
    # build that fails or a game that starts and runs nothing. A C++ game's scripts beside it only don't run.
    folder = Path(project['octp']).parent
    if lua_scripts(folder):
        why = NO_LUA if not engine_has_lua(octave) else \
            "Lua is left out of this game's engine (Build page: Engine parts)." if parts.get('LUA') == 0 else None
        if why and not own_code(folder):
            JOBS.emit('line', text=f'{project["title"]} is a Lua game (Scripts/, and no Source/ and Makefile_GCN of its own). '
                                   + why, level='error')
            return False
        if why:
            JOBS.emit('line', text=f"Its Lua scripts (Scripts/) won't run: {why}", level='warning')
    # a C++ game made from an engine with Lua sets the embedded scripts its packager made; one without makes none
    if own_code(folder) and not engine_has_lua(octave):
        for src in (folder / 'Source').glob('*.cpp'):
            try:
                stale = b'EmbeddedScripts' in src.read_bytes()
            except OSError:
                stale = False
            if stale:
                JOBS.emit('line', text=f"Source/{src.name} still sets the embedded scripts (EmbeddedScripts.h), which an engine "
                                       "without Lua doesn't make: take those lines out (the engine's Template/Source/Main.cpp "
                                       "shows it without them).", level='warning')
    # They're compile flags, and make can't tell when they change: switched since this project's last
    # build (or unknown), its compiled code is made again -- its Intermediate/GCN cleared, as a whole
    # (deleting some of what's in it, the .d files say, left stale objects that crashed a game).
    # (A project with no parts set has the same flags as before parts could be: no rebuild for that.)
    flags = ' '.join(f'{k}={env[k]}' for k in ('SDLOG', 'GECKOLOG', 'DIAG', 'GDB')) \
        + ''.join(f' OCT_{name}={on}' for name, on in sorted(parts.items()))
    built_with = load_state().get('build_flags', {})
    if built_with.get(project['octp']) != flags:
        intermediate = folder / 'Intermediate' / 'GCN'
        if intermediate.is_dir():
            JOBS.emit('line', text=f'Build options changed ({flags}): compiling it all again', level='info')
            shutil.rmtree(intermediate, ignore_errors=True)
    # A project without its own code is compiled as the engine's Standalone program, in Standalone/Intermediate/GCN,
    # which every such project shares: cleared the same way when the flags differ from its last build's, whichever
    # project that was.
    standalone_with = load_state().get('standalone_flags', {})
    if not own_code(folder) and standalone_with.get(str(octave).lower()) != flags:
        intermediate = octave / 'Standalone' / 'Intermediate' / 'GCN'
        if intermediate.is_dir():
            JOBS.emit('line', text=f'Standalone was last compiled with other options: compiling it again ({flags})', level='info')
            shutil.rmtree(intermediate, ignore_errors=True)
    if parts:
        variant = parts_variant(features, parts)
        JOBS.emit('line', text='Engine parts: ' + ', '.join(f'{n.lower()} {"in" if on else "out"}' for n, on in parts.items())
                  + f' (the engine library in Engine/Build/GCN{variant})', level='info')
    JOBS.emit('line', text=f'Using toolchain: {toolchain_label(dkp)} ({dkp})', level='info')
    JOBS.emit('line', text=f'Building project: {project["title"]}', level='info')
    engine_warning()
    if not convert_assets(project):
        JOBS.emit('line', text='Build stopped: an asset failed to convert (above).', level='error')
        return False
    if not run_build_py(project):
        return False
    # A project with its own code links the engine library its makefile names (Build/GCN<variant>) but doesn't make
    # it, as Standalone does: for parts other than the defaults, the engine's own makefile brings that library up to
    # date first (the whole engine compiled the first time, in its own folder; after that only what changed).
    if parts and own_code(folder):
        JOBS.emit('progress', step='the engine library for these parts')
        JOBS.emit('line', text=f'Engine library for these parts (Engine/Build/GCN{parts_variant(features, parts)}): '
                               'compiled the first time, a few minutes', level='info')
        engine = (octave / 'Engine').as_posix()
        make = shutil.which('make', path=env['PATH']) or 'make'        # (the toolchain's: Windows looks in ours otherwise)
        if not run_logged([make, '--no-print-directory', '-C', engine, '-f', f'{engine}/Makefile_GCN',
                           f'-j{min(os.cpu_count() or 2, 12)}'], octave, env):
            JOBS.emit('line', text='The engine library for these parts failed to build: the lines above say why.', level='error')
            return False
    JOBS.emit('progress', step='packaging the assets')
    start = time.time()
    try:
        iso.unlink()
    except OSError:
        pass
    run_logged([str(octave / 'Octave.exe'), '-headless', '-project', Path(project['octp']).as_posix(),
                '-build', 'GameCube'], octave, env)
    if not iso.exists():
        JOBS.emit('line', text='Build failed: no disc image was made (the lines above say why).', level='error')
        return False
    save_state(build_flags={**load_state().get('build_flags', {}), project['octp']: flags})
    if not own_code(folder):
        save_state(standalone_flags={**load_state().get('standalone_flags', {}), str(octave).lower(): flags})
    JOBS.emit('line', text='Build successful!', level='success')
    if env['GDB']:
        JOBS.emit('line', text='A Debug (GDB) build: on the console it waits at its start, the screen black, for GDB '
                                '(Debug page: Start GDB, then "continue").', level='info')
    JOBS.emit('line', text=f'Output: {iso} ({iso.stat().st_size / 2**20:.1f} MB)', level='success')
    JOBS.emit('line', text=f'Total time: {time.time() - start:.1f}s', level='info')
    rescan()                                         # (the new build's date and size, before "done")
    return True


# --- the engine (the Engine page) ------------------------------------------------------------------
# Octave-libogc as DolphinWorks drives it: its own builder (Tools/builder.py, --status and --build) says
# what's built and stale and builds it; its GitHub releases say what's newest.

ENGINE_REPO = 'myuu-151/Octave-libogc'
ENGINE_CACHE = {'status': None, 'time': 0, 'latest': None, 'latest_time': 0}
ENGINE_PARTS = (('gcn', 'GameCube engine library', 'libEngine.a: what every GameCube game links'),
                ('editor', 'Editor', 'Octave.exe: the editor, and the packager every Build uses'),
                ('runtime', 'Windows game program', 'for packaging a game for Windows'),
                ('shaders', 'Shaders', 'the Vulkan shaders the editor and Windows games draw with'),
                ('ffmpeg', 'ffmpeg', 'video and sound conversion when packaging'))


def engine_builder(octave):
    builder = octave / 'Tools' / 'builder.py'
    return builder if builder.exists() else None


def engine_status(fresh=False):
    """Octave's builder's --status (what's built, what's stale, what building needs), cached a minute."""
    octave = find_octave()
    if not octave:
        return None
    if fresh or not ENGINE_CACHE['status'] or ENGINE_CACHE['status'].get('root') != str(octave) \
            or time.time() - ENGINE_CACHE['time'] > 60:
        builder, status = engine_builder(octave), None
        if builder:
            try:
                out = subprocess.run([sys.executable, str(builder), '--status'], cwd=octave, capture_output=True,
                                     timeout=60, creationflags=NO_WINDOW).stdout
                status = json.loads(out.decode('utf-8', 'replace').strip().splitlines()[-1])
            except (OSError, subprocess.SubprocessError, ValueError, IndexError):
                status = None
        ENGINE_CACHE.update(status=status or {'root': str(octave), 'version': octave_version(octave),
                                               'git': (octave / '.git').exists(), 'old_builder': True},
                            time=time.time())
    return ENGINE_CACHE['status']


def engine_latest():
    """The newest Octave-libogc release on GitHub (its tag, name, notes' first line, zip): asked once an hour,
    in the background; None until the answer's in."""
    if time.time() - ENGINE_CACHE['latest_time'] > 3600:
        ENGINE_CACHE['latest_time'] = time.time()

        def ask():
            try:
                with urllib.request.urlopen(f'https://api.github.com/repos/{ENGINE_REPO}/releases/latest', timeout=30) as r:
                    release = json.load(r)
                asset = next((a for a in release['assets'] if a['name'].endswith('.zip')), None)
                ENGINE_CACHE['latest'] = {'tag': release['tag_name'], 'name': release['name'], 'url': release['html_url'],
                                          'zip': asset and asset['browser_download_url'], 'size': asset and asset['size']}
            except (OSError, ValueError, KeyError):
                ENGINE_CACHE['latest_time'] = 0                  # (offline: ask again next time)
        threading.Thread(target=ask, daemon=True).start()
    return ENGINE_CACHE['latest']


def build_env():
    """Settings' Build environment: the C++ toolsets the engine's builder found (its --status: every Visual Studio's,
    the one the engine's projects ask for, the one Automatic builds with). None until its status is in (asked for in
    the background, so the page doesn't wait); {'old_builder': True} from a builder that can't choose one."""
    status = ENGINE_CACHE['status']
    if not status:
        if not ENGINE_CACHE.get('asking'):
            ENGINE_CACHE['asking'] = True

            def ask():
                try:
                    engine_status()
                finally:
                    ENGINE_CACHE['asking'] = False
            threading.Thread(target=ask, daemon=True).start()
        return None
    needs = status.get('needs') or {}
    if 'visual_studios' not in needs:
        return {'old_builder': True}
    return {'studios': needs.get('visual_studios') or [], 'wanted': needs.get('toolset_wanted'),
            'auto': needs.get('toolset')}


def engine_parts(status):
    """The parts the engine's builder reports (its --status): an engine without Lua (Octave-libogc's main) has no
    Windows game program (runtime), so no row for it; a part DolphinWorks doesn't know is shown by its key."""
    reported = (status or {}).get('parts')
    if not isinstance(reported, dict):
        return list(ENGINE_PARTS)
    known = [p for p in ENGINE_PARTS if p[0] in reported]
    return known + [(key, key, '') for key in reported if key not in {p[0] for p in ENGINE_PARTS}]


def engine_payload(fresh=False):
    octave = find_octave()
    status = engine_status(fresh)
    return {'status': status, 'latest': engine_latest(), 'parts': engine_parts(status),
            'lua': engine_has_lua(octave), 'octave': str(octave) if octave else None,
            'editor_running': bool(octave) and process_running(octave / 'Octave.exe')}


def process_running(exe):
    """Whether this very program (by its path) is running."""
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command',
                              f"(Get-Process | Where-Object {{ $_.Path -eq '{exe}' }}).Count"],
                             capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip()
        return out not in ('', '0')
    except (OSError, subprocess.SubprocessError):
        return False


def engine_build(parts):
    """Octave's builder, without its window, for these parts: its steps and errors into the log."""
    octave = find_octave()
    builder = octave and engine_builder(octave)
    if not builder:
        JOBS.emit('line', text="This Octave has no builder (Tools/builder.py): update it first.", level='error')
        return False
    dkp = chosen_toolchain()
    toolset = load_state().get('vs_toolset', 'auto')            # (Settings' Build environment: Automatic is the builder's own)
    args = [sys.executable, str(builder), '--build', ','.join(parts)] + (['--toolchain', str(dkp)] if dkp else []) \
        + (['--toolset', toolset] if toolset and toolset != 'auto' else [])
    JOBS.emit('line', text=f'Building the engine ({", ".join(parts)}) in {octave}', level='info')
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    proc = subprocess.Popen(args, cwd=octave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            startupinfo=startup, creationflags=NO_WINDOW | LOW_PRIORITY)
    phase = step = ''
    ok = False
    for raw in proc.stdout:
        try:
            event = json.loads(raw.decode('utf-8', 'replace'))
        except ValueError:
            continue
        kind, data = event.get('kind'), event.get('data', [])
        if kind == 'line' and (len(data) < 2 or data[1]):               # (its window's lines: steps and errors)
            JOBS.emit('line', text=data[0], level=level_of(data[0]))
        elif kind == 'phase':
            phase = data[0]
            JOBS.emit('progress', step=phase)
        elif kind == 'step':
            step = data[0]
            JOBS.emit('progress', step=f'{phase}: {step}')
        elif kind == 'progress':
            JOBS.emit('progress', step=f'{phase}: {step}, {data[0]} of {data[1]}')
        elif kind == 'count':
            JOBS.emit('progress', step=f'{phase}: {step}, {data[0]} files')
        elif kind == 'done':
            ok = bool(data and data[0])
    proc.wait()
    VERSIONS.clear()
    engine_status(fresh=True)
    JOBS.emit('line', text='The engine is built.' if ok else
              f'The engine build failed: the lines above say why (all of it: {octave / "builder.log"}).',
              level='success' if ok else 'error')
    return ok


def engine_update():
    """The newest engine: a git checkout pulls (fast-forward only: local commits stay yours to merge); an
    installed release is replaced by the newest one, unpacked beside it first and swapped in once whole."""
    octave = find_octave()
    if not octave:
        JOBS.emit('line', text='No Octave-libogc: install it from Packages.', level='error')
        return False
    if (octave / '.git').exists():
        JOBS.emit('progress', step='git pull')
        ok = run_logged(['git', 'pull', '--ff-only'], octave, dict(os.environ))
        VERSIONS.clear()
        status = engine_status(fresh=True)
        stale = [name for key, name, _ in engine_parts(status) if status and (status.get('parts', {}).get(key) or {}).get('stale')]
        JOBS.emit('line', text=('Updated.' + (f' Changed since they were built: {", ".join(stale)} (Engine page: Build).'
                                              if stale else '')) if ok else
                  'git pull did not fast-forward (local commits, or changes in the way): the lines above say which.',
                  level='success' if ok else 'error')
        return ok
    latest = engine_latest()
    if not latest or not latest.get('zip'):
        JOBS.emit('line', text="Couldn't reach GitHub for the newest release.", level='error')
        return False
    if process_running(octave / 'Octave.exe'):
        JOBS.emit('line', text='Close the Octave editor first: its files are in use.', level='error')
        return False
    archive = octave.parent / f'{octave.name}-{latest["tag"]}.zip'
    fresh = octave.parent / f'{octave.name}.new'
    JOBS.emit('line', text=f'Downloading Octave-libogc {latest["tag"]} ({latest["size"] / 2**20:.0f} MB)', level='info')
    with urllib.request.urlopen(latest['zip'], timeout=60) as r, open(archive, 'wb') as out:
        done = 0
        while block := r.read(1 << 20):
            out.write(block)
            done += len(block)
            JOBS.emit('progress', step=f'downloading {latest["tag"]}', done=done >> 20, total=latest['size'] >> 20)
    JOBS.emit('progress', step='unpacking')
    shutil.rmtree(fresh, ignore_errors=True)
    with zipfile.ZipFile(archive) as z:
        z.extractall(fresh)
    archive.unlink()
    if not (fresh / 'Octave.exe').exists():
        JOBS.emit('line', text='The release had no Octave.exe in it: nothing changed.', level='error')
        shutil.rmtree(fresh, ignore_errors=True)
        return False
    (fresh / '.dolphinworks-release').write_text(latest['tag'] + '\n')
    old = octave.parent / f'{octave.name}.old'
    shutil.rmtree(old, ignore_errors=True)
    octave.rename(old)
    fresh.rename(octave)
    shutil.rmtree(old, ignore_errors=True)
    VERSIONS.clear()
    engine_status(fresh=True)
    JOBS.emit('line', text=f'Octave-libogc {latest["tag"]}: {octave}', level='success')
    return True


# --- DolphinWorks itself: the newest release, put over this folder (Settings) ------------------------

APP_REPO = 'GLITCHKISS/DolphinWorks'
APP_ROOT = HERE.parent                                 # the DolphinWorks folder (app/ is in it)
APP_CACHE = {'latest': None, 'time': 0}


def version_numbers(text):
    """(0, 3, 2) of '0.3.2 (prototype)' or 'v0.3.2'; () if it has none."""
    m = re.search(r'\d+(?:\.\d+)*', text or '')
    return tuple(int(x) for x in m.group(0).split('.')) if m else ()


def app_latest(fresh=False, wait=False):
    """DolphinWorks' newest release on GitHub (its tag, name, page, zip): asked once an hour (fresh: now), in the
    background unless `wait`; None until the answer's in."""
    def ask():
        try:
            with urllib.request.urlopen(f'https://api.github.com/repos/{APP_REPO}/releases/latest', timeout=20) as r:
                release = json.load(r)
            asset = next((a for a in release['assets'] if a['name'].endswith('.zip')), None)
            APP_CACHE['latest'] = {'tag': release['tag_name'], 'name': release['name'], 'url': release['html_url'],
                                   'zip': asset and asset['browser_download_url'], 'size': asset and asset['size']}
        except (OSError, ValueError, KeyError):
            APP_CACHE['time'] = 0                        # (offline: ask again next time)
    if fresh or time.time() - APP_CACHE['time'] > 3600:
        APP_CACHE['time'] = time.time()
        if wait:
            ask()
        else:
            threading.Thread(target=ask, daemon=True).start()
    return APP_CACHE['latest']


def app_update():
    """The newest DolphinWorks: a git checkout pulls (fast-forward only); otherwise the newest release's files are
    put over this folder -- only those that changed, a program in use (DolphinWorks.exe) renamed aside first, as
    Windows lets a running one be renamed but not replaced; the settings (app/.state.json) and anything the release
    hasn't are kept -- and DolphinWorks starts again (restart_app)."""
    if (APP_ROOT / '.git').exists():
        JOBS.emit('progress', step='git pull')
        if not run_logged(['git', 'pull', '--ff-only'], APP_ROOT, dict(os.environ)):
            JOBS.emit('line', text="git pull did not fast-forward (local commits, or changes in the way): the lines above "
                                   "say which.", level='error')
            return False
        what = 'the newest commits'
    else:
        latest = app_latest(fresh=True, wait=True)
        if not latest or not latest.get('zip'):
            JOBS.emit('line', text="Couldn't reach GitHub for the newest release.", level='error')
            return False
        JOBS.emit('line', text=f'Downloading DolphinWorks {latest["tag"]} ({latest["size"] / 2**20:.1f} MB)', level='info')
        data = bytearray()
        with urllib.request.urlopen(latest['zip'], timeout=60) as r:
            while block := r.read(1 << 18):
                data += block
                JOBS.emit('progress', step=f'downloading {latest["tag"]}', done=len(data) >> 10, total=latest['size'] >> 10)
        top = 'DolphinWorks/'
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
            files = [i for i in z.infolist() if not i.is_dir() and i.filename.startswith(top)]
            if top + 'app/server.py' not in {i.filename for i in files}:
                JOBS.emit('line', text="That release isn't laid out as DolphinWorks is: nothing changed.", level='error')
                return False
            changed = 0
            for info in files:
                rel = Path(info.filename[len(top):])
                if rel.is_absolute() or '..' in rel.parts or rel == Path('app/.state.json'):
                    continue                             # (nothing outside this folder; the settings are yours)
                target, content = APP_ROOT / rel, z.read(info)
                if target.is_file() and target.read_bytes() == content:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file() and target.suffix.lower() in ('.exe', '.dll'):
                    aside = target.with_name(target.name + '.old')
                    try:
                        aside.unlink(missing_ok=True)
                    except OSError:
                        pass
                    target.rename(aside)                 # (removed when DolphinWorks next starts)
                fresh = target.with_name(target.name + '.new')
                fresh.write_bytes(content)
                os.replace(fresh, target)
                changed += 1
        what = f'{latest["tag"]} ({changed} files changed)'
    JOBS.emit('line', text=f'DolphinWorks {what}: starting it again.', level='success')
    threading.Timer(1.5, restart_app).start()            # (the log's lines reach the page first)
    return True


def restart_app():
    """DolphinWorks started again. In its window (DolphinWorks.exe, which runs this with --no-window): a helper,
    outside the window's job (which ends everything in it when the window closes), waits for the window to close
    and opens DolphinWorks.exe again -- the new one, if the update brought one -- and the window is asked to close,
    as when it's closed by hand (a game playing in it ends cleanly). Otherwise: say to open it again."""
    exe = HERE / 'DolphinWorks.exe'
    window = ctypes.windll.user32.FindWindowW('DolphinWorks', None)
    if '--no-window' not in sys.argv or not exe.exists() or not window:
        JOBS.emit('line', text='Close DolphinWorks and open it again to finish.', level='warning')
        return
    helper = ('import ctypes, subprocess, sys, time\n'
              'window = int(sys.argv[1])\n'
              'for _ in range(300):\n'
              '    if not ctypes.windll.user32.IsWindow(window):\n'
              '        break\n'
              '    time.sleep(0.1)\n'
              'time.sleep(0.5)\n'
              'subprocess.Popen([sys.argv[2]], cwd=sys.argv[3])\n')
    try:
        subprocess.Popen([sys.executable, '-c', helper, str(window), str(exe), str(HERE)], cwd=HERE,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=CREATE_BREAKAWAY_FROM_JOB | NO_WINDOW, close_fds=True)
    except OSError:
        JOBS.emit('line', text='Close DolphinWorks and open it again to finish.', level='warning')
        return
    ctypes.windll.user32.PostMessageW(window, 0x0010, 0, 0)      # WM_CLOSE


def engine_warning():
    """A line for a game's build when the engine library is older than the engine's source (a checkout)."""
    status = engine_status()
    gcn = status and (status.get('parts') or {}).get('gcn') or {}
    if gcn.get('stale'):
        JOBS.emit('line', text=f'The engine library is older than its source ({gcn.get("to_compile")} files changed): this '
                                'game links the old one. Build it on the Engine page first to take the changes.', level='warning')


def chosen_toolchain():
    found, chosen = find_toolchains(), load_state().get('toolchain')
    for p in found:
        if chosen and p.resolve() == Path(chosen).resolve():
            return p
    return found[0] if found else None


def deploy(project, drive):
    iso = Path(project['iso'])
    target = Path(drive + '\\') / iso.name
    total = iso.stat().st_size
    JOBS.emit('line', text=f'Copying {iso.name} to {drive}', level='info')
    with open(iso, 'rb') as src, open(target.with_suffix('.part'), 'wb') as out:
        done = 0
        while True:
            block = src.read(4 << 20)
            if not block:
                break
            out.write(block)
            done += len(block)
            JOBS.emit('progress', step=f'copying to {drive}', done=done >> 20, total=total >> 20)
    if target.exists():
        target.unlink()
    target.with_suffix('.part').rename(target)
    JOBS.emit('line', text=f'On the SD card: {target}. Boot it with Swiss.', level='success')
    return True


BREAKAWAY = 0x01000000                             # CREATE_BREAKAWAY_FROM_JOB


def start_apart(args, cwd=None, flags=0x00000008, startupinfo=None, stay=True):
    """Starts a program; stay: it outlives the app (out of DolphinWorks.exe's job, which ends with the app).
    Where breaking away isn't allowed (an older DolphinWorks.exe, or no job at all), it starts as before."""
    if stay:
        try:
            return subprocess.Popen(args, cwd=cwd, creationflags=flags | BREAKAWAY, startupinfo=startupinfo)
        except OSError:
            pass
    return subprocess.Popen(args, cwd=cwd, creationflags=flags, startupinfo=startupinfo)


def launch(args, cwd=None, minimized=False, stay=True):
    startup = None
    if minimized:
        # its first window opens minimized: a game run from the app shows only once DolphinWorks.exe has
        # taken its window in (it would sit on the desktop meanwhile, while Dolphin starts the game)
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 7                                     # SW_SHOWMINNOACTIVE
    return start_apart(args, cwd, 0x00000008, startup, stay)        # DETACHED_PROCESS


# a game run from the app: no "stop the emulation?" question (the app's Stop, or closing the app, ends
# it), the game in a window of its own (which DolphinWorks.exe puts in its Run page), and no pausing
# when that window loses focus (it's inside the app, which has it)
RUN_CONFIG = ['-C', 'Dolphin.Interface.ConfirmStop=False', '-C', 'Dolphin.Display.RenderToMain=False',
              '-C', 'Dolphin.Interface.PauseOnFocusLost=False']
if os.environ.get('DOLPHINWORKS_MUTE'):              # (tests: no sound)
    RUN_CONFIG += ['-C', 'Dolphin.DSP.Volume=0']
# and a game inside the app reads the pads with Background Input on: its window is a child of the
# app's, which Windows never makes the active window, so Dolphin would think it never had focus and
# read no input at all. (A -C setting is only for that run, popped out or not: a game run from a
# browser, or Dolphin opened by itself, keeps the user's own setting.)
EMBED_CONFIG = ['-C', 'Dolphin.Input.BackgroundInput=True']


# --- the HTTP side -------------------------------------------------------------------------------

# --- what else a GameCube project needs (the Packages page) ----------------------------------------

def python_package(name):
    """A Python package's version, in the Python the builders use (this one), or None."""
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return None


def visual_studio():
    """(name, folder) of a Visual Studio with the C++ tools, or None."""
    vswhere = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft Visual Studio' / 'Installer' / 'vswhere.exe'
    if not vswhere.exists():
        return None
    try:
        out = subprocess.run([str(vswhere), '-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
                              '-format', 'json'], capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW).stdout
        found = json.loads(out or '[]')
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not found:
        return None
    vs = found[0]
    return vs.get('displayName', 'Visual Studio'), vs.get('installationPath', '')


def vulkan_sdk():
    """(version, folder) of the Vulkan SDK, or None: its VULKAN_SDK variable (as saved, too: the app may have
    started before it was set), else the newest in C:\\VulkanSDK."""
    folder = os.environ.get('VULKAN_SDK')
    if not folder:
        try:
            import winreg
            for root, key in ((winreg.HKEY_CURRENT_USER, 'Environment'),
                              (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')):
                try:
                    with winreg.OpenKey(root, key) as k:
                        folder = winreg.QueryValueEx(k, 'VULKAN_SDK')[0]
                        break
                except OSError:
                    pass
        except ImportError:
            pass
    if not folder:
        versions = sorted(Path(r'C:\VulkanSDK').glob('*/Include/vulkan')) if Path(r'C:\VulkanSDK').is_dir() else []
        folder = str(versions[-1].parent.parent) if versions else None
    if not folder or not Path(folder).is_dir():
        return None
    return Path(folder).name, folder


def ftdi_driver():
    """The FTDI serial driver (the USB Gecko's): (installed, what's there). It has two halves, the bus (ftdibus)
    and the COM port (ftdiport); installed, each sits in Windows' driver store (copied into System32\\drivers
    only once the Gecko is first plugged in)."""
    store = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'DriverStore' / 'FileRepository'
    found = {}
    for half in ('ftdibus', 'ftdiport'):
        for folder in sorted(store.glob(f'{half}.inf_*')):
            if not folder.is_dir():
                continue
            try:
                raw = (folder / f'{half}.inf').read_bytes()
                text = raw.decode('utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode('latin-1')
                ver = re.search(r'DriverVer\s*=\s*[^,]*,\s*([0-9.]+)', text)
                found[half] = ver.group(1) if ver else 'installed'
            except OSError:
                found[half] = 'installed'
    if not found:
        return False, ''
    if len(found) == 1:
        missing = 'ftdiport' if 'ftdibus' in found else 'ftdibus'
        return False, f'{next(iter(found))} {next(iter(found.values()))} only: install {missing}.inf too'
    return True, f"{found['ftdibus']} (bus and COM port)"


PACKAGES_CACHE = {}


def other_packages():
    """Python and the rest, checked once a minute at most (Visual Studio's check takes a moment)."""
    if time.time() - PACKAGES_CACHE.get('at', 0) > 60:
        vs, vk, ftdi = visual_studio(), vulkan_sdk(), ftdi_driver()
        blender, vscode, cursor = find_blender(), find_vscode(), find_cursor()
        pil, np = python_package('pillow'), python_package('numpy')
        PACKAGES_CACHE.update(at=time.time(), list=[
            {'name': 'Python 3', 'group': 'required', 'ok': True, 'where': f'{sys.version.split()[0]}: {Path(sys.executable).parent}',
             'purpose': 'The app and the builders'},
            {'name': 'Pillow', 'group': 'required', 'ok': bool(pil), 'where': pil or '', 'purpose': "Making the games' assets",
             'fix': 'py -m pip install pillow'},
            {'name': 'numpy', 'group': 'required', 'ok': bool(np), 'where': np or '', 'purpose': "Making the games' assets",
             'fix': 'py -m pip install numpy'},
            {'name': 'Visual Studio (C++)', 'group': 'optional', 'ok': bool(vs), 'where': ': '.join(vs) if vs else '',
             'purpose': 'Building the engine from source', 'link': 'https://visualstudio.microsoft.com/'},
            {'name': 'Vulkan SDK', 'group': 'optional', 'ok': bool(vk), 'where': ': '.join(vk) if vk else '',
             'purpose': 'Building the engine from source', 'link': 'https://vulkan.lunarg.com/sdk/home#windows'},
            {'name': 'Blender', 'group': 'optional', 'ok': bool(blender), 'where': str(blender.parent) if blender else '',
             'purpose': "Models as .blend files (the Content page's Raw/)", 'link': 'https://www.blender.org/download/'},
            {'name': 'VS Code', 'group': 'optional', 'ok': bool(vscode), 'where': str(vscode.parents[1]) if vscode else '',
             'purpose': 'Editing code with Lua autocomplete (else Visual Studio, or the Content page)',
             'link': 'https://code.visualstudio.com/'},
            {'name': 'Cursor', 'group': 'optional', 'ok': bool(cursor), 'where': str(cursor.parents[3]) if cursor else '',
             'purpose': 'Editing code with Lua autocomplete (VS Code based; Settings: Code editor)', 'link': 'https://cursor.com/'},
            {'name': 'USB Gecko driver (FTDI)', 'group': 'optional', 'ok': ftdi[0], 'where': ftdi[1],
             'purpose': 'The USB Gecko as a COM port', 'link': 'https://ftdichip.com/drivers/vcp-drivers/'},
        ])
    return PACKAGES_CACHE['list']


def state_payload():
    toolchains = find_toolchains()
    chosen = chosen_toolchain()
    dolphin, profiles = find_dolphin()
    octave = find_octave()
    st = load_state()
    return {
        'version': VERSION,
        'packages': other_packages(),
        'projects': PROJECTS,
        'custom_paths': {kind: bool(st.get(kind)) for kind in PATHS},
        'project_roots': [{'path': str(p), 'default': p in DEFAULT_ROOTS, 'exists': p.is_dir()} for p in project_roots()],
        'selected': st.get('selected'),
        'toolchains': [{'path': str(p), 'label': toolchain_label(p)} for p in toolchains],
        'toolchain': str(chosen) if chosen else None,
        'octave': str(octave) if octave else None,
        'octave_version': octave_version(octave) if octave else None,
        'dolphin': {'path': str(dolphin), 'version': dolphin_version(dolphin), 'profiles': profiles} if dolphin else None,
        'dolphins': [{'path': str(p), 'version': dolphin_version(p), 'where': p.parent.name,
                      'profiles': (p / 'User-Accurate').is_dir()} for p in find_dolphins()],
        'profile': st.get('profile', 'Fast'),
        'build_type': st.get('build_type', 'Release'),
        'sd_log': st.get('sd_log', False),
        'gecko_log': st.get('gecko_log', False),
        'hide_paths': st.get('hide_paths', False),      # (Settings: user folders shown as Default on screen)
        'ide': st.get('ide', 'auto'),
        'ides': list(find_ides()),
        'vs_toolset': st.get('vs_toolset', 'auto'),
        'engine_features': engine_features(octave),
        'engine_lua': engine_has_lua(octave),
        'engine_parts': st.get('engine_parts', {}),
        'app_update': {'latest': app_latest(), 'git': (APP_ROOT / '.git').exists()},
        'build_env': build_env(),
        'gecko': usb_gecko(),
        'sd_cards': sd_cards(),
        'sd_card': st.get('sd_card'),
        'busy': JOBS.busy,
        'gecko_console': GECKO.status(),
        'gecko_source': st.get('gecko_source', 'auto'),
    }


PROJECTS = []
TYPES = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml',
         '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.ico': 'image/x-icon', '.json': 'application/json'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body=b'', kind='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, code=200):
        self.send(code, json.dumps(data).encode())

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(url.query, keep_blank_values=True)   # (?fresh: a flag with no value)
        if url.path == '/api/state':
            return self.json(state_payload())
        if url.path == '/api/history':
            return self.json(JOBS.history)
        if url.path == '/api/content':
            try:
                return self.json({'ok': True, **content(by_id(query.get('id', [''])[0]))})
            except (ValueError, OSError) as e:
                return self.json({'ok': False, 'message': str(e)})
        if url.path == '/api/disc_files':
            project = by_id(query.get('id', [''])[0])
            files = disc.disc_files(project['iso']) if project and Path(project['iso']).exists() else None
            if files is None:
                return self.json({'ok': False, 'message': 'No disc image yet: Build it first.' if project else 'No game.'})
            return self.json({'ok': True, 'iso': project['iso'], 'files': files})
        if url.path == '/api/disc_file':
            project = by_id(query.get('id', [''])[0])
            files = disc.disc_files(project['iso']) if project and Path(project['iso']).exists() else None
            entry = next((f for f in files or [] if f['path'] == query.get('path', [''])[0]), None)
            if not entry:
                return self.send(404) if query.get('raw') else self.json({'ok': False, 'message': 'Not on the disc.'})
            if query.get('raw'):
                kind = MEDIA.get(Path(entry['path']).suffix.lower())
                if not kind or entry['size'] > 64 * 2**20:
                    return self.send(404)
                return self.send(200, disc.read_range(project['iso'], entry['offset'], entry['size']), kind)
            head = disc.read_range(project['iso'], entry['offset'], entry['size'], 512)
            return self.json({'ok': True, **entry, 'asset': disc.asset_info(head)})
        if url.path == '/api/luaapi':
            # (an engine without Lua: an empty API, and lua false, so the page offers none)
            return self.json({**lua_api(), 'lua': engine_has_lua() is not False})
        if url.path == '/api/file':
            try:
                path = project_file(by_id(query.get('id', [''])[0]), query.get('path', [''])[0])
                if query.get('raw'):
                    kind = MEDIA.get(path.suffix.lower())
                    return self.send(200, path.read_bytes(), kind) if kind else self.send(404)
                if path.suffix.lower() not in TEXT_FILES or path.stat().st_size > 2 * 2**20:
                    return self.json({'ok': False, 'message': 'Not a text file DolphinWorks edits.'})
                return self.json({'ok': True, 'text': path.read_bytes().decode('utf-8', 'replace'), 'time': path.stat().st_mtime})
            except (ValueError, OSError) as e:
                return self.json({'ok': False, 'message': str(e)})
        if url.path == '/api/engine':
            return self.json(engine_payload(fresh='fresh' in query))
        if url.path == '/api/gecko_history':
            return self.json(GECKO.history)
        if url.path == '/api/events':
            return self.events()
        if url.path == '/api/image':
            project = by_id(query.get('id', [''])[0])
            kind = query.get('kind', ['banner'])[0]
            if project and kind in ('disc_banner', 'card_icon', 'card_banner'):     # (from the disc and the game's files)
                frame = query.get('frame', [''])[0]
                png = (disc.bnr_picture(project['bnr']) if kind == 'disc_banner' and project.get('bnr')
                       else disc.card_picture(project.get('card'), kind[len('card_'):], int(frame) if frame.isdigit() else None)
                       if kind != 'disc_banner' else None)
                return self.send(200, png, 'image/png') if png else self.send(404)
            path = project and kind in ('banner', 'screenshot', 'icon') and project.get(kind)   # (pictures only)
            if path and Path(path).exists():
                return self.send(200, Path(path).read_bytes(), TYPES.get(Path(path).suffix.lower(), 'image/png'))
            return self.send(404)
        path = UI / ('index.html' if url.path in ('/', '') else url.path.lstrip('/'))
        if path.resolve().is_relative_to(UI.resolve()) and path.is_file():
            return self.send(200, path.read_bytes(), TYPES.get(path.suffix.lower(), 'application/octet-stream'))
        self.send(404)

    def events(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        q = queue.Queue()
        with JOBS.lock:
            JOBS.listeners.append(q)
        try:
            while True:
                try:
                    event = q.get(timeout=15)
                    self.wfile.write(f'data: {json.dumps(event)}\n\n'.encode())
                except queue.Empty:
                    self.wfile.write(b': ping\n\n')
                self.wfile.flush()
        except OSError:
            pass
        finally:
            with JOBS.lock:
                JOBS.listeners.remove(q)

    def do_POST(self):
        global PROJECTS
        length = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(length) or b'{}')
        action = urllib.parse.urlparse(self.path).path.rsplit('/', 1)[-1]
        project = by_id(body.get('id'))
        if action == 'settings':
            save_state(**{k: v for k, v in body.items() if k in
                          ('toolchain', 'dolphin', 'profile', 'build_type', 'sd_log', 'gecko_log', 'sd_card', 'selected', 'ide', 'hide_paths',
                           'vs_toolset', 'gecko_source')})
            return self.json({'ok': True})
        if action == 'gdb' and project:
            return self.json(start_gdb(project))
        if action == 'engine_part' and project and project.get('octp'):
            # one of the engine's parts in or out for this project: kept only where it isn't the engine's default
            feature = next((f for f in engine_features() or [] if f['name'] == body.get('name')), None)
            if not feature:
                return self.json({'ok': False, 'message': "This engine has no such part."})
            every = load_state().get('engine_parts', {})
            chosen = dict(every.get(project['octp']) or {})
            on = 1 if body.get('on') else 0
            if on == feature['default']:
                chosen.pop(feature['name'], None)
            else:
                chosen[feature['name']] = on
            if chosen:
                every[project['octp']] = chosen
            else:
                every.pop(project['octp'], None)
            save_state(engine_parts=every)
            return self.json({'ok': True, 'parts': chosen})
        if action == 'rename' and project:
            names = load_state().get('names', {})
            title = ' '.join(str(body.get('title', '')).split())[:120]    # (one line, trimmed)
            if title and title != project['own_title']:
                names[project['key']] = title
            else:
                names.pop(project['key'], None)                         # (empty, or its own: back to its own)
            save_state(names=names)
            PROJECTS = scan_projects()
            return self.json({'ok': True})
        if action == 'generate_card' and project and project['octp']:
            if engine_has_lua() is False:               # (SaveInfo.lua is applied by the engine's Lua startup)
                return self.json({'ok': False, 'message': "This engine has no Lua, so no Scripts/SaveInfo.lua: the game's "
                                  "C++ sets the memory card info itself (SYS_SetSaveInfo)."})
            try:
                made = disc.generate_save_info(Path(project['octp']).parent, (project['bnr'] or {}).get('title') or project['title'],
                                               'Saved game', project['bnr'])
            except (ValueError, OSError) as e:
                return self.json({'ok': False, 'message': str(e)})
            JOBS.emit('line', text=f'Made {made}: the memory card info, applied by Octave at startup', level='info')
            PROJECTS = scan_projects()
            return self.json({'ok': True})
        if action == 'banner' and project:
            # A picture of the user's own for the art up top, at its full size (the page sends it as a PNG, 2048 px
            # wide at most): banner.png in the project's folder -- beside the disc image, for one on its own -- which
            # the art up top takes first. Only DolphinWorks shows it: the disc's own banner is the 96x32 one below.
            try:
                data = base64.b64decode(body.get('data') or '', validate=True)
            except (ValueError, TypeError):
                data = b''
            if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 32 * 2**20:
                return self.json({'ok': False, 'message': 'That picture could not be read (a PNG up to 32 MB).'})
            dest = Path(project['root']) / 'banner.png'
            try:
                dest.write_bytes(data)
            except OSError as e:
                return self.json({'ok': False, 'message': f'Could not save {dest}: {e}'})
            JOBS.emit('line', text=f'Banner saved: {dest}', level='info')
            PROJECTS = scan_projects()
            return self.json({'ok': True, 'path': str(dest)})
        if action in ('disc_text', 'picture') and project:
            if JOBS.busy:
                return self.json({'ok': False, 'message': 'Wait for the build to finish.'})
            note = None
            try:
                if action == 'disc_text':
                    edit_text(project, body.get('field'), str(body.get('value', '')))
                else:
                    if body.get('fix_code') and project['octp']:    # (the game's code changed to take this: then a build)
                        changed = disc.make_animated(project['card'])
                        JOBS.emit('line', text=f'Changed {changed}: it takes an animated memory card icon now', level='info')
                        project['card'] = disc.read_card(Path(project['octp']).parent, disc.read_disc(project['iso']) if project['built'] else None)
                    frames = body.get('frames') or [body.get('rgba', '')]
                    note = edit_picture(project, body.get('which'), [base64.b64decode(f) for f in frames])
            except disc.StillOnly as e:
                # (an Octave project's code DolphinWorks can change: the app offers to, and to build it)
                return self.json({'ok': False, 'message': str(e), 'fixable': e.fixable if project['octp'] else None})
            except ValueError as e:
                return self.json({'ok': False, 'message': str(e)})
            except PermissionError:
                return self.json({'ok': False, 'message': 'The disc image is in use (running in Dolphin?): close it and try again.'})
            except OSError as e:
                return self.json({'ok': False, 'message': f'Not written: {e}'})
            finally:
                PROJECTS = scan_projects()
            return self.json({'ok': True, 'message': note})
        if action == 'engine_build':
            parts = [k for k in body.get('parts', []) if k in {key for key, _, _ in engine_parts(engine_status())}]
            if not parts:
                return self.json({'ok': False, 'message': 'Tick a part to build.'})
            return self.json({'ok': JOBS.start('Build the engine', lambda: engine_build(parts)), 'busy': JOBS.busy})
        if action == 'app_update':
            return self.json({'ok': JOBS.start('Update DolphinWorks', app_update), 'busy': JOBS.busy})
        if action == 'app_check':
            return self.json({'latest': app_latest(fresh=True, wait=True)})
        if action == 'engine_update':
            return self.json({'ok': JOBS.start('Update the engine', engine_update), 'busy': JOBS.busy})
        if action == 'engine_editor':
            octave = find_octave()
            if not octave:
                return self.json({'ok': False, 'message': 'No Octave-libogc: install it from Packages.'})
            launch([str(octave / 'Octave.exe')], cwd=octave)
            return self.json({'ok': True})
        if action == 'engine_folder':
            octave = find_octave()
            if octave:
                launch(['explorer', str(octave)])
            return self.json({'ok': bool(octave)})
        if action == 'gecko_connect':
            # the console's source: a USB Gecko, or Dolphin's (over TCP); Automatic, the USB Gecko when one is plugged in
            source = body.get('source') or load_state().get('gecko_source', 'auto')
            if source == 'dolphin' or (source != 'usb' and not usb_gecko()):
                GECKO.disconnect()
                DOLPHIN_GECKO.start()
                return self.json({'ok': True, 'message': "Listening for Dolphin's Gecko", **GECKO.status()})
            DOLPHIN_GECKO.stop()
            ok, message = GECKO.connect()
            return self.json({'ok': ok, 'message': message, **GECKO.status()})
        if action == 'gecko_disconnect':
            GECKO.disconnect()
            DOLPHIN_GECKO.stop()
            return self.json({'ok': True, **GECKO.status()})
        if action == 'gecko_send':
            ok = GECKO.send(str(body.get('text', ''))) if GECKO.handle is not None else DOLPHIN_GECKO.send(str(body.get('text', '')))
            return self.json({'ok': ok, 'message': None if ok else 'Not connected to the USB Gecko or Dolphin.', **GECKO.status()})
        if action == 'gecko_log_open':
            # the Dolphin session's log file: opened (its program for .txt), or shown in Explorer
            path = DOLPHIN_GECKO.file
            if not path or not Path(path).exists():
                return self.json({'ok': False, 'message': 'No log saved yet.'})
            if body.get('reveal'):
                launch(['explorer', '/select,', str(path)])
            else:
                os.startfile(str(path))
            return self.json({'ok': True})
        if action in ('save_file', 'add_files', 'asset_settings', 'new_script', 'new_folder', 'move_file', 'rename_file',
                      'delete_file', 'reveal_file') and project:
            try:
                if action in ('move_file', 'rename_file'):
                    src = project_file(project, body.get('path', ''))
                    if action == 'move_file':
                        dest_dir = project_file(project, body.get('to', ''))
                        if not dest_dir.is_dir():
                            raise ValueError('Not a folder.')
                        dest = dest_dir / src.name
                    else:
                        name = str(body.get('name', '')).strip()
                        if not name or any(c in name for c in '\\/:*?"<>|') or name in ('.', '..'):
                            raise ValueError('Not a name a file can have.')
                        dest = src.with_name(name)
                    folder = project_folder(project)
                    if src == folder or dest == src:
                        return self.json({'ok': True, 'path': src.relative_to(folder).as_posix()})
                    if dest.exists():
                        raise ValueError(f'{dest.name} is there already.')
                    if src.is_dir() and (dest == src or src in dest.parents):
                        raise ValueError('A folder can\'t go inside itself.')
                    old_rel, new_rel = src.relative_to(folder).as_posix(), dest.relative_to(folder).as_posix()
                    src.rename(dest)
                    if old_rel.split('/')[0] == 'Raw' or new_rel.split('/')[0] == 'Raw':
                        raw_moved(project, old_rel, new_rel)
                    return self.json({'ok': True, 'path': new_rel})
                if action == 'delete_file':
                    target = project_file(project, body.get('path', ''))
                    folder = project_folder(project)
                    if target == folder or target.suffix.lower() == '.octp' and target.parent == folder:
                        raise ValueError("That's the project itself.")
                    rel = target.relative_to(folder).as_posix()
                    if rel.split('/')[0] == 'Raw':
                        raw_moved(project, rel, 'Raw/.deleted/' + rel)      # (its settings set aside, its assets gone)
                    to_recycle_bin(target)
                    return self.json({'ok': True})
                if action == 'reveal_file':
                    target = project_file(project, body.get('path', ''))
                    launch(['explorer', '/select,', str(target)] if target.is_file() else ['explorer', str(target)])
                    return self.json({'ok': True})
                if action == 'save_file':
                    path = project_file(project, body.get('path', ''))
                    if path.suffix.lower() not in TEXT_FILES:
                        raise ValueError('Not a text file DolphinWorks edits.')
                    text = str(body.get('text', ''))
                    base = body.get('base_time')
                    if path.exists() and base and not body.get('force') and abs(path.stat().st_mtime - float(base)) > 0.001:
                        # changed on disk since it was opened (another program, a script): the editor asks first
                        return self.json({'ok': False, 'conflict': True, 'time': path.stat().st_mtime,
                                          'message': f'{path.name} changed on disk since it was opened.'})
                    old = path.read_bytes().decode('utf-8', 'replace') if path.exists() else ''
                    if '\r\n' in old:                      # (its line endings kept)
                        text = text.replace('\r\n', '\n').replace('\n', '\r\n')
                    path.write_bytes(text.encode('utf-8'))
                    return self.json({'ok': True, 'time': path.stat().st_mtime})
                if action == 'add_files':
                    where = project_file(project, 'Raw/' + str(body.get('folder', '')).strip('/'))
                    where.mkdir(parents=True, exist_ok=True)
                    added = []
                    for f in body.get('files', []):
                        name = Path(str(f.get('name', ''))).name
                        if not name or name.startswith('.'):
                            continue
                        (where / name).write_bytes(base64.b64decode(f.get('data', '')))
                        added.append(name)
                    return self.json({'ok': True, 'added': added})
                if action == 'asset_settings':
                    update_asset_settings(project, str(body.get('source', '')), body.get('settings') or {})
                    return self.json({'ok': True})
                if action == 'new_script':
                    if engine_has_lua() is False:
                        raise ValueError(NO_LUA)
                    name = str(body.get('name', '')).strip()
                    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$', name):
                        raise ValueError('A script name is letters, digits and _ (it names its Lua class too).')
                    where = str(body.get('folder') or 'Scripts').strip('/')
                    if where.split('/')[0] != 'Scripts':
                        where = 'Scripts'
                    path = project_file(project, f'{where}/{name}.lua')
                    if path.exists():
                        raise ValueError(f'Scripts/{name}.lua is there already.')
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(SCRIPT_TEMPLATE.format(name=name), newline='\n')
                    return self.json({'ok': True, 'path': path.relative_to(project_folder(project)).as_posix()})
                if action == 'new_folder':
                    path = project_file(project, body.get('path', ''))
                    path.mkdir(parents=True, exist_ok=True)
                    return self.json({'ok': True})
            except (ValueError, OSError) as e:
                return self.json({'ok': False, 'message': str(e)})
        if action == 'disc_extract' and project:
            files = disc.disc_files(project['iso']) if Path(project['iso']).exists() else None
            want = str(body.get('path', ''))
            chosen = [f for f in files or [] if f['path'] == want or (want == '' or f['path'].startswith(want + '/'))]
            if not chosen:
                return self.json({'ok': False, 'message': 'Not on the disc.'})
            folder = pick_folder(f'Where to put {Path(want).name or "the disc"}\'s files')
            if not folder:
                return self.json({'ok': False, 'cancelled': True})
            base = Path(folder)
            strip = want.rsplit('/', 1)[0] + '/' if '/' in want and len(chosen) == 1 else (want.rsplit('/', 1)[0] + '/' if '/' in want else '')
            for f in chosen:
                rel = f['path'][len(strip):] if strip and f['path'].startswith(strip) else f['path']
                out = base / rel.replace('&&SystemData', 'SystemData')
                out.parent.mkdir(parents=True, exist_ok=True)
                with open(project['iso'], 'rb') as src, open(out, 'wb') as dst:
                    src.seek(f['offset'])
                    left = f['size']
                    while left:
                        block = src.read(min(left, 1 << 20))
                        if not block:
                            break
                        dst.write(block)
                        left -= len(block)
            launch(['explorer', str(base)])
            return self.json({'ok': True, 'count': len(chosen), 'folder': str(base)})
        if action == 'convert' and project:
            return self.json({'ok': JOBS.start(f'Convert {project["title"]}\'s assets',
                                               lambda: convert_assets(project, bool(body.get('all')))), 'busy': JOBS.busy})
        if action == 'open_code' and project:
            folder = project_folder(project)
            target = project_file(project, body.get('path', '')) if body.get('path') else None
            write_code_settings(project)
            ides = find_ides()
            chosen = load_state().get('ide', 'auto')
            # the one chosen in Settings, else VS Code or Cursor (they take Octave's Lua API), else Visual Studio
            order = [chosen] if chosen in ides else ['VS Code', 'Cursor', 'Visual Studio']
            name = next((n for n in order if n in ides), None)
            if name in ('VS Code', 'Cursor'):
                launch(['cmd', '/c', str(ides[name]), str(folder)] + ([str(target)] if target else []), cwd=folder)
                return self.json({'ok': True, 'editor': name})
            devenv = ides.get('Visual Studio') if name == 'Visual Studio' else None
            if devenv:
                # a file: into Visual Studio (the open one, if there is); the folder: Open Folder, with IntelliSense
                launch([str(devenv), '/Edit', str(target)] if target else [str(devenv), str(folder)], cwd=folder)
                return self.json({'ok': True, 'editor': 'Visual Studio'})
            return self.json({'ok': False, 'message': 'No VS Code, Cursor or Visual Studio found: edit it here, or install one.'})
        if action == 'new_build_py' and project:
            path = project_folder(project) / 'build.py'
            if path.exists():
                return self.json({'ok': False, 'message': 'build.py is there already.'})
            octave = find_octave()
            template = octave / 'Template' / 'build.py' if octave else None
            if not template or not template.exists():
                return self.json({'ok': False, 'message': "This Octave's Template has no build.py: update it (Engine page)."})
            path.write_text(template.read_text().replace('OctTemplate', project['title']), newline='\n')
            return self.json({'ok': True, 'path': 'build.py'})
        if action == 'new_project':
            try:
                octp = new_project(str(body.get('name', '')).strip(), body.get('kind'), body.get('where') or str(DEFAULT_ROOTS[0]))
            except (ValueError, OSError) as e:
                return self.json({'ok': False, 'message': str(e)})
            save_state(selected=str(octp))
            PROJECTS = scan_projects()
            JOBS.emit('line', text=f'New project: {octp}', level='success')
            return self.json({'ok': True, 'octp': str(octp)})
        if action == 'pick_folder':
            folder = pick_folder(body.get('title') or 'Choose a folder')
            return self.json({'ok': bool(folder), 'path': folder})
        if action == 'rescan':
            PROJECTS = scan_projects()
            return self.json({'ok': True})
        if action == 'add_root':
            folder = body.get('path') or pick_folder()
            if not folder:
                return self.json({'ok': False, 'cancelled': True})
            folder = str(Path(folder).resolve())
            if not Path(folder).is_dir():
                return self.json({'ok': False, 'message': f'Not a folder: {folder}'})
            st = load_state()
            hidden = [h for h in st.get('hidden_roots', []) if h.lower() != folder.lower()]
            roots = st.get('project_roots', [])
            if folder.lower() not in [str(p).lower() for p in DEFAULT_ROOTS + [Path(r) for r in roots]]:
                roots = roots + [folder]
            save_state(project_roots=roots, hidden_roots=hidden)     # (a removed default comes back)
            PROJECTS = scan_projects()
            return self.json({'ok': True, 'path': folder})
        if action == 'set_path' and body.get('kind') in PATHS:
            ok, message = set_path(body['kind'], body.get('path'))
            return self.json({'ok': ok, 'path': message} if ok else {'ok': False, 'cancelled': message is None, 'message': message})
        if action == 'reset_path' and body.get('kind') in PATHS:
            st = load_state()
            st.pop(body['kind'], None)
            if body['kind'] in ('toolchain', 'dolphin'):
                st.pop(f'{body["kind"]}_folders', None)
            STATE.write_text(json.dumps(st, indent=1))
            return self.json({'ok': True})
        if action == 'remove_root':
            path = str(body.get('path', '')).lower()
            st = load_state()
            roots = [r for r in st.get('project_roots', []) if r.lower() != path]
            hidden = st.get('hidden_roots', [])
            if path in [str(p).lower() for p in DEFAULT_ROOTS] and path not in [h.lower() for h in hidden]:
                hidden = hidden + [str(next(p for p in DEFAULT_ROOTS if str(p).lower() == path))]
            save_state(project_roots=roots, hidden_roots=hidden)
            PROJECTS = scan_projects()
            return self.json({'ok': True})
        if action == 'build' and project and project.get('octp'):          # (a disc image alone has nothing to build)
            ok = JOBS.start(f'Build {project["title"]}', lambda: build(project, body))
            return self.json({'ok': ok, 'busy': JOBS.busy})
        if action == 'run' and project:
            dolphin, profiles = find_dolphin()
            if not dolphin:
                return self.json({'ok': False, 'message': 'No Dolphin: install it with dolphinworks.bat.'})
            if not Path(project['iso']).exists():
                return self.json({'ok': False, 'message': 'Build it first: there is no disc image yet.'})
            args = [str(dolphin / 'Dolphin.exe')]
            if profiles:
                args += ['-u', str(dolphin / ('User-Accurate' if body.get('profile') == 'Accurate' else 'User'))]
            config = RUN_CONFIG + (EMBED_CONFIG if body.get('embed') else [])
            proc = launch(args + config + ['-b', '-e', project['iso']], cwd=dolphin, minimized=bool(body.get('embed')),
                          stay=not body.get('embed'))       # (a game inside the app ends with it)
            JOBS.emit('line', text=f'Running {project["title"]} in Dolphin ({body.get("profile", "Fast")})', level='info')
            return self.json({'ok': True, 'pid': proc.pid, 'title': project['title']})
        if action == 'dolphin':
            dolphin, profiles = find_dolphin()
            if dolphin:
                args = [str(dolphin / 'Dolphin.exe')]
                if profiles:
                    args += ['-u', str(dolphin / ('User-Accurate' if body.get('profile') == 'Accurate' else 'User'))]
                launch(args, cwd=dolphin)
            return self.json({'ok': bool(dolphin)})
        if action == 'editor' and project and project.get('octp'):
            octave = find_octave()
            if not octave:
                return self.json({'ok': False, 'message': 'No Octave-libogc: install it with dolphinworks.bat.'})
            launch([str(octave / 'Octave.exe'), '-project', Path(project['octp']).as_posix()], cwd=octave)
            return self.json({'ok': True})
        if action == 'folder' and project:
            launch(['explorer', project['root']])
            return self.json({'ok': True})
        if action == 'builder' and project and project.get('builder'):
            launch(['cmd', '/c', 'start', '', project['builder']], cwd=project['root'])
            return self.json({'ok': True})
        if action == 'deploy' and project:
            if not Path(project['iso']).exists():
                return self.json({'ok': False, 'message': 'Build it first: there is no disc image yet.'})
            drive = body.get('drive')
            if not drive:
                return self.json({'ok': False, 'message': 'Insert an SD card (or choose one).'})
            return self.json({'ok': JOBS.start(f'Deploy {project["title"]}', lambda: deploy(project, drive))})
        if action == 'setup':
            setup = HERE.parent / 'dolphinworks.bat'
            launch(['cmd', '/c', 'start', '', str(setup)], cwd=setup.parent)
            return self.json({'ok': True})
        self.json({'ok': False, 'message': 'unknown action'}, 404)


def by_id(pid):
    return next((p for p in PROJECTS if p['id'] == pid), None)


def rescan():
    global PROJECTS
    PROJECTS = scan_projects()


def find_edge():
    for base in (os.environ.get('ProgramFiles(x86)'), os.environ.get('ProgramFiles'), os.environ.get('LOCALAPPDATA')):
        if base and (Path(base) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe').exists():
            return Path(base) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe'
    return None


def brand_window(proc):
    """The app's own icon (app.ico, the dolphin leaping from a wave in a D) on its window and taskbar
    button, in place of the badge Edge draws for app windows: the window is found by its title,
    its icons set (sized for its screen's scaling), and set again if Edge puts its own back."""
    user32 = ctypes.windll.user32
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.SendMessageW.restype = ctypes.c_void_p
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    ico = str(HERE / 'app.ico')
    loaded = {}

    def icon(size):
        if size not in loaded:
            loaded[size] = user32.LoadImageW(None, ico, 1, size, size, 0x10)   # IMAGE_ICON, LR_LOADFROMFILE
        return loaded[size]

    found = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def each(hwnd, _):
        title = ctypes.create_unicode_buffer(64)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), title, 64)
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 64)
        if title.value == 'DolphinWorks' and cls.value.startswith('Chrome_WidgetWin') and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            found.append(hwnd)
        return True

    callback = callback_type(each)
    while proc.poll() is None:
        found.clear()
        user32.EnumWindows(callback, None)
        for hwnd in found:
            dpi = user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96
            big, small = icon(round(32 * dpi / 96)), icon(round(16 * dpi / 96))
            if big and user32.SendMessageW(hwnd, 0x7F, 1, None) != big:          # WM_GETICON, ICON_BIG
                user32.SendMessageW(hwnd, 0x80, 1, big)                          # WM_SETICON, ICON_BIG
                user32.SendMessageW(hwnd, 0x80, 0, small)                        # WM_SETICON, ICON_SMALL
        time.sleep(2)


def main():
    global PROJECTS
    try:
        (DW_ROOT / 'Projects').mkdir(parents=True, exist_ok=True)   # the default home for projects
    except OSError:
        pass
    PROJECTS = scan_projects()
    for aside in HERE.glob('*.old'):                    # (programs an update renamed aside while they ran)
        try:
            aside.unlink()
        except OSError:
            pass
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{port}/'
    if '--no-window' in sys.argv:
        print(url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return
    edge = find_edge()
    if not edge:
        import webbrowser
        webbrowser.open(url)
        while True:
            time.sleep(3600)
    profile = HERE / '.window'
    # a window of its own (its own Edge profile), the size of the design; closing it ends the app
    proc = subprocess.Popen([str(edge), f'--app={url}', f'--user-data-dir={profile}', '--window-size=1440,960',
                             '--no-first-run', '--disable-features=Translate'])
    threading.Thread(target=brand_window, args=(proc,), daemon=True).start()
    proc.wait()
    server.shutdown()


if __name__ == '__main__':
    main()
