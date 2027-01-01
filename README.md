# orbit-agent-bridge

Telegram bridge to a shared local AI CLI server. One private chat drives the same persistent agent conversation as your desktop CLI, with local voice transcription, automatic fallback when the primary agent is down, an inline control panel, and a scheduled memory sync.

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Telegram Bot API](https://img.shields.io/badge/Telegram_Bot_API-26A5E4?style=flat-square&logo=telegram&logoColor=white)
![faster-whisper](https://img.shields.io/badge/faster--whisper-FFD21E?style=flat-square)
![systemd](https://img.shields.io/badge/systemd-2D333B?style=flat-square&logo=systemd&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-FCC624?style=flat-square&logo=linux&logoColor=black)

## Architecture

```
                    ┌──────────────────────────────┐
  Telegram (mobile) │         bot.py (getUpdates)  │
  text / voice      │  owner-only private chat     │
                    └───────┬──────────────┬───────┘
                            │              │
              voice (.ogg)  │              │ text
                            v              v
                 ┌──────────────────┐   ┌────────────────────┐
                 │ faster-whisper   │   │  brain.py          │
                 │ local CPU int8   │   │  auto|agy|ds|codex │
                 │ base/small/medium│   └─────┬────────┬─────┘
                 └────────┬─────────┘         │        │
                          │ transcript        │        │ fallback
                          v                   v        v
                    ┌───────────┐   ┌────────────────┐  ┌──────────────────┐
                    │  bot.py   │──▶│ primary agent  │  │ DeepSeek via     │
                    └───────────┘   │ CLI (persistent│  │ OpenCode CLI     │
                                    │ conversation)  │  └────────┬─────────┘
                                    └───────┬────────┘           │
                                            │ transcript           │ recent_chat.jsonl
                                            v                      v
                                    ┌────────────────────────────────────┐
                                    │ memory_sync.py (DeepSeek)          │
                                    │ cursor → diff → MEMORY.md + backup │
                                    └────────────────┬───────────────────┘
                                                     │ daily systemd timer
                                                     v
                                       $ORBIT_WORKDIR/MEMORY.md
```

The primary agent and Telegram share one conversation id (`main_conversation_id`), so a chat started on the desktop continues on the phone. If the primary CLI fails (quota, region, timeout, missing binary), `auto` mode answers through DeepSeek with recent context and queues those turns so the primary agent catches up on the next successful call.

## Features

- **Shared conversation** — persistent conversation id, resumable from desktop CLI and Telegram alike.
- **Automatic fallback** — `auto` tries the primary agent, then DeepSeek via OpenCode CLI. Failure reasons are shortened to one line (`quota/limit`, `timeout`, `region`, `auth`, `CLI unavailable`).
- **Voice messages** — local `faster-whisper` (CPU, `int8`, VAD filter), switchable between `base`, `small`, `medium` at runtime. No audio leaves the machine.
- **Interactive `/menu`** — inline keyboard for status, diagnostics, brain selection, memory refresh, memory view, server restart, whisper model cycle, and chat reset with confirmation.
- **Owner-only access** — pairing code on first `/start`, then private-chat and user-id checks; stale messages (>10 min) are ignored. Bot tokens are redacted from logs.
- **Memory sync** — `/remember [fact]` or the daily timer merges new turns from the agent transcript and fallback log into `MEMORY.md`, with timestamps cursor and the last 20 backups kept.
- **Offline diagnostics** — `/heal` checks user services, CLI server status, disk space, backups, and configured health endpoints without needing any LLM.

## Quick start

### 1. Install

```bash
git clone https://github.com/KeetCut/orbit-agent-bridge.git
cd orbit-agent-bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Requirements: Python 3.10+; only `requests` and `faster-whisper` at runtime. The primary agent CLI and `opencode` must be on `PATH` (or `~/.local/bin`) for their respective modes.

### 2. Configure

Review `.env.example` (or export the variables) and copy it to `.env`:

```dotenv
# Telegram bot token from @BotFather
ORBIT_BOT_TOKEN=

# Working directory for the agent (also where memory file lives)
ORBIT_WORKDIR=/home/you/Work

# Voice model: base | small | medium (default: small)
ORBIT_WHISPER_MODEL=small

# Optional overrides
ORBIT_TOKEN_FILE=/home/you/.config/orbit-agent-bridge/token
XDG_STATE_HOME=/home/you/.local/state

# Primary agent binary (default: agy on PATH or ~/.local/bin/agy)
# OpenCode binary (default: opencode on PATH)
```

Either put the token in `ORBIT_BOT_TOKEN` or in `ORBIT_TOKEN_FILE` with mode `600`.

Start it once in a terminal:

```bash
set -a && . ./.env && set +a
.venv/bin/python bot.py
```

On first run it prints a random `/start <code>` command. Send it to the bot from your private chat; that user id is written to `owner.txt` in the state directory and becomes the only allowed owner.

### 3. systemd user units

`~/.config/systemd/user/orbit-agent.service`:

```ini
[Unit]
Description=Orbit Agent Bridge — Telegram to shared local AI CLI
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/Projects/github/orbit-agent-bridge
EnvironmentFile=%h/Projects/github/orbit-agent-bridge/.env
ExecStart=%h/Projects/github/orbit-agent-bridge/.venv/bin/python %h/Projects/github/orbit-agent-bridge/bot.py
Environment=PYTHONUNBUFFERED=1
Environment=AGY_CLI_DISABLE_AUTO_UPDATE=1
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

Optional daily memory sync — `orbit-memory-sync.service`:

```ini
[Unit]
Description=Orbit memory sync
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/Projects/github/orbit-agent-bridge
EnvironmentFile=%h/Projects/github/orbit-agent-bridge/.env
ExecStart=%h/Projects/github/orbit-agent-bridge/.venv/bin/python %h/Projects/github/orbit-agent-bridge/memory_sync.py
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=NO_COLOR=1
```

`orbit-memory-sync.timer`:

```ini
[Unit]
Description=Daily memory sync at 23:00

[Timer]
OnCalendar=*-*-* 23:00:00
RandomizedDelaySec=120
Persistent=true

[Install]
WantedBy=timers.target
```

Enable everything:

```bash
systemctl --user daemon-reload
systemctl --user enable --now orbit-agent.service
systemctl --user enable --now orbit-memory-sync.timer
journalctl --user -u orbit-agent.service -f
```

## Optional Codex and project reports

Run `codex` once as the user running the bot and sign in. Set `ORBIT_WORKDIR` to a dedicated workspace. The default is your home directory, which is too broad for most deployments. Ensure the service can find the CLI on PATH. Select `/brain codex` or use the menu. Each message starts an ephemeral `codex exec` in workspace-write mode with a 300-second timeout. The prompt includes up to 4,000 characters from the memory file and the last four exchanges. Keep credentials out of both. Replies enter the recent log and pending sync for the next primary-agent turn. Auto mode still falls back to DeepSeek.

`/pulse` runs your own report executable in a background thread. Set `ORBIT_PULSE_BIN` to its absolute path or install it at `$ORBIT_WORKDIR/bin/orbit-pulse`. The bridge passes `--hours N`, forwards stdout to the owner, allows one report at a time and waits up to 180 seconds. Only print content suitable for Telegram. Project sources and chat credentials stay outside the repository. You can test with this example in a Git workspace.

```sh
#!/bin/sh
set -eu
[ "$1" = "--hours" ]
git log --since="$2 hours ago" --format='%h %s' -20
```

## Standalone CLI helpers

These optional scripts run independently of the Telegram menu.

- `python3 scripts/ai-route --status` displays remaining quotas from Omarchy usage JSON. Preview a routing decision with `python3 scripts/ai-route --dry-run --task code "review this module"`. Code, ops and PoE tasks go to Codex when both Codex windows have at least 20% remaining. All other cases, including missing quota data, use DeepSeek through OpenCode. Omitting `--dry-run` sends the prompt to the selected provider. The delegation log records timing and exit status without the prompt.
- `python3 scripts/orbit-autocompact --dry-run` checks the shared Antigravity conversation and writes local metrics. The default thresholds are 32 turns, 8 images or 400,000 bytes since the last checkpoint. The helper waits for at least 3 idle minutes and a stable transcript. Without the flag it can run `/compact` and checks for a new completed checkpoint. It requires the Antigravity CLI transcript layout under `~/.gemini/antigravity-cli/brain`.
- To schedule the check, review the paths in both `systemd/orbit-autocompact.*.example` files, copy them to `~/.config/systemd/user/` without the `.example` suffix, run `systemctl --user daemon-reload` and enable `orbit-autocompact.timer` with `systemctl --user enable --now orbit-autocompact.timer`. It checks every 15 minutes.

## Commands

| Command | Action |
| --- | --- |
| `/menu` | Inline control panel (status, heal, brain mode, memory, whisper, reset). |
| `/start` | Same as `/menu`; also used with the pairing code on first run. |
| `/status` | Conversation id, active brain mode, CLI availability, whisper model, memory mtime. |
| `/heal` | Diagnostics: user units, CLI server status, disk usage, endpoint checks. |
| `/heal restart` | Restart the primary CLI server, then run diagnostics. |
| `/brain` | Show the menu; `/brain auto\|agy\|deepseek\|codex` switches mode. |
| `/pulse [hours]` | Run the configured project report. Defaults to 24 hours. |
| `/whisper` | Show model; `/whisper base\|small\|medium` switches it (loaded lazily). |
| `/remember` | Sync new dialogue into `MEMORY.md`; `/remember <fact>` forces an explicit fact. |
| `/new` | Sync memory, then clear the shared conversation id for a clean chat. |

Inline buttons map to the same actions: Status, Diagnostics, Auto / AGY / DeepSeek / Codex, Project report, Refresh memory, Read memory, Restart server, Cycle whisper model, and Refresh chat (two-step confirm).

## Layout

```
bot.py            Telegram long-poll loop, owner pairing, commands, inline menu, whisper
brain.py          mode dispatcher, primary CLI runner, DeepSeek fallback, healthcheck
acp.py            persistent Agent Client Protocol (stdio JSON-RPC) session helper
memory_sync.py    cursor-based transcript diff + MEMORY.md update with backups
requirements.txt  requests, faster-whisper
```

State lives under `${XDG_STATE_HOME:-~/.local/state}/orbit-agent-bridge`: `main_conversation_id`, `brain_mode.txt`, `recent_chat.jsonl`, `pending_agy_sync.jsonl`, `memory_cursor.json`, `memory_backups/`, `state.txt`, `whisper_model.txt`.

## Notes
 
- The bridge runs agy with `--dangerously-skip-permissions`. Use a dedicated account, limit its access and set `ORBIT_OWNER_ID` before startup. DeepSeek fallback and memory sync send conversation excerpts to the configured provider.

- Voice messages over 5 minutes or 15 MB are rejected before download.
- All LLM failures surface as a short reason plus a hint to run `/heal`.
- The memory sync prompt forbids storing passwords, tokens, API keys, or payment details.
