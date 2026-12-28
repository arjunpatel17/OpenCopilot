# Architecture

## Overview

OpenCopilot is a cloud-native application that lets users run GitHub Copilot agents via a **web dashboard**, **REST/WebSocket API**, or **Telegram bot**. It wraps the standalone `copilot` CLI (`@github/copilot`) with session management, file storage, real-time streaming, and a custom agent/skill system — all deployed on Azure.

```
┌─────────────────────────────────────────────────────────────────────┐
│                          Clients                                    │
│                                                                     │
│   ┌──────────────┐   ┌──────────────┐   ┌────────────────────────┐ │
│   │ Web Dashboard │   │ REST / WS    │   │ Telegram Bot           │ │
│   │ (frontend/)   │   │ Clients      │   │ (@BotFather webhook)   │ │
│   └──────┬───────┘   └──────┬───────┘   └───────────┬────────────┘ │
└──────────┼──────────────────┼───────────────────────┼──────────────┘
           │                  │                       │
           ▼                  ▼                       ▼
┌─────────────────────────────────────────────────────────────────────┐
│                     FastAPI Backend (port 8000)                      │
│                                                                     │
│  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌──────┐ ┌────────┐ ┌─────┐ │
│  │ /chat   │ │ /agents │ │ /files  │ │/logs │ │/skills │ │/tg  │ │
│  │ Router  │ │ Router  │ │ Router  │ │Router│ │Router  │ │Route│ │
│  └────┬────┘ └────┬────┘ └────┬────┘ └──┬───┘ └───┬────┘ └──┬──┘ │
│       │           │           │         │         │          │     │
│  ┌────▼────┐ ┌────▼─────┐ ┌──▼──────┐  │    ┌────▼─────┐ ┌─▼──┐ │
│  │Copilot  │ │Agent     │ │Blob     │  │    │Agent     │ │Tg  │ │
│  │Service  │ │Parser    │ │Storage  │  │    │Parser    │ │Bot │ │
│  ├─────────┤ └──────────┘ └─────────┘  │    └──────────┘ └────┘ │
│  │Session  │                           │                         │
│  │Manager  │    Response Parser        │                         │
│  └─────────┘                           │                         │
│       │                                │                         │
│       ▼                                │                         │
│  ┌──────────────────┐   ┌──────────────▼──┐                     │
│  │ copilot CLI       │   │ In-Memory Log   │                     │
│  │ (@github/copilot) │   │ Buffer + Queues │                     │
│  └──────────────────┘   └─────────────────┘                     │
└─────────────────────────────────────────────────────────────────────┘
           │                                    │
           ▼                                    ▼
┌─────────────────────┐            ┌─────────────────────┐
│  GitHub Copilot     │            │  Azure Blob Storage  │
│  (AI models)        │            │  (files, sessions)   │
└─────────────────────┘            └─────────────────────┘
```

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12, FastAPI, Uvicorn |
| Frontend | Vanilla HTML/CSS/JS, WebSocket streaming |
| AI | GitHub Copilot via standalone **`copilot`** CLI (`@github/copilot` npm package) |
| Storage | Azure Blob Storage (prod) / local filesystem (dev) |
| Job queue | Azure Queue Storage (also the KEDA scale signal) |
| Auth | Azure Entra ID (JWT, RS256) — optional |
| Chat Platform | Telegram Bot API (webhook) |
| Deployment | Docker → Azure Container Registry → Azure Container Apps |

## Project Structure

```
├── backend/
│   └── app/
│       ├── main.py              # FastAPI app, CORS, static files, startup
│       ├── config.py            # Settings from environment variables
│       ├── auth.py              # Azure AD JWT verification
│       ├── models/
│       │   ├── agent.py         # AgentSummary, AgentDetail
│       │   ├── chat.py          # ChatSession, ChatMessage, MessageContent
│       │   ├── file.py          # BlobFileInfo, FileTreeNode
│       │   └── skill.py         # SkillSummary, SkillDetail
│       ├── routers/
│       │   ├── chat.py          # POST /api/chat, WS /api/chat/stream
│       │   ├── agents.py        # CRUD for .agent.md files
│       │   ├── skills.py        # CRUD for .skill.md files
│       │   ├── files.py         # Upload, download, browse blob storage
│       │   ├── logs.py          # Log snapshot + WS streaming
│       │   ├── cron.py          # Queue a scheduled run, poll run status
│       │   ├── higgsfield.py    # Higgsfield gateway and sign-in callback
│       │   └── telegram.py      # Webhook receive/setup
│       └── services/
│           ├── copilot.py       # Runs Copilot CLI, streams output, manages logs
│           ├── session_manager.py  # Chat session persistence (blob-backed)
│           ├── response_parser.py  # Parses CLI output into structured blocks
│           ├── blob_storage.py     # Azure Blob / local file abstraction
│           ├── agent_parser.py     # Reads/writes .agent.md and .skill.md
│           ├── cron_store.py       # Scheduled job definitions (blob-backed)
│           ├── cron_runner.py      # Executes runs off the request path
│           ├── job_queue.py        # Azure Queue hand-off + KEDA scale signal
│           ├── run_store.py        # Durable run records clients poll
│           ├── higgsfield.py       # Higgsfield sign-in and MCP client
│           ├── higgsfield_gateway.py  # Guard and approval for every Higgsfield call
│           ├── telegram_approvals.py  # Approve / Decline buttons
│           ├── telegram_chat.py    # Per-chat history and state (blob-backed)
│           ├── telegram_format.py  # Markdown → Telegram formatting
│           └── telegram_bot.py     # Telegram message handling
├── frontend/
│   ├── index.html               # Two-panel dashboard (file explorer + logs)
│   ├── css/style.css            # Dark theme, VS Code-inspired
│   └── js/app.js               # File tree, log streaming, preview modal
├── workspace/                   # Mounted volume for .agent.md / .skill.md files
├── Dockerfile                   # Python 3.12 + standalone copilot CLI
├── fonts.conf                   # Same-width free fonts for the ones the books name
├── deploy.sh                    # Provisions Azure resources, builds & deploys
├── update.sh                    # Rebuilds image and restarts container
├── apply-scale.sh               # Container App scale rules (shared by both)
├── secure-app.sh                # Sign-in and Telegram allow-list (shared by both)
├── persist-books.sh             # Azure Files share for the book engine (shared by both)
├── connect-store.sh             # One-time access to the ChildrensBooks test store
└── setup-telegram.sh            # Interactive Telegram bot setup
```

## Core Flows

### Chat (WebSocket Streaming)

```
Client                    Backend                    Copilot CLI
  │                          │                           │
  │── WS connect ──────────▶│                           │
  │── {message, agent} ────▶│                           │
  │                          │── create/load session ──▶│ (blob storage)
  │                          │── spawn subprocess ─────▶│
  │                          │                           │── query AI model
  │                          │◀── stdout chunks ────────│
  │◀── {type:"chunk"} ──────│                           │
  │◀── {type:"tool"} ───────│  (tool call detected)    │
  │◀── {type:"chunk"} ──────│                           │
  │                          │◀── process exits ────────│
  │                          │── parse response ───────▶│
  │                          │── sync workspace files ─▶│ (blob storage)
  │                          │── save session ─────────▶│ (blob storage)
  │◀── {type:"done"} ───────│                           │
```

1. Client opens WebSocket to `/api/chat/stream` and sends JSON with message, optional agent name, and session ID.
2. Backend loads or creates a `ChatSession`, saves the user message.
3. The backend runs `copilot --output-format json --allow-all --agent <agent-name> -p <prompt>`. If an agent is specified, it's passed via `--agent`; otherwise no agent flag is set (freeform chat).
4. The CLI outputs structured JSONL events. The backend parses `assistant.message_delta` (text chunks), `tool.execution_start` (tool calls), `assistant.turn_start` (turn boundaries), `session.error` (errors), and `result` (completion). Tool events are forwarded to the client as separate messages.
5. On completion, the raw output is parsed into structured `MessageContent` blocks (text, code, file references). Workspace files are synced to blob storage. The assistant message is saved to the session.

### Synchronous Chat

`POST /api/chat` — Same flow but waits for the full response before returning. Used for short queries.

### Telegram Bot

```
Telegram ──webhook──▶ /api/telegram/webhook ──▶ telegram_bot.py
                                                    │
                                                    ├── parse command (/agent, /plan, etc.)
                                                    ├── call copilot service
                                                    ├── stream + edit message in chat
                                                    ├── turn paid requests and next steps into buttons
                                                    └── store history (10 turns, 12,000 chars)
```

Commands like `/agent <name> <prompt>` trigger the same Copilot service. Responses are streamed by editing the Telegram message progressively. Every message is written in standard Markdown and sent with `send_markdown`: `telegram_format.py` parses it into text plus Telegram's own formatting, so new code never uses a `parse_mode` or escapes by hand (`escape`, `code`, `link` and `quote` make plain text safe). Per-chat history (last 10 turns, in `sessions/telegram/`) provides conversation context. It is stored because the app usually scales to zero before the user replies.

### Paid requests (Higgsfield)

The children's book agents can spend the owner's Higgsfield credits, so nothing they send reaches Higgsfield directly:

```
copilot CLI ──MCP──▶ /api/higgsfield/mcp ──▶ higgsfield_gateway.py
 (run key)                                       │
                                                 ├── engine guard: free, refuse or ask?
                                                 ├── ask: Approve / Decline in Telegram (30 min)
                                                 └── higgsfield.py ──▶ mcp.higgsfield.ai
                                                      (owner's token)
```

- **Who gets access.** Only a Telegram run, by an allow-listed user, of an agent that lists `higgsfield/*`. Every other run passes `--disable-mcp-server higgsfield`.
- **Two human steps.** A run started by a command can't spend; one started by the user's reply to a plan can, one tap per request.
- **Why not the CLI's hooks.** With `--allow-all` in an untrusted folder the CLI skips repository hooks, and a hook that times out lets the call through. The gateway refuses whenever the guard or the approval fails. The workspace's own hook still protects VS Code sessions, and steps aside when `OPENCOPILOT_GATEWAY` is set.
- **No double spending.** The record of a paid request is stored before the request is sent, so a crash can't lose it. A call is repeated only after a refusal that means it wasn't processed (an expired token or session). If the CLI gives up on a call, its approval is withdrawn. If Higgsfield doesn't answer an approved request, the agent is told to look for the job instead of sending it again.
- **Secrets.** The sign-in is encrypted in `private/higgsfield.json` with a key derived from the webhook secret. Agents' processes don't receive the bot's secrets, and on Linux can't read the server's environment.

### Scheduled Jobs (asynchronous)

Agent runs routinely take longer than any HTTP request is allowed to live, so scheduled jobs are queued rather than executed inline:

```
Azure Function timer (every 5 min)
  │
  ├── read cron/jobs.json from Blob Storage   (does not wake the Container App)
  │
  └── POST /api/cron/run/{job_id} ──▶ create run record ──▶ enqueue to `agent-runs`
                                            │                        │
                                      202 + run_id             KEDA sees depth ≥ 1
                                                                     │
                                              consumer_loop ◀────────┘
                                                    │
                                                    ├── run agent (minutes to hours)
                                                    ├── renew message visibility
                                                    ├── sync workspace → blob
                                                    ├── email / Telegram notify
                                                    └── delete message → scale to 0
```

Clients poll `GET /api/cron/runs/{run_id}` for status and results.

Two platform limits force this design, and both are load-bearing:

1. **Container Apps closes any HTTP request idle for 240 seconds.** A request that runs an agent to completion before responding is cut off long before it finishes.
2. **The default HTTP scale rule measures concurrent requests.** Once the connection above is cut, the metric drops to zero and KEDA deactivates the last replica after the cooldown, killing the in-flight `copilot` subprocess.

The queue solves both. A run message stays in `agent-runs` — invisible, with its visibility timeout continually renewed — for the entire run, so queue depth stays ≥ 1 and KEDA keeps a replica alive until the work is genuinely done. No client needs to stay connected. See [apply-scale.sh](apply-scale.sh) for the scale rules; both the HTTP rule (to wake the app) and the queue rule (to keep it alive) are required.

A `cooldownPeriod` set without explicit `rules` is silently discarded by the platform, which is why the scale configuration is applied from one shared script and verified after it is written.

## Copilot CLI

All AI interactions go through the standalone `copilot` CLI (`@github/copilot` npm package) in non-interactive mode with structured JSONL output:

```
copilot --output-format json --allow-all [--agent <agent>] [--model <model>] -p <prompt>
```

| Flag | Purpose |
|------|---------|
| `--output-format json` | JSONL event stream (deltas, tool calls, errors) |
| `--allow-all` | Enable all permissions (tools, paths, URLs) |
| `--agent <agent>` | Use a custom agent (resolved by name from `.agent.md` files) |
| `--model <model>` | AI model (default `hydrafusion-max`, which also needs `--experimental`) |
| `--available-tools` | Restrict tools (used in plan mode for read-only: `read`, `search`, `web`) |
| `-p <prompt>` | Non-interactive prompt (exits after completion) |

The `copilot` CLI discovers agents from `.github/agents/*.agent.md` files relative to the **git root** of the working directory. The workspace directory is initialized as a git repo at startup (via `ensure_workspace_dirs()` and in the Dockerfile) so agent discovery works correctly.

The backend reads JSONL events from stdout and dispatches them:

| Event type | Action |
|-----------|--------|
| `assistant.message_delta` | Yield text chunk to client, except a Copilot Fusion draft |
| `assistant.message` | Yield the answer Fusion chose, if it wasn't streamed |
| `tool.execution_start` | Emit tool event marker (`\x00TOOL:name\|desc`) |
| `assistant.turn_start` | Insert turn separator |
| `session.error` | Yield error, kill process |
| `result` | Process complete |

## Agents & Skills

**Agents** (`.agent.md` in `workspace/.agents/`) define specialized AI personas:

```yaml
---
name: stock-analysis
description: Analyze stock prices
argument-hint: TICKER at $PRICE
tools: [edit, search, web]
skills: [data-analysis]
---

You are a stock analyst. Given a ticker and price...
```

**Skills** (`.skill.md` in `workspace/.skills/`) are reusable instruction modules that agents reference via the `skills` field. Both are managed through CRUD API endpoints and parsed from YAML frontmatter + markdown body.

## Storage

`blob_storage.py` provides a unified interface with two backends:

- **Azure Blob Storage** (production): Uses `AZURE_STORAGE_CONNECTION_STRING`. Files stored in the `workspace` container.
- **Local filesystem** (development): Falls back when no connection string is set. Files stored under `WORKSPACE_DIR`.

Used for: user-uploaded files, Copilot-generated files, chat session JSON (`sessions/{uuid}.json`), agent/skill markdown files.

The container's disk is wiped at every start, so in Azure:

- **At startup** the workspace is restored from storage, and agent runs wait for it. Files the image ships keep the image's version, except the books, pictures and paid-job records that agents edit (`_AGENT_EDITED`): an edit survives restarts until a deploy changes the same file, and even then a copy is kept in `private/replaced/`.
- **After each run** only files whose contents changed are uploaded. Before each paid request, the files in `_AGENT_EDITED` are uploaded too.
- **The book engine's `dist/`** is an Azure Files share, because one book's paid files run to hundreds of megabytes.
- `sessions/`, `cron/` and `private/` hold the app's own state and never enter the workspace.

## Authentication

Controlled by `AUTH_ENABLED` env var:

- **Disabled** (default): All requests get a dummy user identity. The deployed app uses this mode behind Container Apps' built-in Microsoft sign-in, which `secure-app.sh` limits to the owner.
- **Enabled** (production): Validates Azure Entra ID JWT tokens (RS256). Checks audience, issuer, and expiration. JWKS keys are fetched and cached from Microsoft's discovery endpoint.

## Real-Time Logs

The Copilot service maintains an in-memory activity log (last 500 entries) with async subscriber queues. The frontend connects via WebSocket to `/api/logs/stream` and receives:

- **Snapshot**: Current log buffer + any active process
- **Text deltas**: Incremental CLI output
- **Tool events**: Tool name + description
- **Process lifecycle**: Start/end markers with status

## Deployment

`deploy.sh` provisions the full Azure stack:

1. Resource Group
2. Azure Container Registry — image built in the cloud (no local Docker needed)
3. Storage Account — for blob storage
4. Container Apps Environment + Container App — runs the FastAPI server on port 8000, scales 0–1 replicas
5. Azure Function App — timer trigger for cron job execution (Consumption plan, runs every 1 min)

`update.sh` rebuilds the image in ACR and restarts the container app. Both scripts finish with `persist-books.sh` (the `dist/` share), `secure-app.sh` (the lock, which it verifies) and `apply-scale.sh`.

The **Dockerfile** installs Python 3.12, the standalone GitHub Copilot CLI (`@github/copilot` via npm), and mounts `/workspace` for agent/skill files. It also installs Chromium, FFmpeg and the fonts the book engine needs. The app gets 2 CPUs and 4 GiB, because an agent running the books' layout test uses 1.8 GB.

## Scheduled Jobs (Cron)

Users can schedule recurring agent runs via the Telegram `/cron` command. Jobs are persisted in Azure Blob Storage and executed by an external Azure Function timer.

```
Telegram                    Container App                 Azure Function
   │                        (scale-to-zero)               (timer, every 1 min)
   │── /cron daily ──▶      │                              │
   │                         │── save job to blob ──▶      │
   │◀── "Job created" ──    │                              │
   │                         │     (sleeping)               │
   │                         │                              │── GET /api/cron/due
   │                         │◀─── wakes up ───────────────│
   │                         │── return due job IDs ──────▶│
   │                         │                              │── POST /api/cron/run/{id}
   │                         │◀─── wakes up ───────────────│
   │                         │── run agent ──▶              │
   │                         │── send email ──▶             │
   │◀── "✅ completed" ──   │                              │
```

**Components:**
- **`cron_store.py`** — CRUD for jobs, persisted as `cron/jobs.json` in blob storage. Each job has an ID, agent, prompt, schedule preset, email, and `last_run` timestamp. `is_job_due()` compares `last_run + interval` against current time.
- **`/api/cron/due`** — Returns IDs of jobs whose interval has elapsed. Secured with `X-Cron-Secret` header.
- **`/api/cron/run/{id}`** — Executes a job: runs the agent via `copilot` CLI, emails full results via Azure Communication Services, sends a short Telegram notification (success/failure). Secured with `X-Cron-Secret`.
- **Azure Function** (`azure-function/`) — Timer trigger that fires every minute, calls `/api/cron/due`, then `/api/cron/run/{id}` for each due job. Wakes the container only when work is needed.

**Schedule presets:** `every 1h`, `every 6h`, `daily`, `weekly`, `weekdays`

**Telegram commands:**
- `/cron <schedule> <agent> <prompt> --email user@example.com` — create a job
- `/crons` — list your jobs (shows IDs)
- `/uncron <id>` — delete a job

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `GH_TOKEN` | GitHub CLI authentication |
| `AZURE_STORAGE_CONNECTION_STRING` | Blob storage access |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `TELEGRAM_WEBHOOK_SECRET` | Webhook verification secret |
| `WORKSPACE_DIR` | Agent/skill file location (default: `/workspace`) |
| `AUTH_ENABLED` | Toggle Azure AD auth (`true`/`false`) |
| `COPILOT_MODEL` | Default AI model (`hydrafusion-max`: Copilot Fusion at Max effort) |
| `CORS_ORIGINS` | Allowed CORS origins (default: `["*"]`) |
| `AZURE_COMM_CONNECTION_STRING` | Azure Communication Services (for cron email) |
| `EMAIL_SENDER_ADDRESS` | Sender email address for cron notifications |
| `CRON_SECRET` | Shared secret for cron API auth (auto-generated by deploy.sh) |
