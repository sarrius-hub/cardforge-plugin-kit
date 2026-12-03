"""Plugin safeguards that are plain code, not endpoints: the fingerprint of a plugin folder and the code scan that gives hints.

A plugin is Python code with CardForge's own access, and nothing here can change that. What this file offers:
  fingerprint(folder)   a SHA-256 over every file of a plugin folder (sorted names and bytes), so a change after the plugin was
                        trusted is noticed. Only a top-level `data` folder is left out: that is
                        where an added plugin keeps its own files (api.data_dir), which change as it works.
  scan(folder, ...)     HINTS about what the code can do (runs programs, talks to the network, writes files, reads the
                        environment, runs text as code...), found by reading the Python with `ast` and the .js files as text.
                        Hints only: this cannot find everything (code can be built up at run time or hidden) and it flags
                        harmless code too. Not a guarantee. A hint is compared with what the plugin declared in plugin.json.
Nothing here imports or runs the plugin's code."""
from __future__ import annotations

import ast
import hashlib
import os
import re

HINTS_NOTE = "Hints only: this can't find everything and flags harmless code too. Not a guarantee."
MAX_FILE = 2 * 1024 * 1024   # a source file bigger than this is not read for hints
MAX_HINTS = 200              # the scan stops collecting after this many
SHOWN = 20                   # how many the page lists before "and N more"
_SKIP_DIRS = ()  # __pycache__ is NOT skipped: compiled code left in a plugin's folder is code too (see plugins._import)


# ---------------------------------------------------------------- the fingerprint
def _files(folder: str) -> list[tuple[str, str]]:
    """(relative path with /, real path) of every file under folder that counts, sorted. Links are listed, never followed."""
    out = []
    for root, dirs, names in os.walk(folder, followlinks=False):
        rel_root = os.path.relpath(root, folder)
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not (rel_root == "." and d == "data" and not os.path.islink(os.path.join(root, d))))
        for n in sorted(names):
            p = os.path.join(root, n)
            out.append((os.path.normpath(os.path.join(rel_root, n)).replace(os.sep, "/"), p))
        for d in dirs:  # a link to a folder shows up in dirs and is never walked into; it still counts
            p = os.path.join(root, d)
            if os.path.islink(p):
                out.append((os.path.normpath(os.path.join(rel_root, d)).replace(os.sep, "/"), p))
    return sorted(out)


_fp_cache: dict = {}


def fingerprint(folder: str, fresh: bool = False) -> str:
    """SHA-256 (hex) over the plugin folder's files: for each, its relative name, its size and its bytes. A link counts by where it points.
    The answer is kept while no file's size or modification time changes (for the Settings page, which asks often); a change that keeps both
    would be missed, so a check that guards a decision (switching on, trusting, loading at start-up) passes fresh=True and reads every byte."""
    files = _files(folder)
    sig = []
    for rel, p in files:
        try:
            st = os.lstat(p)
            sig.append((rel, st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((rel, -1, 0))
    key = (os.path.realpath(folder), tuple(sig))
    if not fresh and key in _fp_cache:
        return _fp_cache[key]
    h = hashlib.sha256()
    for rel, p in files:
        h.update(rel.encode("utf-8", "replace") + b"\0")
        if os.path.islink(p):
            h.update(b"link\0" + os.readlink(p).encode("utf-8", "replace") + b"\n")
            continue
        try:
            size = os.path.getsize(p)
            h.update(str(size).encode() + b"\0")
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError:
            h.update(b"unreadable")
        h.update(b"\n")
    d = h.hexdigest()
    if len(_fp_cache) > 50:
        _fp_cache.clear()
    _fp_cache[key] = d
    return d


# ---------------------------------------------------------------- Python hints
# each rule: what it can do in plain words, and the permissions that would cover it (any one; () = nothing declares this)
_NET = ("network",)
_FILES = ("data-files", "media-files")
_RUN = ("commands",)
_MODULES = {
    "subprocess": ("can run other programs", _RUN), "socket": ("can open its own network connections", _NET), "ctypes": ("can load and call native code", _RUN),
    "importlib": ("can load code chosen while it runs", ()), "pickle": ("can rebuild objects from data, which can run code", ()),
    "marshal": ("can rebuild code objects from data", ()), "httpx": ("is a web client: it can talk to other sites", _NET),
    "requests": ("is a web client: it can talk to other sites", _NET), "urllib": ("can talk to other sites", _NET),
    "aiohttp": ("is a web client: it can talk to other sites", _NET), "http.client": ("is a web client: it can talk to other sites", _NET),
}


def _mod(name: str):
    """The _MODULES rule for a module name like 'urllib.request' (its first part, or the whole dotted name), or None."""
    return _MODULES.get(name) or _MODULES.get(name.split(".")[0])
_CALLS = {
    "eval": ("runs text as code", ()), "exec": ("runs text as code", ()), "compile": ("builds code from text", ()), "__import__": ("loads a module chosen while it runs", ()),
    "os.system": ("runs a shell command", _RUN), "os.popen": ("runs a shell command", _RUN), "os.getenv": ("reads an environment variable", ("app-settings",)),
    "shutil.rmtree": ("can delete a whole folder", _FILES), "os.remove": ("can delete a file", _FILES), "os.unlink": ("can delete a file", _FILES),
    "os.rmdir": ("can delete a folder", _FILES), "os.rename": ("can move or rename a file", _FILES), "os.replace": ("can replace a file", _FILES),
    "os.removedirs": ("can delete folders", _FILES), "shutil.move": ("can move files", _FILES), "shutil.copy": ("can copy files", _FILES),
    "shutil.copyfile": ("can copy files", _FILES), "shutil.copytree": ("can copy folders", _FILES),
}
_ATTRS = {  # a method called on anything (a Path, say): by its name alone
    "write_text": ("writes a file", _FILES), "write_bytes": ("writes a file", _FILES), "unlink": ("can delete a file", _FILES),
    "rmdir": ("can delete a folder", _FILES), "rename": ("can move or rename a file", _FILES),
}
_EXEC_PREFIXES = ("os.exec", "os.spawn", "os.posix_spawn", "os.fork")


def _dotted(n) -> str:
    """'os.path.join' for that attribute chain, or '' when it is not a plain chain of names."""
    parts = []
    while isinstance(n, ast.Attribute):
        parts.append(n.attr)
        n = n.value
    if isinstance(n, ast.Name):
        parts.append(n.id)
        return ".".join(reversed(parts))
    return ""


def _write_mode(call: ast.Call) -> str | None:
    """For open(...) / path.open(...): 'write' when the mode writes, 'unknown' when it can't be told, None when it only reads."""
    mode = None
    pos = 1 if _dotted(call.func) in ("open", "io.open", "codecs.open") or isinstance(call.func, ast.Name) else 0
    if len(call.args) > pos:
        mode = call.args[pos]
    for kw in call.keywords:
        if kw.arg == "mode":
            mode = kw.value
    if mode is None:
        return None
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        if not re.fullmatch(r"[rwxabt+U]{1,5}", mode.value):
            return None  # not a mode at all (webbrowser.open("https://..."), say)
        return "write" if any(c in mode.value for c in "wax+") else None
    return "unknown"


def _py_hints(rel: str, text: str, add) -> None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        add(rel, 1, "can't be read as Python, so it can't be checked at all (and would not run either)", (), "unreadable")
        return
    for n in ast.walk(tree):
        line = getattr(n, "lineno", 1)
        if isinstance(n, ast.Import):
            for a in n.names:
                rule = _mod(a.name)
                if rule:
                    add(rel, line, f"imports {a.name}, which {rule[0]}", rule[1], "import")
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            rule = _mod(n.module) or next((_mod(f"{n.module}.{a.name}") for a in n.names if _mod(f"{n.module}.{a.name}")), None)
            if rule:
                add(rel, line, f"imports from {n.module}, which {rule[0]}", rule[1], "import")
            for a in n.names:  # from os import system
                full = f"{n.module}.{a.name}"
                if full in _CALLS or full.startswith(_EXEC_PREFIXES) or full == "os.environ":
                    what = _CALLS.get(full, ("starts another program" if not full.endswith("environ") else "reads the environment",
                                             _RUN if not full.endswith("environ") else ("app-settings",)))
                    add(rel, line, f"imports {full}, which {what[0]}", what[1], "import")
        elif isinstance(n, ast.Attribute) and _dotted(n) == "os.environ":
            add(rel, line, "reads os.environ (the environment, where keys and passwords may be)", ("app-settings",), "environ")
        elif isinstance(n, ast.Call):
            name = _dotted(n.func)
            if name in _CALLS:
                add(rel, line, f"calls {name}, which {_CALLS[name][0]}", _CALLS[name][1], "call")
            elif name.startswith(_EXEC_PREFIXES):
                add(rel, line, f"calls {name}, which starts another program", _RUN, "call")
            elif name.split(".")[0] == "subprocess":
                pass  # the import is already flagged
            elif isinstance(n.func, ast.Attribute) and n.func.attr in _ATTRS and name not in ("os.unlink", "os.rmdir", "os.rename"):
                what = _ATTRS[n.func.attr]
                add(rel, line, f"calls .{n.func.attr}(), which {what[0]}", what[1], "call")
            if name in ("open", "io.open", "codecs.open") or (isinstance(n.func, ast.Attribute) and n.func.attr == "open"):
                m = _write_mode(n)
                if m == "write":
                    add(rel, line, "opens a file for writing", _FILES, "write")
                elif m == "unknown":
                    add(rel, line, "opens a file in a mode that can't be told from the code (it may write)", _FILES, "write")


# ---------------------------------------------------------------- JavaScript hints
_JS = [  # (pattern, what it can do, permissions that would cover it)
    (re.compile(r"\beval\s*\("), "runs text as code (eval)", ()),
    (re.compile(r"\bnew\s+Function\b|\bFunction\s*\("), "builds code from text (new Function)", ()),
    (re.compile(r"\bdocument\s*\.\s*cookie\b"), "reads or sets cookies", ()),
    (re.compile(r"\b(localStorage|sessionStorage)\b"), "uses the browser's stored data on this site", ()),
    (re.compile(r"\bXMLHttpRequest\b"), "makes web requests (XMLHttpRequest)", _NET),
    (re.compile(r"\bsendBeacon\b"), "sends data out without waiting for an answer (sendBeacon)", _NET),
    (re.compile(r"\bWebSocket\b"), "opens a live connection (WebSocket)", _NET),
    (re.compile(r"\bimport\s*\("), "loads code chosen while it runs (import())", ()),
    (re.compile(r"createElement\s*\(\s*['\"`]script['\"`]|<script\b", re.I), "creates a script element", ()),
]
_FETCH = re.compile(r"\bfetch\s*\(\s*([^)]*)")


def _js_hints(rel: str, pid: str, text: str, add) -> None:
    own = f"/api/plugins/{pid}/"
    for i, ln in enumerate(text.splitlines(), 1):
        if ln.lstrip().startswith("//"):
            continue
        for rx, what, perms in _JS:
            if rx.search(ln):
                add(rel, i, what, perms, "js")
        for m in _FETCH.finditer(ln):
            arg = m.group(1).strip()
            if not re.match(r"""^[`'"]""" + re.escape(own), arg):
                add(rel, i, "calls fetch( with an address that is not this plugin's own (" + own + "...)", _NET, "js")


# ---------------------------------------------------------------- the scan
def scan(folder: str, pid: str, permissions: list | None, has_page_files: bool = False) -> list[dict]:
    """Hints for one plugin folder: [{"file", "line", "what", "kind"}], the mismatches with plugin.json's permissions first, then the
    rest in file order. permissions: what the plugin declared (None = it doesn't say). has_page_files: plugin.json lists scripts or styles."""
    found: list[dict] = []
    need: dict = {}  # permission set -> first hint that wants it, for the mismatch lines

    def add(rel, line, what, perms, kind):
        if len(found) >= MAX_HINTS:
            return
        found.append({"file": rel, "line": line, "what": what, "kind": kind})
        if perms and not set(perms) & set(permissions or ()):
            need.setdefault(tuple(perms), (rel, line, what))
    for rel, p in _files(folder):
        low = rel.lower()
        if os.path.islink(p):
            add(rel, 1, "is a link to another place, not a file of the plugin", (), "link")
            continue
        if not low.endswith((".py", ".js", ".mjs")):
            continue
        try:
            if os.path.getsize(p) > MAX_FILE:
                add(rel, 1, "is too big to be read for hints", (), "toobig")
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            add(rel, 1, "can't be opened", (), "unreadable")
            continue
        if low.endswith(".py"):
            _py_hints(rel, text, add)
        else:
            _js_hints(rel, pid, text, add)
    mism = []
    label = {("network",): "talks to other sites", ("data-files", "media-files"): "reads or writes files",
             ("commands",): "runs programs", ("app-settings",): "reads settings or the environment"}
    for perms, (rel, line, what) in need.items():
        do = label.get(perms, "does something")
        if permissions is None:
            continue
        mism.append({"file": rel, "line": line, "kind": "mismatch",
                     "what": f"{do} but doesn't declare {' or '.join(perms)} (first seen: {what})"})
    if permissions is not None and has_page_files and "page" not in permissions:
        mism.append({"file": "plugin.json", "line": 1, "kind": "mismatch", "what": "adds browser files but doesn't declare page"})
    if permissions is None:
        mism.append({"file": "plugin.json", "line": 1, "kind": "mismatch", "what": "doesn't say what it needs (no permissions list), so nothing can be compared"})
    return mism + found


def shown(hints: list[dict], limit: int = SHOWN) -> dict:
    """The list the page shows: the first `limit` as plain lines, and how many more there are."""
    items = [{"text": f"{h['file']}:{h['line']}  {h['what']}", "kind": h["kind"]} for h in hints[:limit]]
    return {"items": items, "more": max(0, len(hints) - limit), "total": len(hints), "note": HINTS_NOTE}
