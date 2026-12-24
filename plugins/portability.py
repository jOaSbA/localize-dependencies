# Project portability engine (file-level, pure Python, no KiCad or wx imports).
#
# Localizes a KiCad project's external dependencies into project-local libraries
# so the project is self-contained and portable: 3D models, footprints, and
# symbols. Operates directly on the saved project files via the generic S-expr
# parser (sexpr.py), editing only the exact byte spans it targets.
#
# SAFETY: before any file is modified it is backed up once, and the manifest
# (.portability/manifest.json) is updated after every change, across all runs.
# Writes are atomic and existing files are never overwritten by copies.
# revert() restores the pre-localize state byte-for-byte, removes everything
# the runs created, and leaves alone files edited since (unless forced).
#
# License: GPL-3.0-or-later

import filecmp
import functools
import glob
import hashlib
import json
import os
import re
import shutil
import stat
import sys

import sexpr

# --- layout ------------------------------------------------------------------

STATE_DIRNAME = ".portability"           # holds backups + manifest
MANIFEST_NAME = "manifest.json"
LOCAL_3D_DIRNAME = "packages3D"          # local 3D models (matches KiCad convention)
LOCAL_FP_SUFFIX = ".pretty"
TWIN_EXTS = (".step", ".stp", ".wrl")

_MODEL_DIR_VARS = (
    "KISYS3DMOD", "KICAD6_3DMODEL_DIR", "KICAD7_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR", "KICAD9_3DMODEL_DIR", "KICAD10_3DMODEL_DIR",
)
_INSTALL_GLOBS = (
    r"C:\Program Files\KiCad\*\share\kicad",
    r"C:\Program Files (x86)\KiCad\*\share\kicad",
    # "Install for me only" puts KiCad under the user's own Programs folder.
    # %VAR% only expands on Windows; elsewhere the pattern just matches nothing.
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\KiCad\*\share\kicad"),
    "/usr/share/kicad",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport",
    # Flatpak: the stock libraries live in the org.kicad.KiCad.Library
    # extension, mounted inside the sandbox the plugin also runs in. Issue #2.
    "/app/extensions/Library",
)
# ${KICAD9_FOOTPRINT_DIR} and friends: version number, then the variable kind.
_VERSIONED_VAR = re.compile(r"KICAD(\d+)_(\w+)")


EMBEDDED = "kicad-embed://"               # a model stored inside the board
LIB_TABLES = ("fp-lib-table", "sym-lib-table")


# --- path resolution ---------------------------------------------------------

def _inside(path, folder):
    """True if `path` is `folder` itself or somewhere below it. A plain prefix
    test would count share/kicad-extra-libs as part of share/kicad."""
    a = os.path.normcase(os.path.abspath(path))
    b = os.path.normcase(os.path.abspath(folder))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:      # different drives on Windows
        return False


def _is_autosave(path):
    return os.path.basename(path).startswith("_autosave-")


def _version_key(path):
    """Sort key: newest KiCad version first. A plain string sort ranks "9.0"
    and "6.0" above "10.0", which picks an old install's libraries."""
    m = re.search(r"(\d+)\.(\d+)", path)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _major_minor(version):
    """'9.0.6' / '9.0' -> (9, 0), or None when there is no version."""
    if not version:
        return None
    m = re.search(r"(\d+)\.(\d+)", str(version))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _install_share(kicad_version=None):
    hits = []
    for pat in _INSTALL_GLOBS:
        hits.extend(p for p in glob.glob(pat) if os.path.isdir(p))
    # Several KiCad versions can be installed side by side. The plugin runs
    # inside one of them, so prefer that install's share folder in case the
    # config it reads references another version's stock libraries.
    want = _major_minor(kicad_version)
    hits.sort(key=lambda p: (_version_key(p) == want if want else False,
                             _version_key(p)), reverse=True)
    return hits[0] if hits else None


def _versioned_env(name):
    """Value of the newest set KICAD<n>_<kind> for an unset KICAD<m>_<kind>.
    KiCad resolves an unset ${KICAD9_FOOTPRINT_DIR} through KICAD10_FOOTPRINT_DIR
    this way, so library tables carried over from an older version keep
    working. Issue #2."""
    m = _VERSIONED_VAR.fullmatch(name)
    if not m:
        return None
    hits = []
    for key, val in os.environ.items():
        k = _VERSIONED_VAR.fullmatch(key.upper())
        if val and k and k.group(2) == m.group(2):
            hits.append((int(k.group(1)), val))
    return max(hits)[1] if hits else None


def make_resolver(project_dir, kicad_version=None):
    """Return resolve(raw)->absolute path, expanding ${KIPRJMOD}, KiCad library
    dir vars, and any environment variables. Falls back to the KiCad install
    share dir for unset ${KICAD*_{3DMODEL,FOOTPRINT,SYMBOL}_DIR} (common: the
    plugin runs in a separate process without those set)."""
    share = _install_share(kicad_version)
    env_model = {v: os.environ[v] for v in _MODEL_DIR_VARS
                 if os.environ.get(v) and os.path.isdir(os.environ[v])}
    fallbacks = {}   # var-suffix -> dir
    if share:
        for sub, suffix in (("3dmodels", "_3DMODEL_DIR"),
                            ("footprints", "_FOOTPRINT_DIR"),
                            ("symbols", "_SYMBOL_DIR")):
            d = os.path.join(share, sub)
            if os.path.isdir(d):
                fallbacks[suffix] = d

    def resolve(raw):
        if not raw or raw.startswith(EMBEDDED):
            return raw
        s = re.sub(r"\$\(([^)]+)\)", r"${\1}", raw)   # $(VAR) -> ${VAR}

        def repl(m):
            name = m.group(1)
            if name == "KIPRJMOD":
                return project_dir
            if name in env_model:
                return env_model[name]
            val = os.environ.get(name) or _versioned_env(name)
            if val:
                return val
            for suffix, d in fallbacks.items():
                if name.endswith(suffix):
                    return d
            return m.group(0)

        s = re.sub(r"\$\{([^}]+)\}", repl, s)
        if "${" not in s and not os.path.isabs(s):
            s = os.path.join(project_dir, s)   # KiCad looks in the project first
        return os.path.normpath(s)

    return resolve


# --- library tables ----------------------------------------------------------

def parse_lib_table(path):
    """nickname -> uri from a sym-lib-table / fp-lib-table file (or {} if none)."""
    out = {}
    if not os.path.isfile(path):
        return out
    root = sexpr.parse(_read(path))
    for lib in root.find_all("lib"):
        name = lib.find("name")
        uri = lib.find("uri")
        if name and uri and len(name.children) > 1 and len(uri.children) > 1:
            out[name.children[1].value] = uri.children[1].value
    return out


def _config_base():
    """KiCad's settings root, found the way KiCad finds it: KICAD_CONFIG_HOME
    wins, then the platform's user config dir. Under flatpak XDG_CONFIG_HOME
    points into ~/.var/app/org.kicad.KiCad/config, and ~/.config/kicad belongs
    to some other KiCad install. Issue #2."""
    if os.environ.get("KICAD_CONFIG_HOME"):
        return os.environ["KICAD_CONFIG_HOME"]
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA", ""), "kicad")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Preferences/kicad")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME")
                        or os.path.expanduser("~/.config"), "kicad")


def _config_dirs(kicad_version=None):
    base = _config_base()
    dirs = sorted(glob.glob(os.path.join(base, "*")), key=_version_key,
                  reverse=True) if os.path.isdir(base) else []
    # A running KiCad only ever reads its own version's folder.
    want = _major_minor(kicad_version)
    own = [d for d in dirs if want and _version_key(os.path.basename(d)) == want]
    return own or dirs


@functools.lru_cache(maxsize=64)
def _table_rows(path, stamp):
    """[(nickname, type, uri)] of one table file. `stamp` (mtime, size) keys the
    cache, so an edited table is read again. The scan calls this once per
    footprint, and the stock table alone is ~150 rows."""
    rows = []
    for lib in sexpr.parse(_read(path)).find_all("lib"):
        vals = []
        for key in ("name", "type", "uri"):
            node = lib.find(key)
            vals.append(node.children[1].value
                        if node and len(node.children) > 1 else None)
        rows.append(tuple(vals))
    return rows


def _find_in_table(path, nickname, resolve, seen, kicad_version=None):
    """(uri, type) for `nickname` in one table, following KiCad 10's nested
    (type "Table") entries. The KiCad 10 global table holds the stock libraries
    only through such an entry pointing at the install's template table."""
    path = os.path.normpath(path)
    if path in seen or not os.path.isfile(path):
        return None
    seen.add(path)
    st = os.stat(path)
    nested = []
    for name, typ, uri in _table_rows(path, (st.st_mtime_ns, st.st_size)):
        if typ == "Table":
            if uri:
                nested.append(uri)
        elif name == nickname and uri:
            return uri, typ
    for uri in nested:
        sub = resolve(uri)
        share = _install_share(kicad_version)
        if not os.path.isfile(sub) and share:
            # The stock-table entry holds the absolute path of the install that
            # wrote it, which points nowhere once KiCad is reinstalled elsewhere.
            sub = os.path.join(share, "template", os.path.basename(sub))
        hit = _find_in_table(sub, nickname, resolve, seen, kicad_version)
        if hit:
            return hit
    return None


def resolve_lib(project_dir, table_name, nickname, kicad_version=None):
    """(uri, type) of a library nickname, found the way KiCad does: the project
    table first, then the global table of the running KiCad version (when
    known, else the newest version that has one). Older versions' tables are
    left alone; KiCad never reads them, and their stale ${KICAD9_*} entries are
    what issue #2 tripped over. (None, None) if no table has it."""
    resolve = make_resolver(project_dir, kicad_version)
    tables = [os.path.join(project_dir, table_name)]
    tables += [os.path.join(d, table_name) for d in _config_dirs(kicad_version)
               if os.path.isfile(os.path.join(d, table_name))][:1]
    for t in tables:
        hit = _find_in_table(t, nickname, resolve, set(), kicad_version)
        if hit:
            return hit
    return None, None


def resolve_lib_uri(project_dir, table_name, nickname, kicad_version=None):
    """uri of a library nickname, or None. See resolve_lib()."""
    return resolve_lib(project_dir, table_name, nickname, kicad_version)[0]


def _supported(lib_type):
    """Only KiCad-format libraries can be copied file for file. A Legacy .lib
    or a Database/HTTP library copied into a .kicad_sym would not load."""
    return lib_type is None or lib_type.lower() == "kicad"


def _local_nick(project_dir, table_name, nick, uri_for):
    """Nickname for the local copy of `nick`: nick_local, or nick_local_1, ...
    when the project table already uses that name for some other library."""
    existing = parse_lib_table(os.path.join(project_dir, table_name))
    cand, n = nick + LOCAL_SUFFIX, 0
    while cand in existing and existing[cand] != uri_for(cand):
        n += 1
        cand = "{}{}_{}".format(nick, LOCAL_SUFFIX, n)
    return cand


def _table_header(kind):
    return "fp_lib_table" if kind == "fp" else "sym_lib_table"


def _lib_entry(nickname, uri):
    return ('\t(lib (name "{}")(type "KiCad")(uri "{}")(options "")'
            '(descr "Localized"))').format(nickname, uri)


def add_lib_entries(session, kind, entries):
    """Add {nickname: uri} entries to the project's fp/sym lib table, creating
    the table file if needed. Skips nicknames already present."""
    if not entries:
        return
    table_name = "fp-lib-table" if kind == "fp" else "sym-lib-table"
    path = os.path.join(session.project_dir, table_name)
    existing = parse_lib_table(path)
    new = {n: u for n, u in entries.items() if n not in existing}
    if not new:
        return
    lines = "\n".join(_lib_entry(n, u) for n, u in sorted(new.items()))

    if os.path.isfile(path):
        text = _read(path)
        root = sexpr.parse(text)
        close = root.end - 1                      # offset of final ')'
        nl = "\r\n" if "\r\n" in text else "\n"   # match the file's line endings
        new_text = text[:close] + lines.replace("\n", nl) + nl + text[close:]
        write_validated(session, path, new_text)
    else:
        new_text = "({}\n\t(version 7)\n{}\n)\n".format(_table_header(kind), lines)
        write_validated(session, path, new_text, is_new=True)


def classify(raw, project_dir, kicad_version=None):
    """external / standard / local / missing for a raw model path."""
    if raw.startswith(EMBEDDED):
        return "local"
    resolved = make_resolver(project_dir, kicad_version)(raw)
    if _inside(resolved, project_dir):
        return "local"
    if not os.path.isfile(resolved):
        return "missing"
    share = _install_share(kicad_version)
    is_std = bool(re.search(r"\$[{(]KICAD\d*_3DMODEL_DIR[)}]", raw)) or bool(
        share and _inside(resolved, share))
    return "standard" if is_std else "external"


# --- backup / manifest / revert ---------------------------------------------

def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_in(src, dst):
    """Copy a library file or model into the project. Content only: KiCad
    installs its stock libraries read-only, and a copied read-only flag makes
    KiCad open the project library read-only and stops Revert deleting it."""
    shutil.copyfile(src, dst)


def _read(path):
    """Read a KiCad text file exactly: no newline translation, so CRLF files
    are written back as CRLF."""
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


class Session:
    """Tracks localize runs for safe, exact revert.

    The manifest accumulates across runs: a file is backed up only the first
    time any run touches it, so Revert always returns to the state before the
    first localize. The manifest is rewritten after every change, so a run that
    fails part-way can still be reverted."""

    def __init__(self, project_dir):
        self.project_dir = os.path.abspath(project_dir)
        self.state_dir = os.path.join(self.project_dir, STATE_DIRNAME)
        self._backed = {}      # rel original path -> backup rel path
        self._created_files = []
        self._created_dirs = []
        self._hashes = {}      # rel path -> sha256 after our last write
        self.summary = {}
        man = _load_manifest(self.project_dir)
        if man:
            for e in man.get("backed_up", []):
                self._backed[e["path"]] = e["backup"]
            self._created_files = list(man.get("created_files", []))
            self._created_dirs = list(man.get("created_dirs", []))
            self._hashes = dict(man.get("hashes", {}))
            self.summary = man.get("summary", {})

    def _rel(self, path):
        return os.path.relpath(os.path.abspath(path),
                               self.project_dir).replace(os.sep, "/")

    def backup(self, path):
        """Copy `path` into the backup store once, before it is modified."""
        rel = self._rel(path)
        if (rel in self._backed or rel in self._created_files
                or not os.path.isfile(path)):
            return
        dest = os.path.join(self.state_dir, "backup", rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(path, dest)
        self._backed[rel] = "backup/" + rel
        self._save()

    def mkdir(self, path):
        missing = []   # every level makedirs will create, so Revert removes all
        p = os.path.abspath(path)
        while not os.path.isdir(p):
            missing.append(self._rel(p))
            p = os.path.dirname(p)
        if missing:
            os.makedirs(path, exist_ok=True)
            self._created_dirs.extend(missing)
            self._save()

    def wrote_new_file(self, path):
        """Record `path` as created by us. Call BEFORE writing it, so a write
        that dies half-way still gets cleaned up by Revert."""
        rel = self._rel(path)
        if rel not in self._created_files:
            self._created_files.append(rel)
            self._save()

    def written(self, path):
        """Record the content we left in `path`, so Revert can tell whether
        the user changed it afterwards."""
        self._hashes[self._rel(path)] = _sha256(path)
        self._save()

    def _save(self):
        os.makedirs(self.state_dir, exist_ok=True)
        manifest = {
            "backed_up": [{"path": p, "backup": b} for p, b in self._backed.items()],
            "created_files": self._created_files,
            "created_dirs": self._created_dirs,
            "hashes": self._hashes,
            "summary": self.summary,
        }
        mpath = os.path.join(self.state_dir, MANIFEST_NAME)
        with open(mpath + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
        os.replace(mpath + ".tmp", mpath)

    def save_manifest(self, summary):
        self.summary = summary
        self._save()


def _load_manifest(project_dir):
    mpath = os.path.join(project_dir, STATE_DIRNAME, MANIFEST_NAME)
    if not os.path.isfile(mpath):
        return None
    with open(mpath, "r", encoding="utf-8") as fh:
        return json.load(fh)


def has_backup(project_dir):
    return os.path.isfile(os.path.join(project_dir, STATE_DIRNAME, MANIFEST_NAME))


def revert_conflicts(project_dir):
    """Files changed since we last wrote them (edited by the user, or by KiCad
    saving over them). Revert would discard those edits."""
    man = _load_manifest(os.path.abspath(project_dir)) or {}
    out = []
    for rel, sha in sorted(man.get("hashes", {}).items()):
        p = os.path.join(project_dir, rel)
        if os.path.isfile(p) and _sha256(p) != sha:
            out.append(rel)
    return out


def revert(project_dir, force=False):
    """Restore backed-up files byte-for-byte and remove created files/dirs.
    Files changed since localize (see revert_conflicts) are left alone and
    reported unless `force`. Returns a summary dict."""
    project_dir = os.path.abspath(project_dir)
    state_dir = os.path.join(project_dir, STATE_DIRNAME)
    man = _load_manifest(project_dir)
    if man is None:
        return {"restored": 0, "removed": 0, "errors": ["No portability backup found."]}

    restored = removed = 0
    errors = []
    skip = set() if force else set(revert_conflicts(project_dir))
    for rel in sorted(skip):
        errors.append("skipped {}: changed since localize".format(rel))
    # A skipped file may still point at the local libraries and models, so a
    # partial revert keeps those and the library tables until a full one.
    keep_libs = bool(skip)
    if keep_libs:
        errors.append("kept the local libraries, models and library tables, "
                      "which the skipped files may still use")

    kept_backed, kept_created = [], []   # still pending after this revert
    for entry in man.get("backed_up", []):
        if entry["path"] in skip or (
                keep_libs and os.path.basename(entry["path"]) in LIB_TABLES):
            kept_backed.append(entry)
            continue
        src = os.path.join(state_dir, entry["backup"])
        dst = os.path.join(project_dir, entry["path"])
        try:
            shutil.copy2(src, dst)
            restored += 1
        except OSError as exc:
            kept_backed.append(entry)
            errors.append("restore {}: {}".format(entry["path"], exc))

    for rel in man.get("created_files", []):
        if rel in skip or keep_libs:
            kept_created.append(rel)
            continue
        p = os.path.join(project_dir, rel)
        try:
            if os.path.isfile(p):
                # copies made before 1.0.3 kept the install's read-only flag
                os.chmod(p, stat.S_IREAD | stat.S_IWRITE)
                os.remove(p)
                removed += 1
        except OSError as exc:
            kept_created.append(rel)
            errors.append("remove {}: {}".format(rel, exc))

    # deepest dirs first so they are empty when removed
    for rel in sorted(man.get("created_dirs", []), key=len, reverse=True):
        p = os.path.join(project_dir, rel)
        try:
            if os.path.isdir(p) and not os.listdir(p):
                os.rmdir(p)
        except OSError:
            pass

    if not kept_backed and not kept_created:
        shutil.rmtree(state_dir, ignore_errors=True)
    else:
        # keep only what is still pending, so a later (forced) Revert can
        # finish the job without re-flagging files we already restored
        kept = {e["path"] for e in kept_backed} | set(kept_created)
        man["backed_up"] = kept_backed
        man["created_files"] = kept_created
        man["hashes"] = {p: h for p, h in man.get("hashes", {}).items() if p in kept}
        mpath = os.path.join(state_dir, MANIFEST_NAME)
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump(man, fh, indent=2)

    return {"restored": restored, "removed": removed, "errors": errors}


# --- validation --------------------------------------------------------------

def write_validated(session, path, new_text, is_new=False):
    """Write new_text to path, but only after confirming it re-parses. Backs up
    an existing file first. Raises on parse failure (leaving the original).
    The write is atomic: a crash leaves either the old or the new file."""
    sexpr.parse(new_text)  # will raise SExprError if we produced garbage
    if is_new:
        session.wrote_new_file(path)
    else:
        session.backup(path)
    tmp = path + ".portability-tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, path)
    session.written(path)


def _prop(node, name):
    """Value of a (property "name" "value" ...) child, or None."""
    for c in node.children:
        if (c.kind == "list" and c.head() == "property" and len(c.children) >= 3
                and c.children[1].value == name):
            return c.children[2].value
    return None


def _symbol_instances(root):
    """Top-level schematic symbol instances (the ones carrying a lib_id).
    Excludes the definitions cached under (lib_symbols ...)."""
    return [s for s in root.find_all("symbol") if s.find("lib_id")]


def _schematics(project_dir):
    """Every schematic of the project: the top-level files plus the sheets they
    reference, in subfolders too. Autosaves are skipped, and so are sheets
    outside the project, so a sheet shared with another project is never
    rewritten."""
    project_dir = os.path.abspath(project_dir)
    todo = [p for p in glob.glob(os.path.join(project_dir, "*.kicad_sch"))
            if not _is_autosave(p)]
    seen, out = set(), []
    while todo:
        path = os.path.abspath(todo.pop(0))
        key = os.path.normcase(path)
        if key in seen or not os.path.isfile(path) or not _inside(path, project_dir):
            continue
        seen.add(key)
        out.append(path)
        for sheet in sexpr.parse(_read(path)).find_all("sheet"):
            name = _prop(sheet, "Sheetfile") or _prop(sheet, "Sheet file")
            if name:
                name = name.replace("\\", "/")
                # relative to the parent sheet; to the project as a fallback
                near = os.path.join(os.path.dirname(path), name)
                todo.append(near if os.path.isfile(near)
                            else os.path.join(project_dir, name))
    return sorted(out)


def _boards(project_dir):
    return sorted(p for p in glob.glob(os.path.join(project_dir, "*.kicad_pcb"))
                  if not _is_autosave(p))


def _symbol_refs(sym):
    """Every reference a schematic symbol carries: its Reference field plus one
    per sheet instance (a sheet used twice gives R101 and R201)."""
    refs = {_prop(sym, "Reference")}
    refs.update(n.children[1].value for n in sym.iter_lists()
                if n.head() == "reference" and len(n.children) > 1)
    refs.discard(None)
    return refs


def scan_items(project_dir, include_standard=False, kicad_version=None):
    """One row per symbol, footprint, and 3D model, each with a stable selection
    key. Read-only. A row is a dict: type, ref, name, source, status, key, wanted.

    `kicad_version` is the running KiCad's version (e.g. "9.0"); when several
    versions are installed it makes table and install lookup use that one's
    files instead of the newest install's.

    Keys encode document order so apply() can find the same node again:
      symbol    ('symbol', sch_rel, instance_index)
      footprint ('footprint', pcb_rel, footprint_index)
      model     ('model', pcb_rel, footprint_index, model_index)
    """
    rows = []
    resolve = make_resolver(project_dir, kicad_version)

    def lib_status(table, nick):
        uri, typ = resolve_lib(project_dir, table, nick, kicad_version)
        if uri and not _supported(typ):
            return uri, "unsupported"
        return uri, classify_lib(uri, project_dir, kicad_version)

    for sch in _schematics(project_dir):
        rel = os.path.relpath(sch, project_dir).replace(os.sep, "/")
        root = sexpr.parse(_read(sch))
        for i, sym in enumerate(_symbol_instances(root)):
            lid = sym.find("lib_id")
            if not (lid and lid.children[1:]):
                continue
            libid = lid.children[1].value
            nick = libid.split(":", 1)[0] if ":" in libid else ""
            uri, cat = lib_status("sym-lib-table", nick) if nick else (None, "local")
            rows.append({"type": "symbol", "ref": _prop(sym, "Reference") or "?",
                         "name": libid, "source": uri or "", "status": cat,
                         "key": ("symbol", rel, i),
                         "wanted": _wanted(cat, include_standard)})

    for pcb in _boards(project_dir):
        rel = os.path.relpath(pcb, project_dir).replace(os.sep, "/")
        root = sexpr.parse(_read(pcb))
        for fi, fp in enumerate(root.find_all("footprint")):
            if not (fp.children[1:] and fp.children[1].kind == "atom"):
                continue
            fpid = fp.children[1].value
            ref = _prop(fp, "Reference") or "?"
            nick = fpid.split(":", 1)[0] if ":" in fpid else ""
            uri, cat = lib_status("fp-lib-table", nick) if nick else (None, "local")
            if cat in ("external", "standard") and not os.path.isfile(os.path.join(
                    resolve(uri), fpid.split(":", 1)[1] + ".kicad_mod")):
                cat = "missing"     # the library is there, this footprint is not
            rows.append({"type": "footprint", "ref": ref, "name": fpid,
                         "source": uri or "", "status": cat,
                         "key": ("footprint", rel, fi),
                         "wanted": _wanted(cat, include_standard)})
            for mi, model in enumerate(fp.find_all("model")):
                if not (model.children[1:] and model.children[1].kind == "atom"):
                    continue
                raw = model.children[1].value
                mcat = classify(raw, project_dir, kicad_version)
                rows.append({"type": "model", "ref": ref,
                             "name": os.path.basename(raw.replace("\\", "/")),
                             "source": raw, "status": mcat,
                             "key": ("model", rel, fi, mi),
                             "wanted": _wanted(mcat, include_standard)})
    return rows


# --- 3D model localization ---------------------------------------------------

def _model_sources(resolved):
    """The model file plus its same-stem twins (.step/.wrl/...), one per name."""
    stem = os.path.splitext(os.path.basename(resolved))[0]
    src_dir = os.path.dirname(resolved)
    todo = [resolved]
    for ext in TWIN_EXTS:
        for e in (ext, ext.upper()):
            t = os.path.join(src_dir, stem + e)
            if os.path.isfile(t) and t != resolved:
                todo.append(t)
    out, seen = [], set()
    for src in todo:
        if os.path.basename(src).lower() not in seen:
            seen.add(os.path.basename(src).lower())
            out.append(src)
    return out


def _place_model(session, resolved):
    """Copy a model (and its twins) into packages3D/<*.3dshapes>/ and return
    (kiprjmod_path, files_copied).

    Never overwrites: a destination that already holds identical content is
    reused, and one holding different content (the user's own file, or a
    same-named model from another library) gets a _1, _2, ... suffix instead."""
    project_dir = session.project_dir
    subdir = os.path.basename(os.path.dirname(resolved))
    parts = [LOCAL_3D_DIRNAME] + ([subdir] if subdir else [])
    dest_dir = os.path.join(project_dir, *parts)
    stem, ext = os.path.splitext(os.path.basename(resolved))
    srcs = _model_sources(resolved)

    def dst_for(src, s):
        return os.path.join(dest_dir, s + os.path.splitext(src)[1])

    def fits(s):
        return all(not os.path.exists(dst_for(src, s))
                   or filecmp.cmp(src, dst_for(src, s), shallow=False)
                   for src in srcs)

    n, new_stem = 0, stem
    while not fits(new_stem):
        n += 1
        new_stem = "{}_{}".format(stem, n)

    session.mkdir(dest_dir)
    copied = 0
    for src in srcs:
        dst = dst_for(src, new_stem)
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
            continue
        if os.path.exists(dst):   # identical content, reuse it
            continue
        session.wrote_new_file(dst)
        _copy_in(src, dst)
        session.written(dst)
        copied += 1
    return "${KIPRJMOD}/" + "/".join(parts + [new_stem + ext]), copied


def _local_model(project_dir, resolved):
    """${KIPRJMOD} path of the copy _place_model() made of `resolved`, or None."""
    subdir = os.path.basename(os.path.dirname(resolved))
    parts = [LOCAL_3D_DIRNAME] + ([subdir] if subdir else [])
    stem, ext = os.path.splitext(os.path.basename(resolved))
    name, count = stem + ext, 0
    while os.path.isfile(os.path.join(project_dir, *(parts + [name]))):
        if filecmp.cmp(resolved, os.path.join(project_dir, *(parts + [name])),
                       shallow=False):
            return "${KIPRJMOD}/" + "/".join(parts + [name])
        count += 1
        name = "{}_{}{}".format(stem, count, ext)
    return None


def _update_library_models(session, kicad_version=None):
    """Point the copied footprints at the copied models, or Update Footprints
    from Library would put the external paths back on the board."""
    project_dir = session.project_dir
    resolve = make_resolver(project_dir, kicad_version)
    for rel in list(session._created_files):
        path = os.path.join(project_dir, rel)
        # A copy the user edited since stays theirs, so Revert still warns.
        if (not rel.endswith(".kicad_mod") or not os.path.isfile(path)
                or _sha256(path) != session._hashes.get(rel)):
            continue
        text = _read(path)
        editor = sexpr.Editor(text)
        touched = False
        for model in sexpr.parse(text).find_all("model"):
            if not model.children[1:] or model.children[1].value.startswith(EMBEDDED):
                continue
            resolved = resolve(model.children[1].value)
            if _inside(resolved, project_dir) or not os.path.isfile(resolved):
                continue
            local = _local_model(project_dir, resolved)
            if local:
                editor.replace_atom(model.children[1], local, force_quote=True)
                touched = True
        if touched:
            write_validated(session, path, editor.result())


def localize_models(session, rows, kicad_version=None):
    """Copy the selected 3D models into packages3D/ and remap their (model "...")
    paths. `rows` are the selected scan_items() rows of type 'model'. File-level
    path; the live IPC path lives in the action layer."""
    project_dir = session.project_dir
    resolve = make_resolver(project_dir, kicad_version)
    keys = {r["key"] for r in rows if r["type"] == "model"}
    if not keys:
        return {"files_copied": 0, "remapped": 0, "unique_sources": 0}

    by_pcb = {}
    for k in keys:
        by_pcb.setdefault(k[1], set()).add(k)

    files_copied = remapped = 0
    placed = {}   # normcased source -> new ${KIPRJMOD} path
    for rel, kset in by_pcb.items():
        pcb = os.path.join(project_dir, rel)
        text = _read(pcb)
        root = sexpr.parse(text)
        editor = sexpr.Editor(text)
        for fi, fp in enumerate(root.find_all("footprint")):
            for mi, model in enumerate(fp.find_all("model")):
                if ("model", rel, fi, mi) not in kset or not model.children[1:]:
                    continue
                atom = model.children[1]
                resolved = resolve(atom.value)
                src_key = os.path.normcase(os.path.abspath(resolved))
                if src_key not in placed:
                    placed[src_key], n = _place_model(session, resolved)
                    files_copied += n
                editor.replace_atom(atom, placed[src_key], force_quote=True)
                remapped += 1
        write_validated(session, pcb, editor.result())

    return {"files_copied": files_copied, "remapped": remapped,
            "unique_sources": len(placed)}


# --- footprint / symbol library localization ---------------------------------

LOCAL_LIB_DIRNAME = "libs"
LOCAL_SUFFIX = "_local"


def classify_lib(uri, project_dir, kicad_version=None):
    """external / standard / local / missing for a library uri."""
    if not uri:
        return "missing"
    resolved = make_resolver(project_dir, kicad_version)(uri)
    if _inside(resolved, project_dir):
        return "local"
    if not os.path.exists(resolved):
        return "missing"
    share = _install_share(kicad_version)
    is_std = bool(re.search(r"\$[{(]KICAD\d*_(FOOTPRINT|SYMBOL)_DIR[)}]", uri)) or bool(
        share and _inside(resolved, share))
    return "standard" if is_std else "external"


def _wanted(cat, include_standard):
    return cat == "external" or (cat == "standard" and include_standard)


def localize_footprints(session, rows, kicad_version=None):
    """Copy the selected footprints into ${KIPRJMOD}/libs/<nick>_local.pretty,
    register those libraries in fp-lib-table, and remap the selected footprint
    IDs. Per-item: only the checked footprints move, and both the original and
    the _local nickname stay valid, so unselected footprints are untouched."""
    project_dir = session.project_dir
    resolve = make_resolver(project_dir, kicad_version)
    keys = {r["key"] for r in rows if r["type"] == "footprint"}
    if not keys:
        return {"libraries": 0, "files_copied": 0, "remapped": 0}

    by_pcb = {}
    for k in keys:
        by_pcb.setdefault(k[1], set()).add(k)

    entries = {}
    src_dir_cache = {}
    local_of = {}   # nick -> local nickname
    moved = set()   # (old fpid, new fpid)
    copied = remapped = 0
    for rel, kset in by_pcb.items():
        pcb = os.path.join(project_dir, rel)
        text = _read(pcb)
        root = sexpr.parse(text)
        editor = sexpr.Editor(text)
        for fi, fp in enumerate(root.find_all("footprint")):
            if ("footprint", rel, fi) not in kset:
                continue
            atom = fp.children[1]
            if ":" not in atom.value:
                continue
            nick, name = atom.value.split(":", 1)
            if nick not in src_dir_cache:
                src_dir_cache[nick] = resolve(
                    resolve_lib_uri(project_dir, "fp-lib-table", nick,
                                    kicad_version) or "")
                local_of[nick] = _local_nick(
                    project_dir, "fp-lib-table", nick,
                    lambda n: "${{KIPRJMOD}}/{}/{}{}".format(
                        LOCAL_LIB_DIRNAME, n, LOCAL_FP_SUFFIX))
            local_nick = local_of[nick]
            local_dir = os.path.join(project_dir, LOCAL_LIB_DIRNAME,
                                     local_nick + LOCAL_FP_SUFFIX)
            src_file = os.path.join(src_dir_cache[nick], name + ".kicad_mod")
            dst_file = os.path.join(local_dir, name + ".kicad_mod")
            if not (os.path.isfile(src_file) or os.path.isfile(dst_file)):
                continue    # nothing to copy: remapping would break the part
            session.mkdir(local_dir)
            if os.path.isfile(src_file) and not os.path.isfile(dst_file):
                session.wrote_new_file(dst_file)
                _copy_in(src_file, dst_file)
                session.written(dst_file)
                copied += 1
            new_id = "{}:{}".format(local_nick, name)
            editor.replace_atom(atom, new_id, force_quote=True)
            entries[local_nick] = "${{KIPRJMOD}}/{}/{}{}".format(
                LOCAL_LIB_DIRNAME, local_nick, LOCAL_FP_SUFFIX)
            remapped += 1
            moved.add((atom.value, new_id))
        write_validated(session, pcb, editor.result())

    add_lib_entries(session, "fp", entries)
    _update_footprint_fields(session, moved)
    return {"libraries": len(entries), "files_copied": copied, "remapped": remapped}


def _update_footprint_fields(session, moved):
    """Point the schematic's Footprint fields at the localized footprints, or
    Update PCB from Schematic would put the external ones back. `moved` holds
    (old fpid, new fpid) pairs. A field changes only once every reference of
    its symbol uses the same new footprint on the board, so a reused sheet
    with one instance still external keeps its field, which still resolves."""
    on_board = {}   # reference -> fpid, as the boards are now
    for pcb in _boards(session.project_dir):
        for fp in sexpr.parse(_read(pcb)).find_all("footprint"):
            ref = _prop(fp, "Reference")
            if ref and fp.children[1:]:
                on_board[ref] = fp.children[1].value
    for sch in _schematics(session.project_dir):
        text = _read(sch)
        editor = sexpr.Editor(text)
        touched = False
        for sym in _symbol_instances(sexpr.parse(text)):
            ids = {on_board.get(r) for r in _symbol_refs(sym)}
            if len(ids) != 1 or None in ids:
                continue
            new = ids.pop()
            for c in sym.find_all("property"):
                if (len(c.children) >= 3 and c.children[1].value == "Footprint"
                        and (c.children[2].value, new) in moved):
                    editor.replace_atom(c.children[2], new, force_quote=True)
                    touched = True
        if touched:
            write_validated(session, sch, editor.result())


def localize_symbols(session, rows, kicad_version=None):
    """Localize the libraries of the selected symbols. `rows` are the selected
    scan_items() rows of type 'symbol'.

    Symbols localize per library, not per instance: selecting any symbol of a
    library copies the whole .kicad_sym (so derived symbols keep their 'extends'
    parents) and remaps every instance of that library plus its lib_symbols
    cache entries together. Splitting one library across two nicknames would
    leave the embedded symbol cache inconsistent, so we keep it whole."""
    project_dir = session.project_dir
    resolve = make_resolver(project_dir, kicad_version)

    nicks = set()
    for r in rows:
        if r["type"] == "symbol" and ":" in r["name"]:
            nicks.add(r["name"].split(":", 1)[0])
    if not nicks:
        return {"libraries": 0, "files_copied": 0, "remapped": 0}

    src_file = {}   # nick -> resolved source .kicad_sym
    local_of = {}   # nick -> local nickname
    for nick in nicks:
        uri, typ = resolve_lib(project_dir, "sym-lib-table", nick, kicad_version)
        if uri and _supported(typ):
            src_file[nick] = resolve(uri)
            local_of[nick] = _local_nick(
                project_dir, "sym-lib-table", nick,
                lambda n: "${{KIPRJMOD}}/{}/{}.kicad_sym".format(LOCAL_LIB_DIRNAME, n))
    if not src_file:
        return {"libraries": 0, "files_copied": 0, "remapped": 0}

    entries = {}
    copied = 0
    for nick, sfile in src_file.items():
        local_nick = local_of[nick]
        local_lib = os.path.join(project_dir, LOCAL_LIB_DIRNAME, local_nick + ".kicad_sym")
        session.mkdir(os.path.dirname(local_lib))
        if os.path.isfile(sfile) and not os.path.isfile(local_lib):
            session.wrote_new_file(local_lib)
            _copy_in(sfile, local_lib)
            session.written(local_lib)
            copied += 1
        entries[local_nick] = "${{KIPRJMOD}}/{}/{}.kicad_sym".format(
            LOCAL_LIB_DIRNAME, local_nick)

    remapped = 0
    for sch in _schematics(project_dir):
        text = _read(sch)
        root = sexpr.parse(text)
        editor = sexpr.Editor(text)
        touched = False

        def remap(atom):
            nonlocal remapped, touched
            if atom.kind != "atom" or ":" not in atom.value:
                return
            nick, name = atom.value.split(":", 1)
            if nick in src_file:
                editor.replace_atom(atom, "{}:{}".format(local_of[nick], name),
                                    force_quote=True)
                remapped += 1
                touched = True

        for lst in root.iter_lists():
            head = lst.head()
            if head == "lib_id" and lst.children[1:]:
                remap(lst.children[1])
            elif head == "lib_symbols":
                # direct child (symbol "nick:name" ...) entries only
                for child in lst.children:
                    if child.kind == "list" and child.head() == "symbol" and child.children[1:]:
                        remap(child.children[1])
        if touched:
            write_validated(session, sch, editor.result())

    add_lib_entries(session, "sym", entries)
    return {"libraries": len(entries), "files_copied": copied, "remapped": remapped}


# --- dispatcher --------------------------------------------------------------

def apply_selection(session, rows, kicad_version=None):
    """Localize the given selection of scan_items() rows. Symbols and footprints
    are file-level; models are handled here too (file-level) unless the caller
    localizes them live over IPC instead. Returns {scope: summary}."""
    result = {}
    syms = [r for r in rows if r["type"] == "symbol"]
    fps = [r for r in rows if r["type"] == "footprint"]
    models = [r for r in rows if r["type"] == "model"]
    if syms:
        result["symbols"] = localize_symbols(session, syms, kicad_version)
    if fps:
        result["footprints"] = localize_footprints(session, fps, kicad_version)
    if models:
        result["models"] = localize_models(session, models, kicad_version)
    if fps or models:
        _update_library_models(session, kicad_version)
    return result
