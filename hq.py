#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# ///
"""hq: one home for every project.

  hq                      status of every project, agent, helper and quota
  hq <project> [args]     open Claude in that project (args go to claude)
  hq projects             list registered projects
  hq add <name> <path>    register a new project
  hq actions <project>    list the start/stop buttons a project has
  hq start|stop|run <project> <action>
  hq log <project> [note] show the shared work log, or add a note to it
  hq serve                run the Jarvis hub on http://127.0.0.1:8800 (localhost only)
  hq passcode             set the hub passcode (asks twice, never echoed)
  hq hook <event>         used by Claude Code hooks (session-start, prompt, stop)

Everything is stdlib. The hub binds 127.0.0.1 only; phone access goes through `tailscale serve`.
"""
import argparse, getpass, hashlib, hmac, http.server, json, os, re, secrets, shutil, signal, socket
import sqlite3, subprocess, sys, threading, time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis as J  # noqa: E402  (manager agents: Jarvis + one PM per project)

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SHARED = DATA / "shared"
REG = ROOT / "projects.json"
AUTH = DATA / "auth.json"
HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
PORT = 8800
STAGES = ["idea", "building", "beta", "live"]
UID = os.getuid()
EXTRA_PATH = f"{HOME}/.local/bin:{HOME}/.bun/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


# ─── registry ──────────────────────────────────────────────────────
def _from_example(f: Path):  # first run on a new Mac: start from the example file
    ex = f.with_name(f.stem + ".example" + f.suffix)
    if not f.exists() and ex.exists(): shutil.copy(ex, f)


def load_projects() -> list[dict]:
    _from_example(REG)
    ps = json.loads(REG.read_text())["projects"]
    for p in ps:
        p["dir"] = Path(os.path.expanduser(p["path"])).resolve()
    return ps


def get_project(name: str) -> dict:
    for p in load_projects():
        if p["name"] == name or p["title"].lower() == name.lower():
            return p
    sys.exit(f"hq: no project named {name!r}. Try: hq projects")


def project_for(cwd, projects):
    if not cwd:
        return None
    try:
        c = Path(cwd).resolve()
    except OSError:
        return None
    best = None
    for p in projects:
        if c == p["dir"] or p["dir"] in c.parents:
            if best is None or len(str(p["dir"])) > len(str(best["dir"])):
                best = p
    return best


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def _write_json(p: Path, obj, mode=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj, indent=1))
    if mode:
        os.chmod(tmp, mode)
    os.replace(tmp, p)


def _ago(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90: return f"{sec}s"
    if sec < 5400: return f"{sec // 60}m"
    if sec < 172800: return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


# ─── Claude session transcripts ───────────────────────────────────
def _tail_records(path: Path, nbytes=300_000) -> list[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2); size = f.tell(); f.seek(max(0, size - nbytes)); data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > nbytes:
        lines = lines[1:]
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def _user_text(r: dict):
    c = (r.get("message") or {}).get("content")
    if isinstance(c, list):  # typed messages can arrive as text blocks; tool results have none
        c = "\n".join(i.get("text", "") for i in c if isinstance(i, dict) and i.get("type") == "text"
                      and not i.get("text", "").lstrip().startswith("<"))
    if isinstance(c, str) and c.strip() and not c.lstrip().startswith("<"):
        return c
    return None


def past_brief(sid: str, n: int = 5) -> str:
    """The last n chats on this Mac (not headless agent runs), a few lines each, so a new session starts knowing
    what was asked, what got done and what was left open."""
    try:
        files = sorted(CLAUDE_PROJECTS.glob("*/*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)[:40]
    except OSError:
        return ""
    out = []
    for f in files:
        if len(out) >= n: break
        if sid and f.stem.startswith(sid): continue
        recs = _tail_records(f, 1_500_000)
        if any(r.get("entrypoint") == "sdk-cli" for r in recs[:20]): continue   # PM, worker and Jarvis runs
        asks = [t for r in recs if r.get("type") == "user" and (t := _user_text(r)) and not t.startswith("[Request interrupted")]
        if not asks or _role(asks[0]): continue
        said = next((it["text"] for r in reversed(recs) if r.get("type") == "assistant"
                     for it in reversed((r.get("message") or {}).get("content") or [])
                     if isinstance(it, dict) and it.get("type") == "text" and it.get("text", "").strip()), "")
        cwd = next((r["cwd"] for r in reversed(recs) if r.get("cwd")), "")
        when = datetime.fromtimestamp(f.stat().st_mtime).strftime("%a %d %b %H:%M")
        out.append(f"### {when} · {str(cwd).replace(str(HOME), '~')} · session {f.stem[:8]}\n"
                   + "You asked (oldest first):\n" + "\n".join("- " + _clip(a.replace("\n", " "), 200) for a in asks[-6:])
                   + "\nClaude's last reply: " + _clip(said.replace("\n", " "), 450))
    if not out: return ""
    return ("[hq brief: the last %d chats on this Mac, newest first] Read this before anything else. Build on it, "
            "don't redo work or re-ask what was settled, and treat questions Claude left unanswered as still open "
            "(raise them). Full detail: `claude-sessions %d 30`.\n\n" % (len(out), n)) + "\n\n".join(out)[:7000]


def pm_name(p: dict) -> str:
    """A PM's name: projects.json "short" if set, else a one-word title as is, else the title's initials (My Cool App → MCA PM)."""
    w = p.get("title", p["name"]).split()
    return f'{p.get("short") or (w[0] if len(w) == 1 else "".join(x[0] for x in w).upper())} PM'


def _role(ask) -> str | None:
    """Which HQ agent a headless session is, from the opening of its prompt (agents/pm.md, worker.md, jarvis.md)."""
    a = (ask or "").lstrip()
    if a.startswith("You are the project manager (PM)"): return "pm"
    if a.startswith("You are a worker agent"): return "worker"
    if a.startswith("You are Jarvis"): return "jarvis"
    return None


def sessions(projects, hours=48) -> list[dict]:
    now = time.time(); out = []
    for f in CLAUDE_PROJECTS.glob("*/*.jsonl"):
        try:
            mt = f.stat().st_mtime
        except OSError:
            continue
        if now - mt > hours * 3600:
            continue
        cwd = ask = said = tool = entry = None
        recs = _tail_records(f)
        if not any(r.get("type") == "user" and _user_text(r) for r in recs):
            recs = _tail_records(f, 4_000_000)  # long tool output can push the last typed message further back
        for r in recs:
            cwd = r.get("cwd") or cwd
            entry = r.get("entrypoint") or entry
            if r.get("type") == "user":
                t = _user_text(r)
                if t: ask = t
            elif r.get("type") == "assistant":
                for it in (r.get("message") or {}).get("content") or []:
                    if not isinstance(it, dict): continue
                    if it.get("type") == "text" and it.get("text", "").strip(): said = it["text"]
                    elif it.get("type") == "tool_use": tool = it.get("name")
        age = now - mt
        role = _role(ask)
        p = None if role == "jarvis" else project_for(cwd, projects)
        out.append({
            "sid": f.stem[:8], "project": p["name"] if p else None, "cwd": str(cwd or "").replace(str(HOME), "~"),
            "status": "working" if age < 90 else "recent" if age < 1800 else "idle",
            "age": _ago(age), "age_s": int(age), "ask": _clip(ask, 160), "said": _clip(said, 200),
            "tool": tool, "via": {"sdk-cli": "headless", "cli": "terminal"}.get(entry or "", entry or "?"), "role": role,
        })
    out.sort(key=lambda s: s["age_s"])
    return out


# ─── jobs, ports, actions ─────────────────────────────────────────
def launchd() -> dict:
    try:
        r = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    d = {}
    for line in r.stdout.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3:
            d[parts[2]] = {"pid": None if parts[0] == "-" else int(parts[0]), "exit": parts[1]}
    return d


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _pids_on_port(port: int) -> list[int]:
    r = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True)
    return [int(x) for x in r.stdout.split()]


def _env():
    e = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
    e["PATH"] = EXTRA_PATH
    return e


def do_action(p: dict, action_id: str, op: str) -> str:
    """Runs only actions declared in projects.json; the browser never sends a command line."""
    for job in p.get("jobs", []):
        if job["id"] == action_id:
            plist = HOME / "Library/LaunchAgents" / f"{job['label']}.plist"
            if op == "start":
                r = subprocess.run(["launchctl", "bootstrap", f"gui/{UID}", str(plist)], capture_output=True, text=True)
            elif op == "stop":
                r = subprocess.run(["launchctl", "bootout", f"gui/{UID}/{job['label']}"], capture_output=True, text=True)
            else:
                return "unknown op"
            return (r.stdout + r.stderr).strip() or f"{job['title']}: {op} ok"
    a = next((a for a in p.get("actions", []) if a["id"] == action_id), None)
    if not a:
        return f"no action {action_id!r} in {p['name']}"
    if a["kind"] == "server":
        if op == "start":
            if port_open(a["port"]):
                return f"{a['label']} is already running"
            log = open(p["dir"] / a.get("log", "hq-server.log"), "ab")
            subprocess.Popen(["/bin/zsh", "-c", a["start"]], cwd=p["dir"], stdout=log, stderr=log,
                             stdin=subprocess.DEVNULL, start_new_session=True, env=_env())
            for _ in range(40):
                time.sleep(0.25)
                if port_open(a["port"]): return f"{a['label']} started on port {a['port']}"
            return f"{a['label']} launched but port {a['port']} isn't answering yet (see {a.get('log')})"
        if op == "stop":
            pids = _pids_on_port(a["port"])
            for pid in pids:
                os.kill(pid, signal.SIGTERM)
            return f"{a['label']} stopped" if pids else f"{a['label']} wasn't running"
    if a["kind"] == "script" and op in ("run", "start"):
        r = subprocess.run(["/bin/zsh", "-c", a["run"]], cwd=p["dir"], capture_output=True, text=True,
                           timeout=180, env=_env())
        return _clip(r.stdout + r.stderr, 1500) or f"{a['label']}: done"
    return f"{a['label']} can't {op}"


# ─── quotas, helpers, vitals ──────────────────────────────────────
def _cap(path: Path, pattern: str, default: int) -> int:
    try:
        m = re.search(pattern, path.read_text())
        return int(m.group(1)) if m else default
    except OSError:
        return default


# ─── allowances: every limit we live under (allowances.json; add new ones there) ──
ALLOW = ROOT / "allowances.json"
EVENTS = DATA / "usage_events.jsonl"
CLAUDE_USAGE = DATA / "claude_usage.json"


def _window(reset: str):
    """(start, next reset) of today's window in the allowance's own time zone."""
    from zoneinfo import ZoneInfo
    tz = {"utc": timezone.utc, "pacific": ZoneInfo("America/Los_Angeles")}.get(reset)
    now = datetime.now(tz) if tz else datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _reset_label(t: datetime) -> str:
    loc = t.astimezone(); days = (loc.date() - datetime.now().astimezone().date()).days
    return ("" if days <= 0 else "tmrw " if days == 1 else loc.strftime("%a ")) + loc.strftime("%H:%M")


def use(aid: str, n: float = 1, note: str = ""):
    DATA.mkdir(parents=True, exist_ok=True)
    with EVENTS.open("a") as f:
        f.write(json.dumps({"id": aid, "n": n, "at": time.time(), "note": note}) + "\n")


def _events_since(aid: str, t0: float) -> float:
    total = 0
    try:
        for l in EVENTS.read_text().splitlines():
            try: e = json.loads(l)
            except ValueError: continue
            if e.get("id") == aid and e.get("at", 0) >= t0: total += e.get("n", 0)
    except OSError:
        pass
    return int(total) if float(total).is_integer() else round(total, 1)


def allowances(projects) -> list[dict]:
    _from_example(ALLOW)
    pdir = {p["name"]: p["dir"] for p in projects}; out = []
    rows = _read_json(ALLOW, {}).get("allowances", [])
    listed = {a.get("via") for a in rows if a.get("kind") == "helperlog"}
    rows += [{"id": f"{n}_free", "label": f"{n.title()} requests", "kind": "helperlog", "via": n, "reset": "utc",
              "note": "auto-added: new ask-ai helper (add a cap in allowances.json)"}
             for n in helper_names() if n != "ollama" and n not in listed]
    for a in rows:
        r = {"id": a["id"], "label": a["label"], "cap": a.get("cap"), "unit": a.get("unit", ""), "note": a.get("note", ""),
             "project": a.get("project"), "link": a.get("link"), "used": None, "resets": None}
        kind = a.get("kind", "counter")
        if kind == "claude":
            u = _read_json(CLAUDE_USAGE, {}); w = (u.get("rate_limits") or {}).get(a["window"])
            if not w:
                r["note"] = "waiting for a Claude session to report"
            elif w.get("resets_at") and w["resets_at"] < time.time():
                r["used"], r["note"] = 0, "window has reset"
            else:
                r["used"] = round(w.get("used_percentage") or 0)
                if w.get("resets_at"): r["resets"] = _reset_label(datetime.fromtimestamp(w["resets_at"]))
                r["note"] = f"as of {_ago(time.time() - u.get('at', 0))} ago"
            out.append(r); continue
        start, nxt = _window(a.get("reset", "local")); r["resets"] = _reset_label(nxt)
        d = pdir.get(a.get("project"))
        try:
            if kind == "counter":
                r["used"] = _events_since(a["id"], start.timestamp())
            elif kind == "uploads" and d:
                n = 0
                for l in (d / "data/uploads.jsonl").read_text().splitlines():
                    try: j = json.loads(l)
                    except ValueError: continue
                    if j.get("platform") == a["platform"] and j.get("at") and datetime.fromisoformat(j["at"]).astimezone() >= start:
                        n += 1
                r["used"] = n
            elif kind == "sqlite" and d:
                db = sqlite3.connect(f"file:{d / a['db']}?mode=ro", uri=True, timeout=2)
                r["used"] = db.execute(a["query"], (start.date().isoformat(),)).fetchone()[0]; db.close()
            elif kind == "helperlog":
                r["used"] = sum(1 for e in _helper_entries() if e.get("via", "").startswith(a["via"])
                                and _ts(e["at"]) and _ts(e["at"]).astimezone() >= start)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            pass
        out.append(r)
    return out


def statusline():
    """Claude Code status line: shows plan usage and saves it for the hub (the only official source)."""
    try: j = json.load(sys.stdin)
    except ValueError: j = {}
    rl = j.get("rate_limits")
    if rl:
        _write_json(CLAUDE_USAGE, {"rate_limits": rl, "at": time.time()})
    else:
        rl = _read_json(CLAUDE_USAGE, {}).get("rate_limits") or {}
    bits = []
    for key, name in (("five_hour", "5h"), ("seven_day", "wk")):
        w = rl.get(key)
        if w and (not w.get("resets_at") or w["resets_at"] > time.time()):
            b = f"{name} {round(w.get('used_percentage') or 0)}%"
            if w.get("resets_at"): b += " ↻" + _reset_label(datetime.fromtimestamp(w["resets_at"]))
            bits.append(b)
    model = (j.get("model") or {}).get("display_name")
    cwd = (j.get("workspace") or {}).get("current_dir") or j.get("cwd")
    p = project_for(cwd, load_projects()) if cwd else None
    print("HQ ◆ " + " · ".join(bits + [x for x in (model, p and p["title"]) if x]))


def _helper_entries() -> list[dict]:
    entries, cur = [], None
    try:
        lines = (HOME / ".ai-shared/handoff-log.md").read_text(errors="ignore").splitlines()[-4000:]
    except OSError:
        lines = []
    for line in lines:
        if line.startswith("## "):
            cur = {"at": line[3:].strip()}; entries.append(cur)
        elif cur is not None:
            m = re.match(r"- via: (\S+) \| exit: (\S+)", line)
            if m: cur["via"], cur["exit"] = m.groups()
            elif line.startswith("- task: "): cur["task"] = line[8:]
    return entries


ASK_AI = HOME / ".local" / "bin" / "ask-ai"


def helper_names() -> list[str]:
    """Backends in ask-ai's fallback order, read from its own `backends=(...)` line, so a newly added chatbot shows up in HQ by itself."""
    try:
        m = re.search(r"^backends=\(([^)]*)\)", ASK_AI.read_text(), re.M)
        if m and m.group(1).split(): return m.group(1).split()
    except OSError:
        pass
    return ["gemini", "nvidia", "openrouter", "ollama"]


def helpers() -> list[dict]:
    entries = _helper_entries()
    now = datetime.now(); out = []
    for name in helper_names():
        mine = [e for e in entries if e.get("via", "").startswith(name)]
        last = mine[-1] if mine else None
        when = None
        if last:
            try: when = datetime.strptime(last["at"], "%Y-%m-%d_%H%M%S")
            except ValueError: pass
        day = sum(1 for e in mine if _ts(e["at"]) and (now - _ts(e["at"])).total_seconds() < 86400)
        h = {"name": name, "last": _ago((now - when).total_seconds()) + " ago" if when else "never",
             "count24": day, "task": _clip(last.get("task") if last else "", 90),
             "status": "ok" if last and last.get("exit") == "0" else "unknown" if not last else "error"}
        if name == "ollama":
            h["status"] = "up" if port_open(11434) else "down"
        if name == "gemini":  # ask-ai only logs the backend that answered; gemini's failures live in results/*.err
            f = _gemini_fail({e["at"] for e in mine if e.get("exit") == "0"})
            if f and (not when or f["t"] > when.timestamp()):
                h.update(status="error", fail=f["why"], fails24=f["n24"],
                         last=f"tried {_ago(time.time() - f['t'])} ago")
        out.append(h)
    return out


def _gemini_fail(ok_runs=frozenset()):
    """Latest gemini failure from ask-ai's .err files: when, why, and how many in the last 24h."""
    try:
        errs = sorted((HOME / ".ai-shared/results").glob("*.err"), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return None
    now, last, n24 = time.time(), None, 0
    for f in errs[:300]:
        try:
            mt = f.stat().st_mtime
            txt = f.read_text(errors="ignore")
        except OSError:
            continue
        # ask-ai also notes "gemini model: X" on success; only real gemini errors from runs gemini didn't answer count
        bad = [l for l in txt.lower().splitlines() if "gemini" in l and not l.startswith("gemini model:")]
        if not bad or f.stem in ok_runs:
            continue
        txt = "\n".join(bad)
        if now - mt < 86400: n24 += 1
        if last is None:
            low = txt.lower()
            why = "free quota used up" if "quota" in low or "429" in low else "Google busy (503)" if "503" in low \
                else "timed out" if "timed out" in low else "not signed in" if "auth" in low or "login" in low else "error"
            last = {"t": mt, "why": why}
        elif now - mt >= 86400:
            break
    if last: last["n24"] = n24
    return last


def _ts(s):
    try: return datetime.strptime(s, "%Y-%m-%d_%H%M%S")
    except ValueError: return None


def _sh(cmd, timeout=3):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def vitals() -> dict:
    load = os.getloadavg()[0]; cpus = os.cpu_count() or 1
    m = re.search(r"(\d+)%", _sh(["memory_pressure", "-Q"]))
    sw = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", _sh(["sysctl", "vm.swapusage"]))
    th = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", _sh(["pmset", "-g", "therm"]))
    wd = ""
    try:
        wd = (ROOT / "data/watchdog.log").read_text(errors="ignore").strip().splitlines()[-1]
    except (OSError, IndexError):
        pass
    return {"load": round(load, 2), "cpus": cpus, "cpu_pct": min(100, round(load / cpus * 100)),
            "mem_free": int(m.group(1)) if m else None,
            "swap_used": round(float(sw.group(2)) / 1024, 1) if sw else None,
            "swap_total": round(float(sw.group(1)) / 1024, 1) if sw else None,
            "speed_limit": int(th.group(1)) if th else 100, "watchdog": _clip(wd, 200)}


# ─── shared work log (one per project, every session reads/writes it) ──
def shared_entries(name: str, n=None) -> list[dict]:
    f = SHARED / f"{name}.jsonl"
    try:
        lines = f.read_text().splitlines()
    except OSError:
        return []
    out = []
    for l in lines[-(n or 400):]:
        try: out.append(json.loads(l))
        except ValueError: pass
    return out


def shared_append(name: str, entry: dict, replace_key=None):
    SHARED.mkdir(parents=True, exist_ok=True)
    f = SHARED / f"{name}.jsonl"
    entries = shared_entries(name, 400)
    if replace_key and entries and entries[-1].get("key") == replace_key:
        entries[-1] = entry
    else:
        entries.append(entry)
    tmp = f.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text("".join(json.dumps(e) + "\n" for e in entries[-400:]))
    os.replace(tmp, f)


def fmt_entry(e: dict) -> str:
    s = f"[{e.get('at', '')} · {e.get('where', '?')} {e.get('sid', '')}] asked: {e.get('ask', '')}"
    if e.get("did"): s += f"\n   did: {e['did']}"
    if e.get("said"): s += f"\n   result: {e['said']}"
    return s


START = HOME / "Desktop" / "Claude Start"


def autosync_projects() -> list[str]:
    """Register any new project in ~/Desktop/Claude Start (a link or a non-empty folder) that HQ doesn't know yet.
    Runs from the Claude Code hooks (launchd itself can't read Desktop). Only adds, never removes or edits.
    Skip a folder by listing its name in projects.json "autosync_ignore"."""
    try:
        reg = json.loads(REG.read_text())
    except (OSError, ValueError):
        return []
    known = {Path(os.path.expanduser(p["path"])).resolve() for p in reg["projects"]}
    names = {p["name"] for p in reg["projects"]}
    skip = set(reg.get("autosync_ignore", []))
    added = []
    try:
        entries = sorted(START.iterdir())
    except OSError:
        return []
    for e in entries:
        if e.name.startswith(".") or e.name in skip or e.name in names: continue
        try:
            d = e.resolve()
            if not d.is_dir() or d in known or not any(d.iterdir()): continue
        except OSError:
            continue
        reg["projects"].append({"name": e.name, "title": e.name.replace("-", " ").replace("_", " ").title(),
                                "path": str(d).replace(str(HOME), "~"), "color": "#3ff2ff", "stage": "idea"})
        known.add(d); names.add(e.name); added.append(e.name)
    if added:
        REG.write_text(json.dumps(reg, indent=2) + "\n")
    return added


def hook(event: str):
    try:
        inp = json.load(sys.stdin)
    except ValueError:
        return
    if event in ("session-start", "stop"):
        try: autosync_projects()
        except Exception: pass  # a hook must never break a Claude session
    sid = (inp.get("session_id") or "")[:8]
    brief = ""
    if event == "session-start" and inp.get("source", "startup") in ("startup", "clear"):   # every new chat, in any folder
        try: brief = past_brief(sid)
        except Exception: pass
    projects = load_projects()
    p = project_for(inp.get("cwd"), projects)
    if not p:
        if brief: print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief}}))
        return
    seen_f = SHARED / ".seen.json"
    if event == "stop":
        _hook_stop(p, sid, inp)
        return
    entries = shared_entries(p["name"])
    seen = _read_json(seen_f, {})
    if event == "session-start":
        # Up to 12 entries, at most 4 per session, so one busy session can't crowd out the others.
        others, per = [], {}
        for e in reversed([e for e in entries if e.get("sid") != sid]):
            if per.get(e.get("sid"), 0) >= 4: continue
            per[e.get("sid")] = per.get(e.get("sid"), 0) + 1
            others.append(e)
            if len(others) >= 12: break
        others.reverse()
        seen[sid] = len(entries)
        _write_json(seen_f, seen)
        agent = ""
        try:
            ts = [t for t in J.tasks(p["name"]) if t["status"] in ("proposed", "approved", "doing", "blocked")]
            agent = (f"\n[hq agent folder] This project's PM agent lives in {J.adir(p['name'])}/ (README.md explains it). "
                     f"ROLE.md = the user's standing orders; notes.md = PM memory; outbox/ = latest results. To hand the PM a job "
                     f"that runs in the background, use `hq inbox {p['name']} \"...\"`. Open tasks: "
                     + ("; ".join(f"#{t['id']} [{t['status']}] {t['title'][:80]}" for t in ts[-8:]) or "none"))
        except Exception:
            pass
        if others or agent or brief:
            ctx = (brief + "\n\n" if brief else "") + (f"[hq shared log: project '{p['title']}'] Recent work by other Claude sessions on this project "
                   f"(terminal, phone, hub). Build on it; don't redo it.\n" + "\n".join(fmt_entry(e) for e in others)
                   + f"\nOlder history: {SHARED / (p['name'] + '.jsonl')} (one JSON entry per line) — read it only if needed." + agent)
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))
    elif event == "prompt":
        start = seen.get(sid, len(entries))
        new = [e for e in entries[start:] if e.get("sid") != sid][-6:]
        seen[sid] = len(entries)
        _write_json(seen_f, seen)
        if new:
            ctx = (f"[hq shared log: project '{p['title']}'] Since your last message, other sessions did this:\n"
                   + "\n".join(fmt_entry(e) for e in new))
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}))


def _hook_stop(p, sid, inp):
    recs = _tail_records(Path(inp.get("transcript_path", "")), 600_000)
    if not any(r.get("type") == "user" and _user_text(r) for r in recs):
        recs = _tail_records(Path(inp.get("transcript_path", "")), 4_000_000)
    idx = None
    for i, r in enumerate(recs):
        if r.get("type") == "user" and _user_text(r): idx = i
    if idx is None:
        return
    ask_rec = recs[idx]
    files, cmds, said, tools, entry = [], [], None, 0, ask_rec.get("entrypoint")
    for r in recs[idx + 1:]:
        if r.get("type") != "assistant": continue
        for it in (r.get("message") or {}).get("content") or []:
            if not isinstance(it, dict): continue
            if it.get("type") == "tool_use":
                tools += 1; n = it.get("name"); ti = it.get("input") or {}
                if n in ("Edit", "Write", "NotebookEdit", "MultiEdit") and ti.get("file_path"):
                    fp = str(ti["file_path"]).replace(str(p["dir"]) + "/", "").replace(str(HOME), "~")
                    if fp not in files: files.append(fp)
                elif n == "Bash" and ti.get("description"):
                    cmds.append(ti["description"])
            elif it.get("type") == "text" and it.get("text", "").strip():
                said = it["text"]
    if tools == 0:
        return  # plain chat, nothing worth sharing
    did = []
    if files: did.append("edited " + ", ".join(files[:6]) + (f" +{len(files) - 6} more" if len(files) > 6 else ""))
    if cmds: did.append("ran: " + "; ".join(cmds[-4:]))
    where = {"cli": "terminal", "sdk-cli": "hub/headless"}.get(entry or "", entry or "?")
    key = f"{sid}:{ask_rec.get('timestamp')}"
    shared_append(p["name"], {"key": key, "at": datetime.now().strftime("%m-%d %H:%M"), "sid": sid, "where": where,
                              "ask": _clip(_user_text(ask_rec), 220), "did": _clip(" · ".join(did), 300),
                              "said": _clip(said, 260)}, replace_key=key)


# ─── hub chat (typed only; runs headless Claude in the project folder) ──
BUSY: set[str] = set()
BUSY_LOCK = threading.Lock()


def _pq_file(p): return p["dir"] / "data" / "post_queue.json"
def pq_load(p) -> list[dict]:
    f = _pq_file(p)
    if not f.exists(): return []
    try:
        q = json.loads(f.read_text())
        if isinstance(q, list): return q
    except ValueError:
        pass
    raise RuntimeError(f"{f} is unreadable; fix or remove it before changing the queue")


class _pq_lock:
    """Cross-process lock (hub, CLI, worker) around queue changes and worker start."""
    def __init__(self, p): self.f = p["dir"] / "data" / "post_queue.lock"
    def __enter__(self):
        import fcntl
        self.f.parent.mkdir(parents=True, exist_ok=True); self.h = open(self.f, "a"); fcntl.flock(self.h, fcntl.LOCK_EX); return self
    def __exit__(self, *a):
        import fcntl
        fcntl.flock(self.h, fcntl.LOCK_UN); self.h.close()


def _posted_platforms(p, clip) -> list[str]:
    return sorted({u.get("platform") for u in _uploads(p) if u.get("clip") == clip and u.get("platform")})
def pq_save(p, q): _write_json(_pq_file(p), q)
def _pq_pidfile(p): return p["dir"] / "data" / "hq_poster.pid"


def _uploads(p) -> list[dict]:
    out = []
    try:
        for l in (p["dir"] / "data/uploads.jsonl").read_text().splitlines():
            try: out.append(json.loads(l))
            except ValueError: pass
    except OSError:
        pass
    return out


def pq_worker_pid(p):
    try:
        pid = int(_pq_pidfile(p).read_text()); os.kill(pid, 0); return pid
    except (OSError, ValueError):
        return None


def _clip_title(mp4: Path) -> str:
    try:
        m = re.search(r"=== YouTube Shorts ===\s*\nTitle:\s*(.+)", mp4.with_suffix(".txt").read_text(errors="ignore"))
        return m.group(1).strip() if m else mp4.stem
    except OSError:
        return mp4.stem


def pq_candidates(p) -> list[dict]:
    d = p["dir"]; verdicts = _read_json(d / "data/ui_verdicts.json", {})
    posted = {u.get("clip") for u in _uploads(p)}
    queued = {e["clip"] for e in pq_load(p) if e["status"] != "removed"}
    want = [k for k, v in verdicts.items() if v.get("verdict") == "approved" and k not in posted and k not in queued]
    if not want: return []
    idx = {m.stem: m for m in (d / "clips").rglob("*.mp4") if not {"_studio", "_rejected"} & set(m.parts) and not any(x.startswith("_archive") for x in m.parts)}
    return [{"clip": k, "file": str(idx[k].relative_to(d)), "title": _clip_title(idx[k])} for k in want if k in idx]


def pq_state(p) -> dict:
    a = p.get("post_auto") or {}
    try:
        q = [e for e in pq_load(p) if e["status"] != "removed"][-20:]
    except RuntimeError as e:
        return {"candidates": [], "queue": [], "worker": False, "auto": None, "halted": True, "error": str(e)}
    pid = pq_worker_pid(p)
    if not pid and any(e["status"] == "posting" for e in q):  # a worker that died mid-post must not leave "posting"
        with _pq_lock(p):
            full = pq_load(p)
            for e in full:
                if e["status"] == "posting":
                    done = _posted_platforms(p, e["clip"])
                    e["status"] = "needs-you"
                    e["note"] = _clip(f"worker ended mid-post (last step: {e.get('note') or 'unknown'}); logged so far: "
                                      f"{', '.join(done) or 'none'}. Check the platforms before retrying.", 300)
            pq_save(p, full); q = [e for e in full if e["status"] != "removed"][-20:]
    for e in q: e["posted_to"] = _posted_platforms(p, e["clip"])
    halted = any(e["status"] in ("needs-you", "failed") for e in q)
    return {"candidates": pq_candidates(p), "queue": q[::-1], "worker": bool(pid), "halted": halted,
            "auto": (f"{a.get('from')}–{a.get('to')}" + (" · paused until you clear the problem" if halted else "")) if a else None}


# checks that only make a post WAIT (timing, daily cap, series order), not block it. This name was used below but
# never defined, so any failed check crashed pq_add with a NameError (found 2026-12-07).
CONTENT_FAILS_OK = ("min since our last", "quota has room", "series: previous part", "audience: ")   # these only skip that platform


def pq_add(p, clip: str) -> str:
    c = next((c for c in pq_candidates(p) if c["clip"] == clip), None)
    if not c: return "not an approved, unposted clip"
    # series (2026-12-07): queue parts in order, so the worker (oldest first) posts them in order
    txt = (p["dir"] / c["file"]).with_suffix(".txt")
    m = re.search(r"^SERIES: (\S+) part (\d+)/(\d+)", txt.read_text(errors="replace"), re.M) if txt.exists() else None
    if m and int(m.group(2)) > 1:
        prev = f"{m.group(1)}p{int(m.group(2)) - 1}"
        if prev not in {e["clip"] for e in pq_load(p) if e["status"] != "removed"} | {u.get("clip") for u in _uploads(p)}:
            return f"Queue Part {int(m.group(2)) - 1} first: series parts post in order"
    code = ("import json,sys;from pathlib import Path;from " + p.get("post_check_module", "checks") + " import preflight\n"
            "print(json.dumps({pl:[list(x) for x in preflight(Path(sys.argv[1]),pl)] for pl in sys.argv[2:]}))")
    plats = p.get("post_platforms", ["youtube"])
    r = subprocess.run([shutil.which("uv", path=EXTRA_PATH) or "uv", "run", "--quiet", "python", "-c", code, c["file"], *plats],
                       cwd=p["dir"], capture_output=True, text=True, timeout=240, env=_env())
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return "checks didn't run: " + _clip(r.stderr, 300)
    blocking, waiting = [], []
    for pl, checks in res.items():
        for name, ok, detail in checks:
            if not ok:
                (waiting if any(k in name for k in CONTENT_FAILS_OK) else blocking).append(f"{pl}: {name} ({_clip(detail, 80)})")
    if blocking:
        return "Not queued. Fix first: " + "; ".join(dict.fromkeys(blocking))
    with _pq_lock(p):
        q = pq_load(p)
        if any(e["clip"] == clip and e["status"] != "removed" for e in q): return "already queued"
        q.append({**c, "status": "queued", "queued_at": datetime.now().strftime("%m-%d %H:%M"), "note": "; ".join(waiting)})
        pq_save(p, q)
    return "queued" + (f" (will wait: {'; '.join(waiting)})" if waiting else "")


def pq_set(p, clip: str, status: str, note: str = "") -> str:
    with _pq_lock(p):
        q = pq_load(p); hit = False
        for e in q:
            if e["clip"] == clip and e["status"] != "removed":
                if status == "queued" and e["status"] in ("needs-you", "failed"):   # a retry keeps the history
                    done = _posted_platforms(p, clip)
                    note = f"retry ({note or 'by you'}); already posted: {', '.join(done) or 'none'}; before: {e.get('note', '')}"
                e["status"], hit = status, True
                if note: e["note"] = _clip(note, 300)
                e["updated"] = datetime.now().strftime("%m-%d %H:%M")
        pq_save(p, q)
    return "ok" if hit else f"{clip} isn't in the queue"


def pq_log_post(p, clip: str, platform: str, url: str) -> str:
    if platform in _posted_platforms(p, clip): return f"already logged: {clip} on {platform}"
    e = next((e for e in pq_load(p) if e["clip"] == clip), None)
    rec = {"clip": clip, "file": e["file"] if e else "", "platform": platform, "url": url, "privacy": "public",
           "at": datetime.now().isoformat(timespec="seconds"), "method": "chrome (hq worker)",
           "account": (p.get("post_accounts") or {}).get(platform, ""), "submitted": False}
    with (p["dir"] / "data/uploads.jsonl").open("a") as f:
        f.write(json.dumps(rec) + "\n")
    return "logged"


def pq_submitted(p, clip: str, platform: str) -> str:
    f = p["dir"] / "data/uploads.jsonl"; lines = f.read_text().splitlines(); hit = None
    for i, l in enumerate(lines):
        try: j = json.loads(l)
        except ValueError: continue
        if j.get("clip") == clip and j.get("platform") == platform: hit = (i, j)
    if not hit: return "no such post logged"
    hit[1]["submitted"] = True; hit[1]["submitted_at"] = datetime.now().isoformat(timespec="seconds")
    lines[hit[0]] = json.dumps(hit[1]); f.write_text("\n".join(lines) + "\n")
    return "marked submitted"


def pq_studio(p, clip: str) -> str:
    """Upload copy under 10 MB (Chrome's file-upload cap) in clips/_studio/."""
    e = next((e for e in pq_load(p) if e["clip"] == clip), None)
    if not e: return "not in the queue"
    src = p["dir"] / e["file"]; out = p["dir"] / "clips/_studio" / f"{clip}.mp4"; out.parent.mkdir(exist_ok=True)
    if src.stat().st_size < 9.5e6:
        shutil.copy2(src, out); return str(out)
    ff = next(iter(sorted((p["dir"] / ".venv").rglob("ffmpeg"))), None) or shutil.which("ffmpeg", path=EXTRA_PATH)
    probe = subprocess.run([str(ff), "-i", str(src)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", probe)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 60
    for target in (9.0, 8.0, 7.0):
        kbps = max(300, int(target * 8 * 1000 / dur) - 128)
        subprocess.run([str(ff), "-y", "-loglevel", "error", "-i", str(src), "-c:v", "libx264", "-b:v", f"{kbps}k",
                        "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-c:a", "aac", "-b:a", "128k", str(out)], check=True)
        if out.stat().st_size < 9.8e6: return str(out)
    return f"couldn't get under 10 MB: {out}"


# the posting worker: Chrome (incl. file upload) + its own hq and pre-post check commands + reading the rules; nothing else
PQ_TOOLS = ["Read", "Bash(hq postq *)", "Bash(uv run * check *)",
            "mcp__claude-in-chrome__tabs_context_mcp", "mcp__claude-in-chrome__tabs_create_mcp", "mcp__claude-in-chrome__tabs_close_mcp",
            "mcp__claude-in-chrome__navigate", "mcp__claude-in-chrome__get_page_text", "mcp__claude-in-chrome__find",
            "mcp__claude-in-chrome__read_page", "mcp__claude-in-chrome__computer", "mcp__claude-in-chrome__browser_batch",
            "mcp__claude-in-chrome__javascript_tool", "mcp__claude-in-chrome__form_input", "mcp__claude-in-chrome__file_upload"]
PQ_NEVER = ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task", "Bash(rm *)", "Bash(curl *)"]


def _pq_allowed(p) -> bool:
    """data/POST_QUEUE_OK (user 2026-12-08: "post or schedule the 4"): the post queue may run while the project is paused.
    Holds the clips allowed, one per line; it's removed once none of them is still queued."""
    f = p["dir"] / "data" / "POST_QUEUE_OK"
    if not f.exists(): return False
    ok = {x.strip() for x in f.read_text().splitlines() if x.strip() and not x.startswith("#")}
    q = pq_load(p)
    if not any(e["clip"] in ok and e["status"] == "queued" for e in q):
        f.unlink(); return False
    return all(e["clip"] in ok for e in q if e["status"] == "queued")   # anything else queued: stay paused


def pq_run(p, why="manual") -> str:
    held = [f["label"] for f in p.get("flags", []) if (p["dir"] / f["file"]).exists()]
    if held and _pq_allowed(p): held = []   # user let the queued clips post while the rest stays paused
    if held: return f"{p.get('title', p['name'])} is {', '.join(held).lower()} ({p['flags'][0]['file']}); resume it before posting"
    with _pq_lock(p):
        return _pq_start(p, why)


def _pq_start(p, why) -> str:
    if pq_worker_pid(p): return "the posting worker is already running"
    if not any(e["status"] == "queued" for e in pq_load(p)): return "nothing queued"
    w = (_read_json(CLAUDE_USAGE, {}).get("rate_limits") or {}).get("five_hour") or {}
    if (w.get("used_percentage") or 0) >= 85 and (w.get("resets_at") or 0) > time.time():
        return f"Claude 5-hour usage is at {round(w['used_percentage'])}%; waiting for the reset"
    claude = shutil.which("claude", path=EXTRA_PATH) or "claude"
    prompt = (ROOT / ("post_worker.md" if (ROOT / "post_worker.md").exists() else "post_worker.example.md")).read_text()
    log_path = p["dir"] / "data/logs/hq_poster.log"; log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "ab"); log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M} worker start ({why})\n".encode()); log.flush()
    proc = subprocess.Popen([claude, "-p", prompt, "--chrome", "--output-format", "text", "--allowedTools", *PQ_TOOLS,
                             "--disallowedTools", *PQ_NEVER],
                            cwd=p["dir"], stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, env=_env())
    _pq_pidfile(p).write_text(str(proc.pid))
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it so it doesn't linger as a zombie
    return "posting worker started"


def pq_scheduler():
    """Inside `hq serve`: every 5 min, start the worker for queued clips inside the allowed hours, 45+ min after the last post."""
    while True:
        try:
            for p in load_projects():
                a = p.get("post_auto")
                if not (p.get("post_queue") and a) or pq_worker_pid(p): continue
                now = datetime.now().strftime("%H:%M")
                q = pq_load(p)
                if not (a["from"] <= now < a["to"]) or not any(e["status"] == "queued" for e in q): continue
                if any(e["status"] in ("needs-you", "failed") for e in q): continue   # halted until the user clears it
                last = max((u.get("at", "") for u in _uploads(p)), default="")
                if last and (datetime.now() - datetime.fromisoformat(last)).total_seconds() < 45 * 60: continue
                st = p["dir"] / "data/logs/hq_poster.log"   # a run that posted nothing (all waiting on timing): no new run for 45 min
                if st.exists() and time.time() - st.stat().st_mtime < 45 * 60: continue
                pq_run(p, "auto")
        except Exception as e:  # never let the scheduler kill the hub
            print(f"scheduler: {e}", flush=True)
        time.sleep(300)


# ─── state for the hub and `hq status` ────────────────────────────
_CACHE = {"t": 0, "v": None}
_CACHE_LOCK = threading.Lock()


def state() -> dict:
    with _CACHE_LOCK:
        if _CACHE["v"] and time.time() - _CACHE["t"] < 3:
            return _CACHE["v"]
        projects = load_projects(); ld = launchd(); ss = sessions(projects); out = []
        allow = allowances(projects)
        for p in projects:
            mine = [s for s in ss if s["project"] == p["name"]]
            flags = [f["label"] for f in p.get("flags", []) if (p["dir"] / f["file"]).exists()]
            jobs = []
            for j in p.get("jobs", []):
                L = ld.get(j["label"])
                st = "off" if not L else "running" if L["pid"] else "scheduled"
                jobs.append({"id": j["id"], "title": j["title"], "state": st,
                             "pid": L and L["pid"], "exit": L and L["exit"]})
            acts = [{"id": a["id"], "label": a["label"], "kind": a["kind"], "confirm": a.get("confirm", False),
                     "running": port_open(a["port"]) if a["kind"] == "server" else None} for a in p.get("actions", [])]
            links = [{"label": l["label"], "url": l["url"], "port": l.get("port"),
                      "up": port_open(l["port"]) if l.get("port") else None} for l in p.get("links", [])]
            working = sum(1 for s in mine if s["status"] == "working")
            jobs_running = sum(1 for j in jobs if j["state"] == "running")
            status = "alert" if flags else "working" if working or jobs_running else \
                "recent" if any(s["status"] == "recent" for s in mine) else "idle"
            out.append({"name": p["name"], "title": p["title"], "color": p.get("color", "#3ff2ff"), "stage": p.get("stage", "idea"),
                        "path": str(p["dir"]).replace(str(HOME), "~"), "exists": p["dir"].exists(),
                        "status": status, "flags": flags, "sessions": len(mine), "working": working,
                        "jobs": jobs, "actions": acts, "links": links,
                        "quotas": [a for a in allow if a["project"] == p["name"]],
                        "postq": pq_state(p) if p.get("post_queue") else None,
                        "shared": shared_entries(p["name"], 12)[::-1]})
        rn = J.runs()
        for o in out:
            o["pm"] = {"name": pm_name(o), "report": J.report(o["name"]), "tasks": J.tasks(o["name"])[-15:], "inbox": len(J.inbox_pending(o["name"])),
                       "running": (rn.get(o["name"]) or {}).get("label")}
        v = {"now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "vitals": vitals(), "projects": out, "jarvis": J.summary(),
             "sessions": ss[:30], "helpers": helpers(), "allowances": allow}
        _CACHE.update(t=time.time(), v=v)
        return v


def print_status():
    s = state(); v = s["vitals"]
    print(f"HQ  {s['now']}   cpu {v['cpu_pct']}%  mem free {v['mem_free']}%  swap {v['swap_used']}/{v['swap_total']} GB"
          f"  speed limit {v['speed_limit']}%")
    if v["watchdog"]: print(f"  watchdog: {v['watchdog']}")
    for p in s["projects"]:
        mark = {"working": "●", "recent": "◐", "idle": "○", "alert": "▲"}[p["status"]]
        extra = " ".join(f"[{f}]" for f in p["flags"])
        print(f"\n{mark} {p['title']:<18} {p['status']:<8} sessions {p['sessions']}  {extra}  {p['path']}")
        for j in p["jobs"]: print(f"    job  {j['title']:<26} {j['state']}")
        for a in p["actions"]:
            if a["kind"] == "server": print(f"    srv  {a['label']:<26} {'up' if a['running'] else 'down'}")
        for q in p["quotas"]:
            print(f"    cap  {q['label']:<26} {q['used'] if q['used'] is not None else '?'}"
                  f"{'/' + str(q['cap']) if q['cap'] else ''} {q.get('note', '')}")
    print("\nClaude sessions (48h):")
    for x in s["sessions"][:8]:
        print(f"  {x['status']:<8} {x['age']:>4}  {x['project'] or '-':<16} {x['sid']}  {x['ask'][:70]}")
    print("\nHelper AIs:")
    for h in s["helpers"]:
        print(f"  {h['name']:<11} {h['status']:<8} last {h['last']:<10} {h['count24']} in 24h")


# ─── auth ──────────────────────────────────────────────────────────
FAILS = {"n": 0, "until": 0.0}


def _hash(code: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", code.encode(), bytes.fromhex(salt), 300_000).hex()


def set_passcode():
    a = getpass.getpass("New hub passcode (8+ characters): ")
    if len(a) < 8: sys.exit("Too short: use at least 8 characters.")
    if getpass.getpass("Again: ") != a: sys.exit("They didn't match.")
    salt = secrets.token_hex(16)
    _write_json(AUTH, {"salt": salt, "hash": _hash(a, salt), "tokens": {}, "guests": _read_json(AUTH, {}).get("guests", {})}, mode=0o600)
    print("Passcode saved. Every phone/browser is logged out and must sign in again (guest links keep working).")


def _token_ok(tok: str | None) -> bool:
    if not tok: return False
    a = _read_json(AUTH, {})
    h = hashlib.sha256(tok.encode()).hexdigest()
    exp = a.get("tokens", {}).get(h)
    return bool(exp and exp > time.time()) or h in a.get("guests", {})


def _guest(tok: str | None) -> dict | None:
    """A guest link's owner ({"who", "project"}), or None for your own login."""
    if not tok: return None
    return _read_json(AUTH, {}).get("guests", {}).get(hashlib.sha256(tok.encode()).hexdigest())


def guest_cmd(op: str, who: str | None, project: str | None):
    """Personal links. With a project, the link opens only that project's desk page (nothing else in HQ is visible);
    without one, it works like your own login.
    Only the hash is stored, so a link is shown once; making a new one for the same person cancels the old one."""
    a = _read_json(AUTH, {})
    if not a: sys.exit("Set the hub passcode first: hq passcode")
    g = a.setdefault("guests", {})
    mine = [h for h, v in g.items() if who and v["who"] == who]
    if op == "list":
        for v in g.values(): print(f"  {v['who']:<14} {v.get('project') or '-':<18} made {v['at']}")
        return print("  (no guest links)") if not g else None
    if not who: sys.exit("Say who: hq guest add|set|rm <who> [project]")
    if project: get_project(project)   # must exist
    if op == "rm":
        for h in mine: del g[h]
        _write_json(AUTH, a, mode=0o600); return print(f"{who}'s link no longer works." if mine else f"No link for {who}.")
    if op == "set":
        if not mine: sys.exit(f"No link for {who}: hq guest add {who} {project or ''}")
        for h in mine: g[h]["project"] = project
        _write_json(AUTH, a, mode=0o600); return print(f"{who}'s link now opens on {project or 'the whole hub'} (same link).")
    for h in mine: del g[h]
    tok = secrets.token_urlsafe(32)
    g[hashlib.sha256(tok.encode()).hexdigest()] = {"who": who, "project": project, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    _write_json(AUTH, a, mode=0o600)
    host = "your-mac.your-tailnet.ts.net"
    try:
        ts = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        host = json.loads(subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=10).stdout)["Self"]["DNSName"].rstrip(".")
    except Exception: pass
    print(f"Link for {who}{' (opens on ' + project + ')' if project else ''}. It's shown only this once and works like your passcode, so send it privately:")
    print(f"  https://{host}/g/{tok}")
    if mine: print("(Their old link has stopped working.)")


def _login(code: str) -> str | None:
    if time.time() < FAILS["until"]: return None
    a = _read_json(AUTH, {})
    if a and hmac.compare_digest(_hash(code, a["salt"]), a["hash"]):
        FAILS.update(n=0, until=0)
        tok = secrets.token_urlsafe(32)
        a["tokens"] = {k: v for k, v in a.get("tokens", {}).items() if v > time.time()}
        a["tokens"][hashlib.sha256(tok.encode()).hexdigest()] = time.time() + 30 * 86400
        _write_json(AUTH, a, mode=0o600)
        return tok
    FAILS["n"] += 1
    if FAILS["n"] >= 5:
        FAILS["until"] = time.time() + 60 * 2 ** min(FAILS["n"] - 5, 6)  # 1 min, 2, 4 … up to ~1 h
    return None


LOGIN_HTML = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>HQ</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#02070d;color:#bff8ff;
font:16px ui-monospace,Menlo,monospace}form{border:1px solid #3ff2ff55;padding:28px;border-radius:14px;box-shadow:0 0 40px #3ff2ff22;
text-align:center}input{background:#041520;border:1px solid #3ff2ff88;color:#e8fdff;padding:12px;border-radius:8px;font:inherit;
width:220px}button{margin-top:14px;background:#3ff2ff;color:#02070d;border:0;padding:10px 24px;border-radius:8px;font:inherit;
font-weight:700}.e{color:#ff6b7a;min-height:1.4em;margin-top:10px}h1{letter-spacing:.4em;font-weight:400;color:#3ff2ff}</style></head>
<body><form method=post action=/login><h1>H.Q.</h1><input type=password name=code autofocus autocomplete=current-password
placeholder=passcode><br><button>Unlock</button><div class=e>%s</div></form></body></html>"""


class Hub(http.server.BaseHTTPRequestHandler):
    server_version = "hq"

    def log_message(self, *a):
        pass

    def _host_ok(self) -> bool:  # blocks DNS-rebinding: only localhost or this Mac's tailnet name
        h = (self.headers.get("Host") or "").split(":")[0].lower()
        return h in ("127.0.0.1", "localhost") or h.endswith(".ts.net")

    def _tok(self):
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return c["hq"].value if "hq" in c else None

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)): body = json.dumps(body).encode()
        elif isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = min(int(self.headers.get("Content-Length") or 0), 64_000)
        return self.rfile.read(n)

    def do_GET(self):
        if not self._host_ok(): return self._send(403, "bad host", "text/plain")
        u = urlparse(self.path)
        if u.path.startswith("/g/"):   # guest link: becomes this browser's login, then opens the hub
            tok = u.path[3:]
            if time.time() < FAILS["until"] or not _guest(tok):
                FAILS["n"] += 1
                if FAILS["n"] >= 5: FAILS["until"] = time.time() + 60 * 2 ** min(FAILS["n"] - 5, 6)
                return self._send(404, "This link isn't valid any more. Ask for a new one.", "text/plain")
            secure = "" if (self.headers.get("Host") or "").startswith(("127.0.0.1", "localhost")) else "; Secure"
            return self._send(303, "", "text/plain", {"Location": "/desk", "Set-Cookie":
                              f"hq={tok}; HttpOnly; SameSite=Lax; Path=/; Max-Age={365 * 86400}{secure}"})
        if u.path in ("/theme.css", "/bar.js"):   # shared by the hub and the desk; no personal data
            return self._send(200, (ROOT / u.path[1:]).read_bytes(), "text/css" if u.path.endswith("css") else "text/javascript")
        if not _token_ok(self._tok()):
            page = u.path in ("/", "/desk")
            return self._send(200 if page else 401, LOGIN_HTML % "" if page else {"error": "login"},
                              "text/html" if page else "application/json")
        scope = (_guest(self._tok()) or {}).get("project")   # a guest link for one project sees only that project's desk
        if scope and u.path in ("/", "/api/state"):
            return self._send(303, "", "text/plain", {"Location": "/desk"}) if u.path == "/" else self._send(403, {"error": "not yours"})
        if u.path == "/":
            return self._send(200, (ROOT / "hub.html").read_bytes(), "text/html")
        if u.path == "/desk":
            return self._send(200, (ROOT / "desk.html").read_bytes(), "text/html")
        if u.path == "/api/desk":
            return self._send(200, J.desk(scope))
        if u.path == "/api/brief":   # the Brief button (bar.js): the latest Jarvis briefing, and whether a new one is being made
            if scope: return self._send(403, {"error": "not yours"})
            sm = J.summary()
            return self._send(200, {"brief": sm["brief"], "running": bool((sm.get("runs") or {}).get("jarvis"))})
        if u.path == "/api/state":
            g = _guest(self._tok())
            return self._send(200, {**state(), "viewer": g["who"] if g else None, "home": g.get("project") if g else None})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok(): return self._send(403, "bad host", "text/plain")
        u = urlparse(self.path)
        if u.path == "/login":
            code = parse_qs(self._body().decode(errors="ignore")).get("code", [""])[0]
            tok = _login(code)
            if not tok:
                wait = max(0, int(FAILS["until"] - time.time()))
                return self._send(401, LOGIN_HTML % (f"Locked for {wait}s" if wait else "Wrong passcode"), "text/html")
            secure = "" if (self.headers.get("Host") or "").startswith(("127.0.0.1", "localhost")) else "; Secure"
            return self._send(303, "", "text/plain", {"Location": "/", "Set-Cookie":
                              f"hq={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={30 * 86400}{secure}"})
        # API calls need the session cookie AND a custom header (another site can't send that without CORS approval).
        if not _token_ok(self._tok()) or self.headers.get("X-HQ") != "1":
            return self._send(401, {"error": "login"})
        scope = (_guest(self._tok()) or {}).get("project")   # a guest link for one project: no Jarvis, no other projects
        if scope and u.path == "/api/jarvis": return self._send(403, {"error": "not yours"})
        if u.path == "/api/voice":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 16000 * 2 * 35:   # up to ~35 s of 16 kHz int16 audio
                return self._send(413, {"error": "audio too long"})
            return self._send(200, stt(self.rfile.read(n)))
        try:
            j = json.loads(self._body() or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        if u.path == "/logout":
            return self._send(200, {"ok": True}, extra={"Set-Cookie": "hq=; Max-Age=0; Path=/"})
        if u.path == "/api/tts":
            text = re.sub(r"\s+", " ", str(j.get("text", ""))).strip()[:600]
            voice = re.sub(r"[^a-z_]", "", str(j.get("voice", "am_michael")))[:20]
            wav = tts(text, voice, max(.7, min(1.4, float(j.get("speed") or 1.0)))) if text else None
            return self._send(200, wav, "audio/wav") if wav else self._send(503, {"error": "voice unavailable"})
        if u.path == "/api/jarvis":
            op = str(j.get("op")); _CACHE["t"] = 0
            if op == "brief": return self._send(200, {"msg": J.brief("manual")})
            if op == "delegate": return self._send(200, {"msg": J.delegate(str(j.get("goal", ""))[:600])})
            if op == "watch": return self._send(200, {"msg": f"{len(J.watch())} active alerts"})
            return self._send(400, {"error": "bad op"})
        if u.path == "/api/desk":
            _CACHE["t"] = 0
            return self._send(200, J.desk_op(j, scope))
        try:
            p = next(p for p in load_projects() if p["name"] == j.get("project"))
        except StopIteration:
            return self._send(404, {"error": "no such project"})
        if scope and p["name"] != scope: return self._send(403, {"error": "not yours"})
        if u.path == "/api/pm":
            op, tid = str(j.get("op")), int(j.get("task") or 0); _CACHE["t"] = 0
            if op == "run": return self._send(200, {"msg": J.pm_run(p["name"], str(j.get("goal", ""))[:600])})
            if op == "approve":
                t = J.set_task(p["name"], tid, "approved")
                return self._send(200, {"msg": J.work(p["name"], tid) if t else "no such task"})
            if op == "reject": return self._send(200, {"msg": "rejected" if J.set_task(p["name"], tid, "rejected") else "no such task"})
            if op == "retry": return self._send(200, {"msg": J.work(p["name"], tid)})
            return self._send(400, {"error": "bad op"})
        if u.path == "/api/action":
            _CACHE["t"] = 0
            return self._send(200, {"msg": do_action(p, str(j.get("action")), str(j.get("op")))})
        if u.path == "/api/postq":
            op, clip = str(j.get("op")), str(j.get("clip", ""))
            _CACHE["t"] = 0
            if op == "add": return self._send(200, {"msg": pq_add(p, clip)})
            if op == "remove": return self._send(200, {"msg": pq_set(p, clip, "removed")})
            if op == "retry": return self._send(200, {"msg": pq_set(p, clip, "queued", "retry")})
            if op == "run": return self._send(200, {"msg": pq_run(p)})
            return self._send(400, {"error": "bad op"})
        if u.path == "/api/note":
            text = _clip(j.get("text"), 400)
            if text:
                shared_append(p["name"], {"at": datetime.now().strftime("%m-%d %H:%M"), "sid": "note",
                                          "where": "hub", "ask": text})
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


# ─── voice: local Whisper, push-to-talk from the hub ─────────────
VOICE = {"proc": None, "lock": threading.Lock(), "last": 0.0}
VOICE_PY = next((p for p in (ROOT / "stt/.venv/bin/python",) if p.exists()),
                ROOT / "stt/.venv/bin/python")   # a venv with mlx-whisper (see README)


def stt(pcm: bytes) -> dict:
    """Raw 16 kHz mono int16 PCM -> {"text"} via a warm local Whisper worker. Audio stays on this Mac."""
    import select
    if not VOICE_PY.exists():
        return {"error": "local Whisper not found: set up stt/.venv (see README)"}
    vocab = ", ".join(p["title"] for p in load_projects())
    prompt = f"HQ voice commands. Projects: {vocab}. Open, close, start, stop, pause, resume, watchdog, dashboard, " \
             f"confirm, cancel, send, theme Jarvis, Iron, Matrix, Dark, Tactical, Light. Tell {vocab.split(',')[0]} to"
    with VOICE["lock"]:
        p = VOICE["proc"]
        if not p or p.poll() is not None:
            VOICE["proc"] = p = subprocess.Popen([str(VOICE_PY), str(ROOT / "voice_worker.py")], stdin=subprocess.PIPE,
                                                 stdout=subprocess.PIPE, stderr=open(DATA / "voice.log", "a"), text=True,
                                                 env={**os.environ, "HF_HUB_OFFLINE": "1"})
        f = DATA / "voice" / f"{secrets.token_hex(6)}.pcm"
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(pcm)
        try:
            p.stdin.write(json.dumps({"path": str(f), "prompt": prompt}) + "\n"); p.stdin.flush()
            ready, _, _ = select.select([p.stdout], [], [], 90)   # first call loads the model (a few seconds)
            line = p.stdout.readline() if ready else ""
        except OSError as e:
            line = json.dumps({"error": f"voice worker: {e}"})
        finally:
            f.unlink(missing_ok=True)
            VOICE["last"] = time.time()
        if not line:
            p.kill(); VOICE["proc"] = None
            return {"error": "speech recognition timed out"}
        return json.loads(line)


TTS = {"proc": None, "lock": threading.Lock(), "last": 0.0}
TTS_PY = ROOT / "tts/.venv/bin/python"          # Kokoro (open-source neural voice), runs on this Mac


def tts(text: str, voice: str, speed: float = 1.0):
    """Text -> WAV bytes from a warm local Kokoro worker, or None. Text never leaves this Mac."""
    import select
    if not TTS_PY.exists():
        return None
    with TTS["lock"]:
        p = TTS["proc"]
        if not p or p.poll() is not None:
            TTS["proc"] = p = subprocess.Popen([str(TTS_PY), str(ROOT / "tts_worker.py")], stdin=subprocess.PIPE,
                                               stdout=subprocess.PIPE, stderr=open(DATA / "voice.log", "a"), text=True)
        f = DATA / "voice" / f"{secrets.token_hex(6)}.wav"
        f.parent.mkdir(exist_ok=True)
        try:
            p.stdin.write(json.dumps({"text": text, "voice": voice, "speed": speed, "path": str(f)}) + "\n"); p.stdin.flush()
            ready, _, _ = select.select([p.stdout], [], [], 60)
            res = json.loads(p.stdout.readline() or "{}") if ready else {}
            return f.read_bytes() if res.get("ok") and f.exists() else None
        except (OSError, ValueError):
            return None
        finally:
            f.unlink(missing_ok=True)
            TTS["last"] = time.time()


def voice_reaper():  # free the models' memory after 10 idle minutes
    while True:
        time.sleep(60)
        for W in (VOICE, TTS):
            with W["lock"]:
                p = W["proc"]
                if p and p.poll() is None and time.time() - W["last"] > 600:
                    p.terminate(); W["proc"] = None


def serve(port=PORT):
    if not _read_json(AUTH, {}).get("hash"):
        print("Waiting for a passcode: run  hq passcode  in Terminal.", flush=True)
        while not _read_json(AUTH, {}).get("hash"):  # launchd keeps us alive; start as soon as it's set
            time.sleep(5)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Hub)
    threading.Thread(target=pq_scheduler, daemon=True).start()
    import cwatch as CW
    CW.H = sys.modules[__name__]
    threading.Thread(target=CW.scheduler, daemon=True).start()   # campaign verdict watcher (every few hours)
    threading.Thread(target=voice_reaper, daemon=True).start()
    threading.Thread(target=J.scheduler, daemon=True).start()
    print(f"HQ hub on http://127.0.0.1:{port}  (localhost only; phone via tailscale serve)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ─── CLI ───────────────────────────────────────────────────────────
def _wait_runs():
    while J.runs(): time.sleep(3)


def main():
    J.bind(sys.modules[__name__])
    argv = sys.argv[1:]
    cmds = {"status", "projects", "add", "actions", "start", "stop", "run", "log", "serve", "passcode", "hook", "use", "statusline", "postq", "allowances", "stage", "jarvis", "pm", "tasks", "approve", "inbox", "outbox", "guest", "facts", "skeptic", "clean", "cwatch", "-h", "--help"}
    if argv and argv[0] not in cmds:  # `hq my-app …` → open Claude there
        p = get_project(argv[0])
        os.chdir(p["dir"])
        os.execvp("claude", ["claude", *argv[1:]])
    ap = argparse.ArgumentParser(prog="hq", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status"); sub.add_parser("projects"); sub.add_parser("passcode")
    a = sub.add_parser("add"); a.add_argument("name"); a.add_argument("path"); a.add_argument("--title")
    a = sub.add_parser("jarvis"); a.add_argument("op", nargs="?", default="status", choices=["status", "brief", "watch", "delegate"]); a.add_argument("goal", nargs="*")
    a = sub.add_parser("pm"); a.add_argument("project"); a.add_argument("goal", nargs="*")
    a = sub.add_parser("tasks"); a.add_argument("project")
    a = sub.add_parser("inbox"); a.add_argument("project"); a.add_argument("text", nargs="*")
    a = sub.add_parser("outbox"); a.add_argument("project"); a.add_argument("n", nargs="?", type=int, default=1)
    a = sub.add_parser("approve"); a.add_argument("project"); a.add_argument("task", type=int)
    a = sub.add_parser("facts", help="live numbers with source + time (read-only)"); a.add_argument("project"); a.add_argument("--fresh", action="store_true")
    a = sub.add_parser("skeptic", help="independent check of the latest manager review"); a.add_argument("project")
    a = sub.add_parser("guest"); a.add_argument("op", choices=["add", "set", "rm", "list"]); a.add_argument("who", nargs="?"); a.add_argument("project", nargs="?")
    a = sub.add_parser("stage"); a.add_argument("project"); a.add_argument("stage", nargs="?", choices=STAGES)
    a = sub.add_parser("actions"); a.add_argument("project")
    for c in ("start", "stop", "run"):
        a = sub.add_parser(c); a.add_argument("project"); a.add_argument("action")
    a = sub.add_parser("log"); a.add_argument("project"); a.add_argument("note", nargs="*")
    a = sub.add_parser("serve"); a.add_argument("--port", type=int, default=PORT)
    a = sub.add_parser("hook"); a.add_argument("event", choices=["session-start", "prompt", "stop"])
    a = sub.add_parser("use"); a.add_argument("id"); a.add_argument("n", nargs="?", type=float, default=1); a.add_argument("note", nargs="?", default="")
    sub.add_parser("statusline"); sub.add_parser("allowances")
    a = sub.add_parser("cwatch", help="campaign verdict watcher: show, or run a check now (uses Claude + Chrome)")
    a.add_argument("op", choices=["show", "run"]); a.add_argument("project")
    a = sub.add_parser("clean", help="files cleaner: plan, show, apply (needs the user's go-ahead), cancel")
    a.add_argument("op", choices=["plan", "show", "apply", "cancel"]); a.add_argument("project", nargs="?", help="project (plan) or plan id")
    a.add_argument("paths", nargs="*"); a.add_argument("--why"); a.add_argument("--ok"); a.add_argument("--by", default="terminal")
    a = sub.add_parser("postq"); a.add_argument("op", choices=["list", "add", "set", "posted", "submitted", "studio", "run"])
    a.add_argument("args", nargs="*")
    o = ap.parse_args(argv)
    if o.cmd in (None, "status"): print_status()
    elif o.cmd == "projects":
        for p in load_projects(): print(f"{p['name']:<18} {str(p['dir']).replace(str(HOME), '~')}")
    elif o.cmd == "add":
        reg = json.loads(REG.read_text())
        if any(p["name"] == o.name for p in reg["projects"]): sys.exit(f"{o.name} is already registered")
        path = Path(os.path.expanduser(o.path)).resolve()
        reg["projects"].append({"name": o.name, "title": o.title or o.name.replace("-", " ").title(),
                                "path": str(path).replace(str(HOME), "~"), "color": "#3ff2ff", "stage": "idea"})
        REG.write_text(json.dumps(reg, indent=2) + "\n"); print(f"added {o.name} → {path}")
    elif o.cmd == "jarvis":   # runs in this process; brief/pm runs wait here until done
        if o.op == "watch":
            for a in J.watch().values(): print(f"[{a['project']}] {a['text']}  (since {a['first']})")
        elif o.op == "delegate": print(J.delegate(" ".join(o.goal))); _wait_runs()
        elif o.op == "brief": print(J.brief("manual")); _wait_runs(); print(json.dumps(J.summary()["brief"], indent=1)[:3000])
        else:
            b = J.summary()["brief"]; print(f"last check-in: {b.get('at', 'never')}  {b.get('headline', '')}")
            for a in J.summary()["alerts"]: print(f"  ! [{a['project']}] {a['text']}")
    elif o.cmd == "pm": print(J.pm_run(get_project(o.project)["name"], " ".join(o.goal))); _wait_runs()
    elif o.cmd == "inbox":   # drop a request for the project's PM; the hub picks it up within a minute
        n = get_project(o.project)["name"]
        if o.text: print(J.inbox_add(n, " ".join(o.text)))
        else:
            w = J.inbox_pending(n); print(f"{len(w)} waiting in {J.adir(n) / 'inbox'}"); [print("  " + f.name) for f in w]
    elif o.cmd == "outbox":
        fs = sorted((J.adir(get_project(o.project)["name"]) / "outbox").glob("*.md"))[-o.n:]
        print("\n\n".join(f.read_text() for f in fs) or "nothing yet")
    elif o.cmd == "facts": print(J.live_facts(get_project(o.project)["name"], fresh=o.fresh))
    elif o.cmd == "skeptic": print(J.skeptic_latest(get_project(o.project)["name"]))
    elif o.cmd == "tasks":
        for t in J.tasks(get_project(o.project)["name"]): print(f"#{t['id']:<3} {t['status']:<9} {t['title']}")
    elif o.cmd == "approve":
        n = get_project(o.project)["name"]
        print(J.work(n, o.task) if J.set_task(n, o.task, "approved") else "no such task"); _wait_runs()
    elif o.cmd == "stage":   # how built-out a project is: sets its orbit on the hub (live = closest to the core)
        reg = json.loads(REG.read_text())
        p = next((p for p in reg["projects"] if p["name"] == o.project), None)
        if not p: sys.exit(f"no project {o.project}")
        if o.stage:
            p["stage"] = o.stage; REG.write_text(json.dumps(reg, indent=2) + "\n")
        print(f"{p['name']}: {p.get('stage', 'idea')}  ({' → '.join(STAGES)})")
    elif o.cmd == "actions":
        p = get_project(o.project)
        for j in p.get("jobs", []): print(f"{j['id']:<12} launchd job  (start/stop)  {j['title']}")
        for a in p.get("actions", []): print(f"{a['id']:<12} {a['kind']:<12} {a['label']}")
    elif o.cmd in ("start", "stop", "run"): print(do_action(get_project(o.project), o.action, o.cmd))
    elif o.cmd == "log":
        p = get_project(o.project)
        if o.note:
            shared_append(p["name"], {"at": datetime.now().strftime("%m-%d %H:%M"), "sid": "note", "where": "terminal",
                                      "ask": " ".join(o.note)}); print("noted")
        else:
            for e in shared_entries(p["name"], 15): print(fmt_entry(e))
    elif o.cmd == "serve": serve(o.port)
    elif o.cmd == "passcode": set_passcode()
    elif o.cmd == "guest": guest_cmd(o.op, o.who, o.project)
    elif o.cmd == "use": use(o.id, o.n, o.note); print(f"{o.id} +{o.n:g}")
    elif o.cmd == "statusline": statusline()
    elif o.cmd == "allowances":
        for a in allowances(load_projects()):
            u = "?" if a["used"] is None else f"{a['used']}{a['unit']}"
            print(f"{a['label']:<34} {u:>6}{'/' + str(a['cap']) + a['unit'] if a['cap'] else '':<8} "
                  f"{'↻ ' + a['resets'] if a['resets'] else '':<14} {a['note']}")
    elif o.cmd == "cwatch":
        import cwatch as CW
        CW.H = sys.modules[__name__]
        p = get_project(o.project)
        if not p.get("campaign_watch"): sys.exit(f"{o.project} has no campaign watch")
        print(CW.run(p, "manual") if o.op == "run" else CW.show(p))
    elif o.cmd == "clean":
        import clean as C
        C.H = sys.modules[__name__]
        print(C.main(o))
    elif o.cmd == "postq":
        p = next((p for p in load_projects() if p.get("post_queue")), None)
        if not p: sys.exit("no project has a post queue")
        g = o.args
        if o.op == "list":
            for e in pq_load(p):
                if e["status"] != "removed":
                    done = _posted_platforms(p, e["clip"])
                    print(f"{e['status']:<10} {e['clip']:<40} {e['file']}  posted: {','.join(done) or '-'}  {e.get('note', '')}")
        elif o.op == "add": print(pq_add(p, g[0]))
        elif o.op == "set": print(pq_set(p, g[0], g[1], " ".join(g[2:])))
        elif o.op == "posted": print(pq_log_post(p, g[0], g[1], g[2]))
        elif o.op == "submitted": print(pq_submitted(p, g[0], g[1]))
        elif o.op == "studio": print(pq_studio(p, g[0]))
        elif o.op == "run": print(pq_run(p))
    elif o.cmd == "hook":
        try: hook(o.event)
        except Exception as e:  # a broken hook must never block a Claude session
            print(f"hq hook error: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
