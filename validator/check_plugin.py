#!/usr/bin/env python3
"""Checks a CardForge plugin (a folder or a .zip) without running it: python3 check_plugin.py PATH [--json] [--as-example]

It is CardForge's own check (plugininstall.check_zip, the code reading in plugindev.py and the hints in pluginsafety.py, copied unchanged from
the CardForge version named in ../kit.json). Nothing of the plugin is imported or run. Exit code 0 = no errors, 1 = errors, 2 = could not start."""
import json
import os
import shutil
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "stubs"))   # fastapi, starlette stand-ins
sys.path.insert(0, HERE)

# CardForge's own ids a plugin may not take (the plugins that ship with it); only their names are needed
SHIPPED_IDS = ['appletv', 'bbc', 'cbs', 'channel4', 'disney', 'hbomax', 'paramount', 'stan', 'wikisimpsons']


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    as_json = "--json" in argv
    ids = [] if "--as-example" in argv else SHIPPED_IDS   # --as-example: for the shipped example itself, whose id CardForge already has
    if len(args) != 1:
        print(__doc__)
        return 2
    target = args[0]
    work = tempfile.mkdtemp(prefix="cfcheck_")
    try:
        from app import plugininstall, plugins, plugindev, settings
        settings.DATA = work
        shipped = os.path.join(work, "shipped")
        for pid in ids:
            os.makedirs(os.path.join(shipped, pid))
        plugins.builtin_dir = lambda: shipped
        zpath = target
        if os.path.isdir(target):
            zpath = os.path.join(work, "folder.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, names in os.walk(target):
                    dirs[:] = sorted(d for d in dirs if d not in (".git", "__pycache__", "node_modules"))
                    for n in sorted(names):
                        p = os.path.join(root, n)
                        if not os.path.islink(p):
                            zf.write(p, os.path.relpath(p, target).replace(os.sep, "/"))
        elif not os.path.isfile(target):
            print(f"No such file or folder: {target}")
            return 2
        stage = plugininstall.new_stage()
        try:
            res = plugindev.check(zpath, stage)
        finally:
            plugininstall.drop(stage)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        p = res.get("plugin")
        print(f"{p['name']} ({p['id']}) version {p['version']}, plugin API {p['api']}" if p else "Plugin not readable")
        for title, key in (("Errors", "errors"), ("Warnings", "warnings")):
            if res[key]:
                print(f"\n{title}:")
                for m in res[key]:
                    print("  - " + m)
        h = (res.get("hints") or {}).get("lines") or []
        if h:
            print("\nCode hints (" + res["hints"]["note"] + "):")
            for m in h:
                print("  - " + m)
        print("\n" + ("OK: no errors." if res["ok"] else "Not OK.") + " " + res["next"])
        print("(" + res["not_checked"] + ")")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
