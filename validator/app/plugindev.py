"""The plugin dev kit: read-only endpoints that help an AI model (or a person) write a CardForge plugin (routes: /api/plugin-dev/...).

  GET  /api/plugin-dev                 what is here and the limits
  GET  /api/plugin-dev/guide           one Markdown guide, built from the code (docstrings, constants, the shipped plugins), so it cannot drift
  GET  /api/plugin-dev/schema          JSON Schema for plugin.json plus the zip rules
  GET  /api/plugin-dev/examples        the plugins that ship with CardForge; /examples/{id} gives one's source files
  POST /api/plugin-dev/validate        a plugin .zip (raw body, Content-Type application/zip): every problem Add plugin would find, plus more hints
  POST /api/plugin-dev/validate-files  the same for {"files": {"plugin.json": "...", "plugin.py": "..."}} (for a model that can't make a zip)

Nothing here ever imports or runs a plugin's code, installs anything or writes to the plugins folder. The validator unpacks into a temporary
folder inside DATA_DIR (removed when the check ends; a client that hangs up mid-check can leave one that start-up removes) with plugininstall.check_zip, the very check Add plugin makes (so it is never stricter or looser), reads the Python
with `ast` (never `exec`/`import`), and always removes the folder. One check runs at a time. Access is whatever the rest of /api has (the
password, if one is set); changes need the X-CardForge header like every other POST (the middleware in main.py).
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import re
import threading
import zipfile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from starlette.concurrency import run_in_threadpool

from . import plugininstall, plugins, pluginsafety

router = APIRouter()

MAX_FILES_JSON = 200
MAX_MESSAGES = 100  # errors and warnings are each cut off here, so a hostile file cannot make an answer or memory grow
MAX_JSON_BYTES = 2 * 1024 * 1024   # all file texts of a validate-files call together
MAX_EXAMPLE_FILE = 200 * 1024
_EXAMPLE_SUFFIX = (".json", ".py", ".js", ".css")
_busy = threading.Lock()
HOOKS = ("router", "image_source", "card_profile", "poster_kind")  # the PluginAPI methods a plugin calls to add something
NOT_RUN = ("Nothing was imported or run. Not checked: whether register(api) works when it runs, whether imports resolve, whether a site answers, "
           "or how a card or poster looks.")


# ---------------------------------------------------------------- what the code says
def _api_facts():
    """A PluginAPI that was never given a plugin: only used to read the names it offers (nothing of a plugin runs)."""
    return plugins.PluginAPI(plugins._record("dev", "/nonexistent", "added"))


def _api_names() -> dict:
    api = _api_facts()
    cls = {n for n in dir(plugins.PluginAPI) if not n.startswith("_")}
    poster = [n for n in vars(api.poster) if not n.startswith("_")] + ["templates_dir"]  # templates_dir is a property of the class, the rest are set per instance
    return {"api": sorted(cls | {"id", "dir", "assets_dir"}), "draw": sorted(vars(api.draw)), "frames": sorted(vars(api.frames)), "poster": sorted(set(poster))}


def _sig(fn) -> str:
    s = inspect.signature(fn)
    return str(s.replace(parameters=[p for n, p in s.parameters.items() if n != "self"]))


def limits() -> dict:
    return {"zip_max_bytes": plugininstall.MAX_ZIP, "unpacked_max_bytes": plugininstall.MAX_UNPACKED, "entries_max": plugininstall.MAX_FILES,
            "manifest_max_bytes": plugininstall.MAX_MANIFEST, "validate_files_max": MAX_FILES_JSON, "validate_files_max_bytes": MAX_JSON_BYTES,
            "api_version": plugins.API_VERSION}


def schema() -> dict:
    """JSON Schema for plugin.json, from the same constants the loader (plugins._read_manifest) uses. The loader's own message is the final word."""
    strs = {"type": "array", "items": {"type": "string", "minLength": 1}}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "CardForge plugin.json",
        "type": "object",
        "required": ["id", "name", "version", "api"],
        "additionalProperties": True,
        "properties": {
            "id": {"type": "string", "pattern": plugins._ID.pattern,
                   "description": f"lower-case words joined with hyphens; must be the folder's name. Not one of: {', '.join(plugins.NOT_AN_ID)}; "
                                  "not the id of a shipped or already added plugin."},
            "name": {"type": "string", "minLength": 1, "description": "shown in Settings → Plugins"},
            "version": {"type": ["string", "number"], "minLength": 1, "description": "any non-empty text or number"},
            "api": {"type": "integer", "minimum": 1, "maximum": plugins.API_VERSION,
                    "description": f"the plugin API version it needs; this CardForge offers {plugins.API_VERSION}, a larger number is refused"},
            "python": {"type": "string", "default": "plugin.py", "description": "the file that defines register(api); inside the plugin folder, not under data/ or __pycache__/"},
            "scripts": {"type": "array", "items": {"type": "string", "pattern": "\\.js$"}, "description": "front-end .js files under static/ (served at /api/plugins/<id>/static/<file> while the plugin is on)"},
            "styles": {"type": "array", "items": {"type": "string", "pattern": "\\.css$"}, "description": "front-end .css files under static/"},
            "provides": {**strs, "description": "plain English lines shown in Settings → Plugins, e.g. 'Finds episode pictures on Apple TV.'"},
            "changes": {"type": "array", "maxItems": 100, "items": {"type": "object", "required": ["version", "items"], "additionalProperties": False,
                        "properties": {"version": {"type": ["string", "number"]}, "items": {"type": "array", "minItems": 1, "maxItems": 30, "items": {"type": "string", "minLength": 1, "maxLength": 300}}}},
                        "description": "optional, newest first: what each version changed, one short line each. Shown in Settings → Plugins and, for every version newer than the installed one, in the Replace dialog"},
            "permissions": {"type": "array", "items": {"enum": list(plugins.PERMISSIONS)},
                            "description": "what the plugin says it needs. Declared, not enforced. " + "; ".join(f"{k}: {v}" for k, v in plugins.PERMISSIONS.items())},
            "profiles": {"type": "array", "items": {"type": "string", "pattern": plugins._PART_ID.pattern},
                         "description": "the ids it gives api.card_profile, so a template that names one can say which plugin it needs while the plugin is not loaded"},
            "kinds": {"type": "array", "items": {"type": "string", "pattern": plugins._PART_ID.pattern, "not": {"const": "style"}},
                      "description": "the ids it gives api.poster_kind (never 'style')"},
        },
        "x-zip": {
            "layout": "plugin.json either at the top of the zip, or inside the one folder that holds everything (the folder's name is ignored). "
                      "Finder's __MACOSX, .DS_Store and ._ files are skipped.",
            "refused": ["a password", "a link or any entry that is not a plain file or folder", "a path that is absolute, has .., a backslash or a NUL",
                        "a top-level data/ folder (a plugin makes its own at run time)", "compiled Python (__pycache__, .pyc, .pyo)",
                        "more than one top folder", "a file beside the one top folder", "a zip with no plugin.json", "the same path twice"],
            "limits": limits(),
        },
        "x-reserved-route-first-parts": list(plugins.RESERVED),
        "x-reserved-plugin-ids": list(plugins.NOT_AN_ID),
        "x-core-source-ids": list(plugins.CORE_SOURCE_IDS),
        "x-core-show-setting-names": sorted(plugins.CORE_SHOW_KEYS),
    }


# ---------------------------------------------------------------- the shipped plugins as examples
def _shipped() -> list:
    base = plugins.builtin_dir()
    out = []
    try:
        names = sorted(n for n in os.listdir(base) if plugins._ID.fullmatch(n) and os.path.isfile(os.path.join(base, n, "plugin.json")))
    except OSError:
        return out
    for pid in names:
        try:
            with open(os.path.join(base, pid, "plugin.json"), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        out.append({"id": pid, "name": m.get("name", pid), "provides": m.get("provides", []), "permissions": m.get("permissions"), "api": m.get("api")})
    return out


def example_files(pid: str, root: str | None = None) -> dict | None:
    """The text files (plugin.json, python, front-end) of a plugin that ships with CardForge; None when there is no such one. Never an added plugin.
    `root` (the public plugin kit's export only) reads the folder `root/<pid>/` instead, for a plugin that no longer ships."""
    if not isinstance(pid, str):
        return None
    if root is not None:
        if not plugins._ID.fullmatch(pid) or not os.path.isfile(os.path.join(root, pid, "plugin.json")):
            return None
        base = os.path.realpath(os.path.join(root, pid))
    elif not any(e["id"] == pid for e in _shipped()):
        return None
    else:
        base = os.path.realpath(os.path.join(plugins.builtin_dir(), pid))
    files = {}
    for root, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in ("data", "__pycache__", "assets"))
        for n in sorted(names):
            p = os.path.realpath(os.path.join(root, n))
            if not p.startswith(base + os.sep) or not n.lower().endswith(_EXAMPLE_SUFFIX) or os.path.islink(os.path.join(root, n)):
                continue
            try:
                if os.path.getsize(p) > MAX_EXAMPLE_FILE or len(files) >= 20:
                    continue
                with open(p, encoding="utf-8") as f:
                    files[os.path.relpath(p, base).replace(os.sep, "/")] = f.read()
            except (OSError, UnicodeDecodeError):
                continue
    return files


# ---------------------------------------------------------------- the guide
# Nothing ships in the image, so the guide carries its own small made-up image source (checked by scripts/test_plugindev.py: it must pass the validator)
MINI_EXAMPLE = {
    "plugin.json": json.dumps({"id": "example-site", "name": "Example site", "version": "1.0", "api": 1,
                               "provides": ["Finds episode pictures on Example Site."],
                               "changes": [{"version": "1.0", "items": ["First version."]}], "permissions": ["network"]}, indent=2) + "\n",
    "plugin.py": '''"""A made-up image source: episode pictures from a made-up site, by the show's `example_slug` setting."""
import httpx


def register(api):
    def stills(ctx, season, episode, title):
        slug = ctx.cfg.get("example_slug")
        if not slug:
            return []
        r = httpx.get(f"https://example.com/shows/{slug}/season/{season}.json", headers=api.UA, timeout=30)
        r.raise_for_status()
        out = []
        for it in r.json().get("episodes", []):
            if it.get("number") == episode and it.get("image"):
                out.append(api.cand("examplesite", it["image"], "Example site: " + str(it.get("title", ""))))
        return out

    api.image_source("examplesite", "Example site", stills, order=120, fields={"example_slug": ""},
                     uses=lambda ctx: bool(ctx.cfg.get("example_slug")), tip="Example site: set the show's slug.")
''',
}


def _frontend_notes() -> str:
    """The comment block at the top of plugins.js (what a plugin's front-end file can call), as it stands."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "plugins.js")
    lines = []
    try:
        with open(p, encoding="utf-8") as f:
            for ln in f:
                if not ln.startswith("//"):
                    break
                lines.append(ln[2:].rstrip("\n")[1:] if ln[2:3] == " " else ln[2:].rstrip("\n"))
    except OSError:
        return "(plugins.js could not be read)"
    return "\n".join(lines[1:]).strip()


def guide(example_root: str | None = None) -> str:
    n = _api_names()
    L = []
    add = L.append
    add("# Writing a CardForge plugin\n")
    add("CardForge makes TV episode title cards and posters. A plugin adds to it without touching its core: a new place episode pictures come from "
        "(an *image source*), a special card layout (a *card profile*), a complete poster design (a *poster kind*), extra routes, and optionally its own "
        "screens in the browser. This guide is built from the running code, so it matches this version of CardForge "
        f"(plugin API version **{plugins.API_VERSION}**). Where this guide and a validator message differ, trust the validator.\n")
    add("## How to work\n")
    add("1. Write `plugin.json` and `plugin.py` (and `static/` files if it needs screens).\n"
        "2. Check them: `POST /api/plugin-dev/validate-files` with `{\"files\": {\"plugin.json\": \"...\", \"plugin.py\": \"...\"}}`, or `POST /api/plugin-dev/validate` with the .zip. "
        "Both need the header `X-CardForge: 1`. The check reads the files only; it never runs them.\n"
        "3. Zip it and give it to the person to add in CardForge: Settings → Plugins → Add plugin. They must be logged in with a password; the plugin arrives "
        "**switched off**, they review it (Review and trust), switch it on, then restart CardForge.\n")
    add("## The folder\n")
    add("```\n<id>/                 the folder (or put these straight at the top of the zip)\n  plugin.json        required\n  plugin.py          defines register(api) (the name can be changed with \"python\")\n"
        "  static/            front-end files listed in plugin.json scripts / styles\n  assets/            anything else it ships (api.assets_dir)\n```\n")
    add("`plugin.json` (full JSON Schema: `GET /api/plugin-dev/schema`):\n")
    for k, v in schema()["properties"].items():
        req = " (required)" if k in schema()["required"] else ""
        add(f"- `{k}`{req}: {v.get('description', '')}")
    add("")
    add(f"Permissions are the names {', '.join(f'`{k}`' for k in plugins.PERMISSIONS)}. They are what the plugin says about itself, **not enforced**: a plugin is Python code "
        "with CardForge's own access. Declare what it really does (`network` for web requests, `data-files` for `api.data_dir` / `api.lookup_dir`, `page` if it has scripts or styles). "
        "The review shows a code scan whose hints are compared with the declared list.\n")
    add("## Rules\n")
    add("- A plugin never imports CardForge's own modules (`app.*`); everything it may borrow is on `api`. It may import packages installed in CardForge's image "
        "(the image-source plugins made so far use `httpx`).\n"
        "- `register(api)` runs once at start-up. A bad manifest, a newer `api` number, or an error in `register` marks the plugin as failed with that message; it never stops CardForge.\n"
        "- A plugin's hooks, routes and files only work while it is switched on.\n"
        f"- Routes added with `api.router(APIRouter)` appear at `/api/plugins/<id>/...`. A route may not start with: {', '.join(plugins.RESERVED)}.\n"
        f"- The folder id may not be: {', '.join(plugins.NOT_AN_ID)}, nor the id of a plugin that ships with CardForge or is already added.\n"
        f"- An image source id is lower-case letters and digits and may not be one of {', '.join(plugins.CORE_SOURCE_IDS)}. A show setting name a plugin owns (`fields`, a `url_field` key) "
        "may not be one the core uses, nor one another source declared. Core names: " + ", ".join(f"`{k}`" for k in sorted(plugins.CORE_SHOW_KEYS)) + ".\n"
        "- Show- or site-specific code belongs in a plugin, never in the core.\n"
        "- An added plugin keeps its own files in `api.data_dir`; do not put a `data/` folder, compiled Python or `__pycache__` in the zip.\n"
        f"- Zip limits: {plugininstall._mb(plugininstall.MAX_ZIP)} zip, {plugininstall._mb(plugininstall.MAX_UNPACKED)} unpacked, at most {plugininstall.MAX_FILES} entries, "
        "forward slashes only, no links, no password.\n")
    add("## What `api` offers (`register(api)`)\n")
    add(f"Names: {', '.join(f'`api.{x}`' for x in n['api'])}.\n")
    for name in HOOKS:
        fn = getattr(plugins.PluginAPI, name)
        add(f"### `api.{name}{_sig(fn)}`\n")
        add("```\n" + (inspect.getdoc(fn) or "") + "\n```\n")
    for name in ("UA", "cand", "norm", "slugify", "lookup_dir", "data_dir"):
        member = inspect.getattr_static(plugins.PluginAPI, name)
        fn = member.fget if isinstance(member, property) else member
        add(f"### `api.{name}`{'' if isinstance(member, property) else _sig(fn)}\n")
        add("```\n" + (inspect.getdoc(fn) or "") + "\n```\n")
    add("### `api.draw` (for card layouts and poster designs)\n")
    add(f"Members: {', '.join(f'`{x}`' for x in n['draw'])}.\n")
    add("```\n" + (inspect.getdoc(plugins.PluginAPI.draw.fget) or "") + "\n```\n")
    add("### `api.frames` (pictures from an episode's video, with `ctx.video(season, episode)`)\n")
    add(f"Members: {', '.join(f'`{x}`' for x in n['frames'])}.\n")
    add("```\n" + (inspect.getdoc(plugins.PluginAPI.frames.fget) or "") + "\n```\n")
    add("### `api.poster`\n")
    add("```\n" + (inspect.getdoc(plugins.PluginAPI.poster.fget) or "") + "\n```\n")
    add("### `ctx` (what an image source's hooks receive)\n")
    add("```\n" + (inspect.getdoc(plugins.SourceContext) or "") + "\n```\n")
    add("## Front end (optional)\n")
    add("Files listed in `scripts` / `styles` load when the page opens, while the plugin is on. This is the comment block at the top of CardForge's `plugins.js`, as it stands:\n")
    add("```\n" + _frontend_notes() + "\n```\n")
    add("## A complete small plugin\n")
    shipped = _shipped()
    ex = example_files("cbs") or {}
    if ex and shipped:
        add("This is the shipped CBS plugin, an image source. It is one of the examples at `GET /api/plugin-dev/examples/<id>` (" + str(len(shipped)) + " ship with CardForge: "
            + ", ".join(f"`{e['id']}`" for e in shipped) + "). ")
    else:
        ex = example_files("cbs", example_root) or {}
        if ex:
            add("This is the CBS plugin, an image source, kept as an example. CardForge itself ships no plugins: the image-source plugins for streaming sites are "
                "separate zips that are added in Settings → Plugins.")
        else:
            ex = MINI_EXAMPLE
            add("No plugins ship with CardForge, so `GET /api/plugin-dev/examples` lists none. This is a small made-up image source "
                "instead; the docstrings above are the reference.")
    add("There is no example of `api.card_profile` or `api.poster_kind`; the docstrings above are the reference for those.\n")
    for name, text in ex.items():
        add(f"`{name}`:\n\n```{'json' if name.endswith('.json') else 'python'}\n{text.rstrip()}\n```\n")
    add("## Limits of the check\n")
    add(NOT_RUN + " The code hints are hints only: they cannot find everything and flag harmless code too.\n")
    return "\n".join(L)


# ---------------------------------------------------------------- the validator
def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _arg(call: ast.Call, pos: int, name: str):
    if len(call.args) > pos and not isinstance(call.args[pos], ast.Starred):
        return call.args[pos]
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


def _dict_keys(node) -> list:
    return [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)] if isinstance(node, ast.Dict) else []


def _analyse(rel: str, tree: ast.AST, names: dict, rec: dict, errors: list, warnings: list, is_main: bool) -> None:
    """What can be read from the code without running it: register(api), the api.* names, the arguments of the four hooks (bound against the real
    signatures), ids and setting names written as literals, and imports of CardForge's own modules."""
    apiname = None
    if is_main:
        reg = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "register"), None)
        if reg is None:
            errors.append(f"{rel}: there is no top-level `def register(api):`. CardForge calls it at start-up.")
        elif isinstance(reg, ast.AsyncFunctionDef):
            errors.append(f"{rel}:{reg.lineno}: register must be a plain `def`, not `async def`.")
        elif not reg.args.args and not reg.args.vararg:
            errors.append(f"{rel}:{reg.lineno}: register must take one argument (the api): `def register(api):`.")
        else:
            apiname = reg.args.args[0].arg if reg.args.args else None
    taken_ids = {"image_source": {s["id"] for r in plugins._plugins.values() for s in r["image_sources"]},
                 "card_profile": {s["id"] for r in plugins._plugins.values() for s in r["card_profiles"]},
                 "poster_kind": {s["id"] for r in plugins._plugins.values() for s in r["poster_kinds"]}}
    taken_fields = {k: s["name"] for r in plugins._plugins.values() for s in r["image_sources"] for k in s["fields"]}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.level > 0 or (node.module or "").split(".")[0] == "app"):
            warnings.append(f"{rel}:{node.lineno}: imports CardForge's own code. A plugin never does that; use what `api` offers (and relative imports don't work in a plugin).")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] == "app":
                    warnings.append(f"{rel}:{node.lineno}: imports CardForge's own code (`{a.name}`). A plugin never does that; use what `api` offers.")
        if not apiname:
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == apiname:
            if node.attr not in names["api"]:
                errors.append(f"{rel}:{node.lineno}: `{apiname}.{node.attr}` does not exist. `api` offers: {', '.join(names['api'])}.")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name) and node.value.value.id == apiname:
            which = names.get(node.value.attr) if node.value.attr in ("draw", "poster", "frames") else None
            if which is not None and node.attr not in which:
                errors.append(f"{rel}:{node.lineno}: `{apiname}.{node.value.attr}.{node.attr}` does not exist. It offers: {', '.join(which)}.")
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == apiname and node.func.attr in HOOKS):
            continue
        hook = node.func.attr
        where = f"{rel}:{node.lineno}: api.{hook}(...)"
        if not any(isinstance(a, ast.Starred) for a in node.args) and not any(k.arg is None for k in node.keywords):
            try:
                inspect.signature(getattr(plugins.PluginAPI, hook)).bind(None, *[None] * len(node.args), **{k.arg: None for k in node.keywords})
            except TypeError as ex:
                errors.append(f"{where}: {ex}.")
        if hook == "router":
            continue
        pid = _const_str(_arg(node, 0, "id"))
        if pid is not None:
            if hook == "image_source":
                if not re.match(r"^[a-z0-9]+$", pid):
                    errors.append(f"{where}: the source id {pid!r} must be lower-case letters and digits.")
                elif pid in plugins.CORE_SOURCE_IDS:
                    errors.append(f"{where}: the source id {pid!r} is one CardForge keeps for itself ({', '.join(plugins.CORE_SOURCE_IDS)}).")
            elif not plugins._PART_ID.match(pid) or (hook == "poster_kind" and pid == "style"):
                errors.append(f"{where}: the id {pid!r} must be lower-case words joined with - or _{' and not \"style\"' if hook == 'poster_kind' else ''}.")
            if pid in taken_ids[hook]:
                errors.append(f"{where}: the id {pid!r} is already taken by another plugin that is loaded.")
            if hook in ("card_profile", "poster_kind"):
                declared = rec["profiles"] if hook == "card_profile" else rec["kinds"]
                key = "profiles" if hook == "card_profile" else "kinds"
                if pid not in declared:
                    warnings.append(f"{where}: plugin.json does not list {pid!r} under \"{key}\". Without it, a template that names it can't say which plugin it needs while this one is off.")
        if hook == "image_source":
            keys = _dict_keys(next((k.value for k in node.keywords if k.arg == "fields"), None))
            uf = next((k.value for k in node.keywords if k.arg == "url_field"), None)
            if isinstance(uf, ast.Dict):
                for k, v in zip(uf.keys, uf.values):
                    if isinstance(k, ast.Constant) and k.value == "key" and _const_str(v):
                        keys.append(_const_str(v))
            for key in keys:
                if key in plugins.CORE_SHOW_KEYS:
                    errors.append(f"{where}: the setting name {key!r} is one CardForge uses itself; pick another.")
                elif key in taken_fields:
                    errors.append(f"{where}: the setting name {key!r} is already used by the {taken_fields[key]} image source; pick another.")


def _walk_files(folder: str):
    for root, dirs, names in os.walk(folder):
        dirs.sort()
        for n in sorted(names):
            yield os.path.join(root, n)


class _Capped(list):
    """A list that stops growing at a few times MAX_MESSAGES, so analysing a huge file cannot fill memory before the answer is cut."""

    def append(self, x):
        if len(self) < MAX_MESSAGES * 3:
            super().append(x)


def check(zip_path: str, stage: str) -> dict:
    """Validates the zip at zip_path inside `stage` (a folder from plugininstall.new_stage(), removed by the caller). Never imports or runs it."""
    errors: list = _Capped()
    warnings: list = _Capped()
    out = {"ok": False, "errors": errors, "warnings": warnings, "hints": None, "plugin": None, "not_checked": NOT_RUN}
    try:
        folder, pid, rec = plugininstall.check_zip(zip_path, stage)
    except plugininstall.Refused as ex:
        errors.append(str(ex))
        return out
    kind, why = plugininstall.taken(pid, rec["name"])
    if kind == "installed":  # Add plugin would refuse it, but Replace takes exactly this zip: a hint, not a failure
        warnings.append(f"A plugin with the id {pid!r} is already installed, so Add plugin would refuse this zip. Use Replace (Settings → Plugins → Replace) to put it in its place.")
    elif why:
        errors.append(why)
    names = _api_names()
    pyfile = plugins._safe_inside(folder, rec["python"])
    files = []
    for p in _walk_files(folder):
        rel = os.path.relpath(p, folder).replace(os.sep, "/")
        files.append(rel)
        if not rel.endswith(".py"):
            continue
        try:
            if os.path.getsize(p) > pluginsafety.MAX_FILE:
                warnings.append(f"{rel}: is too big to be read ({plugininstall._mb(pluginsafety.MAX_FILE)} is the most).")
                continue
            with open(p, encoding="utf-8") as f:
                text = f.read()
            tree = ast.parse(text, rel)
        except SyntaxError as ex:
            errors.append(f"{rel}:{ex.lineno or 1}: Python can't read this: {ex.msg}.")
            continue
        except (UnicodeDecodeError, ValueError, RecursionError, MemoryError) as ex:
            errors.append(f"{rel}: can't be read as Python source ({ex.__class__.__name__}).")
            continue
        _analyse(rel, tree, names, rec, errors, warnings, is_main=bool(pyfile) and os.path.realpath(p) == os.path.realpath(pyfile))
    static = os.path.join(folder, "static")
    for x in rec["scripts"]:
        sp = plugins._safe_inside(static, x)
        try:
            mentions = True
            if sp:
                with open(sp, encoding="utf-8", errors="replace") as f:
                    mentions = "CFPlugins" in f.read(400_000)
            if not mentions:
                warnings.append(f"static/{x}: never mentions CFPlugins, so nothing in it registers with CardForge's page.")
        except OSError:
            pass
    if rec["permissions"] is None:
        warnings.append('plugin.json has no "permissions". Settings → Plugins will say it doesn\'t say what it needs; declare them (see the schema).')
    if not rec.get("changes") or rec["changes"][0]["version"] != rec["version"]:
        warnings.append('plugin.json has no "changes" entry for its version: Settings → Plugins and the Replace dialog have nothing to say about what this version changed. '
                        'List newest first, e.g. {"version": "1.1", "items": ["a short line"]}.')
    if not rec["provides"]:
        warnings.append('plugin.json has no "provides": the plugin list has nothing to say about what it adds.')
    hints = pluginsafety.scan(folder, pid, rec["permissions"], bool(rec["scripts"] or rec["styles"]))
    out["hints"] = {"lines": [f"{h['file']}:{h['line']}  {h['what']}" for h in hints], "note": pluginsafety.HINTS_NOTE}
    out["plugin"] = {"id": pid, "name": rec["name"], "version": rec["version"], "api": rec["api"], "python": rec["python"], "provides": rec["provides"],
                     "permissions": rec["permissions"], "profiles": rec["profiles"], "kinds": rec["kinds"], "scripts": rec["scripts"], "styles": rec["styles"], "files": files}
    for lst, what in ((errors, "errors"), (warnings, "warnings")):
        if len(lst) > MAX_MESSAGES:
            extra = len(lst) - MAX_MESSAGES
            del lst[MAX_MESSAGES:]
            lst.append(f"... and more {what} (only the first {MAX_MESSAGES} are shown).")
    out["ok"] = not errors
    out["next"] = ("Zip it, then Settings → Plugins → Add plugin (needs a password login). It arrives switched off; review it, switch it on, restart CardForge."
                   if out["ok"] else "Fix the errors and check again.")
    return out


class _One:
    """Holds the one-check-at-a-time lock for a whole request, upload included (429 when another is running)."""

    def __enter__(self):
        if not _busy.acquire(blocking=False):
            raise HTTPException(429, "Another check is running. Try again in a moment.")

    def __exit__(self, *a):
        _busy.release()


def _run(zip_path: str, stage: str) -> dict:
    return check(zip_path, stage)


# ---------------------------------------------------------------- the routes
@router.get("/api/plugin-dev")
def api_plugin_dev():
    return {
        "what": "Read-only help for writing a CardForge plugin. Nothing here installs or runs a plugin.",
        "start_here": "/api/plugin-dev/guide",
        "api_version": plugins.API_VERSION,
        "endpoints": [
            {"method": "GET", "path": "/api/plugin-dev/guide", "returns": "Markdown guide built from the code"},
            {"method": "GET", "path": "/api/plugin-dev/schema", "returns": "JSON Schema for plugin.json, the zip rules, reserved names"},
            {"method": "GET", "path": "/api/plugin-dev/examples", "returns": "the plugins that ship with CardForge (none at present)"},
            {"method": "GET", "path": "/api/plugin-dev/examples/{id}", "returns": "one shipped plugin's source files"},
            {"method": "POST", "path": "/api/plugin-dev/validate", "body": "a plugin .zip (Content-Type: application/zip)", "needs": "X-CardForge: 1"},
            {"method": "POST", "path": "/api/plugin-dev/validate-files", "body": {"files": {"plugin.json": "text", "plugin.py": "text"}}, "needs": "X-CardForge: 1"},
        ],
        "limits": limits(),
    }


@router.get("/api/plugin-dev/guide")
def api_plugin_dev_guide():
    return PlainTextResponse(guide(), media_type="text/markdown; charset=utf-8")


@router.get("/api/plugin-dev/schema")
def api_plugin_dev_schema():
    return schema()


@router.get("/api/plugin-dev/examples")
def api_plugin_dev_examples():
    return {"examples": _shipped(), "note": "Only plugins that ship with CardForge are listed, never one that was added."}


@router.get("/api/plugin-dev/examples/{pid}")
def api_plugin_dev_example(pid: str):
    files = example_files(pid)
    if files is None:
        raise HTTPException(404, "No such example. GET /api/plugin-dev/examples lists them.")
    return {"id": pid, "files": files}


@router.post("/api/plugin-dev/validate")
async def api_plugin_dev_validate(request: Request):
    """Checks a plugin .zip sent as the raw body. Same size limits and reading as Add plugin; answers 200 with ok false and the problems."""
    raw = request.headers.get("content-length")
    if raw is None:
        raise HTTPException(411, "The upload did not say how big it is, so it was refused.")
    if not raw.strip().isdigit():
        raise HTTPException(400, "The upload's size could not be read, so it was refused.")
    sent = int(raw)
    if sent > plugininstall.MAX_ZIP:
        raise HTTPException(413, f"That file is over {plugininstall._mb(plugininstall.MAX_ZIP)}; a plugin zip may be at most that.")
    with _One():
        return await _validate_upload(request, sent)


async def _validate_upload(request: Request, sent: int) -> dict:
    stage = plugininstall.new_stage()
    try:
        path, size = f"{stage}/upload.zip", 0
        with open(path, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > plugininstall.MAX_ZIP:
                    raise HTTPException(413, f"That file is over {plugininstall._mb(plugininstall.MAX_ZIP)}; a plugin zip may be at most that.")
                if size > sent:
                    raise HTTPException(400, "The upload was bigger than it said, so it was refused.")
                out.write(chunk)
        return await run_in_threadpool(_run, path, stage)
    finally:
        plugininstall.drop(stage)


@router.post("/api/plugin-dev/validate-files")
async def api_plugin_dev_validate_files(request: Request):
    """Checks plugin files sent as JSON ({"files": {"path": "text"}}): they are put in a zip and checked exactly like a zip upload."""
    raw = request.headers.get("content-length", "")
    if not raw.strip().isdigit():
        raise HTTPException(411, "The upload did not say how big it is, so it was refused.")
    if int(raw) > MAX_JSON_BYTES * 2:  # JSON escaping can double the text; checked before any of it is read
        raise HTTPException(413, f"The files together may be at most {plugininstall._mb(MAX_JSON_BYTES)}.")
    with _One():
        return await _validate_json(request)


async def _validate_json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, 'Send JSON: {"files": {"plugin.json": "...", "plugin.py": "..."}}.')
    files = body.get("files") if isinstance(body, dict) else None
    if not isinstance(files, dict) or not files:
        raise HTTPException(400, 'Send {"files": {"plugin.json": "...", "plugin.py": "..."}}.')
    if len(files) > MAX_FILES_JSON:
        raise HTTPException(413, f"At most {MAX_FILES_JSON} files.")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        raise HTTPException(400, "Every file name and every file's text must be a string.")
    if sum(len(v.encode("utf-8")) for v in files.values()) > MAX_JSON_BYTES:
        raise HTTPException(413, f"The files together may be at most {plugininstall._mb(MAX_JSON_BYTES)}.")
    stage = plugininstall.new_stage()
    try:
        path = f"{stage}/upload.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
            for name, text in files.items():
                info = zipfile.ZipInfo(name)
                info.external_attr = 0o100644 << 16
                zf.writestr(info, text)
        return await run_in_threadpool(_run, path, stage)
    finally:
        plugininstall.drop(stage)
