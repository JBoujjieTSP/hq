"""Live facts: numbers fetched right now from the source, for managers and the skeptic.

Every line carries its source and the time it was fetched, so nobody has to trust a stale file.
Read-only: public pages and local files only. Nothing is posted, nothing is sent with personal data.
Private projects (projects.json "private": true) get local facts only, never a network call.

Set up per project in <project>/agent/facts.json, one or more sources:
    {"uploads": {"log": "data/uploads.jsonl", "pause_file": "data/HOLD", "snapshot": "data/analytics_latest.json",
                 "ytdlp": ".venv/bin/yt-dlp"},             # public post stats (YouTube/TikTok) via yt-dlp
     "app_store": {"app_id": 123456789, "country": "us", "search_terms": ["my app", "..."]}}   # listing + search ranks

    hq facts <project>          print the live facts (cached for 20 min)
    hq facts <project> --fresh  fetch again now
"""
import json
import subprocess
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CACHE = Path(__file__).resolve().parent / "data" / "facts"
MAX_AGE_MIN = 20


def _now(): return datetime.now().strftime("%Y-%m-%d %H:%M")


def _mtime(p):
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if p.exists() else "missing"


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "hq-facts/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ─── posted content (an uploads log with public URLs) ─────────────
def uploads(d, c):
    L, log = [], d / c.get("log", "data/uploads.jsonl")
    if c.get("pause_file"):
        hold = d / c["pause_file"]
        L.append(f"Posting paused: {'YES (' + c['pause_file'] + ' set ' + _mtime(hold) + ')' if hold.exists() else 'no'} [source: {c['pause_file']}, checked {_now()}]")
    if c.get("snapshot"):
        L.append(f"Last stats snapshot file: {_mtime(d / c['snapshot'])} (anything quoted from it is that old) [source: {c['snapshot']}]")
    posts, seen = [], set()
    for line in log.read_text().splitlines() if log.exists() else []:
        try: r = json.loads(line)
        except ValueError: continue
        url = (r.get("url") or "").strip()
        if not url or url == "unknown" or url in seen: continue
        seen.add(url); posts.append(r)
    ytdlp = d / c.get("ytdlp", ".venv/bin/yt-dlp")

    def look(r):
        url, plat = r["url"], (r.get("platform") or "?").lower()
        logged = r.get("privacy") or "?"
        if r.get("link_status") in ("dead", "deleted") or logged in ("private", "deleted"):
            return (plat, f"{plat} {url}: logged as {r.get('link_status') or logged}, not checked")
        if plat not in ("youtube", "tiktok") or not ytdlp.exists():
            return (plat, f"{plat} {url}: can't be read without a signed-in browser (check by hand)")
        try:
            p = subprocess.run([str(ytdlp), "--skip-download", "-j", "--no-warnings", url],
                               capture_output=True, text=True, timeout=60)
            i = json.loads(p.stdout.splitlines()[0])
            age = f", age limit {i['age_limit']}" if i.get("age_limit") else ""
            return (plat, f"{plat} {url} \"{(i.get('title') or '')[:50]}\": {i.get('view_count')} views, "
                          f"{i.get('like_count') or 0} likes, {i.get('comment_count') or 0} comments, "
                          f"{i.get('availability') or 'public'}{age}; posted {r.get('at', '?')[:16]}"
                          + (f"; campaign {r['campaign']}" if r.get("campaign") else "")
                          + (", submitted" if r.get("submitted") else ""))
        except Exception as e:
            return (plat, f"{plat} {url}: could not read ({type(e).__name__}); logged {logged}")

    with ThreadPoolExecutor(6) as ex:
        rows = list(ex.map(look, posts))
    for plat, line in sorted(rows):
        L.append(f"{line} [source: live public page via yt-dlp, fetched {_now()}]" if "views" in line else f"{line} [source: {c.get('log', 'data/uploads.jsonl')}]")
    L.append("NOT available here: traffic sources, impressions, retention (YouTube Studio only; the token has no analytics scope).")
    return L


def campaign_posts(folder):
    """Live view counts of a project's campaign posts only (uploads log rows with a "campaign"), newest first.
    Used by the morning briefing (user 2026-12-08: "add the views count to the morning briefing", "only for campaigns")."""
    d = Path(folder); cfgf = d / "agent" / "facts.json"
    c = (json.loads(cfgf.read_text()) if cfgf.exists() else {}).get("uploads")
    log = d / (c or {}).get("log", "data/uploads.jsonl")
    if not c or not log.exists(): return []
    posts, seen = [], set()
    for line in reversed(log.read_text().splitlines()):          # newest entry for each URL wins
        try: r = json.loads(line)
        except ValueError: continue
        url = (r.get("url") or "").strip()
        if not r.get("campaign") or not url or url == "unknown" or url in seen: continue
        seen.add(url)
        if r.get("link_status") in ("dead", "deleted") or r.get("privacy") in ("deleted", "private"): continue
        if not url.startswith("http"): continue
        if c.get("campaigns_active") is not None and r["campaign"] not in c["campaigns_active"]: continue   # closed campaigns can't earn
        posts.append(r)
    ytdlp = d / c.get("ytdlp", ".venv/bin/yt-dlp")

    def look(r):
        row = {"campaign": r["campaign"], "platform": (r.get("platform") or "?").lower(), "url": r["url"],
               "posted": (r.get("at") or "")[:16].replace("T", " "), "submitted": bool(r.get("submitted")),
               "title": r.get("title") or "", "views": None, "note": ""}
        if row["platform"] not in ("youtube", "tiktok") or not ytdlp.exists():
            row["note"] = "check by hand"; return row
        try:
            p = subprocess.run([str(ytdlp), "--skip-download", "-j", "--no-warnings", r["url"]], capture_output=True, text=True, timeout=60)
            i = json.loads(p.stdout.splitlines()[0])
            row.update(views=i.get("view_count"), likes=i.get("like_count") or 0, title=row["title"] or (i.get("title") or "")[:60])
        except Exception:
            row["note"] = "not public yet" if r.get("privacy") in ("private", "scheduled") else "couldn't read"
        return row

    with ThreadPoolExecutor(6) as ex:
        rows = list(ex.map(look, posts))
    return sorted(rows, key=lambda x: x["posted"], reverse=True)


# ─── an App Store app: listing + search ranks ─────────────────────
def app_store(d, c):
    L, APP_ID, cc = [], int(c["app_id"]), c.get("country", "us")
    try:
        a = _get_json(f"https://itunes.apple.com/lookup?id={APP_ID}&country={cc}")["results"][0]
        L.append(f"App Store listing: \"{a.get('trackName')}\" v{a.get('version')} (released {str(a.get('currentVersionReleaseDate'))[:10]}), "
                 f"age rating {a.get('trackContentRating')}, genres {', '.join(a.get('genres', []))}, "
                 f"{a.get('userRatingCount', 0)} ratings avg {a.get('averageUserRating', '-')}, price {a.get('formattedPrice')} "
                 f"[source: itunes.apple.com/lookup?id={APP_ID}, fetched {_now()}]")
    except Exception as e:
        L.append(f"App Store listing: could not fetch ({type(e).__name__})")
    terms = c.get("search_terms", [])

    def rank(t):
        try:
            res = _get_json("https://itunes.apple.com/search?" + urllib.parse.urlencode(
                {"term": t, "entity": "software", "country": cc, "limit": 100}))["results"]
            pos = next((i + 1 for i, r in enumerate(res) if r.get("trackId") == APP_ID), None)
            return f"{cc.upper()} search \"{t}\": {'#' + str(pos) if pos else 'not in top 100'}"
        except Exception as e:
            return f"{cc.upper()} search \"{t}\": could not fetch ({type(e).__name__})"

    with ThreadPoolExecutor(4) as ex:
        for line in ex.map(rank, terms):
            L.append(f"{line} [source: iTunes Search API (close to, not identical to, the App Store app), fetched {_now()}]")
    return L


# ─── agent health (a project's own checker writes data/health.json) ──
def health(d, c):
    p = d / c.get("file", "data/health.json")
    if not p.exists():
        return ["Agent health: no check has run yet (the health job writes " + c.get("file", "data/health.json") + ")"]
    h = json.loads(p.read_text())
    L = [f"Agent health, checked {h['at'][:16].replace('T', ' ')}{' (project PAUSED)' if h.get('paused') else ''}: "
         + ("no problems" if h.get("ok") else f"{len(h['problems'])} problem(s)") + f" [source: {c.get('file', 'data/health.json')}]"]
    L += [f"  {a['state'].upper()} {a['name']}: {a['detail']}" for a in h.get("agents", [])]
    L += [f"  PROBLEM: {x['text']}" for x in h.get("problems", [])]
    return L


SOURCES = {"uploads": uploads, "app_store": app_store, "health": health}


def facts(name, folder, private=False, fresh=False):
    """Text block of live facts for a project. Cached briefly so a PM run and its skeptic see the same numbers."""
    CACHE.mkdir(parents=True, exist_ok=True)
    cf = CACHE / f"{name}.json"
    if not fresh and cf.exists():
        c = json.loads(cf.read_text())
        if (datetime.now() - datetime.fromisoformat(c["at"])).total_seconds() < MAX_AGE_MIN * 60:
            return c["text"]
    cfgf = Path(folder) / "agent" / "facts.json"
    conf = json.loads(cfgf.read_text()) if cfgf.exists() else {}
    srcs = [(k, v) for k, v in conf.items() if k in SOURCES]
    if private or not srcs:
        lines = ["No live source is set up for this project: only its files. Quote every number with the file and its date."]
    else:
        lines = []
        for k, v in srcs:
            try: lines += SOURCES[k](Path(folder), v)
            except Exception as e: lines.append(f"Live facts ({k}) failed: {type(e).__name__}: {e}")
    text = f"Live facts for {name}, fetched {_now()}:\n" + "\n".join(f"- {x}" for x in lines)
    cf.write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "text": text}))
    return text
