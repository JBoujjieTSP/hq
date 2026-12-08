"""Jarvis: the manager over every HQ project, with one project manager (PM) per project and worker agents under each PM.

Cost model (the user is on Claude Pro):
  * watch()     free: rule-based checks of HQ's own state every 5 min (failed jobs, posts needing you, limits, heat).
  * digest()    free: a helper AI (ask-ai: Gemini -> NVIDIA -> OpenRouter -> local Ollama) condenses a project's logs/git/jobs.
                Projects marked "private" in projects.json use local Ollama only.
  * brief()     one Claude call (Sonnet, no tools) over all digests: briefing, stage updates, which PMs to run.
  * pm_run()    one Claude call per project: read-only tools + tests + `hq log`/`hq stage` (the "small things"),
                proposes bigger tasks for the user to approve. Never edits code.
  * work()      runs only after the user approves a task: a Claude worker that may edit the project's files,
                but cannot push, post, email, delete or spend.
Automatic Claude runs are skipped when Claude usage is above the limits in data/jarvis/config.json.
"""
import json
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime

H = None          # the running hq module (bound by hq.serve / hq.main)
STAGES = ["idea", "building", "beta", "live"]
LOCK = threading.Lock()
DEFAULTS = {"daily_at": "08:30", "catchup_hours": 3, "max_5h": 70, "max_week": 80, "manual_max_5h": 90, "auto_pm_max": 2, "max_parallel": 2, "auto_inbox_per_day": 3}
PM_TOOLS = ["Read", "Grep", "Glob", "Bash(git status*)", "Bash(git log*)", "Bash(git diff*)", "Bash(git show*)",
            "Bash(ls *)", "Bash(wc *)", "Bash(hq log *)", "Bash(hq stage *)", "Bash(hq actions *)", "Bash(hq facts *)", "Bash(hq clean plan *)", "Bash(hq clean show*)", "Bash(hq clean apply *)", "Bash(hq clean cancel *)",
            "Bash(uv run pytest*)", "Bash(uv run python -m pytest*)", "Bash(pytest*)", "Bash(npm test*)"]
WORK_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)",
              "Bash(ls *)", "Bash(mkdir *)", "Bash(uv run pytest*)", "Bash(uv run python -m pytest*)", "Bash(pytest*)",
              "Bash(npm test*)", "Bash(npm run build*)", "Bash(npm run lint*)", "Bash(hq log *)"]
SKEPTIC_TOOLS = ["Read", "Grep", "Glob", "Bash(hq facts *)"]
SKEPTIC_WEB = ["WebFetch", "WebSearch"]
NEVER = ["Bash(git push*)", "Bash(git reset*)", "Bash(git checkout*)", "Bash(rm *)", "Bash(curl *)", "Bash(wget *)",
         "Bash(*outreach*)", "Bash(*send*)", "Bash(*yt-upload*)", "Bash(*yt-delete*)", "Bash(*ytupload*)",
         "Bash(*resume_all*)", "Bash(*pause_all*)", "Bash(*HOLD*)", "Bash(mv *)", "Bash(*postq*)", "Bash(hq postq*)", "Bash(hq run*)", "Bash(hq start*)",
         "Bash(hq stop*)", "WebFetch", "mcp__claude-in-chrome",
         # no agents inside agents: a PM or worker can't spawn sub-agents or write agent/settings files into a project
         "Agent", "Task", "Edit(.claude/**)", "Write(.claude/**)", "MultiEdit(.claude/**)",
         # the agent folder (backlog, notes, inbox) is managed by HQ, not edited by the agents themselves
         "Edit(agent/**)", "Write(agent/**)", "MultiEdit(agent/**)"]


def bind(mod):
    global H, JD, PMD, AG
    H = mod
    JD, PMD, AG = H.DATA / "jarvis", H.DATA / "pm", H.ROOT / "agents"
    JD.mkdir(parents=True, exist_ok=True); PMD.mkdir(parents=True, exist_ok=True)


def now(): return datetime.now().strftime("%Y-%m-%d %H:%M")
def cfg(): return {**DEFAULTS, **H._read_json(JD / "config.json", {})}
def _reg(name): return next((p for p in H.load_projects() if p["name"] == name), None)


# ─── agent folders: each project's PM lives in <project>/agent/ ────
# The folder is the agent: its standing orders, memory, backlog, inbox and outbox are plain files that the
# always-on hub, headless runs, open Claude sessions and ordinary scripts all read and write. Nothing needs a
# Claude window open: the hub (launchd) checks every inbox each minute and hands new requests to the PM.
README = """# Agent folder: {title}

This folder is the project manager (PM) agent for this project. HQ's hub runs it in the background,
so it works without a Claude window open (the Mac has to be awake).

| File | What it is | Who writes it |
|---|---|---|
| ROLE.md | Standing orders for this project's PM: priorities, rules, what to watch. | You |
| notes.md | The PM's working memory between runs. | The PM |
| tasks.json | The backlog. Tasks are approved on the HQ hub or with `hq approve`. | The PM and workers |
| report.json | The latest PM report. | The PM |
| inbox/ | Drop a .md or .txt file here (or run `hq inbox {name} "..."`) and the PM picks it up within a minute. | You, scripts, any Claude session |
| inbox/done/ | Requests already handed to the PM. | HQ |
| outbox/ | One readable file per PM review or worker task. | The PM and workers |

Scripts do the repetitive work for free (launchd jobs). Claude runs only when a request needs judgement,
and only while Claude usage is under HQ's limits. Workers can't edit this folder.
"""
ROLE = """# Standing orders for the {title} PM

Write what this project's manager should always keep in mind: goals, priorities, things to watch, things never to do.
The PM reads this file at the start of every run. Leave it empty to let the PM decide.
"""


def adir(name, make=True):
    """The project's agent folder, created and migrated from data/pm on first use."""
    reg = _reg(name)
    if not reg: return None
    d = reg["dir"] / "agent"
    if not make or (d / "inbox" / "done").is_dir() and (d / "outbox").is_dir():
        return d
    (d / "inbox" / "done").mkdir(parents=True, exist_ok=True); (d / "outbox").mkdir(exist_ok=True)
    for old, new in ((f"{name}.tasks.json", "tasks.json"), (f"{name}.report.json", "report.json"), (f"{name}.md", "notes.md")):
        if (PMD / old).exists() and not (d / new).exists():
            shutil.move(str(PMD / old), d / new)
    t = reg.get("title", name)
    if not (d / "README.md").exists(): (d / "README.md").write_text(README.format(title=t, name=name))
    if not (d / "ROLE.md").exists(): (d / "ROLE.md").write_text(ROLE.format(title=t))
    gi = reg["dir"] / ".gitignore"   # agent state is local: keep it out of the project's git history
    if (reg["dir"] / ".git").exists() and "agent/" not in (gi.read_text().split() if gi.exists() else []):
        with gi.open("a") as f: f.write(("" if not gi.exists() or gi.read_text().endswith("\n") else "\n") + "agent/\n")
    return d


def _role(name):
    d = adir(name); f = d / "ROLE.md" if d else None
    txt = f.read_text().strip() if f and f.exists() else ""
    return "" if not txt or txt == ROLE.format(title=_reg(name).get("title", name)).strip() else txt[:3000]


def _notes(name):
    d = adir(name)
    return (d / "notes.md").read_text() if d and (d / "notes.md").exists() else ""


def _outbox(name, kind, title, body):
    d = adir(name)
    if not d: return
    f = d / "outbox" / f"{datetime.now():%Y-%m-%d_%H%M%S}-{kind}.md"
    f.write_text(f"# {title}\n\n_{now()}_\n\n{body.strip()}\n")
    for old in sorted(d.joinpath("outbox").glob("*.md"))[:-200]: old.unlink()   # keep the latest 200


def inbox_add(name, text, who="cli"):
    d = adir(name)
    if not d: return "no such project"
    f = d / "inbox" / f"{datetime.now():%Y-%m-%d_%H%M%S}-{who}.md"
    f.write_text(text.strip() + "\n")
    return f"queued for the {_reg(name).get('title', name)} manager ({f.name})"


def inbox_pending(name):
    d = adir(name, make=False)
    if not d or not (d / "inbox").is_dir(): return []
    return sorted(f for f in (d / "inbox").iterdir() if f.is_file() and f.suffix in (".md", ".txt") and not f.name.startswith("."))


def inbox_tick():
    """Hand the oldest new inbox request of each project to its PM. Free when the inbox is empty."""
    for p in H.load_projects():
        n = p["name"]; waiting = inbox_pending(n)
        if not waiting or n in runs(): continue
        if not budget_ok()[0]: return       # stays in the inbox; watch() raises an alert if it waits long
        f = waiting[0]; text = f.read_text().strip()[:2000]
        f.rename(f.parent / "done" / f.name)
        if text: pm_run(n, text, "inbox")
        return                              # one new run per minute, so max_parallel is respected


# ─── budget ───────────────────────────────────────────────────────
def budget_ok(manual=False):
    rl = H._read_json(H.CLAUDE_USAGE, {}).get("rate_limits") or {}
    c, t = cfg(), time.time()
    for key, lim, nm in (("five_hour", c["manual_max_5h"] if manual else c["max_5h"], "5-hour"),
                         ("seven_day", 95 if manual else c["max_week"], "weekly")):
        w = rl.get(key) or {}
        if (w.get("resets_at") or 0) > t and (w.get("used_percentage") or 0) >= lim:
            return False, f"Claude {nm} usage is {round(w['used_percentage'])}% (limit {lim}%)"
    return True, ""


# ─── runs (one agent per project at a time, a few in parallel overall) ──
def runs():
    r = H._read_json(JD / "runs.json", {})
    live = {}
    for k, v in r.items():
        try:
            H.os.kill(v["pid"], 0); live[k] = v
        except (OSError, KeyError, TypeError):
            pass
    return live


def _start(key, kind, label, fn):
    with LOCK:
        r = runs()
        if key in r: return f"{label} is already running"
        if len(r) >= cfg()["max_parallel"]: return "two agents are already running; try again when one finishes"
        r[key] = {"kind": kind, "label": label, "pid": H.os.getpid(), "started": now()}
        H._write_json(JD / "runs.json", r)

    def go():
        try:
            fn()
        except Exception as e:  # never let a thread die silently
            H.shared_append(key if key != "jarvis" else "hq", {"at": now()[5:], "sid": "jarvis", "where": "jarvis",
                                                                "ask": f"{label} failed", "did": f"{type(e).__name__}: {e}"[:300]})
        finally:
            with LOCK:
                r2 = H._read_json(JD / "runs.json", {}); r2.pop(key, None); H._write_json(JD / "runs.json", r2)
            H._CACHE["t"] = 0
    threading.Thread(target=go, daemon=True).start()
    return f"{label} started"


def _claude(prompt, cwd, tools, disallow=None, mode=None, timeout=1200, model="sonnet"):
    claude = shutil.which("claude", path=H.EXTRA_PATH) or "claude"
    cmd = [claude, "-p", prompt, "--output-format", "json", "--model", model]
    cmd += ["--allowedTools", *tools] if tools else []
    cmd += ["--disallowedTools", *(disallow or NEVER)]
    if mode: cmd += ["--permission-mode", mode]
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=H._env(), stdin=subprocess.DEVNULL)
    try:
        return json.loads(r.stdout).get("result") or ""
    except ValueError:
        return (r.stdout or r.stderr or "")[-2000:]


def _json_out(text):
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    try:
        return json.loads(m.group(1)) if m else None
    except ValueError:
        return None


# ─── free parts: watch + gather + digest ──────────────────────────
def watch():
    """Rule-based problem check over HQ's own state. Free. Returns the active alerts."""
    st = H.state(); found = {}
    v = st["vitals"]
    if (v.get("speed_limit") or 100) < 100:
        found["mac:hot"] = ("hq", f"The Mac is throttling ({v['speed_limit']}% speed)")
    for a in st.get("allowances", []):
        if a.get("cap") and a.get("used") is not None and a["used"] >= a["cap"]:
            found[f"limit:{a['id']}"] = (a.get("project") or "hq", f"{a['label']} limit reached ({a['used']}/{a['cap']})")
    for p in st["projects"]:
        for j in p["jobs"]:
            if j["state"] != "off" and j.get("exit") not in (None, "0", "-", ""):
                found[f"job:{p['name']}:{j['id']}"] = (p["name"], f"{j['title']} last exited with code {j['exit']}")
        for e in (p.get("postq") or {}).get("queue", []):
            if e["status"] in ("needs-you", "failed"):
                found[f"pq:{e['clip']}"] = (p["name"], f"Post queue: {e.get('title') or e['clip']} is {e['status']}")
        for t in tasks(p["name"]):
            if t["status"] == "blocked":
                found[f"task:{p['name']}:{t['id']}"] = (p["name"], f"Task blocked: {t['title']}")
        reg = _reg(p["name"]) or {}
        hf = reg["dir"] / "data" / "health.json" if reg.get("dir") else None
        if hf and hf.exists():          # the project's own agent health check (e.g. a health command run every 30 min)
            try: hh = json.loads(hf.read_text())
            except ValueError: hh = {}
            for x in hh.get("problems", []):
                found[f"health:{p['name']}:{x['key']}"] = (p["name"], "Agent health: " + x["text"])
        cw = reg["dir"] / reg["campaign_watch"] if reg.get("dir") and reg.get("campaign_watch") else None
        if cw and cw.exists():          # the campaign verdict watcher (cwatch.py) needs the user
            try: al = json.loads(cw.read_text()).get("alert")
            except ValueError: al = None
            if al: found[f"cwatch:{p['name']}"] = (p["name"], "Campaign watcher: " + al)
        w = inbox_pending(p["name"])
        if w and time.time() - w[0].stat().st_mtime > 1800:
            found[f"inbox:{p['name']}"] = (p["name"], f"{len(w)} request(s) waiting in the agent inbox (Claude usage limit or a busy agent)")
    for h in st.get("helpers", []):
        if h.get("fail"):
            found[f"helper:{h['name']}"] = ("hq", f"Helper AI {h['name']} failing: {h['fail']}")
    old = H._read_json(JD / "alerts.json", {})
    out = {}
    for k, (proj, text) in found.items():
        out[k] = {"project": proj, "text": text, "first": old.get(k, {}).get("first") or now(), "last": now()}
    H._write_json(JD / "alerts.json", out)
    for k in set(out) - set(old):        # a problem that just appeared: the project's PM looks into it
        if k.split(":")[0] in AUTO_INBOX:
            auto_inbox(out[k]["project"], out[k]["text"])
    return out


AUTO_INBOX = {"job", "pq", "task", "health"}   # + agent health problems (2026-12-07)   # failed jobs, posts that failed or need you, blocked tasks


def auto_inbox(name, problem):
    """Put a newly found problem in the PM's inbox, at most cfg()['auto_inbox_per_day'] a day per project."""
    if not _reg(name): return
    f = JD / "auto_inbox.json"; c = H._read_json(f, {}); day = datetime.now().strftime("%Y-%m-%d")
    n = c.get(name, {}).get(day, 0)
    if n >= cfg()["auto_inbox_per_day"]: return
    c[name] = {day: n + 1}; H._write_json(f, c)
    inbox_add(name, f"HQ found a new problem: {problem}\n\nFind the likely cause from the logs and files (read-only). "
                    f"If it needs a fix, propose one small task for it. Keep the review short.", who="auto")


def gather(name):
    """Everything a manager needs to know about a project, from local files only."""
    st = next((p for p in H.state()["projects"] if p["name"] == name), None); reg = _reg(name)
    if not st or not reg: return ""
    L = [f"# {st['title']} ({name})", f"stage: {st['stage']} · status: {st['status']} · folder: {st['path']}"]
    if st["flags"]: L.append("flags: " + ", ".join(st["flags"]))
    if st["jobs"]: L.append("jobs: " + "; ".join(f"{j['title']}={j['state']}" + (f" exit {j['exit']}" if j.get("exit") not in (None, "0") else "") for j in st["jobs"]))
    if st["quotas"]: L.append("limits: " + "; ".join(f"{q['label']} {q['used']}/{q['cap']}" for q in st["quotas"] if q.get("cap")))
    if st.get("postq"): L.append(f"post queue: {len(st['postq']['queue'])} queued, {len(st['postq']['candidates'])} approved clips waiting")
    al = [a["text"] for a in H._read_json(JD / "alerts.json", {}).values() if a["project"] == name]
    if al: L.append("alerts: " + "; ".join(al))
    L.append("\n## Recent work (shared log, newest first)")
    for e in st["shared"][:12]:
        L.append(f"- {e['at']} [{e['where']}] {e['ask']}" + (f" → {e['did']}" if e.get("did") else ""))
    if (reg["dir"] / ".git").exists():
        for title, args in (("git log", ["log", "--oneline", "-8"]), ("git status", ["status", "--short"])):
            try:
                o = subprocess.run(["git", *args], cwd=reg["dir"], capture_output=True, text=True, timeout=8).stdout.strip()
                if o: L.append(f"\n## {title}\n" + "\n".join(o.splitlines()[:20]))
            except (OSError, subprocess.TimeoutExpired):
                pass
    return "\n".join(L)[:9000]


def digest(name):
    """A helper AI condenses gather() for the manager. Free; falls back to the raw text."""
    raw = gather(name); reg = _reg(name) or {}
    ask = shutil.which("ask-ai", path=H.EXTRA_PATH)
    if not ask or not raw: return raw
    args = [ask] + (["--private"] if reg.get("private") else []) + [
        "Condense this project status for its project manager in at most 12 short lines: what changed recently, "
        "what is running or broken, open threads, risks. Facts only, no advice, no preamble."]
    try:
        r = subprocess.run(args, input=raw, capture_output=True, text=True, timeout=240, env=H._env())
        out = (r.stdout or "").strip()
        return out if out and "all backends failed" not in out else raw
    except (OSError, subprocess.TimeoutExpired):
        return raw


# ─── tasks (per-project backlog) ──────────────────────────────────
def tasks(name):
    d = adir(name); return H._read_json(d / "tasks.json", []) if d else []
def _save_tasks(name, ts): H._write_json(adir(name) / "tasks.json", ts[-60:])
def report(name):
    d = adir(name); return H._read_json(d / "report.json", {}) if d else {}


def set_task(name, tid, status, note=""):
    ts = tasks(name)
    for t in ts:
        if t["id"] == tid:
            t["status"] = status; t["updated"] = now()
            if note: t["note"] = note[:600]
            _save_tasks(name, ts)
            return t
    return None


# ─── project manager ──────────────────────────────────────────────
def pm_run(name, goal="", why="manual"):
    reg = _reg(name)
    if not reg: return "no such project"
    ok, msg = budget_ok(manual=why == "manual")
    if not ok: return msg + "; the manager will wait"
    title = reg.get("title", name)

    def job():
        open_t = [t for t in tasks(name) if t["status"] not in ("done", "rejected")]
        notes = _notes(name) or "(none yet)"
        prompt = (AG / "pm.md").read_text().format(
            title=title, name=name, stage=reg.get("stage", "idea"), stages=" → ".join(STAGES), folder=adir(name),
            role=_role(name) or "(none: use your judgement)",
            goal=goal or "(no specific goal: review the project and decide the most useful next steps)",
            digest=digest(name), notes=notes[-4000:], facts=live_facts(name), corrections=corrections(name) or "(none yet)",
            backlog="\n".join(f"- [{t['status']}] #{t['id']} {t['title']}" for t in open_t) or "(empty)")
        out = _claude(prompt, reg["dir"], PM_TOOLS + reg.get("agent_tools", []), timeout=1200)   # + the project's own safe commands (projects.json)
        j = _json_out(out) or {"summary": out[:800] or "The manager returned nothing.", "tasks": []}
        body = re.sub(r"```json\s*\{.*?\}\s*```\s*$", "", out, flags=re.S).strip()   # the reply itself: prompts, copy, checklists
        sk = skeptic(name, j, body) if reg.get("skeptic") else None
        ts = tasks(name); nid = max([t["id"] for t in ts] or [0]) + 1
        for t in (j.get("tasks") or [])[:6]:
            if not t.get("title"): continue
            ts.append({"id": nid, "title": str(t["title"])[:200], "why": str(t.get("why", ""))[:400],
                       "size": t.get("size", "small"), "status": "proposed", "created": now(), "goal": goal[:200]}); nid += 1
        _save_tasks(name, ts)
        if j.get("notes"): (adir(name) / "notes.md").write_text(str(j["notes"])[:6000])
        if j.get("stage") in STAGES and j["stage"] != reg.get("stage"):
            set_stage(name, j["stage"], f"manager: {j.get('stage_reason', '')}")
        H._write_json(adir(name) / "report.json", {"at": now(), "goal": goal, "summary": j.get("summary", ""),
                                                    "did": j.get("did", []), "blocked": j.get("blocked", []),
                                                    "ask_user": j.get("ask_user", ""), "why": why,
                                                    "claims": (j.get("claims") or [])[:40], "skeptic": sk})
        L = (_skeptic_md(sk) if sk else []) + [str(j.get("summary", "")), ""]
        if goal: L[:0] = [f"**Request:** {goal}", ""]
        for head, items in (("Did", j.get("did")), ("Proposed tasks (approve on the hub or with `hq approve`)",
                            [f"{t.get('title')} — {t.get('why', '')}" for t in (j.get("tasks") or []) if t.get("title")]),
                            ("Blocked", j.get("blocked"))):
            if items: L += [f"## {head}", *[f"- {x}" for x in items], ""]
        if j.get("ask_user"): L += ["## Question for you", str(j["ask_user"])]
        if len(body) > 200: L += ["", "## Full reply", "", body[-12000:]]
        _outbox(name, "pm", f"{title} manager review" + (f" ({why})" if why != "manual" else ""), "\n".join(L))
        H.shared_append(name, {"at": now()[5:], "sid": "pm", "where": "manager",
                               "ask": f"Manager review{': ' + goal[:120] if goal else ''}",
                               "did": (f"[skeptic: {sk['verdict']}] " if sk else "") + str(j.get("summary", ""))[:300]})
        if sk and sk["verdict"] == "fail" and not goal.startswith("SKEPTIC"):   # one correction round, never a loop
            inbox_add(name, "SKEPTIC: the independent check failed your last review. Fix these before anything else, "
                            "using `hq facts " + name + "` and the files, then give the corrected plan:\n"
                            + "\n".join(f"- {x}" for x in _bad(sk)), who="skeptic")
    return _start(name, "pm", f"{title} manager", job)


# ─── live facts + the skeptic (an independent checker, not the PM checking itself) ──
def live_facts(name, fresh=False):
    import facts as F
    reg = _reg(name)
    return F.facts(name, reg["dir"], private=bool(reg.get("private")), fresh=fresh) if reg else "no such project"


def corrections(name):
    d = adir(name); f = d / "corrections.md" if d else None
    return f.read_text().strip()[-3000:] if f and f.exists() else ""


def _bad(sk):
    out = [f"{c.get('claim')} → {c.get('result')}: {c.get('evidence', '')}" for c in sk.get("checks", [])
           if c.get("result") in ("wrong", "stale")]
    return out + [str(m) for m in sk.get("missed", [])]


def _skeptic_md(sk):
    n = {r: sum(1 for c in sk.get("checks", []) if c.get("result") == r) for r in ("confirmed", "wrong", "stale", "unverified")}
    head = {"pass": "✅ Skeptic: PASS", "caution": "⚠️ Skeptic: CAUTION", "fail": "⛔ Skeptic: FAIL, don't act on the flagged claims"}.get(sk["verdict"], "Skeptic")
    L = [f"**{head}** ({n['confirmed']} confirmed, {n['wrong']} wrong, {n['stale']} stale, {n['unverified']} unverified; {sk.get('by', '')})",
         str(sk.get("summary", ""))]
    for c in sk.get("checks", []):
        if c.get("result") != "confirmed": L.append(f"- **{c.get('result')}**: {c.get('claim')} ({c.get('evidence', '')})")
    L += [f"- **missed**: {m}" for m in sk.get("missed", [])]
    return L + ["", "---", ""]


def skeptic(name, j, review):
    """Check a PM review against live facts and the files. Claude (Haiku, read-only) when the budget allows, else a free helper AI."""
    reg = _reg(name); title = reg.get("title", name); private = bool(reg.get("private"))
    claims = [c for c in (j.get("claims") or []) if isinstance(c, dict)]
    unsourced = [c.get("claim", "") for c in claims if not str(c.get("source", "")).strip()]
    prompt = (AG / "skeptic.md").read_text().format(
        title=title, name=name, facts=live_facts(name), corrections=corrections(name) or "(none)", role=_role(name) or "(none)",
        web="" if private else "You may also read official pages on the web (platform rules, App Store docs, campaign pages).",
        claims="\n".join(f"- {c.get('claim')} [source: {c.get('source') or 'NONE GIVEN'}; as of {c.get('as_of') or '?'}]" for c in claims)
               or "(the PM listed no claims: check every factual statement in the review yourself)",
        review=(str(j.get("summary", "")) + "\n\n" + review)[-9000:])
    sk, by = None, ""
    if budget_ok()[0]:
        out = _claude(prompt, reg["dir"], SKEPTIC_TOOLS + ([] if private else SKEPTIC_WEB),
                      disallow=[x for x in NEVER if x not in SKEPTIC_WEB] + ["Edit", "Write", "MultiEdit", "NotebookEdit"] + (SKEPTIC_WEB if private else []),
                      timeout=600, model=cfg().get("skeptic_model", "haiku"))
        sk, by = _json_out(out), f"Claude {cfg().get('skeptic_model', 'haiku')}, read-only"
    if not sk:   # free fallback: compares against the live facts only, can't open files
        ask = shutil.which("ask-ai", path=H.EXTRA_PATH)
        try:
            r = subprocess.run([ask] + (["--private"] if private else []) + ["You cannot open files or the web: judge only from the text given. " + prompt],
                               input="", capture_output=True, text=True, timeout=300, env=H._env()) if ask else None
            sk, by = _json_out(r.stdout if r else ""), "free helper AI, facts only"
        except (OSError, subprocess.TimeoutExpired):
            sk = None
    if not sk or sk.get("verdict") not in ("pass", "caution", "fail"):
        sk, by = {"verdict": "caution", "summary": "The skeptic could not run, so nothing in this review was checked.", "checks": [], "missed": []}, "not run"
    for u in unsourced:   # a claim with no source can't pass, whatever the checker said
        sk.setdefault("checks", []).append({"claim": u, "result": "unverified", "evidence": "the PM gave no source"})
    if sk["verdict"] == "pass" and unsourced: sk["verdict"] = "caution"
    sk.update(by=by, at=now())
    bad = _bad(sk)
    if bad:   # durable: the PM can't edit agent/, and sees these at the start of every run
        f = adir(name) / "corrections.md"
        old = f.read_text() if f.exists() else "# Corrections from the Skeptic\nClaims a manager made that a source contradicted. Never repeat them.\n"
        f.write_text(old + f"\n## {now()}\n" + "\n".join(f"- {x[:400]}" for x in bad) + "\n")
    return sk


def skeptic_latest(name):
    """`hq skeptic <project>`: re-check the newest manager review."""
    d = adir(name); rep = report(name)
    pm = sorted((d / "outbox").glob("*-pm.md")) if d else []
    if not pm: return "no manager review yet"
    sk = skeptic(name, {"summary": rep.get("summary", ""), "claims": rep.get("claims", [])}, pm[-1].read_text())
    rep["skeptic"] = sk; H._write_json(d / "report.json", rep)
    return "\n".join(_skeptic_md(sk)[:-3])


def work(name, tid):
    reg = _reg(name); t = next((t for t in tasks(name) if t["id"] == tid), None)
    if not reg or not t: return "no such task"
    if t["status"] not in ("approved", "blocked"): return "approve the task first"
    ok, msg = budget_ok(manual=True)
    if not ok: return msg
    title = reg.get("title", name)

    def job():
        set_task(name, tid, "doing")
        prompt = (AG / "worker.md").read_text().format(title=title, task=t["title"], why=t.get("why", ""),
                                                        notes=_notes(name)[-3000:], role=_role(name) or "(none)")
        out = _claude(prompt, reg["dir"], WORK_TOOLS + reg.get("agent_tools", []), mode="acceptEdits", timeout=1800)
        j = _json_out(out) or {"done": False, "summary": out[:600] or "no output"}
        set_task(name, tid, "done" if j.get("done") else "blocked", str(j.get("summary", ""))[:600])
        _outbox(name, f"task{tid}", f"Task #{tid}: {t['title']} — {'done' if j.get('done') else 'blocked'}",
                str(j.get("summary", "")) + ("\n\n**Files changed:** " + ", ".join(j["files_changed"]) if j.get("files_changed") else "")
                + ("\n\n**Follow-ups:**\n" + "\n".join(f"- {x}" for x in j["follow_ups"]) if j.get("follow_ups") else ""))
        H.shared_append(name, {"at": now()[5:], "sid": "worker", "where": "worker", "ask": f"Task #{tid}: {t['title'][:120]}",
                               "did": str(j.get("summary", ""))[:300] + (f" · files: {', '.join(j.get('files_changed', [])[:6])}" if j.get("files_changed") else "")})
    return _start(name, "worker", f"{title} worker (#{tid})", job)


def set_stage(name, stage, why=""):
    reg = json.loads(H.REG.read_text())
    for p in reg["projects"]:
        if p["name"] == name and stage in STAGES and p.get("stage") != stage:
            old = p.get("stage", "idea"); p["stage"] = stage
            H.REG.write_text(json.dumps(reg, indent=2) + "\n")
            H.shared_append(name, {"at": now()[5:], "sid": "jarvis", "where": "jarvis", "ask": f"Stage {old} → {stage}", "did": why[:300]})


# ─── Jarvis ───────────────────────────────────────────────────────
def brief(why="manual"):
    ok, msg = budget_ok(manual=why == "manual")
    if not ok:
        H._write_json(JD / "brief.json", {**H._read_json(JD / "brief.json", {}), "skipped": f"{now()}: {msg}"})
        return msg + "; check-in skipped"

    def job():
        alerts = watch()
        names = [p["name"] for p in H.load_projects()]
        dig = {}
        th = [threading.Thread(target=lambda n=n: dig.__setitem__(n, digest(n))) for n in names]
        for x in th: x.start()
        for x in th: x.join(300)
        blocks = []
        for p in H.load_projects():
            n = p["name"]; rep = report(n)
            open_t = [t for t in tasks(n) if t["status"] in ("proposed", "approved", "doing", "blocked")]
            blocks.append(f"## {p['title']} ({n}) — stage {p.get('stage', 'idea')}\n{dig.get(n, '')}\n"
                          f"last manager report: {rep.get('at', 'never')} {rep.get('summary', '')}\n"
                          + (f"skeptic on that report: {rep['skeptic']['verdict'].upper()}: {rep['skeptic'].get('summary', '')} "
                             + "; ".join(_bad(rep['skeptic']))[:600] + "\n" if rep.get("skeptic") else "")
                          + f"live facts:\n{live_facts(n)[:1500]}\n"
                          f"open tasks: " + ("; ".join(f"#{t['id']} [{t['status']}] {t['title']}" for t in open_t) or "none"))
        prompt = (AG / "jarvis.md").read_text().format(
            today=datetime.now().strftime("%A %d %B %Y, %H:%M"), stages=" → ".join(STAGES),
            alerts="\n".join(f"- [{a['project']}] {a['text']}" for a in alerts.values()) or "none",
            focus=(JD / "focus.md").read_text().strip() if (JD / "focus.md").exists() else "none set",
            projects="\n\n".join(blocks))
        out = _claude(prompt, H.ROOT, None, disallow=["Bash", "Edit", "Write", "WebFetch", "WebSearch", "mcp__claude-in-chrome", "Agent", "Task"], timeout=900)
        j = _json_out(out) or {"headline": "Briefing could not be parsed.", "spoken": "", "projects": [], "raw": out[:1500]}
        j["at"] = now(); j["why"] = why
        try:   # live view counts of campaign posts, straight from the public pages (not via Claude, so they can't be garbled)
            import facts as F
            cv = {p["name"]: F.campaign_posts(p["dir"]) for p in H.load_projects() if not p.get("private")}
            j["campaign_views"] = {k: v for k, v in cv.items() if v}
            j["campaign_views_at"] = now()
        except Exception as e:
            j["campaign_views_error"] = f"{type(e).__name__}: {e}"
        H._write_json(JD / "brief.json", j)
        (JD / "history").mkdir(exist_ok=True)
        (JD / "history" / f"{datetime.now():%Y-%m-%d_%H%M}.json").write_text(json.dumps(j, indent=1))
        for pj in j.get("projects", []):
            if pj.get("stage") in STAGES and pj.get("name"):
                set_stage(pj["name"], pj["stage"], f"Jarvis: {pj.get('stage_reason', '')}")
        if why == "daily":   # the daily check-in may hand a couple of projects to their managers
            for pj in [p for p in j.get("projects", []) if p.get("needs_pm")][:cfg()["auto_pm_max"]]:
                threading.Thread(target=lambda n=pj["name"], g=pj.get("pm_goal", ""): (time.sleep(5), pm_run(n, g, "daily")), daemon=True).start()
    return _start("jarvis", "jarvis", "Jarvis check-in", job)


def route(goal, private=False):
    """Which project a request is about: name match first, then a helper AI (local-only when private). None if unsure."""
    ps = H.load_projects(); low = " " + re.sub(r"[^a-z0-9 ]", " ", goal.lower()) + " "
    hit = [p for p in ps if f" {p['name'].replace('-', ' ')} " in low or f" {p['title'].lower().replace(chr(39), '')} " in low.replace(chr(39), "")
           or any(len(w) > 3 and f" {w} " in low for w in re.sub(r"[^a-z ]", "", p["title"].lower()).split())]
    if len(hit) != 1:
        ask = shutil.which("ask-ai", path=H.EXTRA_PATH)
        if ask:
            menu = "\n".join(f"{p['name']}: {p['title']}" for p in ps)
            try:
                r = subprocess.run([ask, *(["--private"] if private else ["--use", "openrouter"]), f"Which project does this request belong to? Reply with ONLY the project id, or 'none'.\nProjects:\n{menu}\nRequest: {goal}"],
                                   capture_output=True, text=True, timeout=120, env=H._env(), stdin=subprocess.DEVNULL)
                pick = (r.stdout or "").strip().split()[0].strip("`'\".").lower() if r.stdout.strip() else ""
                hit = [p for p in ps if p["name"] == pick]
            except (OSError, subprocess.TimeoutExpired, IndexError):
                hit = []
    return hit[0] if len(hit) == 1 else None


def delegate(goal):
    """Route a goal to the right project's manager and start it now."""
    goal = goal.strip()
    if not goal: return "What should I do?"
    p = route(goal)
    if not p:
        return "Which project is that for? Say the project name with the request."
    res = pm_run(p["name"], goal, "manual")
    return f"Handed to the {p['title']} manager. " + ("It's working on it." if res.endswith("started") else res)


def summary():
    """What the hub shows."""
    b = H._read_json(JD / "brief.json", {})
    return {"brief": b, "alerts": list(H._read_json(JD / "alerts.json", {}).values()), "runs": runs(), "config": cfg()}


def scheduler():
    last_watch = 0
    while True:
        try:
            t = time.time()
            if t - last_watch > 300:
                watch(); last_watch = t
            inbox_tick()
            c, d = cfg(), datetime.now()
            hh, mm = map(int, c["daily_at"].split(":"))
            done = H._read_json(JD / "daily.json", {}).get("date")
            due = d.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if d >= due and done != d.strftime("%Y-%m-%d"):
                # catch up a missed check-in (Mac asleep at 08:30) only within a few hours; later than that, wait for tomorrow
                late = (d - due).total_seconds() > c["catchup_hours"] * 3600
                H._write_json(JD / "daily.json", {"date": d.strftime("%Y-%m-%d"),
                                                  "result": "skipped: too late to catch up" if late else brief("daily")})
        except Exception:
            pass
        time.sleep(60)


# ─── the Agents desk (desk.html): one place to talk to every PM ────
def _md_title(f):
    for line in f.read_text(errors="ignore").splitlines():
        if line.startswith("# "): return line[2:].strip()
    return f.stem


def desk(only=None):
    """Everything the desk shows. only = a guest's one project: nothing else is included."""
    r = runs(); ok, why = budget_ok()
    full = H.state(); st = {p["name"]: p for p in full["projects"]}; out = []
    for p in H.load_projects():
        n = p["name"]
        if only and n != only: continue
        d = adir(n)
        ob = sorted((d / "outbox").glob("*.md"))[-12:]
        out.append({
            "name": n, "title": p.get("title", n), "color": p.get("color", ""), "stage": p.get("stage", "idea"),
            "pm": H.pm_name(p), "private": bool(p.get("private")), "folder": str(d),
            "running": r.get(n, {}).get("label") if n in r else None,
            "role": (d / "ROLE.md").read_text() if (d / "ROLE.md").exists() else "",
            "inbox": [{"file": f.name, "text": f.read_text(errors="ignore")[:600]} for f in inbox_pending(n)],
            "outbox": [{"file": f.name, "title": _md_title(f), "body": f.read_text(errors="ignore")[:6000]} for f in reversed(ob)],
            "tasks": tasks(n)[-30:], "report": report(n),
            **{k: st.get(n, {}).get(k) for k in ("status", "path", "flags", "links", "jobs", "actions", "quotas", "postq", "shared")}})
    return {"projects": out, "vitals": full["vitals"], "scoped": bool(only),
            "allowances": [] if only else [a for a in full.get("allowances", []) if a["id"].startswith("claude_")],
            "alerts": [a for a in H._read_json(JD / "alerts.json", {}).values() if not only or a["project"] == only],
            "budget": {"ok": ok, "why": why}, "now": now()}


SAFE_FILE = re.compile(r"^[\w.-]+\.(md|txt)$")


def desk_op(j, only=None):
    op, text = str(j.get("op", "")), str(j.get("text", "")).strip()
    name = only or str(j.get("project", ""))   # a guest can only act on their own project
    if op == "send":
        if not text: return {"msg": "Type a request first."}
        if name == "auto":
            reg = route(text, private=True)   # routing stays on this Mac: requests can be private
            if not reg: return {"msg": "I couldn't tell which project that's for. Pick one and send again.", "pick": True}
            name = reg["name"]
        if not _reg(name): return {"msg": "no such project"}
        inbox_add(name, text[:4000], who="desk")
        return {"msg": f"Sent to {H.pm_name(_reg(name))}. It runs in the background; you can close this page.", "project": name}
    reg = _reg(name)
    if not reg: return {"msg": "no such project"}
    d = adir(name)
    if op == "reply":
        if not text: return {"msg": "Type an answer first."}
        rep = report(name); q = rep.get("ask_user", "")
        inbox_add(name, f"The user answered your question.\nQuestion: {q}\nAnswer: {text[:3000]}\n\nCarry on with that in mind.", who="reply")
        rep["answered"] = now(); H._write_json(d / "report.json", rep)
        return {"msg": f"Answer sent to {H.pm_name(reg)}."}
    if op == "dismiss":   # the question no longer matters
        rep = report(name); rep["answered"] = now(); H._write_json(d / "report.json", rep)
        return {"msg": "Question dismissed."}
    if op == "role":
        (d / "ROLE.md").write_text(text[:6000] + "\n")
        return {"msg": "Standing orders saved. The PM reads them at the start of every run."}
    if op == "cancel":
        f = str(j.get("file", ""))
        if not SAFE_FILE.match(f) or not (d / "inbox" / f).is_file(): return {"msg": "That request isn't waiting any more."}
        (d / "inbox" / f).rename(d / "inbox" / "done" / ("cancelled-" + f))
        return {"msg": "Request cancelled."}
    return {"msg": "bad op"}
