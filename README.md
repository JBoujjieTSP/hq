# HQ

A local, Jarvis-style hub for all your projects, built for macOS and [Claude Code](https://claude.com/claude-code).

- **Projects map:** each project is a glowing sphere orbiting a nucleus. How close it orbits depends on how
  built-out it is (`idea → building → beta → live`). Hover a sphere to see the Claude sessions working on it.
- **Jarvis + project managers:** a free rule-based watcher, a daily check-in, and a manager agent per project.
  Managers propose tasks; nothing changes until you approve it on the hub.
- **Agents desk (/desk):** one box to tell any project's manager anything, one list of what needs you across
  projects, and a page per project with its results, queue, standing orders and controls. Clicking a project on the hub opens it.
- **Agent folders:** each manager lives in `<project>/agent/` (ROLE.md for your standing orders, notes, tasks,
  inbox/, outbox/). Drop a request in the inbox (or `hq inbox <project> "..."`) and the hub runs the manager in the
  background within a minute, no Claude window needed. New failed jobs or blocked tasks go to the inbox on their own.
- **Voice:** push to talk (hold Space or the mic button). Whisper runs on your Mac; replies use Kokoro, an open-source
  neural voice that also runs on your Mac.
- **Controls:** start and stop each project's jobs and servers, and a shared
  work log that every Claude session on a project can read.
- **Looks:** themes (Jarvis, Iron, Matrix, Dark, Tactical, Light), matrix rain, and a particle mist around the
  nucleus that reacts to Jarvis's voice. FX safeguards cut CPU when the window isn't in front.
- **Mac app:** a native window with its own icon (`app/`).

Everything runs on your Mac. The hub listens on `127.0.0.1:8800` only.

## Requirements

- macOS on Apple silicon (the voice models use MLX/ONNX)
- [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- [Claude Code](https://claude.com/claude-code), signed in
- Xcode Command Line Tools for the Mac app (`xcode-select --install`)

## Setup

```sh
git clone <this repo> ~/hq && cd ~/hq
ln -s ~/hq/hq.py ~/.local/bin/hq          # the `hq` command (make sure ~/.local/bin is on your PATH)
hq passcode                                 # set the hub passcode
hq serve                                    # open http://localhost:8800
```

On the first run, `projects.json` and `allowances.json` are created from the `.example` files. Edit `projects.json`
to list your own projects, or add one with `hq add <name> <path>`.

### Start the hub at login (optional)

Save this as `~/Library/LaunchAgents/com.hq.hub.plist`, replacing `YOU` with your macOS username, then run
`launchctl load ~/Library/LaunchAgents/com.hq.hub.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.hq.hub</string>
  <key>ProgramArguments</key><array>
    <string>/Users/YOU/.local/bin/uv</string><string>run</string><string>--quiet</string><string>--script</string>
    <string>/Users/YOU/hq/hq.py</string><string>serve</string>
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/YOU/hq/data/hub.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/hq/data/hub.log</string>
</dict></plist>
```

Keep your projects outside `~/Desktop`, `~/Documents` and `~/Downloads`. macOS blocks background jobs from reading those
folders (a symlink from the Desktop is fine).

### Claude Code hooks + status line (recommended)

These let the hub see your sessions, give every session on a project a shared work log, and show your Claude usage.
Add to `~/.claude/settings.json` (use your own path):

```json
{
  "hooks": {
    "SessionStart":     [{"hooks": [{"type": "command", "command": "/Users/YOU/.local/bin/hq hook session-start", "timeout": 10}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/Users/YOU/.local/bin/hq hook prompt", "timeout": 10}]}],
    "Stop":             [{"hooks": [{"type": "command", "command": "/Users/YOU/.local/bin/hq hook stop", "timeout": 15}]}]
  },
  "statusLine": {"type": "command", "command": "/Users/YOU/.local/bin/hq statusline", "padding": 0}
}
```

### Voice (optional)

Speech-to-text (Whisper, about 1.6 GB downloaded once from Hugging Face):

```sh
cd ~/hq && uv venv stt/.venv --python 3.12 && uv pip install --python stt/.venv/bin/python mlx-whisper
stt/.venv/bin/python -c "import mlx_whisper, numpy as np; mlx_whisper.transcribe(np.zeros(16000, dtype=np.float32), path_or_hf_repo='mlx-community/whisper-large-v3-turbo')"
```

Spoken replies (Kokoro, about 350 MB):

```sh
cd ~/hq && uv venv tts/.venv --python 3.12 && uv pip install --python tts/.venv/bin/python kokoro-onnx
mkdir -p tts/models && cd tts/models
curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

Pick a voice from the speaker menu in the header. Without Kokoro, HQ falls back to your Mac's built-in voices.

### Mac app (optional)

```sh
~/hq/app/build.sh      # builds and installs ~/Applications/HQ.app
```

### Phone access (optional)

Use [Tailscale](https://tailscale.com) and `tailscale serve` to reach the hub privately from your phone. **Never use
Tailscale Funnel**, because it would make your hub public. The hub only accepts `localhost` and `*.ts.net` hosts.

## Projects file

Each entry in `projects.json` can have these fields:

| field | what it does |
|---|---|
| `name`, `title`, `path`, `color` | id, display name, folder, sphere colour (warm colours are swapped for cool ones on the map) |
| `stage` | `idea` / `building` / `beta` / `live`. Idea and building share the outer orbit, beta and live the faster inner one; spheres in the same orbit keep even spacing and never touch |
| `short` | the name of the project's manager, e.g. `"Shop"` → "Shop PM" (default: a one-word title, else the title's initials) |
| `links` | buttons that open a URL; `port` shows whether it's up |
| `actions` | `server` (start/stop a command that listens on a port) or `run` (a one-off command; add `"confirm": true` for a two-tap confirm) |
| `jobs` | launchd jobs to start and stop: `{"id", "label", "title"}` where `label` is the LaunchAgent label |
| `flags` | `{"file", "label"}`: shows a warning tag (e.g. PAUSED) while that file exists in the project |
| `private` | `true` = Jarvis's helper digest of this project stays on local Ollama |

New folders (or links) in `~/Desktop/Claude Start` are registered automatically by the Claude Code hooks. List names to skip in a top-level `"autosync_ignore": [...]` in projects.json.

## Commands

```
hq                      status of everything
hq <project>            open Claude Code in that project's folder
hq start|stop|run <project> <action>
hq stage <project> [idea|building|beta|live]
hq log <project> [note] shared work log
hq jarvis [status|watch|brief|delegate <goal>]
hq pm <project> [goal]  ask that project's manager
hq inbox <project> "..."  queue a request for the manager (runs in the background)
hq outbox <project> [n]  show the manager's latest results
hq tasks <project> · hq approve <project> <id>
hq use <id> [n]         count usage against an allowance
hq guest add|set|rm|list <who> [project]  personal link that opens on someone's project
hq facts <project> [--fresh]  live numbers, each with its source and fetch time
hq skeptic <project>    independent check of the manager's latest review
```

## Jarvis and costs

Jarvis and the project managers run `claude -p` with Sonnet and use your Claude plan. Automatic runs are skipped when
your 5-hour usage is at or above 70% or your weekly usage at or above 80%. These limits are set in
`data/jarvis/config.json`. The routine reading uses `ask-ai` if you have it (a script that sends work to free AIs).
Without it, Claude reads the raw notes.

Workers only run after you approve a task. They can edit that project's files but can't commit, push, post, email,
delete or spend.

## Live facts and the Skeptic

Managers go wrong by quoting stale files. Two things guard against that:

- **Live facts** (`facts.py`): before every manager run, HQ fetches current numbers and gives them to the manager,
  each with its source and the time it was fetched. Set the sources per project in `<project>/agent/facts.json`:
  ```json
  {"uploads":   {"log": "data/uploads.jsonl", "pause_file": "data/HOLD", "ytdlp": ".venv/bin/yt-dlp"},
   "app_store": {"app_id": 123456789, "country": "us", "search_terms": ["my app", "storm tracker"]}}
  ```
  `uploads` reads public post stats (YouTube/TikTok) with yt-dlp. `app_store` reads the public iTunes listing
  and search ranks. Private projects never make network calls.
- **The Skeptic** (`agents/skeptic.md`): a separate, read-only reviewer that doesn't share the manager's goals. It
  checks every claim the manager lists (each needs a source and a date) against the live facts, the files and
  official pages, and its verdict (pass, caution or fail) sits above the review. Wrong claims go to
  `agent/corrections.md`, which managers read and can't edit. A fail queues one correction round, never more.
  Turn it on per project with `"skeptic": true` in projects.json. It runs on Haiku (`skeptic_model` in
  `data/jarvis/config.json`) and falls back to `ask-ai` when your usage is high. It can be wrong too, so check its
  "wrong" calls before you act on them.

## License

[MIT](LICENSE). Use it, change it, share it.
