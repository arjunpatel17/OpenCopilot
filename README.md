# OpenCopilot Setup Guide

Run GitHub Copilot agents and commands from a Telegram bot or API — deployed on Azure. The web dashboard provides a file explorer and real-time process log viewer.

> **⚠️ Security Notice**
> - **`--allow-all` flag**: The Copilot CLI runs with `--allow-all`, granting unrestricted tool access (shell, file writes). Anyone who can start an agent run controls the container and its tokens, so keep the deployed app locked to yourself.
> - **The lock**: `deploy.sh` and `update.sh` run [`secure-app.sh`](secure-app.sh). It requires a Microsoft sign-in, limited to the Azure account that ran it, for the web app and API, and limits the Telegram bot to the usernames in `backend/.env` (`TELEGRAM_ALLOWED_USERS`). It fails if the app still answers anonymous requests. Telegram's webhook, the cron API, the Higgsfield callback and the health check stay reachable; all but the last check a secret of their own.
> - **Local runs** have no sign-in (`AUTH_ENABLED=false`); don't expose them to a network.
> - **CORS**: The default `.env.example` allows only `localhost`.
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

### Children's books

Eight agents make children's books, carousels and story videos with the Little Story Library engine, copied from the ChildrensBooks repository into `workspace/tools/childrens-books/`. Start with `book-workflow`: it checks a book and offers its next step as a button that opens a new session with the right agent.

| Step | Agent | Makes | Credits |
| --- | --- | --- | --- |
| Any | `book-workflow` | A check of where a book stands, and its next step | none |
| 1 | `story-designer` | Research, moral, outline, and a picture of each character and place | 2 a picture |
| 2 | `book-illustrator` | Sixteen rhymed pages with a generated picture each, reader and PDF | about 30 |
| 1–2 | `storybook-creator` | A book with drawn (SVG) art instead | none |
| 2b | `storefront-publisher` | The book's listing on the test store | none |
| 3 | `instagram-carousel` | Slides, caption and alt text; never posts | none |
| 4 | `story-video` | The video script (at most 36 sentences, 90 seconds) and kit | none |
| 5 | `story-video-generator` | The vertical video, with voices, captions and a thumbnail | about 7 a second |

```
/agent book-workflow Krishna lifts Govardhan hill
/agent book-workflow where-is-ghanshyam
/agent storybook-creator A gentle Ramayan story about Shabari
/agent instagram-carousel Prepare where-is-ghanshyam
```

Finished work is collected in **`workspace/output/childrens-books/<slug>/`**: the reading PDF, offline reader, manuscript, research, and any current print files, carousel, video kit, joined video and thumbnail. Pictures, voices and clips to judge along the way go to its `review/` folder, and the bot sends them into the chat.

**Pictures and videos cost Higgsfield credits.** Only a Telegram run can spend them, in three steps:

1. Send `/higgsfield` once and sign in. The app keeps the sign-in encrypted; agents never see it.
2. The agent shows what it would make and the total, and stops. Your reply starts the session that can send requests.
3. Each paid request then arrives with **Approve** and **Decline** buttons, and waits up to 30 minutes.

The app runs the engine's guard on every Higgsfield call first, so a request that isn't in the approved plan, repeats one already made or exceeds a cap is refused before you see it. API and scheduled runs have no access to Higgsfield. You can also run the same agents in VS Code by opening `workspace/` as a trusted folder: there the `story-video-guard` hook asks for each confirmation.

- **Local setup:** install Node.js 22 or newer, then run `npm ci` in `workspace/tools/childrens-books`. To publish to the test store from your computer, also run `pnpm install --frozen-lockfile` in its `storefront/` folder and `az login`.
- **Azure:** the image has everything preinstalled. [`persist-books.sh`](persist-books.sh) (run by the deploy scripts) keeps the engine's `dist/` folder, with its paid files, on an Azure Files share. Run [`connect-store.sh`](connect-store.sh) once to let the app add finished books to the test store; it grants write access to the store's catalogue and cover pictures only.
- **Mac only:** the older animated Lion adaptation (`npm run video`) needs macOS voices.
- **Refresh the engine** by applying the ChildrensBooks diff since the last synced commit (currently `4b17682`). This carries over removals and keeps books created here:
  `git -C ../ChildrensBooks diff --binary 4b17682..HEAD | git -C workspace apply --directory=tools/childrens-books`
  Then compare the changed agents and skills in its `.github/` with their OpenCopilot versions in `workspace/.github/`, and update this commit. Only `scripts/collect.mjs`, its test and one line of `scripts/lib/video.mjs` are OpenCopilot's own.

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

The bot maintains **conversation history** (last 10 turns per chat, kept across restarts), so follow-up messages like "expand on that" or "now do the same for MSFT" will have context from prior exchanges.

An agent whose file sets `continues-in-chat: true` also gets your plain replies: after `/agent story-designer …` asks a question, just answer it. `/clear` or another `/agent` command ends that.

An agent can offer a next command as a button by ending its reply with a fenced block marked `run`. The button opens a new session with a fresh history.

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
--model claude-opus-5.6-1m explain quantum computing
/agent stock-analysis --model gpt-6.3-astra AAPL
```

The default is **Copilot Fusion at Max effort** (`COPILOT_MODEL=hydrafusion-max`).
[Copilot Fusion](https://docs.github.com/en/copilot/concepts/models/copilot-fusion)
picks the models, and their reasoning effort, for each request. When it has one
model replace another's draft, OpenCopilot shows only the final answer. Fusion
works with about 272K tokens at a time; for longer material choose a 1M-context
model, such as `claude-opus-5.6-1m`.

`COPILOT_REASONING_EFFORT=high` applies to the other models, in both code/agent
runs and read-only plan mode. Set it to another level, or to an empty string to
leave the CLI's own setting untouched. Haiku 4.5 and Auto have no fixed effort,
so those runs omit it. A `--model` in a message always wins over `COPILOT_MODEL`.

Use `/models` in Telegram or `GET /api/models` for the current account's model
choices. OpenCopilot reads the authenticated Copilot model catalog, excludes
hidden, policy-disabled, internal-only, non-tool-capable, and Claude Fable models, and refreshes
the cache on access after five minutes. Failed requests retain the last successful
catalog and retry after one minute; before discovery, a current public fallback
list is used. Model discovery does not run an AI prompt or consume an LLM turn.

The fallback list, checked on December 27, 2026, has Copilot Fusion at Max and
Standard effort; Claude Opus 5.5/5.6, Sonnet 5/5.5/5.6 and Haiku 5.5; GPT-6.3
Astra, GPT-6.2 Sol/Astra, GPT-6.1 Sol/Terra, GPT-6 Sol/Luna/Astra, GPT-5.6
Sol/Luna and GPT-5.3-Codex; Gemini 4 Carbon/Hydrogen/Neon; MAI Code 2/2 Flash;
Grok 4.7; and Auto. Retired models appear only if the authenticated account still
offers them. Availability depends on the Copilot account's plan and model policies.

- **`-1m` choices** are the base Claude model plus the CLI's `--context long_context`
  option, not separate models. Other providers use their own context limits.
- **Copilot Fusion** isn't in the model catalog, so OpenCopilot adds it to the list
  and turns on the CLI's experimental mode for those runs only.
- **Data retention.** By default Anthropic keeps the prompts and outputs of Claude
  Fable, which OpenCopilot never offers, and of Claude Opus 5.6. Fusion can also use
  Opus 5.6 on business accounts. To rule it out, turn it off in Copilot's
  [model policies](https://docs.github.com/en/copilot/how-tos/copilot-on-github/set-up-copilot/configure-access-to-ai-models).

The container pins Copilot CLI **1.0.117**; rebuild with `./update.sh` to apply
model changes to Azure.

### Introspection commands

| Command | Description |
|---------|-------------|
| `/files` | List all workspace files with clickable links to view/download each one |
| `/agents` | List available agents |
| `/skills` | List available skills |
| `/models` | List available AI models |
| `/mcps` | List configured MCP servers |
| `/version` | Show Copilot CLI version |
| `/higgsfield` | Connect Higgsfield, or show its credit balance (`/higgsfield disconnect` to sign out) |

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
│   │   │   ├── higgsfield.py    # Gateway and sign-in callback
│   │   │   └── telegram.py      # Telegram webhook
│   │   ├── services/
│   │   │   ├── copilot.py       # Copilot CLI wrapper + activity log
│   │   │   ├── agent_parser.py  # .agent.md parser
│   │   │   ├── blob_storage.py  # Azure Blob / local storage
│   │   │   ├── response_parser.py
│   │   │   ├── session_manager.py
│   │   │   ├── higgsfield.py    # Higgsfield sign-in and MCP client
│   │   │   ├── higgsfield_gateway.py  # Guard and approval for every Higgsfield call
│   │   │   ├── telegram_approvals.py  # Approve / Decline buttons
│   │   │   ├── telegram_chat.py # Chat memory kept in storage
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
├── update.sh                    # Rebuild and redeploy after changes
├── secure-app.sh                # Locks the deployed app to its owner
├── persist-books.sh             # Keeps paid book files across restarts
├── connect-store.sh             # Lets the app add books to the test store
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
| `/api/telegram/setup-webhook` | POST, DELETE | Register / remove webhook |
| `/api/higgsfield/callback` | GET | End of a Higgsfield sign-in started in Telegram |
| `/api/higgsfield/mcp` | POST | Higgsfield gateway for agent runs (requires that run's key) |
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
| `TELEGRAM_ALLOWED_USERS` | For paid requests | JSON array of allowed Telegram usernames; empty allows everyone |
| `APPROVAL_TIMEOUT` | No | Seconds a paid request waits for Approve or Decline (default: `1800`) |
| `SERVER_PORT` | If not 8000 | Port the server listens on, for the Higgsfield gateway |
| `CORS_ORIGINS` | No | Allowed CORS origins (default: `["*"]`) |
