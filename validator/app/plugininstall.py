"""Adding a plugin from a .zip (Settings -> Plugins -> Add plugin) and taking an added one away again. Plain code, not endpoints:
the routes are in pluginroutes.py.

A plugin is Python code that runs with the same access as CardForge, so everything the zip holds is checked BEFORE any of it is written
to the plugins folder: the zip is unpacked into a temporary folder inside DATA_DIR (named `.plugin-install-<random>`), checked there with
the same manifest check the loader uses (plugins._read_manifest), and only then moved into DATA_DIR/plugins/<id>/ in one step. On any
refusal, or any other failure, the temporary folder is removed and nothing else on disk has changed. Plugins are read at start-up only,
so an added plugin starts after CardForge restarts (plugins.info() lists it as installed_pending until then); nothing is loaded here.
It is added OFF, with its fingerprint (pluginsafety.fingerprint) saved in plugins.json as the one it is trusted at; he switches it on later.

Replace (Settings -> Plugins -> Replace) puts a new zip in place of an ADDED plugin of the same id. It deletes nothing: the old folder is moved to
DATA_DIR/backups/plugin-<id>-<old version>-<UTC date time>/ and stays there. The plugin's own data/ folder is copied into the new one, the new copy
is switched OFF and trusted at its own fingerprint, and it starts only after he switches it on and restarts (the same rules as a fresh add).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile

from . import activitylog, plugins, pluginsafety, settings

MAX_ZIP = 20 * 1024 * 1024        # the uploaded zip
MAX_UNPACKED = 60 * 1024 * 1024   # everything in it once unpacked (counted as it is written, not as the zip says)
MAX_FILES = 500                   # entries in the zip, folders included
MAX_MANIFEST = 256 * 1024
STAGE_PREFIX = ".plugin-install-"  # the only folders in DATA_DIR this file ever removes besides a plugin's own
GONE_PREFIX = ".plugin-removing-"
NOT_AN_ID = plugins.NOT_AN_ID  # first path parts under /api/plugins/ that are not a plugin's (one list, kept in plugins.py, which load_all also uses)
_lock = threading.Lock()


class Refused(Exception):
    """A zip (or a removal) that is not accepted: the message is in plain words for the page."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _mb(n: int) -> str:
    return f"{n // (1024 * 1024)} MB"


def _show(name: str) -> str:
    """A file name from inside a zip, made safe to put in a message."""
    t = "".join(c if c.isprintable() else "?" for c in name)
    return repr(t if len(t) <= 60 else t[:57] + "...")


def new_stage() -> str:
    os.makedirs(settings.DATA, exist_ok=True)
    return tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=settings.DATA)


def drop(path: str) -> None:
    """Removes a temporary folder made here (only one with this file's prefix directly inside DATA_DIR)."""
    real, root = os.path.realpath(path), os.path.realpath(settings.DATA)
    if os.path.dirname(real) == root and os.path.basename(real).startswith((STAGE_PREFIX, GONE_PREFIX)):
        shutil.rmtree(real, ignore_errors=True)


def cleanup_stale() -> None:
    """Start-up: removes what a crash left behind (only folders with this file's exact prefixes). Never fails."""
    try:
        for n in os.listdir(settings.DATA):
            if n.startswith((STAGE_PREFIX, GONE_PREFIX)) and os.path.isdir(os.path.join(settings.DATA, n)) and not os.path.islink(os.path.join(settings.DATA, n)):
                drop(os.path.join(settings.DATA, n))
    except OSError:
        pass


# ---------------------------------------------------------------- reading the zip's list
def _parts(info: zipfile.ZipInfo) -> list[str]:
    """The entry's path as parts, or Refused when it is anything but a plain relative path."""
    raw = info.orig_filename  # zipfile cuts info.filename at a NUL, so the original is the one to look at
    shown = _show(raw)
    if "\x00" in raw:
        raise Refused(f"The zip holds a file with a hidden character in its name ({shown}), so it was not added.")
    if "\\" in raw:
        raise Refused(f"The zip holds a path with a backslash ({shown}), so it was not added. Paths in the zip must use forward slashes.")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise Refused(f"The zip holds a path that starts at the top of a drive ({shown}), so it was not added.")
    parts = raw.split("/")
    if parts[-1] == "":  # a folder entry
        parts = parts[:-1]
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise Refused(f"The zip holds a path that goes up or out of its own folder ({shown}), so it was not added.")
    return parts


def _junk(parts: list[str]) -> bool:
    """What Finder adds to a zip and nobody wants: skipped, not an error."""
    return parts[0] == "__MACOSX" or parts[-1] == ".DS_Store" or parts[-1].startswith("._")


def _unchecked(rows: list) -> None:
    """Refuses what the fingerprint and the code scan skip or that is not source: a top-level data/ folder, any __pycache__, compiled .pyc/.pyo files."""
    for info, parts in rows:
        shown = _show(info.orig_filename)
        if parts[0] == "data":
            raise Refused(f"The zip holds a data folder ({shown}). A plugin makes its own data folder when it runs, so it was not added; leave it out of the zip.")
        if "__pycache__" in parts or parts[-1].lower().endswith((".pyc", ".pyo")):
            raise Refused(f"The zip holds compiled Python ({shown}). Only the plugin's readable .py files are allowed, so it was not added.")


def _entries(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, list[str]]]:
    """Every entry that will be unpacked with its path under the plugin's folder; Refused for anything unsafe or too big."""
    infos = zf.infolist()
    if len(infos) > MAX_FILES:
        raise Refused(f"The zip holds {len(infos)} files and folders; a plugin may have at most {MAX_FILES}.")
    seen, rows = set(), []
    total = 0
    for i in infos:
        parts = _parts(i)
        if i.flag_bits & 0x1:
            raise Refused(f"The zip is password protected ({_show(i.orig_filename)}). Add one that isn't.")
        kind = stat.S_IFMT(i.external_attr >> 16) if i.create_system == 3 else 0  # the file type a Unix zip keeps in its attributes (0: none given)
        if kind == stat.S_IFLNK:
            raise Refused(f"The zip holds a link ({_show(i.orig_filename)}), so it was not added. Links are not allowed.")
        if kind and kind not in (stat.S_IFREG, stat.S_IFDIR):
            raise Refused(f"The zip holds something that is not a plain file ({_show(i.orig_filename)}), so it was not added.")
        key = tuple(parts)
        if key in seen:
            raise Refused(f"The zip holds {_show(i.orig_filename)} twice, so it was not added.")
        seen.add(key)
        total += i.file_size
        if _junk(parts):
            continue
        rows.append((i, parts))
    if total > MAX_UNPACKED:
        raise Refused(f"The zip unpacks to {_mb(total)}; a plugin may take at most {_mb(MAX_UNPACKED)}.", 413)
    # where plugin.json is decides the layout: at the top of the zip, or inside the one folder that holds everything
    if any(p == ["plugin.json"] and not i.is_dir() for i, p in rows):
        _unchecked(rows)
        return rows
    tops = {p[0] for _, p in rows}
    if not tops:
        raise Refused("The zip is empty.")
    if not any(len(p) == 2 and p[1] == "plugin.json" and not i.is_dir() for i, p in rows):
        raise Refused("There is no plugin.json in the zip. A plugin needs one.")
    if len(tops) > 1:
        raise Refused("The zip has more than one folder at its top. Put the plugin's files in one folder, or straight in the zip with plugin.json.")
    if any(len(p) == 1 and not i.is_dir() for i, p in rows):
        raise Refused("The zip has a file beside its one folder. Put everything inside the folder.")
    rows = [(i, p[1:]) for i, p in rows if len(p) > 1]
    _unchecked(rows)
    return rows


def _unpack(zf: zipfile.ZipFile, rows: list, into: str) -> None:
    root = os.path.realpath(into)
    written = 0
    for info, parts in rows:
        target = os.path.realpath(os.path.join(root, *parts))
        if not target.startswith(root + os.sep):
            raise Refused(f"The zip holds a path that leaves its own folder ({_show(info.orig_filename)}), so it was not added.")
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_UNPACKED:  # what the zip claimed was wrong: stop as soon as it is
                    raise Refused(f"The zip unpacks to more than {_mb(MAX_UNPACKED)}; a plugin may take at most {_mb(MAX_UNPACKED)}.", 413)
                out.write(chunk)


# ---------------------------------------------------------------- the whole install
def check_zip(zip_path: str, stage: str) -> tuple:
    """The checks Add plugin makes before anything goes to the plugins folder: the zip's list, unpacking it inside `stage`, the manifest, the
    python file named in it and the id. Answers (folder, id, rec): the unpacked folder (inside `stage`, named after the id), the id and the
    manifest's record. Raises Refused. Nothing is imported or run, and nothing outside `stage` is written (the plugin dev kit's validator,
    plugindev.py, calls this too, so it can never be stricter or looser than Add plugin)."""
    size = os.path.getsize(zip_path)
    if size == 0:
        raise Refused("The file is empty.")
    if size > MAX_ZIP:
        raise Refused(f"That file is {_mb(size)}; a plugin zip may be at most {_mb(MAX_ZIP)}.", 413)
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise Refused("That isn't a zip file that can be opened. Add the plugin's .zip.")
    with zf:
        rows = _entries(zf)
        payload = os.path.join(stage, "payload")
        os.makedirs(payload)
        try:
            _unpack(zf, rows, payload)
        except Refused:
            raise
        except (OSError, NotImplementedError, RuntimeError, zipfile.BadZipFile, ValueError, EOFError) as ex:
            raise Refused(f"The zip could not be unpacked ({ex.__class__.__name__}). It may be damaged.")
    # the same check the loader makes at start-up; its id has to be the folder's name, so the folder is named after it first
    mpath = os.path.join(payload, "plugin.json")
    pid = None
    try:
        if os.path.getsize(mpath) <= MAX_MANIFEST:
            with open(mpath, encoding="utf-8") as f:
                m = json.load(f)
            if isinstance(m, dict) and isinstance(m.get("id"), str) and plugins._ID.fullmatch(m["id"]):
                pid = m["id"]
    except (OSError, ValueError, RecursionError):  # RecursionError: a deeply nested file; _read_manifest below words it
        pass
    ready = os.path.join(stage, "ready")
    os.makedirs(ready)
    folder = os.path.join(ready, pid or "unnamed")
    os.rename(payload, folder)
    rec = plugins._record(pid or "unnamed", folder, "added")
    if os.path.getsize(os.path.join(folder, "plugin.json")) > MAX_MANIFEST:
        raise Refused("plugin.json is far too large to be a plugin's.")
    plugins._read_manifest(rec)
    if rec["error"]:
        raise Refused("Not added. " + rec["error"])
    pfile = plugins._safe_inside(folder, rec["python"])
    if not pfile or not os.path.isfile(pfile):
        raise Refused(f"Not added. plugin.json names {rec['python']} but that file is not in the zip.")
    if pid in NOT_AN_ID:
        raise Refused(f"Not added. The id {pid!r} is kept by CardForge; pick another.")
    return folder, pid, rec


def taken(pid: str, name: str) -> tuple:
    """("built-in" | "installed" | "", why in plain words): whether this id can't be added, and which way."""
    dest = os.path.join(plugins.user_dir(), pid)
    if os.path.isdir(os.path.join(plugins.builtin_dir(), pid)) or (plugins.get(pid) or {}).get("where") == "built in":
        return "built-in", f"Not added. {name} uses the id {pid!r}, which a plugin that comes with CardForge already has."
    if os.path.lexists(dest) or (plugins.get(pid) is not None):
        return "installed", f"Not added. A plugin with the id {pid!r} is already installed. To put this one in its place, use Replace (Settings \u2192 Plugins \u2192 Replace)."
    return "", ""


def id_taken(pid: str, name: str) -> str:
    """Why this id can't be added, in plain words, or "" when it is free (a plugin that comes with CardForge, or one already added, has it)."""
    return taken(pid, name)[1]


def install(zip_path: str, stage: str) -> dict:
    """Checks the zip at zip_path (check_zip), unpacks it inside `stage` (a folder from new_stage(), removed by the caller) and moves it into
    DATA_DIR/plugins/<id>/. Answers {"id", "name", "version"}; raises Refused with nothing added anywhere else."""
    folder, pid, rec = check_zip(zip_path, stage)
    with _lock:
        dest = os.path.join(plugins.user_dir(), pid)
        why = id_taken(pid, rec["name"])
        if why:
            raise Refused(why)
        made = not os.path.isdir(plugins.user_dir())
        os.makedirs(plugins.user_dir(), exist_ok=True)
        try:
            os.rename(folder, dest)  # same disk (both in DATA_DIR), so this is one step: all of it is there or none of it
        except OSError as ex:
            if made:
                try:
                    os.rmdir(plugins.user_dir())
                except OSError:
                    pass
            raise Refused(f"Not added. The plugin could not be put in place ({ex.__class__.__name__}).", 500)
    try:  # the fingerprint it is trusted at from now on; it is NOT switched on (an added plugin is off until he switches it on)
        plugins.trust(pid, pluginsafety.fingerprint(dest))
    except OSError as ex:
        activitylog.add("errors", f"Plugin {rec['name']} ({pid}) was added, but its fingerprint could not be saved ({ex.__class__.__name__}); it will ask to be reviewed.", "warn")
    activitylog.add("activity", f"Plugin {rec['name']} ({pid}) was added. It is off until you switch it on, and starts after CardForge restarts.")
    return {"id": pid, "name": rec["name"], "version": rec["version"]}


# ---------------------------------------------------------------- taking one away
def remove(pid: str) -> dict:
    """Deletes ONE plugin that was added (DATA_DIR/plugins/<pid>/, with anything the plugin saved in its own folder) and its on/off entry in
    plugins.json. Never a plugin that comes with CardForge, never anything outside DATA_DIR/plugins. This is the one place a plugin's files go.
    The folder is first renamed out of the plugins folder (so it is gone from a restart's point of view in one step), then deleted."""
    if not isinstance(pid, str) or not plugins._ID.fullmatch(pid):
        raise Refused("That is not a plugin name.")
    if os.path.isdir(os.path.join(plugins.builtin_dir(), pid)) or (plugins.get(pid) or {}).get("where") == "built in":
        raise Refused("That plugin comes with CardForge, so it can't be removed. Switch it off instead.")
    base = os.path.realpath(plugins.user_dir())
    path = os.path.join(plugins.user_dir(), pid)
    if os.path.islink(path) or not os.path.isdir(path) or os.path.realpath(path) != os.path.join(base, pid):
        if os.path.lexists(path):
            raise Refused("That plugin's folder is a link, not a folder, so CardForge will not delete it. Remove it by hand.")
        raise Refused("No such plugin has been added.", 404)
    name = (plugins.get(pid) or {}).get("name") or pid
    with _lock:
        gone = tempfile.mkdtemp(prefix=GONE_PREFIX, dir=settings.DATA)
        try:
            os.rename(path, os.path.join(gone, pid))
        except OSError as ex:
            drop(gone)
            raise Refused(f"The plugin could not be removed ({ex.__class__.__name__}).", 500)
        plugins.unload(pid)
        plugins.forget(pid)
        drop(gone)
    activitylog.add("activity", f"Plugin {name} ({pid}) was removed.")
    return {"id": pid, "name": name}


# ---------------------------------------------------------------- putting a new zip in place of an added plugin
BACKUPS = "backups"


def compare_versions(old, new) -> str:
    """"newer", "same", "older" or "unknown" (new compared with old). Only plain numbered versions are compared: "+build" is dropped, the rest is split on "."
    and "-", and when every part of both is a whole number the shorter one is padded with zeros ("1.2" and "1.2.0" are the same). Anything else is "unknown"."""
    def nums(v):
        if not isinstance(v, str) or not v.strip() or len(v) > 100:
            return None
        ps = re.split(r"[.-]", v.strip().split("+")[0])
        return [int(p) for p in ps] if all(re.fullmatch(r"[0-9]+", p) for p in ps) else None
    a, b = nums(old), nums(new)
    if a is None or b is None:
        return "unknown"
    n = max(len(a), len(b))
    a, b = tuple(a + [0] * (n - len(a))), tuple(b + [0] * (n - len(b)))
    return "newer" if b > a else ("older" if b < a else "same")


def _safe_version(v) -> str:
    """An old version as a piece of a folder name: only letters, digits, dot, dash and underscore, at most 40 characters, no "..", else "unknown"."""
    if not isinstance(v, str):
        return "unknown"
    t = re.sub(r"[^A-Za-z0-9._-]", "_", v.strip())[:40]
    return t if t and ".." not in t else "unknown"


def _installed(pid: str) -> str:
    """The folder of an ADDED plugin: a real folder (not a link) directly in DATA_DIR/plugins. Found by the folder alone, not by plugins.find(), so one whose
    plugin.json can't be read can still be replaced. Raises Refused otherwise."""
    if not isinstance(pid, str) or not plugins._ID.fullmatch(pid):
        raise Refused("That is not a plugin name.")
    if os.path.isdir(os.path.join(plugins.builtin_dir(), pid)) or (plugins.get(pid) or {}).get("where") == "built in":
        raise Refused("That plugin comes with CardForge, so it can't be replaced. Switch it off instead.")
    base = os.path.realpath(plugins.user_dir())
    path = os.path.join(plugins.user_dir(), pid)
    if os.path.islink(path) or not os.path.isdir(path) or os.path.realpath(path) != os.path.join(base, pid):
        if os.path.lexists(path):
            raise Refused("That plugin's folder is a link, not a folder, so CardForge will not replace it. Replace it by hand.")
        raise Refused("No such plugin has been added. Use Add plugin instead.", 404)
    return path


def _old_manifest(path: str) -> tuple:
    """(name, version) from the installed folder's plugin.json; (None, None) for what can't be read. The text is untrusted."""
    try:
        mp = os.path.join(path, "plugin.json")
        if os.path.islink(mp) or os.path.getsize(mp) > MAX_MANIFEST:
            return None, None
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
        if not isinstance(m, dict):
            return None, None
        v = m.get("version")
        ok = isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip()
        n = m.get("name")
        return (n.strip() if isinstance(n, str) and n.strip() else None), (str(v).strip() if ok else None)
    except (OSError, ValueError, RecursionError):
        return None, None


def _backup_root(path: str, create: bool) -> str:
    """DATA_DIR/backups, which must be usable and on the same disk as the plugin folder (a rename can't cross disks). create=False (the dry run)
    changes nothing. Raises Refused in plain words."""
    root = os.path.join(settings.DATA, BACKUPS)
    if os.path.islink(root) or (os.path.lexists(root) and not os.path.isdir(root)):
        raise Refused("CardForge's backups folder can't be used (it is not a plain folder), so nothing was replaced.", 500)
    probe = root
    while not os.path.exists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        if create:
            os.makedirs(root, exist_ok=True)
            probe = root
        if not os.access(probe, os.W_OK | os.X_OK):
            raise Refused("CardForge's backups folder can't be written to, so nothing was replaced.", 500)
        if os.stat(probe).st_dev != os.stat(path).st_dev:
            raise Refused("CardForge's backups folder is on another disk than the plugins folder, so the old copy can't be moved there. Nothing was replaced.", 500)
    except OSError as ex:
        raise Refused(f"CardForge's backups folder can't be used ({ex.__class__.__name__}), so nothing was replaced.", 500)
    return root


def _new_backup(root: str, pid: str, version: str) -> str:
    base = f"plugin-{pid}-{_safe_version(version)}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    for n in range(1000):  # a folder that exists is never reused: the next free suffix
        back = os.path.join(root, base if n == 0 else f"{base}-{n}")
        try:
            os.mkdir(back)
            return back
        except FileExistsError:
            continue
        except OSError as ex:
            raise Refused(f"The backup folder could not be made ({ex.__class__.__name__}), so nothing was replaced.", 500)
    raise Refused("No free backup folder name was found, so nothing was replaced.", 500)


def _put_back(pid: str, rec) -> None:
    if rec is not None:
        with plugins._lock:
            plugins._plugins[pid] = rec


def replace(zip_path: str, stage: str, pid: str, confirm: bool = False, expect=None, dry: bool = False) -> dict:
    """Puts the plugin in the zip in place of the ADDED plugin `pid`. Deletes nothing: the old folder is moved into DATA_DIR/backups/.
    dry=True only checks and answers {id, name, old_version, new_version, relation, old_fingerprint, was_on, used_by_count, changes (the zip's plugin.json entries newer than the installed version)}; nothing changes.
    A real call needs `expect` (the old_fingerprint the dry run gave: refused with 409 if the installed files are no longer those) and `confirm`
    unless the zip is a newer version. Raises Refused with nothing changed (an old folder put back if the second move failed). Everything is checked
    again inside the lock, which is taken before plugins._lock (as remove does)."""
    with _lock:
        path = _installed(pid)
        folder, zid, rec = check_zip(zip_path, stage)
        if zid != pid:
            raise Refused(f"That zip is for the plugin {zid!r}, not {pid!r}, so nothing was replaced.")
        old_name, old_version = _old_manifest(path)
        relation = compare_versions(old_version, rec["version"])
        old_fp = pluginsafety.fingerprint(path, fresh=True)
        root = _backup_root(path, create=False)
        if dry:
            return {"id": pid, "name": rec["name"], "old_version": old_version, "new_version": rec["version"], "relation": relation,
                    "old_fingerprint": old_fp, "was_on": plugins._entry(pid).get("enabled") is True, "used_by_count": len(plugins.used_by().get(pid, [])),
                    "changes": [c for c in rec.get("changes", []) if compare_versions(old_version, c["version"]) == "newer"]}
        if not isinstance(expect, str) or not expect:
            raise Refused("Check the zip first (Replace asks CardForge what it would do before it changes anything).")
        if expect != old_fp:
            raise Refused("The installed plugin's files are not the ones that were checked (they changed). Start Replace again.", 409)
        if relation != "newer" and not confirm:
            raise Refused(f"That zip's version is not newer than the installed one (it is {relation}), so it was not replaced unless you confirm.", 409)
        old_data, new_data = os.path.join(path, "data"), os.path.join(folder, "data")
        if os.path.lexists(old_data):
            if os.path.islink(old_data) or not os.path.isdir(old_data):
                raise Refused("The installed plugin's data is a link or not a folder, so CardForge won't copy it. Nothing was replaced.")
            try:  # the plugin's own files go with it; links inside are copied as links, never followed
                shutil.copytree(old_data, new_data, symlinks=True)
            except (OSError, shutil.Error) as ex:
                raise Refused(f"The plugin's own data could not be copied ({ex.__class__.__name__}), so nothing was replaced.", 500)
        new_fp = pluginsafety.fingerprint(folder, fresh=True)
        made_root = not os.path.isdir(root)
        root = _backup_root(path, create=True)
        back = _new_backup(root, pid, old_version)

        def undo_dirs():
            try:
                os.rmdir(back)  # empty (never rmtree)
                if made_root:
                    os.rmdir(root)
            except OSError:
                pass
        saved = plugins._plugins.get(pid)
        plugins.unload(pid)  # first: the loaded record points at the folder that is about to be moved
        moved = os.path.join(back, pid)
        try:
            os.rename(path, moved)
        except OSError as ex:
            _put_back(pid, saved)
            undo_dirs()
            raise Refused(f"The old copy could not be moved to the backups folder ({ex.__class__.__name__}), so nothing was replaced.", 500)
        try:
            os.rename(folder, path)
        except OSError as ex:
            try:
                os.rename(moved, path)
            except OSError:
                activitylog.add("errors", f"Replacing plugin {pid} failed and the old copy could not be moved back. It is in {back}; move it back to {path} by hand.", "error")
                raise Refused(f"The new plugin could not be put in place, and the old copy could not be moved back. It is safe in {back}.", 500)
            _put_back(pid, saved)
            undo_dirs()
            raise Refused(f"The new plugin could not be put in place ({ex.__class__.__name__}), so nothing was replaced.", 500)
        try:  # a replaced plugin is never switched on here; this also records its new fingerprint
            was_on = plugins.replaced(pid, new_fp, old_version or "unknown")
        except OSError as ex:
            activitylog.add("errors", f"Plugin {rec['name']} ({pid}) was replaced, but plugins.json could not be written ({ex.__class__.__name__}); it will ask to be reviewed.", "error")
            raise Refused(f"The plugin was replaced (the old copy is in {back}), but its settings could not be saved ({ex.__class__.__name__}). It will ask to be reviewed.", 500)
    activitylog.add("activity", f"Plugin {rec['name']} ({pid}) was replaced: version {old_version or 'unknown'} to {rec['version']}. It is switched off until you switch it on, and starts after CardForge restarts. The old copy is in backups/{os.path.basename(back)}.")
    used = len(plugins.used_by().get(pid, []))
    msg = (f"Replaced {rec['name']} (version {old_version or 'unknown'} to {rec['version']}). It is switched OFF: switch it on in Settings \u2192 Plugins and restart CardForge. "
           f"The old copy is kept in backups/{os.path.basename(back)}. Reload the page so the old plugin's screens go away. Replace does not fetch updates.")
    if was_on or used:
        msg += (" Until it is switched on and CardForge has restarted, cards and posters whose templates need it are blocked, and if its plugin.json says it draws card layouts, Automatic cards in \"save\" mode stop.")
    return {"ok": True, "id": pid, "name": rec["name"], "old_version": old_version, "new_version": rec["version"], "was_on": was_on,
            "backup": f"backups/{os.path.basename(back)}", "restart": True, "message": msg}
