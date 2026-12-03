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
