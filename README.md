# OpenCopilot Setup Guide

Run GitHub Copilot agents and commands from a Telegram bot or API — deployed on Azure. The web dashboard provides a file explorer and real-time process log viewer.

> **⚠️ Security Notice**
> - **Authentication is disabled by default** (`AUTH_ENABLED=false`). Enable it before exposing to the internet by setting `AUTH_ENABLED=true` and configuring Azure Entra ID credentials.
> - **CORS**: The default `.env.example` allows only `localhost`. Update `CORS_ORIGINS` to your actual domain in production.
> - **`--allow-all` flag**: The Copilot CLI runs with `--allow-all`, granting unrestricted tool access (shell, file writes). Do not expose to untrusted users.
> - **Telegram setup**: Pass `APP_URL` as an environment variable: `APP_URL=https://your-app-url ./setup-telegram.sh`

---

## Prerequisites

- **macOS or Linux** (scripts use bash)
- **Azure CLI** (`az`) — [Install](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli)
- **GitHub CLI** (`gh`) — `brew install gh`
- **Python 3.12+** — [Install](https://www.python.org/downloads/)
- **Telegram account** — for the Telegram bot
- **GitHub account** with Copilot access
- **Azure subscription** — with permissions to create resources

---

## Step 1: Clone & Install

```bash
git clone <your-repo-url> OpenCopilot
cd OpenCopilot

# Create Python virtual environment
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cd ..
```

---

## Step 2: Authenticate CLIs

### GitHub CLI
```bash
gh auth login --web --git-protocol https
```
Follow the browser prompt to authenticate.

### Azure CLI
```bash
az login
```
Select your subscription if prompted.

### Install Azure Container Apps extension
```bash
az extension add --name containerapp -y
```

---

## Step 3: Set Up Agents

Copy your agents and skills into the workspace directory:

```bash
mkdir -p workspace/.github/agents workspace/.github/skills

# If you have the GithubAgents repo:
cp /path/to/GithubAgents/agents/*.agent.md workspace/.github/agents/
cp /path/to/GithubAgents/skills/*.skill.md workspace/.github/skills/
```

Or create agents via the web UI after deployment.

### Children's storybooks

The `storybook-creator` agent and `children-storybook` skill use the Little Story Library engine, copied from the ChildrensBooks repository into `workspace/tools/childrens-books/` together with its existing books. Every finished book is collected in **`workspace/output/childrens-books/<slug>/`**: the reading PDF, offline HTML reader, page overview, manuscript and research notes, plus any current `print/`, `video/`, `instagram/` or `story-video/` exports. Collection checks each social/video package against its own caption or script as well as the book's sources.

```
/agent storybook-creator A gentle Ramayan story about Shabari for ages 1–2
/storybook-creator Make printer files for where-is-ghanshyam
/agent story-video Prepare a one-minute video kit for neelkanth-and-the-gentle-lion
/agent story-video-generator Show the generation plan for neelkanth-and-the-gentle-lion
/agent instagram-carousel Prepare the same book for Instagram
```

- **Local:** install Node.js 22 or newer, then run `npm ci` once in `workspace/tools/childrens-books`.
- **Azure:** The image includes Node.js 22, Chromium and FFmpeg. It can prepare free video kits (text-free page PNGs, at most 24 sentences/60 seconds preserving the moral, and scenes of at most ten images with separate covers), show the generation plan, and assemble already downloaded clips and narration. The web app, Telegram, API and schedules cannot confirm paid calls, so their Copilot runs have Higgsfield disabled. Locally animated, narrated MP4s from `npm run video` still require macOS voices.
- **Paid generation:** Open `workspace/` as a trusted folder in interactive VS Code, verify the `story-video-guard` hook, and authenticate the workspace's Higgsfield MCP server. Select `story-video-generator` for one book. It shows the plan and cost before spending, asks for confirmation on each paid call, and starts with a single cover-scene pilot. It uses Kling 4.0 Flash at 9:16, the book's pictures as references, and separate narration in the chosen voice. The assembled MP4 and review sheet are in `tools/childrens-books/dist/story-video-renders/<slug>/`.
- **Book revisions:** every finished book needs `instagram.json` with exactly five relevant hashtags. Keep any `story-video.json` and exported packages in step with revised words, moral and pictures; use the canonical illustration and full-page review checklists.
- **Refresh the engine** by applying the ChildrensBooks diff since the last synced commit (currently `f07be0c`, in ChildrensBooks). This carries over removals without replacing books created here:
  `git -C ../ChildrensBooks diff --binary f07be0c..HEAD | git -C workspace apply --directory=tools/childrens-books`

---

## Step 4: Local Development (Optional)

To run locally before deploying to Azure:

```bash
# Copy the example env file
cp backend/.env.example backend/.env

# Edit .env — set WORKSPACE_DIR to your full workspace path:
#   WORKSPACE_DIR=/full/path/to/OpenCopilot/workspace

# Start the server
cd backend
source .venv/bin/activate
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open **http://localhost:8000** in your browser to access the file explorer and process log viewer.

> **Note**: Copilot commands are triggered via Telegram or the API. The web UI shows generated files and live process logs.

---

## Step 5: Deploy to Azure

Run the deployment script from the project root:

```bash
./deploy.sh
```

This creates all Azure resources (no local Docker needed):
1. **Resource Group** — `opencopilot-rg`
2. **Azure Container Registry** — builds your Docker image in the cloud
3. **Azure Storage Account** — for files, reports, and chat sessions
4. **Azure Container Apps** — runs your app with a public URL

At the end it prints your public URL, e.g.:
```
https://opencopilot.<random>.eastus.azurecontainerapps.io
```

---

## Step 6: Set Up Telegram Bot

### Create a bot (one-time, ~30 seconds)

1. Open **Telegram** on your phone or desktop
2. Search for **@BotFather** and open the chat
3. Send `/newbot`
4. Enter a **display name** (e.g., `My Copilot Agent`)
5. Enter a **username** (must end in `bot`, e.g., `my_opencopilot_bot`)
6. BotFather replies with your **bot token** — copy it

### Run the setup script

```bash
# Interactive mode — prompts for token and username:
./setup-telegram.sh

# Or pass the token directly:
./setup-telegram.sh YOUR_BOT_TOKEN

# Or pass token + allowed username (non-interactive):
./setup-telegram.sh YOUR_BOT_TOKEN your_telegram_username
```

The script will:
- Verify your token with Telegram
- Update your local `.env`
- Set Azure Container App secrets
- Register the webhook
- Set bot commands (`/start`, `/agent`)

### Chat with your bot

1. Open the link printed by the script: `https://t.me/your_bot_username`
2. Press **Start**
3. Send any message — Copilot responds

---

## Telegram Bot Usage Guide

### Sending prompts

Just send any message to chat with GitHub Copilot. The bot streams the response in real time, editing a single message as text comes in. You'll see tool activity (file reads, web searches, shell commands) inline as `⚡` lines.

The bot maintains **conversation history** (last 10 turns per chat), so follow-up messages like "expand on that" or "now do the same for MSFT" will have context from prior exchanges.

### Running agents

Use `/agent` or shorthand `/agent-name` to run a specific agent with full tool access:

```
/agent stock-analysis AAPL at $242.50
/agent business-plan-analysis AI-powered resume builder SaaS
/agent book-creator A self-help book on building discipline
/real-estate-analysis 505 Regency Trl, Acworth GA
```

### Plan mode (read-only)

Use `/plan` for analysis without file edits or shell commands:

```
/plan Analyze the codebase and propose refactoring
/plan stock-analysis AAPL at $242.50
```

When an agent name is provided after `/plan`, it uses that agent's instructions in read-only mode.

### Other prompt commands

| Command | Description |
|---------|-------------|
| `/explain <prompt>` | Ask Copilot to explain code or concepts |
| `/suggest <prompt>` | Get a shell command suggestion |

### Model selection

Add `--model <id>` to any message to use a specific model:

```
--model claude-opus-5.5-1m explain quantum computing
/agent stock-analysis --model gpt-6.1-sol AAPL
```

Use `/models` in Telegram or `GET /api/models` for the current account's model
choices. OpenCopilot reads the authenticated Copilot model catalog, excludes
hidden, policy-disabled, internal-only, non-tool-capable, and Claude Fable models, and refreshes
the cache on access after five minutes. Failed requests retain the last successful
catalog and retry after one minute; before discovery, a current public fallback
list is used. Model discovery does not run an AI prompt or consume an LLM turn.

The November 29, 2026 catalog includes Claude Opus 5.5, Opus 4.8 fast (preview),
Sonnet 5/5.5 and Haiku 4.5/5.5; GPT-6.2 Sol/Astra, GPT-6.1 Sol/Terra, GPT-6
Sol/Luna/Astra, GPT-5.6 Sol/Luna and GPT-5.3-Codex; Gemini 4
Argon/Carbon/Hydrogen/Neon and 3.8 Flash; MAI Code 2/2 Flash and
MAI-Code-1.1-Flash; Grok 4.6/4.7; Kimi K3; and Auto. Claude and GPT appear first.
Retired public choices are removed from the fallback; any remaining annual-plan
exceptions are shown only when the authenticated account offers them. Fable is
excluded from both catalogs because Anthropic retains its prompts/outputs by
default. The container pins Copilot CLI **1.0.117**; rebuild with `./update.sh`
to apply these changes to Azure.

The default is **Claude Opus 5.5, 1M context, High reasoning**
(`COPILOT_MODEL=claude-opus-5.5-1m`, `COPILOT_REASONING_EFFORT=high`).
Both code/agent runs and read-only plan mode pass `--reasoning-effort high`
explicitly, rather than inheriting a saved CLI preference. Override
`COPILOT_REASONING_EFFORT` to change it, or set it to an empty string to leave
the CLI's effort setting untouched. Per-request model overrides still win over
`COPILOT_MODEL`; the configured reasoning effort applies to both modes. Haiku
4.5 and Auto have no configurable fixed effort, so those runs omit that flag and
log the exception.

The `-1m` choices for supported Claude
models map to the base model ID plus the CLI's `--context long_context` option;
they are not separate model IDs. These verified CLI tiers are independent of
the standard context limit returned by the public model API. Other providers
use their native context limits.
Availability still depends on the Copilot account's plan and model policies.

### Introspection commands

| Command | Description |
|---------|-------------|
| `/files` | List all workspace files with clickable links to view/download each one |
| `/agents` | List available agents |
| `/skills` | List available skills |
| `/models` | List available AI models |
| `/mcps` | List configured MCP servers |
| `/version` | Show Copilot CLI version |

### Utility commands

| Command | Description |
|---------|-------------|
| `/clear` | Clear conversation history for the current chat |
| `/help` | Show the help menu |

### Scheduled Jobs (Cron)

Schedule recurring agent runs that email results automatically. Jobs survive container restarts (persisted in Azure Blob Storage) and are executed by an Azure Function timer.

**Create a job:**
```
/cron <schedule> <agent> <prompt> --email <address> [--time HH:MM]
```

**Schedule presets:** `every 1h`, `every 6h`, `daily`, `weekly`, `weekdays`

The optional `--time HH:MM` flag sets a specific run time in UTC (24h format). Without it, jobs run on an interval basis from when they were created.

**Examples:**
```
/cron daily stock-analysis AAPL at $242.50 --email me@company.com
/cron daily stock-analysis Look up MSFT price --email me@co.com --time 08:00
/cron every 6h real-estate-analysis 505 Regency Trl --email team@co.com
/cron weekdays business-plan-analysis SaaS market update --email ceo@startup.com --time 09:00
```

**Manage jobs:**

| Command | Description |
|---------|-------------|
| `/crons` | List your scheduled jobs (shows IDs) |
| `/uncron <id>` | Delete a scheduled job |

When a job runs, full results are emailed and a short ✅/❌ notification is sent to Telegram.

**Prerequisites for cron:**
- Azure Communication Services resource ([create one](https://learn.microsoft.com/en-us/azure/communication-services/quickstarts/create-communication-resource))
- Verified sender email domain
- Set env vars on the container app:
  ```
  AZURE_COMM_CONNECTION_STRING=<your-connection-string>
  EMAIL_SENDER_ADDRESS=DoNotReply@<your-domain>.azurecomm.net
  ```

### File output

When an agent generates files (reports, code, etc.), the bot sends a summary with **clickable links** to view each file directly. A link to the web file explorer is also included.

### Voice & image input

- **Voice messages**: Automatically transcribed and sent as text prompts (requires Azure Speech key)
- **Images**: Attached images are saved to the workspace and the agent is asked to analyze them

### Examples

```
hi, help me write a Python script
/agent stock-analysis AAPL at $242.50
/plan Analyze the codebase and propose refactoring
/explain What does asyncio.gather do?
/suggest find all Python files larger than 1MB
/files
/clear
```

---

## Updating After Code Changes

```bash
cd OpenCopilot

# Rebuild image in Azure (replace ACR name with yours)
az acr build --registry YOUR_ACR_NAME --image opencopilot:latest --file Dockerfile .

# Update the container app
az containerapp update \
  --resource-group opencopilot-rg \
  --name opencopilot \
  --image YOUR_ACR_NAME.azurecr.io/opencopilot:latest
```

The deploy script prints these exact commands with your ACR name.

---

## Tearing Down

To delete all Azure resources:

```bash
az group delete --name opencopilot-rg --yes --no-wait
```

---

## Project Structure

```
OpenCopilot/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app
│   │   ├── config.py            # Settings (env vars)
│   │   ├── auth.py              # Entra ID JWT auth
│   │   ├── routers/
│   │   │   ├── agents.py        # Agent CRUD API
│   │   │   ├── skills.py        # Skill CRUD API
│   │   │   ├── chat.py          # Chat (WebSocket + REST)
│   │   │   ├── files.py         # File explorer API
│   │   │   ├── logs.py          # Process logs (REST + WebSocket)
│   │   │   └── telegram.py      # Telegram webhook
│   │   ├── services/
│   │   │   ├── copilot.py       # Copilot CLI wrapper + activity log
│   │   │   ├── agent_parser.py  # .agent.md parser
│   │   │   ├── blob_storage.py  # Azure Blob / local storage
│   │   │   ├── response_parser.py
│   │   │   ├── session_manager.py
│   │   │   └── telegram_bot.py  # Telegram message handler
│   │   └── models/              # Pydantic models
│   ├── requirements.txt
│   └── .env                     # Local config (not committed)
├── frontend/
│   ├── index.html               # File explorer + process logs UI
│   ├── css/style.css            # VS Code dark theme
│   └── js/app.js                # File tree, logs WebSocket
├── workspace/
│   └── .github/
│       ├── agents/              # .agent.md files
│       └── skills/              # .skill.md files
├── Dockerfile                   # Container image
├── deploy.sh                    # Azure deployment script
├── setup-telegram.sh            # Telegram bot setup script
└── .gitignore
```

---

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/health` | GET | Health check |
| `/api/agents` | GET, POST | List / create agents |
| `/api/agents/{name}` | GET, PUT, DELETE | Agent CRUD |
| `/api/skills` | GET, POST | List / create skills |
| `/api/skills/{name}` | GET, PUT, DELETE | Skill CRUD |
| `/api/chat` | POST | Synchronous chat |
| `/api/chat/stream` | WebSocket | Streaming chat |
| `/api/chat/sessions` | GET | List chat sessions |
| `/api/chat/sessions/{id}` | GET, DELETE | Session CRUD |
| `/api/files` | GET | List files |
| `/api/files/tree` | GET | File tree |
| `/api/files/content/{path}` | GET | File content |
| `/api/files/upload` | POST | Upload file |
| `/api/files/download/{path}` | GET | Download file/folder |
| `/api/files/{path}` | DELETE | Delete file |
| `/api/logs/snapshot` | GET | Current log buffer + active process |
| `/api/logs/stream` | WebSocket | Live process log stream |
| `/api/telegram/webhook` | POST | Telegram webhook |
| `/api/telegram/setup-webhook` | POST | Register webhook |
| `/api/telegram/webhook` | DELETE | Remove webhook |
| `/api/cron/due` | GET | List due cron jobs (requires `X-Cron-Secret`) |
| `/api/cron/run/{job_id}` | POST | Execute a cron job (requires `X-Cron-Secret`) |

---

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `WORKSPACE_DIR` | Yes | Path to workspace with agents/skills |
| `AZURE_STORAGE_CONNECTION_STRING` | For Azure | Blob storage connection string |
| `AZURE_STORAGE_CONTAINER` | No | Storage container name (default: `copilot-files`) |
| `GH_TOKEN` | For Azure | GitHub token for `gh copilot` in container |
| `AUTH_ENABLED` | No | Enable Entra ID auth (default: `false`) |
| `AZURE_TENANT_ID` | If auth | Entra ID tenant |
| `AZURE_CLIENT_ID` | If auth | Entra ID client ID |
| `TELEGRAM_BOT_TOKEN` | For Telegram | Bot token from @BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | For Telegram | Webhook verification secret |
| `TELEGRAM_ALLOWED_USERS` | No | JSON array of allowed Telegram usernames |
| `CORS_ORIGINS` | No | Allowed CORS origins (default: `["*"]`) |
