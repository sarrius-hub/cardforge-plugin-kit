# CardForge plugin kit

Everything an AI model or a person needs to write a plugin for CardForge (a private, self-hosted app for making TV title cards), as plain files. CardForge itself is private; this repo holds only the plugin help and a checker.

## For an AI model: start here

1. Read the guide: https://raw.githubusercontent.com/sarrius-hub/cardforge-plugin-kit/main/docs/guide.md
2. The `plugin.json` JSON Schema: https://raw.githubusercontent.com/sarrius-hub/cardforge-plugin-kit/main/schema/plugin.schema.json
3. A complete small example (an image source): `examples/cbs/` (https://github.com/sarrius-hub/cardforge-plugin-kit/tree/main/examples/cbs)
4. Limits and the plugin API version: https://raw.githubusercontent.com/sarrius-hub/cardforge-plugin-kit/main/kit.json
5. Check the plugin before handing it back (a model that can run Python): `python3 validator/check_plugin.py <folder or .zip>`. Fix every error and run it again.

The person then adds the zip in CardForge under Settings → Plugins → Add plugin.

## Check a plugin

```
python3 validator/check_plugin.py path/to/my-plugin        # a folder with plugin.json at its top
python3 validator/check_plugin.py my-plugin.zip --json
```

Needs Python 3.10 or newer and nothing else. It is CardForge's own check, copied unchanged, so it finds what Add plugin would refuse, reads the code without running it and lists hints. It never imports or runs the plugin. It cannot tell whether `register(api)` works when it really runs, whether a site answers, or how a card looks.

### In GitHub Actions

```yaml
- uses: actions/checkout@v4
- uses: sarrius-hub/cardforge-plugin-kit@main
  with:
    path: my-plugin
```

## What is here

| Path | What |
|---|---|
| `docs/guide.md` | The plugin guide, written from CardForge's code |
| `schema/plugin.schema.json` | JSON Schema for `plugin.json` |
| `kit.json` | The plugin API version, size limits and which CardForge version this came from |
| `examples/cbs/` | A small example plugin (an image source) |
| `validator/` | The checker |
| `action.yml` | The GitHub Action |
| `site/` | The page published on GitHub Pages |

## Kept up to date

These files are generated from CardForge's own code (`scripts/export_plugin_kit.py`), so they are replaced as a whole with each CardForge change that touches the plugin API. Do not edit them by hand. Generated from CardForge 186f0e3, plugin API 1.

## Licence

MIT, copyright CardForge contributors. See LICENSE.
