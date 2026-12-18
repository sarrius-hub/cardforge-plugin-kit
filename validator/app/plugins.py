"""Plugins: optional add-ons that live in their own folder, so show- or site-specific code stays out of the core.

A plugin is a folder with a plugin.json, in DATA_DIR/plugins/<id>/ (added by zip in Settings -> Plugins), or in app/plugins/<id>/ (shipped in the image; none at present: the
streaming-site plugins are kept in the repo's external-plugins/ folder, outside the image, and are added like any other plugin).
    plugin.json  {"id": "kebab-case, the same as the folder name", "name": "...", "version": "1.0", "api": 1,
                  "python": "plugin.py" (optional), "scripts": ["x.js"], "styles": ["x.css"] (files under static/),
                  "provides": ["Finds episode pictures on Apple TV."] (plain English, shown in Settings -> Plugins),
                  "changes": [{"version": "1.1", "items": ["a short line"]}] (optional, newest first; shown in Settings -> Plugins and, for every version
                  newer than the installed one, when the plugin is replaced),
                  "profiles": ["card-profile-id"], "kinds": ["poster-kind-id"] (optional: the ids the plugin gives api.card_profile / api.poster_kind;
                  they let a template that names one say which plugin it needs while the plugin is not loaded (off, not reviewed,
                  safe mode, waiting for a restart). Only these lists are used for that; nothing is guessed. "style" is not a kind id.)}
    plugin.py    defines register(api); see PluginAPI for what api offers.
    static/      the front-end files, served at /api/plugins/<id>/static/<file> while the plugin is on.
    assets/      anything else the plugin ships (api.assets_dir).
At start-up every plugin is read, checked and imported as `cardforge_plugins.<id>`. A problem with one plugin (a bad
manifest, a newer api, an error in register) is kept as that plugin's `error`, written to Settings -> Logs, and never stops
start-up or the other plugins (SystemExit and other BaseExceptions from a plugin's code are caught too; a plugin folder that is a link out of
its plugins folder is skipped with a line in Logs). Known limit: a plugin that never returns from import or register() hangs start-up, and that cannot be
guarded safely. On/off lives in DATA_DIR/plugins.json as {id: {"enabled": bool, "trusted_sha256": ..., "trusted_at": ...}}. A plugin that
comes with CardForge is always loaded, no entry = on; its routes, files and hooks check the flag each time they are used, so switching it off
takes effect at once for the server (the front-end files load when the page opens, so the page asks to be reloaded).
An ADDED plugin (DATA_DIR/plugins/<id>/) is held to stricter rules, because its Python runs with CardForge's own access: no entry = OFF, and
while it is off, or not trusted, or CardForge is in safe mode, its python file is never imported (only plugin.json is read). It is imported at
start-up only when all of these hold: not in safe mode (env CARDFORGE_SAFE_MODE=1 or the switch kept as the top-level key "_safe_mode"),
its files' SHA-256 fingerprint is the one recorded when it was added or when it was reviewed ("Review and trust"), and it was switched on.
Switching it on takes effect at the next restart. See pluginsafety.py for the fingerprint, and for the code hints and the declared permissions.
This file reaches main.py only through a lazy `from . import main as M` inside functions (SourceContext.keep / kept do).

Image sources (api.image_source, see PluginAPI.image_source and SourceContext): a plugin adds a place episode pictures come from.
The core builds the show page's picture list, its names, its network table, the paste-a-link panel and Download images from what
plugins declare, and calls a plugin's hooks only while the plugin is on.

Special layouts (api.card_profile) and complete poster designs (api.poster_kind): a plugin can take over how one kind of card
template is drawn, and add a kind of poster template that draws the whole poster itself. The core only dispatches (render.render,
posters.draw, postertemplates); it knows no show, network or service by name. Both are asked only while the plugin is on; a template
that needs a plugin that is off or missing is drawn the plain way (a card) or as a grey placeholder (a poster) with a warning."""
from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import tempfile
import types
import threading
import time

from fastapi import APIRouter, Depends, HTTPException

from . import activitylog, pluginsafety, settings

API_VERSION = 1  # what this CardForge offers a plugin; a plugin that needs a newer one is refused
# Source ids the core owns (Stills, TMDB, TVmaze, video frames, uploads, an image address, the picture cache): no plugin may take one.
CORE_SOURCE_IDS = ("z", "tmdb", "tvmaze", "frame", "upload", "url", "cache")
# Show-setting names the core owns: what GET /api/show/{id} reports, what PUT /api/show/{id} accepts and the other settings it keeps in a show's
# file. A plugin's `fields` may not use one (scripts/test_plugins.py checks this list against the real GET and PUT).
CORE_SHOW_KEYS = frozenset((
    "series", "z_folder", "z_guess", "tv_folder", "tv_auto", "tv_found", "recipe", "templates", "tmdb_id", "tmdb_note", "no_titles", "three_lines",
    "series_word", "season_letters", "series_word_choice", "plugin_notes", "mediux_folder", "plex_title", "kind", "finished", "auto", "auto_scope", "auto_by_scope", "auto_why", "network",
    "network_list", "network_used", "network_rule", "sources", "links", "tip", "preferred_network", "image_source", "image_choices",
    "auto_since", "auto_scope_since", "episodes", "reset_at", "season_title_fonts", "season_title_fonts_on", "tmdb_resolved", "tmdb_info", "logo_spots", "title"))
# What a plugin may say it needs (plugin.json "permissions"), each with the plain line the page shows. Declared by the plugin, not enforced:
# a plugin is Python code with CardForge's own access, so this is only what it says about itself.
PERMISSIONS = {
    "network": "Talks to other sites",
    "data-files": "Reads or writes CardForge's own data folder",
    "media-files": "Reads or writes your TV Shows, Backup or other mounted folders",
    "commands": "Runs programs on the computer",
    "app-settings": "Reads CardForge's connection keys and settings",
    "page": "Adds its own screens in the browser",
}
HERE = os.path.dirname(os.path.abspath(__file__))
RESERVED = ("enabled", "static", "review", "trust", "mark-templates", "replace")  # first path parts under /api/plugins/<id>/ that belong to the core: a plugin's router may not use them
NOT_AN_ID = ("enabled", "static", "sources", "install", "safe-mode")  # first path parts under /api/plugins/ that are not a plugin's: no plugin folder may use one as its id
_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_PART_ID = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)*$")  # a card profile's or poster kind's id (kept in a template's "profile" / "kind")
_lock = threading.Lock()
_plugins: dict = {}  # id -> record (see _record)


def builtin_dir() -> str:
    return os.path.join(HERE, "plugins")


def user_dir() -> str:
    return os.path.join(settings.DATA, "plugins")


def state_file() -> str:
    return os.path.join(settings.DATA, "plugins.json")


# ---------------------------------------------------------------- on / off
_state_kept: list = [None, None]  # [(path, mtime_ns, size, inode), parsed plugins.json] while the file is unchanged
_state_lock = threading.Lock()


def _read_state() -> dict:
    """plugins.json as a dict ({} when it is missing or bad). The parsed file is kept while its path, modified time, size and inode are
    unchanged (it is asked for on every plugin check), so a hand edit is seen at once and every write here drops it (_write_state).
    What is returned is always a copy: callers change it before writing it back, and may never touch the kept one."""
    path = state_file()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, st.st_ino)  # taken before reading: a change meanwhile makes the next call read again
    except OSError:
        return {}
    with _state_lock:
        if _state_kept[0] == key:
            return copy.deepcopy(_state_kept[1])
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    with _state_lock:
        _state_kept[0], _state_kept[1] = key, d
    return copy.deepcopy(d)


def _state_drop() -> None:
    with _state_lock:
        _state_kept[0] = _state_kept[1] = None


SAFE_KEY = "_safe_mode"  # a top-level key of plugins.json; a plugin id can never look like this (_ID has no underscore), so the two never mix


def _is_added(pid: str) -> bool:
    """True for a plugin in DATA_DIR/plugins (not one that comes with CardForge), loaded or not."""
    r = _plugins.get(pid)
    if r is not None:
        return r["where"] == "added"
    return (isinstance(pid, str) and bool(_ID.fullmatch(pid)) and os.path.isfile(os.path.join(user_dir(), pid, "plugin.json"))
            and not os.path.isdir(os.path.join(builtin_dir(), pid)))


def _entry(pid: str) -> dict:
    e = _read_state().get(pid) if isinstance(pid, str) and _ID.fullmatch(pid) else None
    return e if isinstance(e, dict) else {}


def is_enabled(pid: str) -> bool:
    """Checked each time a plugin's route, file or hook is used. A plugin that comes with CardForge: no entry = on. An added one: no entry = off,
    and off for good while CardForge is in safe mode."""
    e = _entry(pid)
    if _is_added(pid):
        return e.get("enabled") is True and not safe_mode()["on"]
    return e.get("enabled") is not False


def safe_mode() -> dict:
    """{"on", "env", "switch"}: safe mode means no added plugin is imported (and none counts as on). env: CARDFORGE_SAFE_MODE=1;
    switch: Settings -> Plugins -> Don't load added plugins (kept in plugins.json)."""
    env = os.environ.get("CARDFORGE_SAFE_MODE", "").strip() == "1"
    sw = _read_state().get(SAFE_KEY) is True
    return {"on": env or sw, "env": env, "switch": sw}


def set_safe_switch(on: bool) -> None:
    with _lock:
        cur = _read_state()
        cur[SAFE_KEY] = bool(on)
        _write_state(cur)


def _check_id(pid: str) -> None:
    if not isinstance(pid, str) or not _ID.fullmatch(pid):
        raise ValueError("not a plugin id")


def trusted_record(pid: str) -> dict:
    """{"sha256", "at"} recorded when the plugin was added or reviewed, or {}."""
    e = _entry(pid)
    return {"sha256": e["trusted_sha256"], "at": e.get("trusted_at", "")} if isinstance(e.get("trusted_sha256"), str) else {}


def trust(pid: str, sha256: str) -> None:
    """Records the fingerprint the plugin is trusted at (when it is added, or after Review and trust). It never switches a plugin on, and one that was on is
    switched off, so changed code is only run after he turns it on again."""
    _check_id(pid)
    with _lock:
        cur = _read_state()
        e = dict(cur[pid]) if isinstance(cur.get(pid), dict) else {}
        e["trusted_sha256"], e["trusted_at"] = sha256, time.strftime("%Y-%m-%d %H:%M:%S")
        if "enabled" in e:
            e["enabled"] = False  # reviewing never leaves a plugin on: it is switched on again on purpose
        cur[pid] = e
        _write_state(cur)


def _write_state(cur: dict) -> None:
    """Writes plugins.json beside itself first, then swaps it in whole. The caller holds _lock."""
    os.makedirs(settings.DATA, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=settings.DATA, prefix="plugins.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _state_drop()
        os.replace(tmp, state_file())
        _state_drop()
    except BaseException:
        _state_drop()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def set_enabled(pid: str, on: bool) -> None:
    _check_id(pid)
    with _lock:
        cur = _read_state()
        e = dict(cur[pid]) if isinstance(cur.get(pid), dict) else {}  # keeps the trust record
        e["enabled"] = bool(on)
        if on:
            e["enabled_once"] = True  # the first-time warning has been shown
        cur[pid] = e
        _write_state(cur)


def replaced(pid: str, sha256: str, old_version: str) -> bool:
    """Plugin Replace (plugininstall.replace) calls this after the new files are in place: in ONE read-modify-write it records the new fingerprint as the
    trusted one, switches the plugin OFF for good (a replaced plugin is never switched on by CardForge), forgets that the first-switch-on warning was shown
    (the code is new), notes when and from which version, and whether the stored switch was on (was_on). Every other key of the entry stays. Answers was_on."""
    _check_id(pid)
    with _lock:
        cur = _read_state()
        e = dict(cur[pid]) if isinstance(cur.get(pid), dict) else {}
        was_on = e.get("enabled") is True  # the stored setting, not whether it was loaded
        e["enabled"] = False
        e.pop("enabled_once", None)
        e["trusted_sha256"], e["trusted_at"] = sha256, time.strftime("%Y-%m-%d %H:%M:%S")
        e["replaced_at"], e["replaced_from"], e["was_on"] = time.strftime("%Y-%m-%d %H:%M:%S"), str(old_version)[:100], was_on
        cur[pid] = e
        _write_state(cur)
    return was_on


def forget(pid: str) -> None:
    """Drops one plugin's entry from plugins.json (when a plugin is removed); every other entry stays as it is. Nothing is written if it has none."""
    _check_id(pid)
    with _lock:
        cur = _read_state()
        if pid in cur:
            del cur[pid]
            _write_state(cur)


def unload(pid: str) -> None:
    """A removed plugin stops counting at once: its sources vanish from the lists and its routes answer 404 (its code stays in memory until the restart)."""
    with _lock:
        _plugins.pop(pid, None)


# ---------------------------------------------------------------- what a plugin is handed
class PluginAPI:
    """What register(api) receives. A plugin keeps to this; it never reaches into main.py."""

    def __init__(self, rec: dict):
        self._rec = rec
        self.id = rec["id"]
        self.dir = rec["dir"]
        self.assets_dir = os.path.join(rec["dir"], "assets")

    @property
    def data_dir(self) -> str:
        """A folder for the plugin's own files, made the first time it is asked for: DATA_DIR/plugins/<id>/ for a plugin that comes with CardForge,
        data/ inside its own folder for an added one (the fingerprint ignores that folder, and Remove deletes it with the plugin)."""
        d = os.path.join(self.dir, "data") if self._rec["where"] == "added" else os.path.join(user_dir(), self.id)
        os.makedirs(d, exist_ok=True)
        return d

    def router(self, router: APIRouter) -> None:
        """Adds routes, reachable at /api/plugins/<id>/... only while the plugin is on."""
        if not isinstance(router, APIRouter):
            raise TypeError("api.router needs a FastAPI APIRouter")
        for route in router.routes:
            first = [x for x in (getattr(route, "path", "") or "").split("/") if x][:1]
            if first and first[0] in RESERVED:
                raise ValueError(f"the route {route.path!r} starts with {first[0]!r}, which CardForge keeps for itself under /api/plugins/<id>/ "
                                 f"(reserved: {', '.join(RESERVED)}); give it another name")
        self._rec["routers"].append(router)

    # what a plugin may borrow from the core, so it never imports sources.py or main.py itself
    @property
    def UA(self) -> dict:
        """The browser-like request headers the core uses when it reads a website."""
        from . import sources
        return dict(sources.UA)

    def cand(self, source: str, path_or_url: str, label: str = "", width: int = 0, height: int = 0, **extra) -> dict:
        """Builds one picture candidate (what a source's stills returns a list of): {"source", "ref", "label", "width", "height"}."""
        from . import sources
        return sources.cand(source, path_or_url, label, width, height, **extra)

    def norm(self, text: str) -> str:
        """A title squashed for comparing (lower-case letters and digits only)."""
        from . import sources
        return sources.norm(text)

    def slugify(self, title: str) -> str:
        """A title as a web address part: lower-case, a year in brackets and apostrophes dropped, other runs of characters one hyphen."""
        from . import sources
        return sources._slugify(title)

    @property
    def lookup_dir(self) -> str:
        """Where a site's episode lists are kept for a day (DATA_DIR/imgcache/lookups, part of the image cache: Clear image cache empties it).
        Put a file under a folder of your own, like `<lookup_dir>/<source id>/<name>.json`; the folder is made when the first file is written."""
        from . import sources
        return sources.lookup_dir()

    @property
    def draw(self):
        """The core's own drawing helpers, the very functions the normal card layout uses (not copies), so a special layout drawn with them looks
        exactly like the core's text. Names and signatures as in render.py (and psdimport.py for psd_text_spec):
          get_font(name, size, warn) -> PIL font          (warn: a list; a font that is not installed adds a plain warning and a stand-in is used)
          cover(img, w, h, crop) -> PIL image             the picture scaled and cropped to fill w x h
          text_block(canvas, spec, lines, baselines, scale, warn, boxes=None, box_id="")   one block of text drawn on canvas
          line_width(text, font, tracking_px, word_px=0, optical="") -> float
          word_gap(spec, size) -> float
          reword_season(text, series=True) -> str         "Season" worded as the show's settings say (series True = Series, "mini" = Miniseries, no number)
          hex_rgb("#RRGGBB") -> (r, g, b)
          glyph_safe(text, font, warn=None) -> str        the text with characters the font lacks swapped out
          font_index(refresh=False) -> dict               the installed fonts
          psd_text_spec(layer) -> dict                    the font, size, tracking and colour of a psd_tools text layer"""
        from . import psdimport, render
        return types.SimpleNamespace(
            get_font=render.get_font, cover=render.cover, text_block=render.text_block, line_width=render.line_width, word_gap=render.word_gap,
            reword_season=render.reword_season, hex_rgb=render.hex_rgb, glyph_safe=render.glyph_safe, font_index=render.font_index,
            psd_text_spec=psdimport._text_spec)

    @property
    def frames(self):
        """Pictures and numbers from an episode's video file (needs ffmpeg, Settings → Optional tools; ctx.video(season, episode) gives the file):
          available() -> bool                       ffmpeg is there
          duration(video) -> seconds
          grab(video, t, width=None) -> file path   one frame at t seconds, a small JPEG when width is given (kept in the image cache) else a
                                                    full size PNG; build a candidate for it with api.cand(id, str(t), label, thumb_path=grab(video, t, 320),
                                                    frame=True, t=t): the core then cuts the chosen frame from the video, as it does for its own
                                                    video frames. Such a candidate is never picked by Download images or Automatic cards.
          gray(video, start, end, fps, width, crop=None) -> numpy uint8 array (n, h, w)
                                                    the frames from start to end (seconds) at fps, greyscale, scaled to width pixels wide;
                                                    crop = (top, bottom) as fractions of the height (0.7, 1.0 = the bottom 30%), applied before scaling.
                                                    A span that would need more than about 200 MB raises ValueError.
        Without ffmpeg, grab / gray / duration raise ffmpegtool.FFmpegMissing (a RuntimeError); test available() first. gray also raises a
        RuntimeError when ffmpeg fails on the file (an unreadable video): never keep that as an "empty" answer."""
        from . import ffmpegtool, sources
        return types.SimpleNamespace(available=ffmpegtool.available, duration=sources.duration, grab=sources.grab, gray=sources.gray_frames)

    @property
    def poster(self):
        """What a poster design needs to know about the core's posters:
          W, H                the poster's size in pixels (1000 x 1500)
          picture_ok(path)    True only for a picture file inside the poster templates folder: the core's own check, which a design must
                              use before it opens any picture path kept in a template's JSON
          templates_dir       the poster templates folder (pictures of one template are in a folder of its name there)"""
        from . import postertemplates as PT
        return _PosterHelpers(PT)

    def image_source(self, id: str, name: str, stills, order: int = 100, networks=(), titles=(), fields=None, url_field=None,
                     find_id=None, on_show=None, uses=None, tip: str = "", links=(), auto_add: bool = True, probe: bool = True,
                     auto_order: int | None = None, relabel=None, note_fields: bool = True, slow: bool = False) -> None:
        """Declares an image source: a place episode pictures come from. It appears in the show page's picture list under `name`
        (with the core-drawn tag "Plugin: <plugin name>"), in Download images and in Automatic cards, and only while the plugin is on.

        id        the source id kept in a show's saved pictures, lower-case letters and digits (never one of CORE_SOURCE_IDS).
        name      what the picture list and Automatic cards call it ("Example TV").
        stills    stills(ctx, season, episode, title) -> list of candidates built with api.cand(id, url, label, width, height), exactly
                  what the sources.py functions return. ctx is a SourceContext; episode is the first episode number, title the
                  Sonarr title. May raise: the core catches it and shows "<name>: <error>" under the pictures.
        order     where it sits in the list: TMDB is 10 and TVmaze 90 (the core's two); the site plugins kept in external-plugins/ use Apple TV 20, HBO Max 30,
                  Paramount+ 40, Stan 50, Channel 4 60, Disney+ 70, BBC 80, CBS 100, a plugin that takes frames from the video 106, Wikisimpsons 110 (a larger number comes later; ties go by id).
        networks  network names it belongs to (case-insensitive part of the name). For a name no row has yet, the network table gets a
                  new row (z, this source, tmdb, tvmaze, frame) carrying `tip` and `links`; for a name a row already has (made by the core or
                  by another plugin) the source is added to that row, before TMDB. A name can also be a dict, for a row that needs more:
                  {"match": "Comedy Central", "tip": the row's own hint (default: the source's tip), "links": (default: the source's),
                   "rank": where the new row sits among the new rows, smaller first (default 0; equal ranks keep the order of the sources),
                   "create": False (only join a row someone else made, never make one; the name still counts as the source's network),
                   "listed": False (the row is made but does not list this source, and the name does not make the show use it)}.
        titles    show-title parts it belongs to (case-insensitive), e.g. ("some show",).
        fields    {settings key: value shown when none is saved}: the show settings the plugin owns. They are in GET /api/show/{id} and
                  accepted by PUT /api/show/{id} while the plugin is on. A url_field's key is one too. A name the core uses itself
                  (CORE_SHOW_KEYS) or another source already has is refused: the plugin is marked failed with a plain message.
        url_field {"key": "apple_url", "label": "Apple TV", "host": regex for the address's host, "ok": regex for its path,
                  "example": "tv.apple.com/…", "site": "tv.apple.com" (optional, shown in the hint), "many": False} - one box of the
                  show settings' "paste a link" panel. host and ok are JavaScript-style regular expressions (ok ignores case).
                  Optional: "nets": which network names the panel's hint ("airs on X: paste the link from <site>") points at this site for,
                  as a list of lower-case parts, "=name" meaning the whole name (default: the source's `networks`); "row": where its saved
                  link is listed among the others and "list": where its label sits in "paste a link from A, B or C" (smaller first, default
                  after every plugin that gives one, in source order).
        find_id   find_id(ctx) -> the show's id on this site, or None. Cheap or kept (ctx.keep): the core asks only when it needs it
                  (stills reads it as ctx.id; a link template `{<source id>}` is filled from it).
        on_show   on_show(ctx) -> {settings key: value} or None, run when the show's page data is read, for filling in a setting from what
                  is already known (ctx.homepage). Keys must be in `fields`; only a value that is new is kept. No web requests.
        uses      uses(ctx) -> bool: should this source be tried for the show? Default: the show's network or title matches, or one of
                  the plugin's settings is filled in.
        note_fields  False: while the plugin is off, a filled-in setting alone does not make the show say "needs the plugin" (no plugin code
                  runs while it is off, so uses() can't be asked; a source whose uses() ignores its settings passes False).
        tip, links  the hint and links of the rows made for `networks` (links may hold {tmdb} and {<source id>} for the show's ids).
        slow      True: the source reads the episode's video or is otherwise slow: the picture list shows the other pictures first and adds these
                  when they are ready (GET .../candidates?part=fast, then ?part=slow). The page asks for the slow part only when a plugin source
                  that is on is slow. A slow source should have auto_add=False when its pictures are not for Download images.
        auto_add  False: Download images does not add the source to a show's order by itself even if it is used.
        auto_order  where Download images puts it among the sources it adds by itself (smaller first, default = order).
        relabel   relabel(cand, width, height) -> the picture's label, called only for a probed source (probe True): first with (0, 0) before
                  the picture is measured, so a label never claims a size nobody checked, then with the real size once it is known.
        probe     False: the source reports its pictures' real sizes, so the core does not measure them again."""
        if not isinstance(id, str) or not re.match(r"^[a-z0-9]+$", id):
            raise ValueError("the source id must be lower-case letters and digits")
        if id in CORE_SOURCE_IDS or any(s["id"] == id for r in _plugins.values() for s in r["image_sources"]) or any(s["id"] == id for s in self._rec["image_sources"]):
            raise ValueError(f"the image source id {id!r} is already taken")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("an image source needs a name")
        if not callable(stills):
            raise TypeError("an image source needs a stills function")
        for what, n in (("order", order), ("auto_order", order if auto_order is None else auto_order)):
            if isinstance(n, bool) or not isinstance(n, int):
                raise TypeError(f"{what} must be a whole number")
        rows = []
        for n in networks:
            e = dict(n) if isinstance(n, dict) else {"match": n}
            if not isinstance(e.get("match"), str) or not e["match"].strip():
                raise ValueError("a network needs a name")
            if isinstance(e.get("rank", 0), bool) or not isinstance(e.get("rank", 0), int):
                raise TypeError("a network's rank must be a whole number")
            rows.append({"match": e["match"], "tip": e.get("tip"), "links": [dict(l) for l in e["links"]] if e.get("links") is not None else None,
                         "rank": e.get("rank", 0), "create": e.get("create", True) is not False, "listed": e.get("listed", True) is not False,
                         "explicit": isinstance(n, dict)})
        for what, fn in (("find_id", find_id), ("on_show", on_show), ("uses", uses), ("relabel", relabel)):
            if fn is not None and not callable(fn):
                raise TypeError(f"{what} must be a function")
        flds = {str(k): v for k, v in (fields or {}).items()}
        uf = None
        if url_field is not None:
            uf = dict(url_field)
            missing = [k for k in ("key", "label", "host", "ok", "example") if not isinstance(uf.get(k), str) or not uf[k]]
            if missing:
                raise ValueError("url_field needs " + ", ".join(missing))
            for k in ("host", "ok"):
                re.compile(uf[k])
            uf["many"] = bool(uf.get("many"))
            if "nets" in uf and (not isinstance(uf["nets"], (list, tuple)) or not all(isinstance(x, str) and x for x in uf["nets"])):
                raise ValueError("url_field nets must be a list of text")
            for k in ("row", "list"):
                if k in uf and (isinstance(uf[k], bool) or not isinstance(uf[k], int)):
                    raise TypeError(f"url_field {k} must be a whole number")
            if "nets" in uf:
                uf["nets"] = list(uf["nets"])
            uf["site"] = str(uf.get("site") or uf["example"].split("/")[0])
            flds.setdefault(uf["key"], "")
        taken = {k: s_["name"] for r in _plugins.values() for s_ in r["image_sources"] for k in s_["fields"]}
        taken.update({k: s_["name"] for s_ in self._rec["image_sources"] for k in s_["fields"]})
        for k in flds:
            if k in CORE_SHOW_KEYS:
                raise ValueError(f"the setting name {k!r} is one CardForge uses itself; pick another")
            if k in taken:
                raise ValueError(f"the setting name {k!r} is already used by the {taken[k]} image source; pick another")
        self._rec["image_sources"].append({
            "id": id, "name": name.strip(), "order": order, "networks": tuple(r["match"] for r in rows if r["listed"]), "rows": rows,
            "auto_order": order if auto_order is None else auto_order, "relabel": relabel, "titles": tuple(str(t) for t in titles),
            "fields": flds, "url_field": uf, "find_id": find_id, "on_show": on_show, "uses": uses, "note_fields": bool(note_fields), "stills": stills, "tip": str(tip),
            "links": tuple(dict(l) for l in links), "auto_add": bool(auto_add), "probe": bool(probe), "slow": bool(slow)})

    # ---- special card layouts and complete poster designs
    def card_profile(self, id: str, detect, render, natural_side=None, font_check: bool = False, layers: bool = True, stamp=None) -> None:
        """Declares a special card layout: a kind of card template this plugin draws itself.

        id          the profile's name, lower-case words joined with - or _ (a template may say `"profile": "<id>"` to name it; that is how the
                    core can tell which plugin a template needs when the plugin is off or missing).
        detect      detect(recipe) -> bool: does this plugin draw this card template? Asked for every card drawn while the plugin is on.
                    An error counts as "no" (one line in Settings -> Logs) and the card is drawn the normal way.
        render      render(recipe, still, ctx, crop, boxes) -> (PIL image, list of warnings): exactly what render.render returns.
                    An error draws the normal layout instead, with a warning.
        natural_side  natural_side(recipe, ctx) -> "left", "right" or None: which side the text sits (None = centred or fixed). Default: None.
        font_check  True: Check font works on these templates. False (default): it is refused with a plain message naming the plugin.
        layers      False: the card editor hides its Layers (the layout ignores a template's pictures) and says so.
        stamp       text, or stamp(recipe) -> text, added to the preview and template-picture keys of the cards this plugin draws, for anything
                    besides the plugin's version that changes how they look. The key of every card no plugin draws is never changed."""
        if not isinstance(id, str) or not _PART_ID.match(id):
            raise ValueError("the card profile id must be lower-case words joined with - or _")
        for what, fn in (("detect", detect), ("render", render)):
            if not callable(fn):
                raise TypeError(f"a card profile needs a {what} function")
        for what, fn in (("natural_side", natural_side),):
            if fn is not None and not callable(fn):
                raise TypeError(f"{what} must be a function")
        if stamp is not None and not (callable(stamp) or isinstance(stamp, str)):
            raise TypeError("stamp must be text or a function")
        if any(p["id"] == id for r in _plugins.values() for p in r["card_profiles"]) or any(p["id"] == id for p in self._rec["card_profiles"]):
            raise ValueError(f"the card profile id {id!r} is already taken")
        self._rec["card_profiles"].append({"id": id, "detect": detect, "render": render, "natural_side": natural_side, "font_check": bool(font_check),
                                           "layers": bool(layers), "stamp": stamp})

    def poster_kind(self, id: str, draw, apply, sample_design, save_design, detect_psd=None, import_psd=None, check=None, json_view=None,
                    fonts=None, can_save_as_template: bool = False) -> None:
        """Declares a kind of poster template that is a complete design: the template draws the whole poster, and the poster editor shows
        this plugin's own panels for it (CFPlugins posterDesign / posterTemplateTab / posterHandles). The kind is kept in the template's
        file as `"kind": "<id>"`; a template of a kind nobody provides (the plugin is off or gone) is drawn as a grey placeholder with a
        warning, and can still be duplicated, renamed, zipped and deleted.

        id          the kind's name, lower-case words joined with - or _ (never "style", the core's own).
        draw        draw(fixed, tpl, warn, boxes) -> RGBA PIL image, 1000 x 1500: the base poster. fixed is what apply() made for this poster, tpl
                    the template as saved, warn a list to add plain warnings to, boxes a dict to fill with {handle name: [x0, y0, x1, y1]} (poster
                    pixels) for parts the editor lets him drag. The core then draws the template's own pictures (Layers) over it.
        apply       apply(tpl, sub, network) -> dict: what this poster needs from the template (JSON). sub is the poster's subject ({"kind":
                    "show"|"season"|..., "season", "title", ...}). The core adds "_plugin", "_name", "_kind" and "_save" to it (names starting with _ are the core's).
        sample_design  sample_design(tpl, d) -> d: the editor's sample poster: d is the design after apply(); add what the editor needs (for
                    example the template's settings in d["fixed"]) and return it.
        save_design save_design(tpl, d): copies what the editor changed (d["fixed"]) into tpl, in place. Raise HTTPException(400, plain message)
                    for a value that can't be saved. The core then saves the template's pictures and writes the file.
        detect_psd, import_psd  both or neither. detect_psd(psd) -> bool for a psd_tools PSDImage; import_psd(psd, out_dir, tpl) fills the
                    new template tpl (a dict the core made: name, source, size, overlays, logos, title, label, canvas, notes) and saves pictures
                    into out_dir; it may return a list of notes. The core sets "kind" and writes the file.
        check       check(t) -> list of plain problems with the template's JSON (the Edit JSON tab refuses to save while there are any).
        json_view   json_view(t) -> t: the JSON the Edit JSON tab shows (every setting written out).
        fonts       fonts(t) -> list of {"font": name, ...} text styles beyond the core's own title, label and extra texts: they count for
                    "fonts to add" and for the font list in a template's zip.
        can_save_as_template  True: "Save as template" on a poster with this design makes an ordinary template from its own title and
                    label styles. False (default): it is refused with a plain message."""
        if not isinstance(id, str) or not _PART_ID.match(id) or id == "style":
            raise ValueError("the poster kind id must be lower-case words joined with - or _, and not \"style\"")
        for what, fn in (("draw", draw), ("apply", apply), ("sample_design", sample_design), ("save_design", save_design)):
            if not callable(fn):
                raise TypeError(f"a poster kind needs a {what} function")
        for what, fn in (("detect_psd", detect_psd), ("import_psd", import_psd), ("check", check), ("json_view", json_view), ("fonts", fonts)):
            if fn is not None and not callable(fn):
                raise TypeError(f"{what} must be a function")
        if (detect_psd is None) != (import_psd is None):
            raise ValueError("detect_psd and import_psd go together: give both or neither")
        if any(k["id"] == id for r in _plugins.values() for k in r["poster_kinds"]) or any(k["id"] == id for k in self._rec["poster_kinds"]):
            raise ValueError(f"the poster kind id {id!r} is already taken")
        self._rec["poster_kinds"].append({"id": id, "draw": draw, "apply": apply, "sample_design": sample_design, "save_design": save_design,
                                          "detect_psd": detect_psd, "import_psd": import_psd, "check": check, "json_view": json_view, "fonts": fonts,
                                          "can_save_as_template": bool(can_save_as_template)})


class _PosterHelpers:
    """api.poster: see PluginAPI.poster."""

    def __init__(self, pt):
        self.W, self.H = pt.W, pt.H
        self.picture_ok = pt.picture_ok
        self._pt = pt

    @property
    def templates_dir(self) -> str:
        return self._pt.tdir()


class SourceContext:
    """What a source's hooks (find_id, on_show, uses, stills) receive: one show, as the show page knows it.
        sid       the show's Sonarr id            source    the source's id
        title     the show's title                series    Sonarr's series dict (tvMazeId, tvdbId, imdbId, ...)
        cfg       the show's settings (read, never change; use keep / the on_show result to remember something)
        network   the network in use, lower-case  homepage  TMDB's homepage address for the show, or ""
        tmdb      the show's TMDB id or None      id        find_id(ctx) once per context (None if the plugin has no find_id)
    keep(name, value) / kept(name): a value remembered in the show's own file (a looked-up id, with its time), so a slow look-up is
    not repeated; names are the plugin's own (use a prefix that is the source id).
    video(season, episode) -> the episode's video file on this machine, or None (no file yet, or the path can't be seen). It reads the
    season's listing (Sonarr's answers are cached for 60 seconds) only when asked; a file that holds several episodes is the same
    file for each of them. Use it with api.frames for a source that takes pictures from the video."""

    def __init__(self, sid: int, source: str, cfg: dict, series: dict, network: str = "", homepage: str = "", tmdb=None):
        self.sid, self.source, self.cfg, self.series = sid, source, cfg, series or {}
        self.title = (series or {}).get("title", "")
        self.network, self.homepage, self.tmdb = (network or "").lower(), homepage or "", tmdb
        self._decl = None
        self._id = self._unset = object()

    @property
    def id(self):
        if self._id is self._unset:
            self._id = call(self._decl, "find_id", self, None) if self._decl else None
        return self._id

    def kept(self, name: str, default=None):
        from . import main as M
        return M.show_cfg(self.sid).get(name, default)

    def keep(self, name: str, value) -> None:
        from . import main as M
        cur = M.show_cfg(self.sid)
        cur[name] = value
        M.save_show_cfg(self.sid, cur)

    def video(self, season: int, episode: int):
        """The episode's video file path, or None. Reads the season's listing (cached by Sonarr's 60 second cache), nothing else."""
        from . import main as M
        hit = None
        for e in M.season_episodes(self.sid, int(season)):
            eps = e.get("episodes") or []
            if eps and eps[0] == episode:
                hit = e
                break
            if episode in eps and hit is None:
                hit = e
        v = (hit or {}).get("video")
        return v if v and os.path.isfile(v) else None


# ---------------------------------------------------------------- reading a plugin
def _record(pid: str, path: str, where: str) -> dict:
    return {"id": pid, "dir": path, "where": where, "name": pid, "version": "", "api": None, "python": "plugin.py", "scripts": [],
            "styles": [], "provides": [], "changes": [], "permissions": None, "profiles": [], "kinds": [], "error": "", "routers": [], "image_sources": [], "card_profiles": [], "poster_kinds": [], "module": None,
            "held": "", "loaded": False}  # held: why an added plugin was not imported ("off", "safe", "unreviewed", "changed"); loaded: it was imported


def _safe_inside(base: str, rel: str) -> str | None:
    """The real path of rel under base, or None when it would leave base (.., an absolute path, a link that points out)."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    root = os.path.realpath(base)
    p = os.path.realpath(os.path.join(root, rel))
    return p if p == root or p.startswith(root + os.sep) else None


def _python_in_unchecked_place(base: str, rel: str) -> bool:
    """True when the python file is, by its name or after links are followed, under data/ or __pycache__/ of the plugin folder: the fingerprint
    and the code scan skip those, so code there would run without ever being reviewed."""
    parts = [p for p in os.path.normpath(rel).split(os.sep) if p]
    if parts and parts[0] in ("data", "__pycache__"):
        return True
    real = _safe_inside(base, rel)
    if real:
        under = os.path.relpath(real, os.path.realpath(base)).split(os.sep)
        if under[0] in ("data", "__pycache__") or "__pycache__" in under:
            return True
    return "__pycache__" in parts


def _str_list(m: dict, key: str, problems: list, suffix: str = "") -> list:
    v = m.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        problems.append(f'"{key}" must be a list of text')
        return []
    if suffix:
        bad = [x for x in v if not x.lower().endswith(suffix)]
        if bad:
            problems.append(f'"{key}" holds {bad[0]!r}, which does not end in {suffix}')
    return [x.strip() for x in v]


def _read_changes(m: dict, problems: list) -> list:
    """plugin.json's optional "changes": [{"version": "1.1", "items": ["a short plain line", ...]}, ...], newest first. Shown in Settings -> Plugins and,
    for every entry newer than the installed version, in the Replace dialog. Each version at most 30 lines of at most 300 characters; at most 100 entries."""
    if "changes" not in m:
        return []
    v, out = m["changes"], []
    ok = isinstance(v, list) and len(v) <= 100
    for e in (v if ok else []):
        ver, items = (e.get("version"), e.get("items")) if isinstance(e, dict) else (None, None)
        if not (isinstance(ver, (str, int, float)) and not isinstance(ver, bool) and str(ver).strip() and isinstance(items, list) and 0 < len(items) <= 30
                and all(isinstance(x, str) and x.strip() and len(x) <= 300 for x in items)):
            ok = False
            break
        out.append({"version": str(ver).strip(), "items": [x.strip() for x in items]})
    if not ok:
        problems.append('"changes" must be a list of {"version": "1.1", "items": ["a short line", ...]}, at most 100 versions with 1 to 30 lines of up to 300 characters')
        return []
    return out


def _read_permissions(m: dict, rec: dict, problems: list) -> None:
    """plugin.json's optional "permissions": a list of names from PERMISSIONS. rec["permissions"] stays None when the plugin doesn't say."""
    if "permissions" not in m:
        return
    v = m["permissions"]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        problems.append('"permissions" must be a list of text')
        return
    unknown = [x for x in v if x not in PERMISSIONS]
    if unknown:
        problems.append(f'"permissions" holds {unknown[0]!r}, which CardForge does not know (it knows: {", ".join(PERMISSIONS)})')
        return
    rec["permissions"] = list(dict.fromkeys(v))


def _read_manifest(rec: dict) -> None:
    """Fills rec from plugin.json; any problem goes into rec['error'] in plain words."""
    pid, path = rec["id"], rec["dir"]
    try:
        with open(os.path.join(path, "plugin.json"), encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError, RecursionError) as ex:  # RecursionError: a deeply nested file
        rec["error"] = f"plugin.json can't be read ({ex.__class__.__name__})."
        return
    if not isinstance(m, dict):
        rec["error"] = "plugin.json must hold one JSON object."
        return
    problems: list = []
    mid = m.get("id")
    if not isinstance(mid, str) or not _ID.fullmatch(mid):
        problems.append('"id" must be lower-case words joined with hyphens, like "apple-tv"')
    elif mid != pid:
        problems.append(f'"id" is {mid!r} but the folder is called {pid!r}; they must match')
    name, version = m.get("name"), m.get("version")
    if isinstance(name, str) and name.strip():
        rec["name"] = name.strip()
    else:
        problems.append('"name" is missing')
    if isinstance(version, (str, int, float)) and not isinstance(version, bool) and str(version).strip():
        rec["version"] = str(version).strip()
    else:
        problems.append('"version" is missing')
    api = m.get("api")
    if isinstance(api, bool) or not isinstance(api, int) or api < 1:
        problems.append('"api" must be a whole number, 1 or more')
    else:
        rec["api"] = api
        if api > API_VERSION:
            rec["error"] = (f"This plugin needs plugin version {api} but this CardForge offers {API_VERSION}. "
                            "Update CardForge to use it.")
            return
    py = m.get("python", "plugin.py")
    if not isinstance(py, str) or _safe_inside(path, py) is None:
        problems.append('"python" must be a file inside the plugin folder')
    elif _python_in_unchecked_place(path, py):
        problems.append('"python" may not be in the data or __pycache__ folder: those are not checked when the plugin is reviewed')
    else:
        rec["python"] = py
    static = os.path.join(path, "static")
    for key, suffix in (("scripts", ".js"), ("styles", ".css")):
        files = _str_list(m, key, problems, suffix)
        for x in files:
            p = _safe_inside(static, x)
            if p is None:
                problems.append(f'"{key}" holds {x!r}, which is not a file under static/')
            elif not os.path.isfile(p):
                problems.append(f'"{key}" lists {x!r} but static/{x} is not there')
        rec[key] = files
    rec["provides"] = _str_list(m, "provides", problems)
    rec["changes"] = _read_changes(m, problems)
    _read_permissions(m, rec, problems)
    for key, field in (("profiles", "profiles"), ("kinds", "kinds")):
        ids = _str_list(m, key, problems)
        bad = [x for x in ids if not _PART_ID.match(x) or (key == "kinds" and x == "style")]
        if bad:
            problems.append(f'"{key}" holds {bad[0]!r}, which is not a valid id (lower-case words joined with - or _{", and not style" if key == "kinds" else ""})')
        else:
            rec[field] = list(dict.fromkeys(ids))
    if problems:
        rec["error"] = "plugin.json: " + "; ".join(problems) + "."


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """Compiles the .py file each time and never looks at __pycache__, so a compiled file put there by hand cannot run in its place."""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


def _import(rec: dict, app) -> None:
    """Imports the plugin's python file and calls register(api); mounts the routers it added."""
    pfile = _safe_inside(rec["dir"], rec["python"])
    if not pfile or not os.path.isfile(pfile):
        raise FileNotFoundError(f"{rec['python']} is not in the plugin folder")
    name = "cardforge_plugins." + rec["id"]
    if rec["where"] == "added":  # source only: a planted __pycache__/*.pyc must never run instead of the plugin.py that was reviewed
        spec = importlib.util.spec_from_file_location(name, pfile, loader=_SourceOnlyLoader(name, pfile))
    else:
        spec = importlib.util.spec_from_file_location(name, pfile)
    if spec is None or spec.loader is None:
        raise ImportError(f"{rec['python']} can't be loaded as Python")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    was = sys.dont_write_bytecode
    if rec["where"] == "added":
        sys.dont_write_bytecode = True  # nothing compiled is left in its folder (the fingerprint counts such files)
    try:
        spec.loader.exec_module(mod)
        reg = getattr(mod, "register", None)
        if not callable(reg):
            raise AttributeError(f"{rec['python']} has no register(api) function")
        reg(PluginAPI(rec))
    except BaseException:
        sys.modules.pop(name, None)
        rec["routers"].clear()
        rec["image_sources"].clear()
        rec["card_profiles"].clear()
        rec["poster_kinds"].clear()
        raise
    finally:
        sys.dont_write_bytecode = was
    rec["module"] = mod
    rec["loaded"] = True
    pid = rec["id"]

    def guard(pid=pid):
        if not is_enabled(pid) or pid not in _plugins:
            raise HTTPException(404, "Not found")

    for r in rec["routers"]:
        app.include_router(r, prefix=f"/api/plugins/{pid}", dependencies=[Depends(guard)])


def _held(rec: dict) -> str:
    """Why an added plugin must NOT be imported at this start, or "" when it may: "safe" (safe mode), "unreviewed" (no fingerprint on record, e.g.
    a folder copied in by hand), "changed" (its files are not what was recorded), "off" (not switched on). Reads the folder; never runs it."""
    pid = rec["id"]
    if safe_mode()["on"]:
        return "safe"
    stored = trusted_record(pid).get("sha256")
    if not stored:
        activitylog.add("errors", f"Plugin {rec['name']} ({pid}) was not loaded: it has not been reviewed yet. Open Settings \u2192 Plugins and choose Review and trust.", "warn")
        return "unreviewed"
    if pluginsafety.fingerprint(rec["dir"], fresh=True) != stored:
        activitylog.add("errors", f"Plugin {rec['name']} ({pid}) was not loaded: its files changed since they were added or last reviewed. Open Settings \u2192 Plugins and choose Review and trust.", "warn")
        return "changed"
    return "" if _entry(pid).get("enabled") is True else "off"


def load_all(app, dirs=None) -> dict:
    """Start-up: find, check and import every plugin. Never raises. dirs is for tests; the app uses its own two folders."""
    with _lock:
        _plugins.clear()
    for base, where in (dirs or [(builtin_dir(), "built in"), (user_dir(), "added")]):
        try:
            names = sorted(n for n in os.listdir(base) if os.path.isfile(os.path.join(base, n, "plugin.json")))
        except OSError:
            continue
        real_base = os.path.realpath(base)
        for pid in names:
            try:
                path = os.path.join(base, pid)
                real = os.path.realpath(path)
                if not real.startswith(real_base + os.sep):  # a link (or a folder reached through one) that leads out of the plugins folder
                    activitylog.add("errors", f"Plugin {pid} was not loaded: its folder in {where} is a link to somewhere outside the plugins folder.", "warn")
                    continue
                if pid in NOT_AN_ID:
                    activitylog.add("errors", f"Plugin {pid} was not loaded: the name {pid!r} is kept by CardForge for its own web addresses; rename the folder and the id in plugin.json.", "warn")
                    continue
                if pid in _plugins:
                    activitylog.add("errors", f"Plugin {pid}: a plugin with this name was already loaded, so the one in {where} was skipped.", "warn")
                    continue
                rec = _record(pid, path, where)
                _read_manifest(rec)
                if not rec["error"] and where == "added":
                    rec["held"] = _held(rec)  # decided before the python file is even opened
                if not rec["error"] and not rec["held"]:
                    try:
                        _import(rec, app)
                    except Exception as ex:  # whatever the plugin does wrong stays with the plugin
                        rec["error"] = f"It could not start: {ex.__class__.__name__}: {ex}"[:500]
                    except BaseException as ex:  # SystemExit, GeneratorExit and the like from the plugin's own code: not a reason to stop start-up
                        if isinstance(ex, KeyboardInterrupt):
                            raise
                        rec["error"] = f"It could not start: {ex.__class__.__name__}: {ex}"[:500]
                if rec["error"]:
                    activitylog.add("errors", f"Plugin {rec['name']} ({pid}) is not working. {rec['error']}", "error")
                with _lock:
                    _plugins[pid] = rec
            except Exception as ex:  # nothing here may stop start-up
                activitylog.add("errors", f"Plugin {pid} could not be read: {ex.__class__.__name__}", "error")
    if dirs is None:
        from . import plugininstall  # lazily: it imports this file
        plugininstall.cleanup_stale()  # what a crash in the middle of adding or removing a plugin left in DATA_DIR
    return _plugins


# ---------------------------------------------------------------- what the rest of CardForge asks
def get(pid: str) -> dict | None:
    return _plugins.get(pid)


def _pending() -> list:
    """Plugin folders in DATA_DIR/plugins that this run did not load (added after start-up): read and checked, never imported."""
    out = []
    base = user_dir()
    try:
        names = sorted(n for n in os.listdir(base) if os.path.isfile(os.path.join(base, n, "plugin.json")))
    except OSError:
        return out
    real_base = os.path.realpath(base)
    for pid in names:
        path = os.path.join(base, pid)
        if pid in _plugins or not os.path.realpath(path).startswith(real_base + os.sep):
            continue
        rec = _record(pid, path, "added")
        _read_manifest(rec)
        out.append(rec)
    return out


_hint_cache: dict = {}


def _safety_fields(r: dict, loaded: bool) -> dict:
    """What Settings -> Plugins shows about an ADDED plugin's safety, worked out from its folder now: the fingerprint, whether it matches the
    record, the code hints, and a status word: failed, unreviewed, changed, safe, restart (on, loads at the next restart), running, off."""
    fp = pluginsafety.fingerprint(r["dir"])
    rec = trusted_record(r["id"])
    e = _entry(r["id"])
    wanted = e.get("enabled") is True
    if r["error"]:
        status = "failed"
    elif not rec:
        status = "unreviewed"
    elif rec["sha256"] != fp:
        status = "changed"
    elif safe_mode()["on"]:
        status = "safe"
    elif wanted:
        status = "running" if loaded else "restart"
    else:
        status = "off"
    key = (os.path.realpath(r["dir"]), fp, tuple(r["permissions"] or ()), r["permissions"] is None, bool(r["scripts"] or r["styles"]))
    if key not in _hint_cache:
        if len(_hint_cache) > 50:
            _hint_cache.clear()
        _hint_cache[key] = pluginsafety.shown(pluginsafety.scan(r["dir"], r["id"], r["permissions"], bool(r["scripts"] or r["styles"])))
    return {"status": status, "wanted": wanted, "fingerprint": fp, "trusted": bool(rec) and rec["sha256"] == fp, "trusted_at": rec.get("at", "") if rec else "",
            "ever_enabled": e.get("enabled_once") is True, "hints": _hint_cache[key]}


def _row(r: dict, loaded: bool) -> dict:
    added = r["where"] == "added"
    row = {"id": r["id"], "name": r["name"], "version": r["version"], "enabled": is_enabled(r["id"]) and (loaded or not added), "failed": bool(r["error"]),
           "error": r["error"], "provides": list(r["provides"]), "changes": [dict(c) for c in r["changes"]], "permissions": r["permissions"],
           "permission_lines": None if r["permissions"] is None else [PERMISSIONS[x] for x in r["permissions"]],
           "scripts": list(r["scripts"]) if loaded or not added else [], "styles": list(r["styles"]) if loaded or not added else [],
           "used_by": [], "has_card_layout": bool(r["card_profiles"]), "installed_pending": False, "removable": added,  # used_by is filled in by info()
           "where": r["where"]}
    if added:
        row.update(_safety_fields(r, loaded))
    else:
        row.update({"status": "failed" if r["error"] else ("running" if row["enabled"] else "off"), "wanted": row["enabled"], "fingerprint": None,
                    "trusted": False, "trusted_at": "", "ever_enabled": True, "hints": None})
    return row


def info() -> list:
    """The list Settings -> Plugins shows (GET /api/plugins). installed_pending: a plugin folder added after start-up, which can only start
    after CardForge restarts; removable: it lives in DATA_DIR/plugins (a built-in one never can be removed). Added plugins also carry
    where, status, wanted (the switch), fingerprint, trusted, trusted_at, ever_enabled and hints; see _safety_fields."""
    used = used_by() if any(r["card_profiles"] or r["poster_kinds"] or r["profiles"] or r["kinds"] for r in list(_plugins.values())) else {}  # the templates each plugin's parts are used by (a file scan, only when a plugin has such parts)
    out = [_row(_plugins[pid], _plugins[pid]["loaded"]) for pid in sorted(_plugins)]
    for row in out:
        row["used_by"] = used.get(row["id"], [])
    pend = _pending()
    if pend and not used and any(r["profiles"] or r["kinds"] for r in pend):
        used = used_by()
    for r in pend:
        row = _row(r, False)
        row["installed_pending"] = True
        row["used_by"] = used.get(row["id"], [])
        out.append(row)
    out.sort(key=lambda d: d["id"])
    return out


def find(pid: str) -> dict | None:
    """A plugin's record, loaded or only found in its folder (an added one that this run did not import); None if there is no such plugin."""
    r = _plugins.get(pid)
    if r is not None:
        return r
    return next((x for x in _pending() if x["id"] == pid), None)


def row(pid: str) -> dict | None:
    """One plugin's row as info() gives it, or None."""
    return next((x for x in info() if x["id"] == pid), None)


# ---------------------------------------------------------------- image sources: what the core asks
def declared(include_off: bool = False) -> list:
    """The image sources plugins declared, in list order (order, then id). Plugins that failed to load never appear; plugins that are off
    only with include_off (each row says enabled, plugin and plugin_name)."""
    out = []
    for pid, r in sorted(_plugins.items()):
        if r["error"]:
            continue
        on = is_enabled(pid)
        if on or include_off:
            out += [dict(s, plugin=pid, plugin_name=r["name"], enabled=on) for s in r["image_sources"]]
    out.sort(key=lambda d: (d["order"], d["id"]))
    return out


def image_sources() -> list:
    """The image sources of plugins that are loaded and on."""
    return declared()


def source_names(core: dict) -> dict:
    """The core's {source id: name} with the names of plugin sources that are on added."""
    return {**core, **{d["id"]: d["name"] for d in declared()}}


def call(decl: dict, hook: str, ctx, default):
    """Runs one of a source's hooks (find_id, on_show, uses) while its plugin is on; a plugin that fails gives the default and a line in
    Settings -> Logs, never an error on the page."""
    fn = decl.get(hook)
    if fn is None or not is_enabled(decl["plugin"]):
        return default
    try:
        return fn(ctx)
    except Exception as ex:
        activitylog.add_once("errors", f"Plugin {decl['plugin_name']}: {hook} failed ({ex.__class__.__name__}: {ex})"[:300], "warn")
        return default


def make_context(decl: dict, sid: int, info: dict, cfg: dict | None = None) -> SourceContext:
    """A SourceContext for a show from GET /api/show/{id}'s answer (info); cfg replaces info as ctx.cfg when given."""
    ser = info.get("series") or {}
    ctx = SourceContext(sid, decl["id"], info if cfg is None else cfg, ser, (info["network_used"] if "network_used" in info else info.get("network") or ser.get("network") or ""),  # "" = None was chosen as the preferred network
                        
                        ser.get("homepage") or "", info.get("tmdb_id"))
    ctx._decl = decl
    return ctx


def matches(decl: dict, cfg: dict, title: str, network: str) -> bool:
    """The declared rules alone (no plugin code runs): the show's network or title fits, or one of the plugin's settings is filled in
    (unless the source said note_fields=False, because its own uses() ignores the settings)."""
    n, t = (network or "").lower(), (title or "").lower()
    return (any(m.lower() in n for m in decl["networks"] if m) or any(m.lower() in t for m in decl["titles"] if m)
            or (decl.get("note_fields", True) and any(cfg.get(k) for k in decl["fields"])))


def uses(decl: dict, ctx: SourceContext) -> bool:
    """Should this source be tried for the show: its own uses(ctx) if it has one, else matches()."""
    if decl.get("uses"):
        return bool(call(decl, "uses", ctx, False))
    return matches(decl, ctx.cfg, ctx.title, ctx.network)


def stills(decl: dict, ctx: SourceContext, season: int, episode: int, title: str) -> list:
    """The source's pictures for one episode (empty while its plugin is off). A plugin's error is raised, for the caller to report."""
    if not is_enabled(decl["plugin"]):
        return []
    return decl["stills"](ctx, season, episode, title) or []


def show_fields(cfg: dict) -> dict:
    """The settings plugins own, as GET /api/show/{id} reports them: {key: saved value or the declared default}."""
    return {k: cfg.get(k, v) for d in declared() for k, v in d["fields"].items()}


def show_field_keys() -> list:
    """The settings keys PUT /api/show/{id} accepts on behalf of plugins that are on."""
    return [k for d in declared() for k in d["fields"]]


def slow_ids() -> tuple:
    """Source ids of plugins (that are on) declared slow=True: the picture list asks for these apart from the others."""
    return tuple(d["id"] for d in declared() if d.get("slow"))


def no_probe() -> tuple:
    """Source ids of plugins whose pictures report their own size."""
    return tuple(d["id"] for d in declared() if not d["probe"])


def learn(sid: int, cfg: dict, info_like: dict) -> dict:
    """Runs every on source's on_show(ctx); returns the settings (declared fields not yet filled in) that should be kept."""
    new: dict = {}
    for d in declared():
        got = call(d, "on_show", make_context(d, sid, info_like, cfg), None)
        if isinstance(got, dict):
            for k, v in got.items():
                if k in d["fields"] and v not in (None, "", False) and not cfg.get(k):
                    new[k] = v
    return new


def notes_for_off(cfg: dict, title: str, network: str) -> list:
    """Plain notes for sources whose plugin is off but whose declared rules say this show would use them."""
    return [f"{d['name']} images need the {d['plugin_name']} plugin; turn it on in Settings \u2192 Plugins"
            for d in declared(True) if not d["enabled"] and matches(d, cfg, title, network)]


def merge_networks(core_rows: list) -> list:
    """The network table: the core's rows plus what plugins that are on declared (see PluginAPI.image_source, networks).
    A name no row has yet becomes a new row (z, tmdb, tvmaze, frame, with the plugin's tip and links) and the new rows sit at the top,
    smallest rank first, equal ranks in the order the plugins' sources come. A row is made by the first plugin that spells it out as a
    dict, else by the first that names it; every plugin that names it lists its source in it, before TMDB, in the order of the sources."""
    rows = [dict(r, sources=list(r.get("sources", [])), links=list(r.get("links", []))) for r in core_rows]
    new: list = []  # [rank, row]
    entries = [(d, e) for d in declared() for e in d["rows"]]

    def find(name):
        return next((r for r in [x[1] for x in new] + rows if r.get("match", "").lower() == name.lower()), None)

    for explicit in (True, False):
        for d, e in entries:
            if e["create"] and e["explicit"] == explicit and find(e["match"]) is None:
                new.append([e["rank"], {"match": e["match"], "sources": ["z", "tmdb", "tvmaze", "frame"], "tip": d["tip"] if e["tip"] is None else e["tip"],
                                        "links": [dict(l) for l in (d["links"] if e["links"] is None else e["links"])]}])
    for d, e in entries:
        row = find(e["match"])
        if row is not None and e["listed"] and d["id"] not in row["sources"]:
            row["sources"].insert(row["sources"].index("tmdb") if "tmdb" in row["sources"] else len(row["sources"]), d["id"])
    new.sort(key=lambda x: x[0])  # stable: equal ranks stay in the order they were made
    return [x[1] for x in new] + rows


def relabeler():
    """relabel(source id, cand, width, height) -> a new label or None, for the sources of plugins that are on (PluginAPI.image_source, relabel)."""
    fns = {d["id"]: (d["relabel"], d) for d in declared() if d.get("relabel")}

    def relabel(source, cand, width, height):
        if source not in fns:
            return None
        fn, d = fns[source]
        try:
            v = fn(cand, width, height)
        except Exception as ex:
            activitylog.add_once("errors", f"Plugin {d['plugin_name']}: relabel failed ({ex.__class__.__name__}: {ex})"[:300], "warn")
            return None
        return v if isinstance(v, str) and v else None
    return relabel


def panel() -> list:
    """What the show page needs from plugins' image sources (GET /api/plugins/sources): only plugins that are on."""
    return [{"id": d["id"], "name": d["name"], "plugin": d["plugin"], "plugin_name": d["plugin_name"], "order": d["order"],
             "networks": list(d["networks"]), "titles": list(d["titles"]), "fields": dict(d["fields"]), "url_field": d["url_field"],
             "tip": d["tip"], "links": [dict(l) for l in d["links"]], "slow": bool(d.get("slow"))} for d in declared()]


def static_file(pid: str, rel: str) -> str | None:
    """The real path of a file under the plugin's static/ folder, or None (unknown, off, failed, outside static/, not a file)."""
    r = _plugins.get(pid)
    if not r or r["error"] or not r["loaded"] or not is_enabled(pid):
        return None
    p = _safe_inside(os.path.join(r["dir"], "static"), rel)
    return p if p and os.path.isfile(p) else None


# ---------------------------------------------------------------- special card layouts: what the core asks
def _live(attr: str):
    """(plugin id, record, declaration) for each declaration of `attr` ("card_profiles" / "poster_kinds") of plugins that work and are on."""
    out = []
    for pid, r in sorted(list(_plugins.items())):
        if r["error"] or not r[attr] or not is_enabled(pid):
            continue
        out += [(pid, r, d) for d in r[attr]]
    return out


def hook_failed(who: str, what: str, ex: Exception) -> None:
    activitylog.add_once("errors", f"Plugin {who}: {what} failed ({ex.__class__.__name__}: {ex})"[:300], "warn")


def has_card_profiles() -> bool:
    """Is any card layout declared at all (cheap: lets the core skip all of this for everyone without one)?"""
    return any(r["card_profiles"] for r in list(_plugins.values()))


def card_profile_for(recipe) -> dict | None:
    """The special layout (declaration plus plugin, plugin_name, version) of an enabled plugin that draws this card template, or None.
    A plugin's detect that fails counts as "no" and leaves a line in Settings -> Logs."""
    if not isinstance(recipe, dict) or not has_card_profiles():
        return None
    for pid, r, d in _live("card_profiles"):
        try:
            if d["detect"](recipe):
                return dict(d, plugin=pid, plugin_name=r["name"], version=r["version"])
        except Exception as ex:
            hook_failed(r["name"], "detecting its card layout", ex)
    return None


def card_stamp(recipe) -> str:
    """Added to the preview and template-picture keys of a card template an enabled plugin draws: its id and version (and the plugin's
    own stamp). The EMPTY string for every template no plugin draws, so those keys stay exactly as they were."""
    p = card_profile_for(recipe)
    if p is None:
        return ""
    extra = p.get("stamp")
    if callable(extra):
        try:
            extra = extra(recipe)
        except Exception as ex:
            hook_failed(p["plugin_name"], "its card key stamp", ex)
            extra = ""
    return f"{p['plugin']}@{p['version']}" + (f"+{extra}" if extra else "")


def card_plugin(recipe) -> dict | None:
    """Which plugin a card template belongs to, for badges and the editor: {"id", "name", "state": "on" | "off" | "missing", "layers", "font_check"}.
    "on": an enabled plugin draws it. A template that names a profile (`"profile": "<id>"`) no enabled plugin draws is "off" (the plugin is
    there but switched off) or "missing" (no plugin has that profile): it is drawn the normal way. None: a plain template."""
    p = card_profile_for(recipe)
    if p is not None:
        return {"id": p["plugin"], "name": p["plugin_name"], "state": "on", "layers": p["layers"], "font_check": p["font_check"]}
    want = recipe.get("profile") if isinstance(recipe, dict) else None
    if not isinstance(want, str) or not want:
        return None
    for pid, r in list(_plugins.items()):
        if any(d["id"] == want for d in r["card_profiles"]):
            # the plugin is here: off (so drawn the normal way), or on but its detect didn't claim this template (nothing to say then)
            return None if is_enabled(pid) and not r["error"] else {"id": pid, "name": r["name"], "state": "off", "layers": True, "font_check": True}
    r = _declared_in_manifest("profiles", want)  # an added plugin that is on disk but was not loaded (off, not reviewed, safe mode, waiting for a restart)
    if r is not None:
        return {"id": r["id"], "name": r["name"], "state": "off", "layers": True, "font_check": True, "not_loaded": True}
    return {"id": want, "name": want, "state": "missing", "layers": True, "font_check": True}


def _declared_in_manifest(field: str, want: str) -> dict | None:
    """The record of a plugin that is on disk and says in its plugin.json (`profiles` / `kinds`) that it provides this card profile / poster kind,
    even though it was not imported. Only what the manifest declares counts; None when no plugin does."""
    for r in [*list(_plugins.values()), *_pending()]:
        if want in r.get(field, ()):
            return r
    return None


NEEDS_POSTER_PREFIX = "This poster template needs the "
NEEDS_PREFIX = "This template needs the "  # a card warning that starts like this means: the template's plugin is off, not loaded or not installed


def needs_text(what: str, plugin: dict) -> str:
    """The plain sentence for something (a card template, a poster template) that needs a plugin that is off, not loaded or missing. The same
    words everywhere: the card editor, Save, Automatic cards and the poster editor. A plugin nobody declares is named by its id."""
    return f"This {what} needs the {plugin['name']} plugin. Add it in Settings \u2192 Plugins, switch it on and restart CardForge."


def card_block(recipe) -> str:
    """"" for a card template that can be drawn and saved; else the sentence (NEEDS_PREFIX...) saying its plugin is off, not loaded or missing."""
    pl = card_plugin(recipe) if isinstance(recipe, dict) and recipe.get("profile") else None
    return needs_text("template", pl) if pl and pl["state"] != "on" else ""


def render_card(recipe, still, ctx, crop, boxes, plain):
    """Draws a card: with the special layout of an enabled plugin when one claims the template, else with plain(). A layout that fails
    draws the plain way plus a warning; a template that needs a plugin that is off or missing is drawn the plain way plus a note."""
    p = card_profile_for(recipe)
    if p is not None:
        try:
            img, warn = p["render"](recipe, still, ctx, crop, boxes)
            return img, list(warn or [])
        except Exception as ex:
            hook_failed(p["plugin_name"], "drawing its card layout", ex)
            img, warn = plain()
            return img, [*warn, f"The {p['plugin_name']} plugin couldn't draw this layout ({ex.__class__.__name__}): drawn with the normal layout instead."]
    img, warn = plain()
    block = card_block(recipe)
    if block:
        warn = [*warn, block]
    if down_plugins() and DOWN_CARDS not in warn:  # any card: a template made for a layout of a plugin that isn't running can't be told from a plain one
        warn = [*warn, DOWN_CARDS]
    return img, warn


def card_natural_side(recipe, ctx):
    """(claimed, side): claimed is True when an enabled plugin's layout draws the template; side is what its natural_side says (None without one)."""
    p = card_profile_for(recipe)
    if p is None:
        return False, None
    if p["natural_side"] is None:
        return True, None
    try:
        v = p["natural_side"](recipe, ctx)
    except Exception as ex:
        hook_failed(p["plugin_name"], "its text side", ex)
        return True, None
    return True, v if v in ("left", "right") else None


# ---------------------------------------------------------------- complete poster designs: what the core asks
def poster_kind_decl(kind) -> dict | None:
    """The declaration of a poster kind in any plugin that has one, on or off (plus plugin, plugin_name, version, enabled), or None."""
    if not isinstance(kind, str) or not kind:
        return None
    for pid, r in sorted(list(_plugins.items())):
        for d in r["poster_kinds"]:
            if d["id"] == kind:
                return dict(d, plugin=pid, plugin_name=r["name"], version=r["version"], enabled=(not r["error"]) and is_enabled(pid))
    return None


def poster_kind_on(kind) -> dict | None:
    """The declaration of a poster kind whose plugin works and is on, or None (an ordinary "style" template, or a plugin that is off or gone)."""
    d = poster_kind_decl(kind)
    return d if d and d["enabled"] else None


def is_plugin_kind(kind) -> bool:
    return isinstance(kind, str) and kind not in ("", "style")


def poster_plugin(t) -> dict | None:
    """Which plugin a poster template belongs to, for badges: {"id", "name", "state": "on" | "off" | "missing"}; None for an ordinary template."""
    kind = t.get("kind") if isinstance(t, dict) else None
    if not is_plugin_kind(kind):
        return None
    d = poster_kind_decl(kind)
    if d is None:
        r = _declared_in_manifest("kinds", kind)
        if r is not None:
            return {"id": r["id"], "name": r["name"], "state": "off", "not_loaded": True}
        return {"id": kind, "name": kind, "state": "missing"}
    return {"id": d["plugin"], "name": d["plugin_name"], "state": "on" if d["enabled"] else "off"}


def kind_stamp(kind) -> str:
    """Added to a poster template's picture key: "" for an ordinary template; the plugin's id and version for a kind that is on, "off" for a
    plugin kind that isn't (it draws as a placeholder then)."""
    if not is_plugin_kind(kind):
        return ""
    d = poster_kind_decl(kind)
    if d is None or not d["enabled"]:
        return "off:" + str(kind)
    return f"{d['plugin']}@{d['version']}"


def psd_kind_for(psd) -> dict | None:
    """The poster kind of an enabled plugin that recognises this Photoshop file (detect_psd), or None."""
    for pid, r, d in _live("poster_kinds"):
        if d["detect_psd"] is None:
            continue
        try:
            if d["detect_psd"](psd):
                return dict(d, plugin=pid, plugin_name=r["name"], version=r["version"], enabled=True)
        except Exception as ex:
            hook_failed(r["name"], "recognising a poster PSD", ex)
    return None


def kind_fonts(t) -> list:
    """The extra text styles (each with a "font") a plugin's kind says a poster template has; [] for a kind that is off or has none."""
    d = poster_kind_on(t.get("kind")) if isinstance(t, dict) else None
    if not d or d["fonts"] is None:
        return []
    try:
        return [x for x in (d["fonts"](t) or []) if isinstance(x, dict) and x.get("font")]
    except Exception as ex:
        hook_failed(d["plugin_name"], "listing a template's fonts", ex)
        return []


# ---------------------------------------------------------------- which templates a plugin is used by
def _template_rows() -> list:
    """(kind "card" | "poster", name, the template's JSON) for every template file, for the Settings -> Plugins list and the template badges.
    Only worth reading when some plugin declared a layout or a poster kind, or a template names a profile."""
    from . import main as M, postertemplates as PT
    out = []
    for kind, folder in (("card", M.recipe_dir()), ("poster", PT.tdir())):
        try:
            names = sorted(f for f in os.listdir(folder) if f.endswith(".json"))
        except OSError:
            continue
        for f in names:
            try:
                with open(os.path.join(folder, f), "rb") as fh:
                    raw = fh.read()
                if kind == "card" and b'"profile"' not in raw and not has_card_profiles():
                    continue
                if kind == "poster" and b'"kind"' not in raw:
                    continue
                t = json.loads(raw)
            except (OSError, ValueError):
                continue
            if isinstance(t, dict):
                out.append((kind, str(t.get("name") or f[:-5]) if kind == "poster" else f[:-5], t))
    return out


def template_plugins() -> dict:
    """{"cards": {template name: plugin}, "posters": {template name: plugin}} for every template that needs a plugin (see card_plugin and
    poster_plugin): what the Design lists and the two template editors show as "Uses the <name> plugin"."""
    out: dict = {"cards": {}, "posters": {}}
    for kind, name, t in _template_rows():
        pl = card_plugin(t) if kind == "card" else poster_plugin(t)
        if pl:
            out["cards" if kind == "card" else "posters"][name] = pl
    return out


def used_by() -> dict:
    """{plugin id: [{"kind": "card" | "poster", "name": template name}]}: the templates each plugin's layouts and poster kinds are used by
    (counted while the plugin is off too: by what the template says it needs)."""
    out: dict = {}
    found = template_plugins()
    for pl_kind, key in (("card", "cards"), ("poster", "posters")):
        for name, pl in found[key].items():
            out.setdefault(pl["id"], []).append({"kind": pl_kind, "name": name})
    return out


# ---------------------------------------------------------------- a plugin that draws card layouts is installed but not running
DOWN_CARDS = "A plugin that draws special card layouts is not running, so cards made with its layouts are drawn plain. Check Settings \u2192 Plugins."
DOWN_AUTO = "A plugin that draws card layouts is installed but not running, so Automatic cards are paused. Check Settings \u2192 Plugins."
_down_cache: dict = {"sig": None, "value": []}


def _down_sig():
    def mt(p):
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return 0
    return (int(time.time() // 30), mt(user_dir()), mt(state_file()), os.environ.get("CARDFORGE_SAFE_MODE", ""), tuple(
        (pid, bool(r["loaded"]), bool(r["error"]), is_enabled(pid)) for pid, r in sorted(list(_plugins.items()))))


def down_plugins() -> list:
    """[{"id", "name"}] of installed plugins (built in or added, found by their plugin.json, so a plugin that was never imported counts) that declare
    card `profiles` but are not running now: off, not reviewed or changed, safe mode, waiting for a restart or failing. [] for everyone who has no
    such plugin or whose plugin is running (so nothing below changes anything for them). Kept until the plugins folder, plugins.json or a plugin's
    state changes."""
    sig = _down_sig()
    if _down_cache["sig"] == sig:
        return _down_cache["value"]
    out = []
    for r in [*list(_plugins.values()), *_pending()]:
        if not r.get("profiles"):
            continue
        running = _plugins.get(r["id"]) is r and r["loaded"] and not r["error"] and is_enabled(r["id"])
        if not running:
            out.append({"id": r["id"], "name": r["name"]})
    out.sort(key=lambda d: d["id"])
    _down_cache.update(sig=sig, value=out)
    return out


def down_stamp() -> str:
    """"" unless down_plugins() is not empty; then "down:<ids>". Added to card keys so a preview drawn while a plugin was running is drawn again
    (plain) while it is not, and the preview shows what would be saved."""
    d = down_plugins()
    return "down:" + ",".join(x["id"] for x in d) if d else ""


# ---------------------------------------------------------------- marking the card templates a plugin draws
def templates_to_mark(pid: str) -> list:
    """[(file name, profile id)] of the card templates (recipe files with no "profile" key yet) that an enabled plugin's card layout claims.
    Raises ValueError (plain words) when the plugin is not on, or has no card layout."""
    r = _plugins.get(pid)
    if r is None or r["error"] or not is_enabled(pid):
        raise ValueError("Switch that plugin on (and restart CardForge) first: it is only asked while it is loaded and on.")
    if not r["card_profiles"]:
        raise ValueError("That plugin has no card layout, so there is nothing to mark.")
    from . import main as M
    folder, out = M.recipe_dir(), []
    for f in sorted(os.listdir(folder)):
        if not f.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, f), encoding="utf-8") as fh:
                t = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(t, dict) or "profile" in t:
            continue
        for d in r["card_profiles"]:
            try:
                if d["detect"](t):
                    out.append((f, d["id"]))
                    break
            except Exception as ex:
                hook_failed(r["name"], "detecting its card layout", ex)
    return out


def mark_templates(pid: str, names) -> dict:
    """Writes `"profile": "<id>"` into the card templates named in `names` (the ones the dialog showed) that the plugin's layout still claims and
    that have none yet, after copying every file it will change to DATA_DIR/backups/marked-<plugin id>-<date and time>[-n]/recipes/ (a folder that
    already exists is never reused, and nothing there is ever removed by CardForge). Only called from the button in Settings -> Plugins after he
    agreed, never at start-up. Answers {"marked": n, "names": [...], "backup": folder or None}."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("Say which templates to mark.")
    want = {n + ".json" for n in names}
    todo = [(f, prof) for f, prof in templates_to_mark(pid) if f in want]
    if not todo:
        return {"marked": 0, "names": [], "backup": None}
    import shutil
    from . import main as M, settings, templatestore
    folder = M.recipe_dir()
    base = f"marked-{pid}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    root = os.path.join(settings.DATA, "backups")
    os.makedirs(root, exist_ok=True)
    n = 0
    while True:  # a name that exists is never reused: the next free suffix
        name = base if n == 0 else f"{base}-{n}"
        back = os.path.join(root, name)
        try:
            os.mkdir(back)
            break
        except FileExistsError:
            n += 1
    os.makedirs(os.path.join(back, "recipes"))
    for f, _ in todo:  # every copy first: if one fails nothing has been changed
        shutil.copy2(os.path.join(folder, f), os.path.join(back, "recipes", f))
    for f, prof in todo:
        path = os.path.join(folder, f)
        with open(path, encoding="utf-8") as fh:
            t = json.load(fh)
        t["profile"] = prof
        M.write_json(path, t)
        templatestore.backup_soon(M.CARDS, f[:-5])  # the same refresh of each show's Backup copy as a save in the card editor
    return {"marked": len(todo), "names": [f[:-5] for f, _ in todo], "backup": f"backups/{name}"}
