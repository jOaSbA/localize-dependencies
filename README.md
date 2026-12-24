# Localize Dependencies

[![Tests](https://github.com/jOaSbA/localize-dependencies/actions/workflows/tests.yml/badge.svg)](https://github.com/jOaSbA/localize-dependencies/actions/workflows/tests.yml)
[![KiCad 9 | 10](https://img.shields.io/badge/KiCad-9%20%7C%2010-314CB0?logo=kicad&logoColor=white)](#requirements)
[![Release](https://img.shields.io/github/v/release/jOaSbA/localize-dependencies)](https://github.com/jOaSbA/localize-dependencies/releases/latest)
[![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPLv3%2B-lightgrey)](LICENSE)

A KiCad action plugin that makes a project self-contained. It copies the
external symbols, footprints, and 3D models a project uses into project-local
libraries and updates every reference, so the schematic, board, 3D view, and
STEP export work on any machine. Every run can be reverted exactly. Works on
KiCad 9, 10, and later.

![The Localize Dependencies dialog, listing each symbol, footprint and 3D model with its source library and status.](docs/dialog.png)

## Quick start

1. Save the project (`Ctrl+S`). The plugin works on the files on disk.
2. Run Localize Dependencies from its button
   (<img src="plugins/icon@2x.png" width="24" alt="Localize Dependencies toolbar icon">)
   on the PCB editor's top toolbar. External and third-party items are already
   ticked.
3. Click **Localize**.
4. Close the Schematic and PCB editors **without saving**, then reopen the
   project. Saving first would write the old paths back over the new files.

## Install

From the Plugin and Content Manager: *Tools > Plugin and Content Manager >
Plugins*, find Localize Dependencies, install it, and restart the PCB editor.

Manually: download `localize-dependencies-x.y.z.zip` from the
[Releases](https://github.com/jOaSbA/localize-dependencies/releases) page.
Install it with *Tools > Plugin and Content Manager > Install from File...*, or
unzip the `plugins/` contents into
`Documents/KiCad/<version>/plugins/localize_dependencies/`. Then use *Tools >
External Plugins > Refresh Plugins*.

### Requirements

- **KiCad 9 or later**, with the IPC API server enabled under *Preferences >
  Plugins*.
- **`kicad-python` and `wxPython`**, which KiCad installs itself on first run,
  from `requirements.txt`. On Linux wxPython has no prebuilt package, so it
  comes from your distribution: `sudo apt install python3-wxgtk4.0` on Debian
  and Ubuntu.

## Usage

KiCad stores only references to library symbols, footprints, and 3D models.
Send the project to a colleague or a fab house, and anything from a global or
third-party library can break there. The dialog lists each of those references
with the library it comes from.

The controls that need explaining:

- **Select all / none** and **All symbols / footprints / 3D models** tick rows
  in bulk. The type buttons add to what is already ticked, so click **Select
  none** first to get only that type.
- **Also include standard KiCad libraries** ticks KiCad's own libraries too, so
  the project no longer depends on any global library.
- **Localize** copies the ticked items and updates the references to them.
- **Revert** undoes every run and removes the local copies.

Only rows marked *external* or *standard lib* can be ticked. Grey rows are
already local, missing, or in a library that isn't in KiCad's own format. After a
run, the summary counts what is still missing or can't be copied.

### Where things go

| Item | Copied to | Also updated |
| --- | --- | --- |
| Symbols | `libs/<name>_local.kicad_sym` | `sym-lib-table`, the schematics |
| Footprints | `libs/<name>_local.pretty/` | `fp-lib-table`, the board, the schematics' Footprint fields |
| 3D models | `packages3D/` | the board, the copied footprints |

![The summary after a run, with the number of libraries, files and references per type.](docs/result.png)

### Reverting

Before a file is changed, the original is copied into `.portability/`.
**Revert** puts every file back exactly as it was before the first run, however
many runs there were, including one that failed part-way.

If you edited a file after localizing, Revert asks before throwing that edit
away. If you keep the edit, the local libraries and library tables stay too,
since that file may still use them, and a later Revert can finish the job.

## How it works

The plugin uses KiCad's IPC API (`kicad-python` / `kipy`) only to find the open
project and the KiCad version. It doesn't use the old SWIG bindings, which
KiCad 11 removes.

- **Editing** happens on the project files, with a small S-expression parser
  that rewrites only the references it needs. Everything else stays
  byte-for-byte the same, including tokens it doesn't recognise.
- **Libraries** are looked up the way KiCad does it: the project's own table
  first, then the global table of the KiCad version you're running, even with
  several versions installed.
- **Copies** never overwrite an existing file. A 3D model that clashes with one
  already in `packages3D/` gets a `_1` suffix.

## Known limitations

- The plugin needs the IPC API server (see [Requirements](#requirements)).
  Without it the plugin can only tell you to switch it on.
- KiCad can't reload a project from a plugin, so you have to close and reopen it
  yourself after a run or a revert.
- Symbols move a whole library at a time: ticking one symbol localizes the
  library it comes from, and every symbol in the project that uses it.
- Legacy `.lib`, database, and HTTP libraries can't be copied. They're listed
  as *not a KiCad library*.

## Development

`python build.py` builds `dist/localize-dependencies-<version>.zip` and writes
its SHA-256 and sizes into `metadata.json`.

KiCad runs the installed copy of the plugin, not this checkout. Run `python
tools/install_dev.py <version>` to copy `plugins/` there before trying a change.

Each file in `tests/` runs on its own. The engine tests are pure Python.
`test_dialog.py` needs wx and kipy, for example from the plugin's own KiCad
venv. `test_kicad_projects.py` localizes KiCad's demo projects and checks with
`kicad-cli` that DRC, ERC, and the STEP export give the same results without any
global libraries, and that Revert restores every file. It needs a KiCad install;
set `KICAD_CLI` to test a specific one:

```
KICAD_CLI="C:/Program Files/KiCad/10.0/bin/kicad-cli.exe" python tests/test_kicad_projects.py
```

CI runs all of them on every push, the demo projects on both KiCad 9 and 10.

## License

[GPL-3.0-or-later](LICENSE).
