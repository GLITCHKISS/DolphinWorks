![DolphinWorks](docs/banner.png)

# DolphinWorks

An open-source development suite for Nintendo GameCube

## Components

| Component | Description | Installation |
|---|---|---|
| **[Octave-libogc](https://github.com/myuu-151/Octave-Libogc)**<br>Engine | 3D game engine with a scene editor and Lua scripting. Packages projects as bootable GameCube disc images. | Download the latest release, or build from source with `Build Octave.bat`. |
| **[gekko-toolchain](https://github.com/myuu-151/gekko-toolchain)**<br>Toolchain | Cross-compiler, linker and GameCube libraries: devkitPro's toolchain, distributed as a single archive (unofficial). | Extract the latest release and run `Install.bat`. |
| **[Dolphin](https://dolphin-emu.org)**<br>Emulator | GameCube and Wii emulator for running and debugging builds on PC, with a log window, memory viewer and graphics debugger. | Installed by `dolphinworks.bat`, with a Fast and an Accurate profile. |

## Requirements

| Requirement | Purpose |
|---|---|
| Windows 10 or later | Host platform for the editor, the builders and gekko-toolchain |
| gekko-toolchain, or devkitPro's [`gamecube-dev`](https://devkitpro.org/wiki/Getting_Started) | Building GameCube programs |
| [Python 3](https://www.python.org/downloads/) | Running the builders |
| Python packages: [Pillow](https://pypi.org/project/pillow/) and [numpy](https://pypi.org/project/numpy/) | Making the games' assets (`py -m pip install pillow numpy`) |
| [Visual Studio](https://visualstudio.microsoft.com/) with "Desktop development with C++", and the [Vulkan SDK](https://vulkan.lunarg.com/) | Building the engine from source only |

## Getting started

1. **Run `dolphinworks.bat`.** It installs everything into one folder (`C:\DolphinWorks` by default):
   the Python packages, the toolchain (unless devkitPro or gekko-toolchain is already installed),
   the engine, and Dolphin with two profiles: `Dolphin.bat` for everyday testing and
   `Dolphin (Accurate).bat`, as close to the console as Dolphin goes. If Python isn't installed,
   it offers to install it first.
2. **Build a project:** open the Octave editor from the setup window, create a project and
   package it for GameCube. The output is a disc image (`.iso`).

Run the setup again at any time to update to the latest releases. To install the parts by hand
instead, see each component's repository.

### The DolphinWorks app (prototype)

`app\DolphinWorks.exe` opens the development hub: the Octave projects in `C:\DolphinWorks\Projects` and any folders
added in Settings, each with
**Build**, **Run in Dolphin** (Fast or Accurate), **Run on Hardware** (copies the disc image to an
SD card for Swiss) and **Open in Editor**; the toolchain switch and build options; the USB Gecko
and SD cards as they're plugged in; and the build log, live. It's an app of its own: its own window and
taskbar button (WebView2, built into Windows 11), with nothing to install but Python. Without WebView2 it
opens in an Edge window instead.

- **Games play inside the app:** Run in Dolphin puts the game on the Run page (Stop, Pop out).
- **Debug, on real hardware through a USB Gecko:** a live console (what the game sends, and a line to send
  it) and **Start GDB**: breakpoints, stepping and crashes caught on the console, in GDB.
- **The Gecko log from Dolphin too:** with no USB Gecko plugged in (or Dolphin chosen beside Connect), the console
  reads a game running in Dolphin, built with Gecko log output: Dolphin's emulated Gecko (slot B in DolphinWorks'
  profiles) serves the log on TCP port 55020, or the next free one up to 55023. It reconnects when Dolphin starts the
  game again, drops a link silent for 20 s, and saves each run to `logs\gecko-dolphin-<date>-<time>.txt` in the
  DolphinWorks folder, each line time-stamped, with a link to it under the console. Dolphin serves one reader at a
  time, so DolphinWorks connects only while the console is listening (from opening the Debug page until Disconnect)
  and leaves the port to any other program reading it. A game project's own `Tools/gecko_dolphin_log.py`, which
  did this by hand, isn't needed any more.
- **Disc images on their own** (homebrew, tests) are listed too, to run in Dolphin or put on an SD card.
- **A banner up top, your own:** click the art at the top of a project's page to choose a picture for it, kept at
  its full size (up to 2048 px wide) as the project's `banner.png`. Only DolphinWorks shows it; the disc's own
  banner is the 96x32 one below.
- **Hide user paths** (Settings → Privacy): your user folder shown as `C:\Users\Default` everywhere on screen, for
  screenshots and streams. Only what's shown changes; builds and settings use the real paths.
- **What the disc says, editable:** the game ID and name, the banner Swiss and Dolphin show (its picture,
  title, maker and description), and the memory card's icon, banner, title and description. Click one to
  change it, or a picture to replace it. Edits go into the disc image, and into an Octave project's own files
  (opening.bnr, SaveInfo.lua, save_icon.bin) so the next build keeps them.
- **Games made in code, no editor needed:**
  - **New project:** a Lua or C++ game from Octave's Template, ready to build ("Hello, GameCube!").
  - **Content page:** the game's files as a tree, its code in an editor that completes Octave's Lua API (read
    from the installed engine), and its art, sound, models, videos and fonts: drop them in and every Build turns
    them into Octave assets (Octave's `octkit`, and its own importer for videos and fonts), each with its
    settings and a preview. A project's own `build.py` runs on every Build too. Open in IDE opens Cursor,
    VS Code or Visual Studio, set up with Octave's headers and API.
- **Engine page:** Octave-libogc's version against its newest release (Update), what's built and what's stale,
  and building it with its own builder; Open editor.
- **Engine parts, per project:** the Build page lists the engine's parts (read from its `Engine/OctFeatures.mk`, each
  with what it is and whether it's in by default), a tick box each. A part set other than its default is kept for that
  project and passed to its builds (`OCT_<NAME>=0/1`); a change compiles the game again. The parts off by default
  (navigation, network, video, splines, instancing, 3D text, console, stats) save about 1 MB of the GameCube's memory.
  The engine library for another set is built once, in a folder of its own beside the default one.
- **Engines without Lua:** Octave-libogc's `main` is GameCube-only and C++ only (no Lua VM, no bindings, no
  Windows game program); its `lua` branch keeps Lua. With an engine without Lua, the Engine page shows only the parts
  its builder reports and says it has no Lua; New project makes C++ games only; the Lua API, new scripts and the
  memory card's Generate (a Lua file) are left out; and a Lua game says plainly that it needs the `lua` branch
  instead of failing to build.
- **Memory card info:** Generate makes it for a game that saves (Octave applies Scripts/SaveInfo.lua at startup);
  animated icons from several pictures, a GIF or a strip.

### Hardware tests

[`tests\`](tests/README.md) has two small GameCube programs, as disc images in the release: **geckotest**
(the USB Gecko link, both ways) and **gdbtest** (GDB on the console: breakpoints, a deliberate crash). Boot
them with Swiss to check a setup before debugging a game.

## Running a build

| Target | Method |
|---|---|
| Emulator | Load the disc image in [Dolphin](https://dolphin-emu.org). |
| Hardware | Copy the disc image to an SD card and launch it with [Swiss](https://github.com/emukidid/swiss-gc). |

## Sources

Forks of the toolchain's components are maintained to keep their sources available.

| Component | Repository |
|---|---|
| libogc | [myuu-151/libogc](https://github.com/myuu-151/libogc) |
| libfat | [myuu-151/libfat](https://github.com/myuu-151/libfat) |
| gamecube-tools | [myuu-151/gamecube-tools](https://github.com/myuu-151/gamecube-tools) |
| devkitPPC rules | [myuu-151/devkitppc-rules](https://github.com/myuu-151/devkitppc-rules) |
| devkitPPC build scripts | [myuu-151/buildscripts](https://github.com/myuu-151/buildscripts) |
| GCC | [myuu-151/gcc](https://github.com/myuu-151/gcc) |
| newlib | [myuu-151/newlib](https://github.com/myuu-151/newlib) |
| GDB and binutils | [myuu-151/binutils-gdb](https://github.com/myuu-151/binutils-gdb) |
| Swiss | [myuu-151/swiss-gc-libogc](https://github.com/myuu-151/swiss-gc-libogc) |
| Dolphin | [myuu-151/dolphin](https://github.com/myuu-151/dolphin), with its build on the release at the exact commit |

## License

DolphinWorks is released under the [MIT License](LICENSE). The components it installs keep their own
licenses: see each one's repository.

---

*DolphinWorks is not affiliated with Nintendo or devkitPro. GameCube is a trademark of Nintendo.*
