# Writing a CardForge plugin

CardForge makes TV episode title cards and posters. A plugin adds to it without touching its core: a new place episode pictures come from (an *image source*), a special card layout (a *card profile*), a complete poster design (a *poster kind*), extra routes, and optionally its own screens in the browser. This guide is built from the running code, so it matches this version of CardForge (plugin API version **1**). Where this guide and a validator message differ, trust the validator.

## How to work

1. Write `plugin.json` and `plugin.py` (and `static/` files if it needs screens).
2. Check them with the validator in this repo: `python3 validator/check_plugin.py <folder or .zip>` (add `--json` for a machine-readable answer). A running CardForge also offers the same check at `POST /api/plugin-dev/validate`, but you do not need one. The check reads the files only; it never runs them.
3. Zip it and give it to the person to add in CardForge: Settings → Plugins → Add plugin. They must be logged in with a password; the plugin arrives **switched off**, they review it (Review and trust), switch it on, then restart CardForge.

## The folder

```
<id>/                 the folder (or put these straight at the top of the zip)
  plugin.json        required
  plugin.py          defines register(api) (the name can be changed with "python")
  static/            front-end files listed in plugin.json scripts / styles
  assets/            anything else it ships (api.assets_dir)
```

`plugin.json` (full JSON Schema: `GET /api/plugin-dev/schema`):

- `id` (required): lower-case words joined with hyphens; must be the folder's name. Not one of: enabled, static, sources, install, safe-mode; not the id of a shipped or already added plugin.
- `name` (required): shown in Settings → Plugins
- `version` (required): any non-empty text or number
- `api` (required): the plugin API version it needs; this CardForge offers 1, a larger number is refused
- `python`: the file that defines register(api); inside the plugin folder, not under data/ or __pycache__/
- `scripts`: front-end .js files under static/ (served at /api/plugins/<id>/static/<file> while the plugin is on)
- `styles`: front-end .css files under static/
- `provides`: plain English lines shown in Settings → Plugins, e.g. 'Finds episode pictures on Apple TV.'
- `changes`: optional, newest first: what each version changed, one short line each. Shown in Settings → Plugins and, for every version newer than the installed one, in the Replace dialog
- `permissions`: what the plugin says it needs. Declared, not enforced. network: Talks to other sites; data-files: Reads or writes CardForge's own data folder; media-files: Reads or writes your TV Shows, Backup or other mounted folders; commands: Runs programs on the computer; app-settings: Reads CardForge's connection keys and settings; page: Adds its own screens in the browser
- `profiles`: the ids it gives api.card_profile, so a template that names one can say which plugin it needs while the plugin is not loaded
- `kinds`: the ids it gives api.poster_kind (never 'style')

Permissions are the names `network`, `data-files`, `media-files`, `commands`, `app-settings`, `page`. They are what the plugin says about itself, **not enforced**: a plugin is Python code with CardForge's own access. Declare what it really does (`network` for web requests, `data-files` for `api.data_dir` / `api.lookup_dir`, `page` if it has scripts or styles). The review shows a code scan whose hints are compared with the declared list.

## Rules

- A plugin never imports CardForge's own modules (`app.*`); everything it may borrow is on `api`. It may import packages installed in CardForge's image (the image-source plugins made so far use `httpx`).
- `register(api)` runs once at start-up. A bad manifest, a newer `api` number, or an error in `register` marks the plugin as failed with that message; it never stops CardForge.
- A plugin's hooks, routes and files only work while it is switched on.
- Routes added with `api.router(APIRouter)` appear at `/api/plugins/<id>/...`. A route may not start with: enabled, static, review, trust, mark-templates, replace.
- The folder id may not be: enabled, static, sources, install, safe-mode, nor the id of a plugin that ships with CardForge or is already added.
- An image source id is lower-case letters and digits and may not be one of z, tmdb, tvmaze, frame, upload, url, cache. A show setting name a plugin owns (`fields`, a `url_field` key) may not be one the core uses, nor one another source declared. Core names: `auto`, `auto_by_scope`, `auto_scope`, `auto_scope_since`, `auto_since`, `auto_why`, `episodes`, `finished`, `image_choices`, `image_source`, `kind`, `links`, `logo_spots`, `mediux_folder`, `network`, `network_list`, `network_rule`, `network_used`, `no_titles`, `plex_title`, `plugin_notes`, `preferred_network`, `recipe`, `reset_at`, `season_letters`, `season_title_fonts`, `season_title_fonts_on`, `series`, `series_word`, `series_word_choice`, `sources`, `templates`, `three_lines`, `tip`, `title`, `tmdb_id`, `tmdb_info`, `tmdb_note`, `tmdb_resolved`, `tv_auto`, `tv_folder`, `tv_found`, `z_folder`, `z_guess`.
- Show- or site-specific code belongs in a plugin, never in the core.
- An added plugin keeps its own files in `api.data_dir`; do not put a `data/` folder, compiled Python or `__pycache__` in the zip.
- Zip limits: 20 MB zip, 60 MB unpacked, at most 500 entries, forward slashes only, no links, no password.

## What `api` offers (`register(api)`)

Names: `api.UA`, `api.assets_dir`, `api.cand`, `api.card_profile`, `api.data_dir`, `api.dir`, `api.draw`, `api.frames`, `api.id`, `api.image_source`, `api.lookup_dir`, `api.norm`, `api.poster`, `api.poster_kind`, `api.router`, `api.slugify`.

### `api.router(router: 'APIRouter') -> 'None'`

```
Adds routes, reachable at /api/plugins/<id>/... only while the plugin is on.
```

### `api.image_source(id: 'str', name: 'str', stills, order: 'int' = 100, networks=(), titles=(), fields=None, url_field=None, find_id=None, on_show=None, uses=None, tip: 'str' = '', links=(), auto_add: 'bool' = True, probe: 'bool' = True, auto_order: 'int | None' = None, relabel=None, note_fields: 'bool' = True, slow: 'bool' = False) -> 'None'`

```
Declares an image source: a place episode pictures come from. It appears in the show page's picture list under `name`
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
probe     False: the source reports its pictures' real sizes, so the core does not measure them again.
```

### `api.card_profile(id: 'str', detect, render, natural_side=None, font_check: 'bool' = False, layers: 'bool' = True, stamp=None) -> 'None'`

```
Declares a special card layout: a kind of card template this plugin draws itself.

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
            besides the plugin's version that changes how they look. The key of every card no plugin draws is never changed.
```

### `api.poster_kind(id: 'str', draw, apply, sample_design, save_design, detect_psd=None, import_psd=None, check=None, json_view=None, fonts=None, can_save_as_template: 'bool' = False) -> 'None'`

```
Declares a kind of poster template that is a complete design: the template draws the whole poster, and the poster editor shows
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
            label styles. False (default): it is refused with a plain message.
```

### `api.UA`

```
The browser-like request headers the core uses when it reads a website.
```

### `api.cand`(source: 'str', path_or_url: 'str', label: 'str' = '', width: 'int' = 0, height: 'int' = 0, **extra) -> 'dict'

```
Builds one picture candidate (what a source's stills returns a list of): {"source", "ref", "label", "width", "height"}.
```

### `api.norm`(text: 'str') -> 'str'

```
A title squashed for comparing (lower-case letters and digits only).
```

### `api.slugify`(title: 'str') -> 'str'

```
A title as a web address part: lower-case, a year in brackets and apostrophes dropped, other runs of characters one hyphen.
```

### `api.lookup_dir`

```
Where a site's episode lists are kept for a day (DATA_DIR/imgcache/lookups, part of the image cache: Clear image cache empties it).
Put a file under a folder of your own, like `<lookup_dir>/<source id>/<name>.json`; the folder is made when the first file is written.
```

### `api.data_dir`

```
A folder for the plugin's own files, made the first time it is asked for: DATA_DIR/plugins/<id>/ for a plugin that comes with CardForge,
data/ inside its own folder for an added one (the fingerprint ignores that folder, and Remove deletes it with the plugin).
```

### `api.draw` (for card layouts and poster designs)

Members: `cover`, `font_index`, `get_font`, `glyph_safe`, `hex_rgb`, `line_width`, `psd_text_spec`, `reword_season`, `text_block`, `word_gap`.

```
The core's own drawing helpers, the very functions the normal card layout uses (not copies), so a special layout drawn with them looks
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
  psd_text_spec(layer) -> dict                    the font, size, tracking and colour of a psd_tools text layer
```

### `api.frames` (pictures from an episode's video, with `ctx.video(season, episode)`)

Members: `available`, `duration`, `grab`, `gray`.

```
Pictures and numbers from an episode's video file (needs ffmpeg, Settings → Optional tools; ctx.video(season, episode) gives the file):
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
RuntimeError when ffmpeg fails on the file (an unreadable video): never keep that as an "empty" answer.
```

### `api.poster`

```
What a poster design needs to know about the core's posters:
W, H                the poster's size in pixels (1000 x 1500)
picture_ok(path)    True only for a picture file inside the poster templates folder: the core's own check, which a design must
                    use before it opens any picture path kept in a template's JSON
templates_dir       the poster templates folder (pictures of one template are in a folder of its name there)
```

### `ctx` (what an image source's hooks receive)

```
What a source's hooks (find_id, on_show, uses, stills) receive: one show, as the show page knows it.
    sid       the show's Sonarr id            source    the source's id
    title     the show's title                series    Sonarr's series dict (tvMazeId, tvdbId, imdbId, ...)
    cfg       the show's settings (read, never change; use keep / the on_show result to remember something)
    network   the network in use, lower-case  homepage  TMDB's homepage address for the show, or ""
    tmdb      the show's TMDB id or None      id        find_id(ctx) once per context (None if the plugin has no find_id)
keep(name, value) / kept(name): a value remembered in the show's own file (a looked-up id, with its time), so a slow look-up is
not repeated; names are the plugin's own (use a prefix that is the source id).
video(season, episode) -> the episode's video file on this machine, or None (no file yet, or the path can't be seen). It reads the
season's listing (Sonarr's answers are cached for 60 seconds) only when asked; a file that holds several episodes is the same
file for each of them. Use it with api.frames for a source that takes pictures from the video.
```

## Front end (optional)

Files listed in `scripts` / `styles` load when the page opens, while the plugin is on. This is the comment block at the top of CardForge's `plugins.js`, as it stands:

```
Front end for plugins (app/plugins.py on the server). A plugin's script files load at page start, before the first page opens
(boot.js waits for loadPlugins(), at most about 2 seconds), and call CFPlugins.register(id, spec) while they load.

  CFPlugins.register('apple-tv', {
    settingsSection: {id: 'main', title: 'Apple TV', icon: 'link', note: 'short line', body: () => element or Promise<element>},
    designTab:       {id: 'main', title: 'Apple TV', render: () => element or Promise<element>},
  });

Either part is optional. The core wraps every contributed title with pluginTag() ("Plugin: <name>") so it is always clear what
comes from a plugin. A section is reached at #/settings/x_<plugin>_<id>, a design tab at #/design/x_<plugin>_<id>
(hyphens become underscores). An error inside a plugin's script or body is shown on its own page and never breaks CardForge.
CFPlugins.list() gives the server's rows (id, name, version, enabled, failed, error, provides, scripts, styles, used_by) plus
loadError (what went wrong loading its files, '' if nothing); an ADDED plugin's row (where: 'added') also says status (off, restart, running, safe,
unreviewed, changed, failed), wanted (its switch), fingerprint, permissions and hints: only a plugin that is running has its files loaded.
CFPlugins.tag(name) is pluginTag(name).
CFPlugins.sources() gives what is known of the image sources of the plugins that are on; await CFPlugins.loadSources() when they are needed (GET /api/plugins/sources: id, name, plugin, plugin_name, order,
networks, titles, fields, url_field, tip, links); the show page builds its paste-a-link panel from their url_field, and
CFPlugins.sourceTag(id) is the "Plugin: <name>" tag for a picture from such a source (null for any other source).
Front-end files load when the page opens: after a plugin is switched on or off the page needs a reload.

Special card layouts and complete poster designs (the server side is api.card_profile / api.poster_kind). A plugin that has them may also give:
  posterDesign(ctx)       -> {note: 'one line under the poster', body: () => [elements], when?: () => bool}   the Design tab of a poster template
                             whose kind this plugin provides (a complete design). The core adds a heading with the "Plugin: <name>" tag and puts the
                             tag on every heading (.sec) inside the body; Art, Title and Gradient & label say "Not available with the <name> layout (plugin)".
  posterTemplateTab(ctx)  -> element or [elements]   what the Template tab of a poster shows besides the template list, when the poster's design is
                             this plugin's complete design (for example a version or a colour for this one poster).
  posterHandles           -> {<name a draw reported in boxes>: {title: 'Drag to move X', start(ctx) -> [x, y], move(ctx, x, y)}}   parts of the poster the
                             editor lets him drag. x and y are poster pixels (1000 x 1500); start gives where the part is now, move is given where
                             the pointer put it (kept inside the poster) and changes the design; the core redraws the poster.
  cardEditor(r)           -> {noLayers: true}   for a card template (r is the recipe) this plugin draws: the card editor leaves out Layers and says so.
ctx = {d (the poster's design), changed(ms), drawTab(), colourIn, slider(label, obj, key, min, max, step, unit), fonts (getter), fontWithShow, toast, h,
api, isTpl, key, poster (the poster's data), fontSel(obj), colour(label, obj, key), tick(label, obj, key, redraw), choice(obj, key, [[value, label]], label), textIn(label, obj, key, hint)}.
```

## A complete small plugin

This is the CBS plugin, an image source, kept as an example. CardForge itself ships no plugins: the image-source plugins for streaming sites are separate zips that are added in Settings → Plugins.
There is no example of `api.card_profile` or `api.poster_kind`; the docstrings above are the reference for those.

`plugin.json`:

```json
{
  "id": "cbs",
  "name": "CBS",
  "version": "1.0",
  "api": 1,
  "provides": [
    "Finds episode pictures on CBS."
  ],
  "changes": [
    {
      "version": "1.0",
      "items": [
        "First version."
      ]
    }
  ],
  "permissions": [
    "network"
  ]
}
```

`plugin.py`:

```python
"""CBS episode pictures, read from cbs.com's own episode list. A show's CBS address name (the part after cbs.com/shows/) is its
`cbs_slug` setting; it is filled in from TMDB's homepage when that is a cbs.com address."""
import re

import httpx


def register(api):
    def find_slug(ctx):
        return ctx.cfg.get("cbs_slug") or None

    def on_show(ctx):
        m = re.search(r"cbs\.com/shows/([^/?#]+)", ctx.homepage)
        return {"cbs_slug": m.group(1)} if m and not ctx.cfg.get("cbs_slug") else None

    def stills(ctx, season, episode, title):
        slug = ctx.id
        if not slug:
            return []
        url = f"https://www.cbs.com/shows/{slug}/xhr/episodes/page/0/size/50/xs/0/season/{season}/"
        r = httpx.get(url, headers={**api.UA, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                      timeout=30, follow_redirects=True)
        r.raise_for_status()
        j = r.json()
        items = (j.get("result") or {}).get("data") or []
        want = api.norm(title)
        out = []
        for it in items:
            num = None
            for k, v in it.items():
                if "episode" in k.lower() and "num" in k.lower() and str(v).isdigit():
                    num = int(v)
                    break
            t = it.get("episode_title") or it.get("title") or it.get("label") or ""
            thumb = (it.get("thumb") or {}).get("large") if isinstance(it.get("thumb"), dict) else None
            if not thumb:
                continue
            if num == episode or (want and api.norm(t) == want):
                out.append(api.cand("cbs", thumb, f"CBS: {t}"))
        return out

    api.image_source(
        "cbs", "CBS", stills, order=100,
        networks=("CBS", {"match": "Paramount", "create": False}),  # a CBS row of its own in the network table, and a place in the Paramount row if there is one
        fields={"cbs_slug": ""},
        find_id=find_slug, on_show=on_show,
        uses=lambda ctx: bool(ctx.id),  # tried for any show that has a CBS slug, whatever its network
        tip="CBS stills: set the show's CBS slug (the part after cbs.com/shows/).",
        links=({"label": "CBS", "url": "https://www.cbs.com/shows/{cbs}/"},))
```

## Limits of the check

Nothing was imported or run. Not checked: whether register(api) works when it runs, whether imports resolve, whether a site answers, or how a card or poster looks. The code hints are hints only: they cannot find everything and flag harmless code too.
