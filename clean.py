"""Files cleaner (user 2026-12-08): "a files cleaner that runs locally, can only be told from you or a pm when to delete.
i want to keep our memory tight. whenever anything is posted to completion ... we can give the go ahead to delete
anything not relevant."

Nothing here runs on its own: no schedule, no hub button. Two steps, both from the command line (the terminal Claude
session or a project's PM):

  hq clean plan <project> <path>... --why "reason"   list exactly what would go, with sizes (deletes nothing)
  hq clean show [plan-id]                            list plans, or one plan in full
  hq clean apply <plan-id> --ok "<the user's go-ahead, in their words>"
                                                     delete everything in that plan, permanently
  hq clean cancel <plan-id>

Safety: a path must sit inside the project's registered folder, and a plan is refused if any item is, or contains,
something protected: code tracked by git, the agent/ folder, memory and notes, keys and tokens, databases, the
uploads log, project config (see PROTECT and projects.json "clean_protect"). apply re-checks every item first.
Every plan and deletion is logged in data/clean/ and the project's shared log.
"""
from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

H = None                     # the hq module (bound by hq.main)
ROOT = Path(__file__).resolve().parent
CD = ROOT / "data" / "clean"
PLANS = CD / "plans"
LOG = CD / "log.jsonl"

# top-level folders of a project that are never cleaned (deeper folders with these names are fine, e.g. data/x/src)
TOP = [".git", "agent", "src", "scripts", "lib", "app", "mobile", "lessons", "design", ".claude"]
# names (any depth) that may never be deleted, nor any folder that contains them
PROTECT = [".git", "CLAUDE.md", "AGENTS.md", "README.md", "ROLE.md", "notes.md", "MEMORY.md",
           ".env", ".env.*", "*token*", "*secret*", "*credential*", "*.pem", "*.key",
           "*.db", "*.sqlite", "*.sqlite3", "uploads.jsonl", "permissions*",
           # chatbot memory (user 2026-12-08: "as long as we arent losing any memory from the chatbots"): never cleaned
           "*memory*", "MEMORY*", "pm", "pm.bak*", "shared", "chat", "history", "jarvis", "inbox", "outbox",
           "tasks.json", "report*.json", "corrections.md", "notes*", "*.jsonl", "brief*.json",
           "*.py", "*.sh", "*.js", "*.tsx", "*.jsx", "*.html", "*.css", "*.swift", "*.kt", "*.plist",   # code, wherever it is
           "pyproject.toml", "uv.lock", "package.json", "package-lock.json", "projects.json", "allowances.json"]


def _now(): return datetime.now().strftime("%Y-%m-%d %H:%M")
def _size(p: Path) -> int:
    if p.is_symlink() or p.is_file(): return p.lstat().st_size
    return sum(f.lstat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())
def _real(paths) -> int:
    """Disk space really freed: each file counted once, even when hard-linked under several names."""
    seen, n = set(), 0
    for p in map(Path, paths):
        for f in ([p] if p.is_file() or p.is_symlink() else p.rglob("*")):
            if f.is_symlink() or not f.is_file(): continue
            st = f.lstat()
            if (st.st_dev, st.st_ino) in seen: continue
            seen.add((st.st_dev, st.st_ino)); n += st.st_blocks * 512 if st.st_nlink > 1 else st.st_size
    return n
def _gb(n): return f"{n / 1e9:.2f} GB" if n >= 1e8 else f"{n / 1e6:.1f} MB"


def _project(name):
    p = next((x for x in H.load_projects() if x["name"] == name), None)
    if not p: raise SystemExit(f"no project '{name}' (see `hq projects`)")
    return p


def _blocked(item: Path, root: Path, extra: list[str]) -> str | None:
    """Why this path can't be deleted, or None if it can."""
    try: rel = item.resolve().relative_to(root.resolve())
    except ValueError: return "outside the project folder"
    if str(rel) in ("", "."): return "the project folder itself"
    def hit(path: Path, r: Path):
        if r.parts and r.parts[0] in TOP: return path
        if any(fnmatch.fnmatch(part, pat) for part in r.parts for pat in PROTECT): return path
        if any(fnmatch.fnmatch(str(r), pat) for pat in extra): return path
        return None
    if hit(item, rel): return f"protected ({rel})"
    if item.is_dir() and not item.is_symlink():
        for f in item.rglob("*"):
            r = f.resolve().relative_to(root.resolve()) if f.resolve().is_relative_to(root.resolve()) else None
            if r is not None and hit(f, r): return f"contains protected {r}"
    if (root / ".git").exists():   # code and anything else git tracks is kept in history, not cleaned
        out = subprocess.run(["git", "-C", str(root), "ls-files", "--", str(rel)], capture_output=True, text=True).stdout.strip()
        if out: return f"tracked by git ({out.splitlines()[0]}{' …' if out.count(chr(10)) else ''})"
    return None


def plan(project, paths, why, by):
    p = _project(project); root = Path(p["dir"]); extra = p.get("clean_protect", [])
    items, refused = [], []
    for raw in paths:
        f = (Path(raw).expanduser() if os.path.isabs(os.path.expanduser(raw)) else root / raw)
        if not f.exists() and not f.is_symlink(): refused.append(f"{raw}: doesn't exist"); continue
        why_not = _blocked(f, root, extra)
        if why_not: refused.append(f"{raw}: {why_not}"); continue
        items.append({"path": str(f), "bytes": _size(f)})
    if refused:
        return "Plan NOT made. Fix or drop these:\n" + "\n".join(f"  - {r}" for r in refused)
    if not items: return "Nothing to plan."
    PLANS.mkdir(parents=True, exist_ok=True)
    pid = datetime.now().strftime("%m%d-%H%M%S-%f")[:15]
    j = {"id": pid, "project": project, "created": _now(), "by": by, "why": why, "status": "planned",
         "items": items, "total": _real([i["path"] for i in items])}
    (PLANS / f"{pid}.json").write_text(json.dumps(j, indent=1))
    H.shared_append(project, {"at": _now()[5:], "sid": "cleaner", "where": "cleaner",
                              "ask": f"Cleanup plan {pid} by {by}: {why[:150]}", "did": f"{len(items)} items, {_gb(j['total'])}; waiting for the user's go-ahead"})
    return show(pid)


def show(pid=None):
    if not pid:
        L = [f"{j['id']}  {j['status']:9} {j['project']:14} {_gb(j['total']):>9}  {j['why'][:70]}"
             for j in (json.loads(f.read_text()) for f in sorted(PLANS.glob("*.json")))] if PLANS.exists() else []
        return "\n".join(L) or "No cleanup plans."
    f = PLANS / f"{pid}.json"
    if not f.exists(): return f"no plan {pid}"
    j = json.loads(f.read_text())
    L = [f"Cleanup plan {j['id']} for {j['project']} ({j['status']}), by {j['by']} at {j['created']}: {j['why']}"]
    L += [f"  {_gb(i['bytes']):>9}  {i['path']}" for i in j["items"]]
    L.append(f"  {_gb(j['total']):>9}  TOTAL, {len(j['items'])} items" + (f"; freed {_gb(j.get('freed', 0))} at {j.get('applied')}" if j["status"] == "done" else ""))
    if j["status"] == "planned": L.append(f"Delete for good with: hq clean apply {j['id']} --ok \"<the user's go-ahead>\"")
    return "\n".join(L)


def apply(pid, ok, by):
    f = PLANS / f"{pid}.json"
    if not f.exists(): return f"no plan {pid}"
    j = json.loads(f.read_text())
    if j["status"] != "planned": return f"plan {pid} is {j['status']}, not planned"
    if len((ok or "").split()) < 2: return "Refused: --ok must quote the user's go-ahead in their own words."
    p = _project(j["project"]); root = Path(p["dir"]); extra = p.get("clean_protect", [])
    for i in j["items"]:          # re-check: things change between plan and go-ahead
        x = Path(i["path"])
        if x.exists() or x.is_symlink():
            why_not = _blocked(x, root, extra)
            if why_not: return f"Refused, nothing deleted: {i['path']} is now {why_not}. Make a new plan."
    freed, gone = _real([i["path"] for i in j["items"] if Path(i["path"]).exists()]), []   # real space, hard links once
    for i in j["items"]:
        x = Path(i["path"])
        if not x.exists() and not x.is_symlink(): gone.append(f"already gone: {x}"); continue
        if x.is_dir() and not x.is_symlink(): shutil.rmtree(x)
        else: x.unlink()
    j.update(status="done", applied=_now(), applied_by=by, ok=ok, freed=freed, notes=gone)
    f.write_text(json.dumps(j, indent=1))
    CD.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as lg: lg.write(json.dumps({"at": _now(), "plan": pid, "project": j["project"], "by": by, "ok": ok,
                                                   "freed": freed, "items": [i["path"] for i in j["items"]]}) + "\n")
    H.shared_append(j["project"], {"at": _now()[5:], "sid": "cleaner", "where": "cleaner",
                                   "ask": f"Cleanup {pid} applied by {by} (user: \"{ok[:100]}\")", "did": f"deleted {len(j['items'])} items, freed {_gb(freed)}"})
    return f"Deleted plan {pid}: {len(j['items'])} items, freed {_gb(freed)}." + ("\n" + "\n".join(gone) if gone else "")


def cancel(pid):
    f = PLANS / f"{pid}.json"
    if not f.exists(): return f"no plan {pid}"
    j = json.loads(f.read_text())
    if j["status"] != "planned": return f"plan {pid} is {j['status']}"
    j["status"] = "cancelled"; f.write_text(json.dumps(j, indent=1)); return f"plan {pid} cancelled"


def main(a):
    if a.op == "plan": return plan(a.project, a.paths, a.why or "no reason given", a.by)
    if a.op == "show": return show(a.project)
    if a.op == "apply": return apply(a.project, a.ok, a.by)
    if a.op == "cancel": return cancel(a.project)
