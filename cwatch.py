"""Campaign verdict watcher (user 2026-12-08: "run those commands automatically", "we want this to be automated as much as
possible"). Checks Content Rewards for the verdict on submitted posts, records views, and carries out the user's
standing rule for each group (e.g. "if neither are accepted by content rewards delete them immediately").

A project opts in with projects.json "campaign_watch": "data/campaign_watch.json". That file lists the groups:
  {"every_hours": 3, "from": "09:00", "to": "23:00",
   "yt_check": "mypkg.youtube",   # optional: module with service() (YouTube API client) to confirm deletions
   "groups": [{"name": "My campaign", "rule": "delete_if_all_rejected", "rule_words": "<the user's words>",
               "items": [{"label": "Part 1", "url": "https://youtube.com/shorts/ID", "video_id": "ID", "hint": "..."}]}]}

Each run (inside `hq serve`, or `hq cwatch run`):
  1. a headless Claude with Chrome only (no shell, no files) reads the Submissions page and returns each item's status;
  2. HQ records it, logs changes to the shared log, and raises an HQ alert when something needs the user;
  3. delete_if_all_rejected: when EVERY item of the group is rejected, a second headless Claude deletes exactly those
     video IDs in YouTube Studio, and HQ confirms through the YouTube API that they are gone. One rejected and the
     rest approved/pending: no deletion, an alert asks the user.
A group stops being checked once every item has a final verdict.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

H = None   # the hq module
ROOT = Path(__file__).resolve().parent
CHROME = ["mcp__claude-in-chrome__tabs_context_mcp", "mcp__claude-in-chrome__tabs_create_mcp", "mcp__claude-in-chrome__tabs_close_mcp",
          "mcp__claude-in-chrome__navigate", "mcp__claude-in-chrome__get_page_text", "mcp__claude-in-chrome__find",
          "mcp__claude-in-chrome__read_page", "mcp__claude-in-chrome__computer", "mcp__claude-in-chrome__browser_batch",
          "mcp__claude-in-chrome__javascript_tool"]
NEVER = ["Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task",
         "mcp__claude-in-chrome__form_input", "mcp__claude-in-chrome__file_upload", "mcp__claude-in-chrome__upload_image"]
FINAL = ("approved", "rejected")


def _now(): return datetime.now().strftime("%Y-%m-%d %H:%M")


def _cfg(p):
    f = p["dir"] / p["campaign_watch"]
    return f, (json.loads(f.read_text()) if f.exists() else {"groups": []})


def _claude(prompt, cwd, log):
    claude = shutil.which("claude", path=H.EXTRA_PATH) or "claude"
    r = subprocess.run([claude, "-p", prompt, "--chrome", "--model", "sonnet", "--output-format", "text",
                        "--allowedTools", *CHROME, "--disallowedTools", *NEVER],
                       cwd=cwd, capture_output=True, text=True, timeout=1200, stdin=subprocess.DEVNULL, env=H._env())
    out = (r.stdout or "") + (r.stderr or "")
    with log.open("a") as f: f.write(f"\n=== {_now()}\n{out[-4000:]}\n")
    m = re.findall(r"```json\s*(\{.*?\})\s*```", out, re.S) or re.findall(r"(\{\s*\"(?:results|deleted)\".*\})", out, re.S)
    try: return json.loads(m[-1]) if m else None
    except ValueError: return None


def _usage_ok():
    w = (H._read_json(H.CLAUDE_USAGE, {}).get("rate_limits") or {}).get("five_hour") or {}
    return not ((w.get("used_percentage") or 0) >= 85 and (w.get("resets_at") or 0) > time.time())


def _gone_on_youtube(p, ids, mod):
    """Ask the YouTube API (read-only token) which of these video IDs still exist. mod = config "yt_check"."""
    if not mod: return None, "no yt_check module configured, so deletion can't be confirmed"
    py = p["dir"] / ".venv/bin/python"
    code = (f"import json,sys\nimport {mod} as y\n"
            f"r=y.service().videos().list(part='id',id='{','.join(ids)}').execute()\n"
            "print(json.dumps([i['id'] for i in r.get('items',[])]))")
    try:
        r = subprocess.run([str(py), "-c", code], cwd=p["dir"], capture_output=True, text=True, timeout=60)
        still = json.loads(r.stdout.strip().splitlines()[-1])
        return [i for i in ids if i not in still], still
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def run(p, why="manual") -> str:
    f, c = _cfg(p)
    open_groups = [g for g in c.get("groups", []) if not g.get("done")]
    if not open_groups: return "nothing to watch"
    if not _usage_ok(): return "Claude 5-hour usage is at 85%+; skipped"
    log = p["dir"] / "data/logs/campaign_watch.log"; log.parent.mkdir(parents=True, exist_ok=True)
    items = [dict(i, group=g["name"]) for g in open_groups for i in g["items"] if i.get("status") not in FINAL]
    prompt = (ROOT / "campaign_watch.md").read_text().replace("{items}", json.dumps(
        [{k: i.get(k) for k in ("group", "label", "url", "hint")} for i in items], indent=1))
    res = _claude(prompt, p["dir"], log)
    c["last_run"] = _now(); c["last_why"] = why
    if not res or not isinstance(res.get("results"), list):
        c["alert"] = f"Campaign watcher couldn't read Content Rewards at {_now()} (see data/logs/campaign_watch.log)"
        f.write_text(json.dumps(c, indent=1)); return c["alert"]
    got = {r.get("url"): r for r in res["results"]}
    changes, alerts = [], []
    for g in open_groups:
        for i in g["items"]:
            r = got.get(i["url"])
            if not r: continue
            st = str(r.get("status", "")).lower()
            if st not in ("pending", "approved", "rejected", "not_found"): continue
            if st != i.get("status"):
                changes.append(f"{g['name']} {i['label']}: {i.get('status') or 'new'} → {st}" + (f" ({r['reason']})" if r.get("reason") else ""))
                i["status"] = st; i["status_at"] = _now(); i["reason"] = r.get("reason", "")
        sts = [i.get("status") for i in g["items"]]
        if g.get("rule") == "delete_if_all_rejected" and sts and all(s == "rejected" for s in sts):
            out = delete(p, g, log)
            changes.append(out); g["done"] = True
        elif all(s in FINAL for s in sts):
            g["done"] = True; changes.append(f"{g['name']}: all verdicts in ({', '.join(sts)})")
            if "rejected" in sts and g.get("rule") == "delete_if_all_rejected":
                alerts.append(f"{g['name']}: some posts were rejected and some approved. Your rule only covers 'neither accepted': decide what to do with the rejected one.")
        elif "rejected" in sts:
            alerts.append(f"{g['name']}: {', '.join(i['label'] for i in g['items'] if i.get('status') == 'rejected')} rejected, the rest not yet decided.")
    c["alert"] = " ".join(alerts)
    f.write_text(json.dumps(c, indent=1))
    msg = "; ".join(changes) or "no change: " + ", ".join(f"{i['group']} {i['label']} {got.get(i['url'], {}).get('status', '?')}" for i in items)
    if changes: H.shared_append(p["name"], {"at": _now()[5:], "sid": "cwatch", "where": "campaign watcher", "ask": f"Verdict check ({why})", "did": msg[:300]})
    return msg


def delete(p, g, log) -> str:
    ids = [i["video_id"] for i in g["items"]]
    prompt = (ROOT / "campaign_delete.md").read_text().replace("{items}", json.dumps(
        [{k: i.get(k) for k in ("label", "video_id", "title")} for i in g["items"]], indent=1))
    _claude(prompt, p["dir"], log)
    gone, still = _gone_on_youtube(p, ids, _cfg(p)[1].get("yt_check"))
    up = p["dir"] / "data/uploads.jsonl"
    with up.open("a") as fh:
        for i in g["items"]:
            if gone and i["video_id"] in gone:
                fh.write(json.dumps({"clip": i.get("clip", ""), "platform": "youtube", "url": i["url"], "privacy": "deleted",
                                     "link_status": "deleted", "at": _now().replace(" ", "T"), "campaign": g["name"],
                                     "note": f"deleted by campaign watcher: all rejected; user rule: {g.get('rule_words', '')}"}) + "\n")
    g["deleted"] = gone or []
    if gone is not None and not still:
        return f"{g['name']}: every post rejected → deleted {', '.join(gone)} (confirmed gone on YouTube)"
    H.shared_append(p["name"], {"at": _now()[5:], "sid": "cwatch", "where": "campaign watcher", "ask": f"{g['name']}: delete after rejection",
                                "did": f"NOT all deleted: still on YouTube {still}"})
    return f"{g['name']}: every post rejected, but deletion is NOT confirmed (still on YouTube: {still}). Needs you."


def scheduler():
    """Inside `hq serve`: run each project's watcher every N hours inside its hours."""
    while True:
        try:
            for p in H.load_projects():
                if not p.get("campaign_watch"): continue
                f, c = _cfg(p)
                if not [g for g in c.get("groups", []) if not g.get("done")]: continue
                now = datetime.now().strftime("%H:%M")
                if not (c.get("from", "09:00") <= now < c.get("to", "23:00")): continue
                last = c.get("last_run")
                if last and (datetime.now() - datetime.strptime(last, "%Y-%m-%d %H:%M")).total_seconds() < c.get("every_hours", 3) * 3600: continue
                run(p, "auto")
        except Exception as e:  # noqa: BLE001
            try: (ROOT / "data" / "cwatch_error.log").open("a").write(f"{_now()} {type(e).__name__}: {e}\n")
            except OSError: pass
        time.sleep(300)


def show(p) -> str:
    f, c = _cfg(p)
    L = [f"Campaign watcher for {p['name']}: last run {c.get('last_run', 'never')}, every {c.get('every_hours', 3)} h {c.get('from', '09:00')}-{c.get('to', '23:00')}"]
    for g in c.get("groups", []):
        L.append(f"  {g['name']} ({g.get('rule', 'watch only')}){' DONE' if g.get('done') else ''}")
        L += [f"    {i['label']}: {i.get('status', 'not checked')} {i.get('status_at', '')} {i['url']}" for i in g["items"]]
    if c.get("alert"): L.append("  ALERT: " + c["alert"])
    return "\n".join(L)
