#!/bin/bash
set -euo pipefail

# ============================================================
# Deploy OpenCopilot to Azure Container Apps
# No local Docker required — builds in the cloud via ACR Tasks
# ============================================================

# ---------- Configuration ----------
RESOURCE_GROUP="opencopilot-rg"
LOCATION="eastus"
# Reuse the existing ACR in the resource group if one is already there;
# only mint a new globally-unique name on the very first deploy. Without
# this, every re-run of deploy.sh leaves behind another Basic ACR at ~$5/mo.
ACR_NAME=$(az acr list --resource-group "$RESOURCE_GROUP" --query "[0].name" -o tsv 2>/dev/null || true)
if [[ -z "$ACR_NAME" ]]; then
    ACR_NAME="opencopilotacr$(openssl rand -hex 3)"
fi
CONTAINER_APP_NAME="opencopilot"
CONTAINER_ENV_NAME="opencopilot-env"
IMAGE_NAME="opencopilot"
STORAGE_ACCOUNT_NAME="opencopilotsa$(openssl rand -hex 3)"
STORAGE_CONTAINER="copilot-files"
# Queue that carries agent runs. Also the KEDA scale signal that keeps a
# replica alive for the full duration of a run (see apply-scale.sh).
AGENT_QUEUE="agent-runs"
# Copilot LLM model used for agent runs. Must be a model available to the
# Copilot CLI for the GH_TOKEN account (see https://api.githubcopilot.com/models).
# Avoid "-internal" variants — those are gated to GitHub employees only.
# hydrafusion-max is Copilot Fusion at max effort, which that list omits. Fusion
# chooses its own reasoning effort; the setting below is for the other models.
COPILOT_MODEL="hydrafusion-max"
COPILOT_REASONING_EFFORT="high"

# GitHub tokens for the container:
#   GH_TOKEN      — arjun-d-patel (Copilot LLM access)
#   GH_REPO_TOKEN — arjunpatel17  (git repo operations: clone, push, PRs)
GH_TOKEN=$(gh auth token --user arjun-d-patel 2>/dev/null || gh auth token 2>/dev/null)
GH_REPO_TOKEN=$(gh auth token --user arjunpatel17 2>/dev/null || echo "")
if [[ -z "$GH_TOKEN" ]]; then
    echo "ERROR: Not logged into GitHub CLI. Run: gh auth login"
    exit 1
fi
if [[ -z "$GH_REPO_TOKEN" ]]; then
    echo "WARNING: arjunpatel17 token not found — git repo operations may fail."
    echo "         Run: gh auth login --user arjunpatel17"
    GH_REPO_TOKEN="$GH_TOKEN"  # fallback to LLM token
fi

echo "=== OpenCopilot Azure Deployment ==="
echo "Resource Group: $RESOURCE_GROUP"
echo "Location:       $LOCATION"
echo ""

# ---------- Step 0: Ensure submodules are initialized ----------
echo ">>> Step 0: Initializing submodules..."
git submodule update --init --recursive 2>/dev/null || echo "    Submodule not available — deploying without workspace content"
mkdir -p workspace/.github/agents workspace/.github/skills workspace/tools

# ---------- Step 1: Create Resource Group ----------
echo ">>> Step 1/7: Creating resource group..."
az group create \
    --name "$RESOURCE_GROUP" \
    --location "$LOCATION" \
    --output none

# ---------- Step 2: Create Azure Container Registry ----------
echo ">>> Step 2/7: Creating container registry..."
az acr create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$ACR_NAME" \
    --sku Basic \
    --admin-enabled true \
    --output none

echo "    ACR: $ACR_NAME.azurecr.io"

# ---------- Step 3: Build image in ACR (no local Docker needed) ----------
echo ">>> Step 3/7: Building container image in Azure (this takes a few minutes)..."
az acr build \
    --registry "$ACR_NAME" \
    --image "${IMAGE_NAME}:latest" \
    --file Dockerfile \
    . \
    --no-logs

echo "    Image: $ACR_NAME.azurecr.io/${IMAGE_NAME}:latest"

# ---------- Step 4: Create Storage Account ----------
echo ">>> Step 4/7: Creating storage account..."
az storage account create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$STORAGE_ACCOUNT_NAME" \
    --location "$LOCATION" \
    --sku Standard_LRS \
    --min-tls-version TLS1_2 \
    --output none

STORAGE_CONNECTION_STRING=$(az storage account show-connection-string \
    --resource-group "$RESOURCE_GROUP" \
    --name "$STORAGE_ACCOUNT_NAME" \
    --query connectionString -o tsv)

az storage container create \
    --name "$STORAGE_CONTAINER" \
    --connection-string "$STORAGE_CONNECTION_STRING" \
    --output none

az storage queue create \
    --name "$AGENT_QUEUE" \
    --connection-string "$STORAGE_CONNECTION_STRING" \
    --output none

echo "    Storage: $STORAGE_ACCOUNT_NAME"

# ---------- Step 5: Create Container Apps Environment ----------
echo ">>> Step 5/7: Creating Container Apps environment..."
az containerapp env create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_ENV_NAME" \
    --location "$LOCATION" \
    --output none

# ---------- Step 6: Get ACR credentials ----------
echo ">>> Step 6/7: Getting registry credentials..."
ACR_USERNAME=$(az acr credential show --name "$ACR_NAME" --query username -o tsv)
ACR_PASSWORD=$(az acr credential show --name "$ACR_NAME" --query "passwords[0].value" -o tsv)

# ---------- Optional third-party API keys (read from backend/.env if present) ----------
# Same pattern as TELEGRAM_BOT_TOKEN further below.
ENV_FILE_FOR_KEYS="$(dirname "$0")/backend/.env"
FINNHUB_API_KEY=""
if [[ -f "$ENV_FILE_FOR_KEYS" ]]; then
    FINNHUB_API_KEY=$(grep '^FINNHUB_API_KEY=' "$ENV_FILE_FOR_KEYS" | cut -d= -f2- | tr -d '[:space:]')
fi
if [[ -z "$FINNHUB_API_KEY" ]]; then
    echo "    NOTE: FINNHUB_API_KEY not found in $ENV_FILE_FOR_KEYS."
    echo "          earnings-calendar agent will fail-fast until you add it:"
    echo "          az containerapp secret set -g $RESOURCE_GROUP -n $CONTAINER_APP_NAME --secrets finnhub-key=<key>"
    echo "          az containerapp update      -g $RESOURCE_GROUP -n $CONTAINER_APP_NAME --set-env-vars FINNHUB_API_KEY=secretref:finnhub-key"
fi

# ---------- Step 7: Deploy Container App ----------
echo ">>> Step 7/7: Deploying container app..."
# An agent plus the book layout test's Chromium needs 1.8 GB. Keep the size the
# same as in update.sh.
az containerapp create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --environment "$CONTAINER_ENV_NAME" \
    --image "$ACR_NAME.azurecr.io/${IMAGE_NAME}:latest" \
    --registry-server "$ACR_NAME.azurecr.io" \
    --registry-username "$ACR_USERNAME" \
    --registry-password "$ACR_PASSWORD" \
    --target-port 8000 \
    --ingress external \
    --min-replicas 0 \
    --max-replicas 1 \
    --cpu 2 \
    --memory 4Gi \
    --env-vars \
        "GH_TOKEN=secretref:gh-token" \
        "GH_REPO_TOKEN=secretref:gh-repo-token" \
        "GITHUB_PERSONAL_ACCESS_TOKEN=secretref:gh-repo-token" \
        "AZURE_STORAGE_CONNECTION_STRING=secretref:storage-conn" \
        "AZURE_STORAGE_CONTAINER=$STORAGE_CONTAINER" \
        "AGENT_QUEUE_NAME=$AGENT_QUEUE" \
        "WORKSPACE_DIR=/workspace" \
        "AUTH_ENABLED=false" \
        "COPILOT_MODEL=$COPILOT_MODEL" \
        "COPILOT_REASONING_EFFORT=$COPILOT_REASONING_EFFORT" \
    --secrets \
        "gh-token=$GH_TOKEN" \
        "gh-repo-token=$GH_REPO_TOKEN" \
        "storage-conn=$STORAGE_CONNECTION_STRING" \
    --output none

# ---------- Optional: wire FINNHUB_API_KEY if present in backend/.env ----------
# Same two-step pattern used for Telegram below: secret-set, then update env vars.
# Required by the earnings-calendar / stocks-social-media agents.
if [[ -n "$FINNHUB_API_KEY" ]]; then
    echo "    Wiring FINNHUB_API_KEY from backend/.env..."
    az containerapp secret set \
        --resource-group "$RESOURCE_GROUP" \
        --name "$CONTAINER_APP_NAME" \
        --secrets "finnhub-key=$FINNHUB_API_KEY" \
        --output none

    az containerapp update \
        --resource-group "$RESOURCE_GROUP" \
        --name "$CONTAINER_APP_NAME" \
        --set-env-vars "FINNHUB_API_KEY=secretref:finnhub-key" \
        --output none
fi

# Scale rules. Agent runs are driven by the queue, not by the HTTP request that
# started them, so KEDA keeps a replica alive until the run actually finishes.
"$(dirname "$0")/apply-scale.sh" \
    "$RESOURCE_GROUP" "$CONTAINER_APP_NAME" "$STORAGE_ACCOUNT_NAME" "$AGENT_QUEUE"

# ---------- Get the app URL ----------
APP_URL=$(az containerapp show \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --query "properties.configuration.ingress.fqdn" -o tsv)

# ---------- Step 8/10: Deploy Azure Function (cron timer) ----------
echo ">>> Step 8/10: Deploying cron timer function..."
FUNC_APP_NAME="opencopilot-cron"
FUNC_STORAGE_NAME="opencopilotcronsa"
CRON_SECRET=$(openssl rand -hex 16)

# Create storage account for the function app
az storage account create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$FUNC_STORAGE_NAME" \
    --location "$LOCATION" \
    --sku Standard_LRS \
    --min-tls-version TLS1_2 \
    --output none

# Create Function App (Consumption plan, Python 3.12)
az functionapp create \
    --resource-group "$RESOURCE_GROUP" \
    --name "$FUNC_APP_NAME" \
    --storage-account "$FUNC_STORAGE_NAME" \
    --consumption-plan-location "$LOCATION" \
    --runtime python \
    --runtime-version 3.12 \
    --functions-version 4 \
    --os-type Linux \
    --https-only true \
    --output none

# Set function app settings
az functionapp config appsettings set \
    --resource-group "$RESOURCE_GROUP" \
    --name "$FUNC_APP_NAME" \
    --settings \
        "CONTAINER_APP_URL=https://$APP_URL" \
        "CRON_SECRET=$CRON_SECRET" \
        "STORAGE_CONNECTION_STRING=$STORAGE_CONNECTION_STRING" \
        "STORAGE_CONTAINER=$STORAGE_CONTAINER" \
    --output none

# Deploy function code
pushd azure-function > /dev/null
func azure functionapp publish "$FUNC_APP_NAME" --python 2>/dev/null || {
    echo "    NOTE: Install Azure Functions Core Tools to auto-deploy the function."
    echo "    Run: brew install azure-functions-core-tools@4"
    echo "    Then: cd azure-function && func azure functionapp publish $FUNC_APP_NAME --python"
}
popd > /dev/null

# Also set CRON_SECRET on the container app so it can verify requests
az containerapp secret set \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --secrets "cron-secret=$CRON_SECRET" \
    --output none

az containerapp update \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --set-env-vars "CRON_SECRET=secretref:cron-secret" \
    --output none

echo "    Function App: $FUNC_APP_NAME"
echo "    Cron Secret:  (auto-generated and set on both function + container app)"

# ---------- Step 9/10: Create Azure Communication Services (email) ----------
echo ">>> Step 9/10: Setting up email service..."
COMM_NAME="opencopilot-comm"
EMAIL_SVC_NAME="opencopilot-email"

az communication create \
    --name "$COMM_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --location global \
    --data-location unitedstates \
    --output none

az communication email create \
    --name "$EMAIL_SVC_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --location global \
    --data-location unitedstates \
    --output none 2>/dev/null

az communication email domain create \
    --domain-name AzureManagedDomain \
    --email-service-name "$EMAIL_SVC_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --location global \
    --domain-management azuremanaged \
    --output none 2>/dev/null

# Link email domain to communication service
DOMAIN_ID=$(az communication email domain show \
    --domain-name AzureManagedDomain \
    --email-service-name "$EMAIL_SVC_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --query "id" -o tsv)

az communication update \
    --name "$COMM_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --linked-domains "$DOMAIN_ID" \
    --output none

# Get connection string and sender address
COMM_CONN_STRING=$(az communication list-key \
    --name "$COMM_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --query "primaryConnectionString" -o tsv)

EMAIL_DOMAIN=$(az communication email domain show \
    --domain-name AzureManagedDomain \
    --email-service-name "$EMAIL_SVC_NAME" \
    --resource-group "$RESOURCE_GROUP" \
    --query "fromSenderDomain" -o tsv)

EMAIL_SENDER="DoNotReply@${EMAIL_DOMAIN}"

echo "    Email sender: $EMAIL_SENDER"

# ---------- Step 10/10: Set email env vars on container app ----------
echo ">>> Step 10/10: Configuring email on container app..."
az containerapp secret set \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --secrets "comm-conn=$COMM_CONN_STRING" \
    --output none

az containerapp update \
    --resource-group "$RESOURCE_GROUP" \
    --name "$CONTAINER_APP_NAME" \
    --set-env-vars \
        "AZURE_COMM_CONNECTION_STRING=secretref:comm-conn" \
        "EMAIL_SENDER_ADDRESS=$EMAIL_SENDER" \
    --output none

echo "    Email configured on container app"

# ---------- Step 11: Configure Telegram Bot ----------
TELEGRAM_BOT_INFO="(not configured)"
ENV_FILE="$(dirname "$0")/backend/.env"
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
    TELEGRAM_SECRET=$(grep '^TELEGRAM_WEBHOOK_SECRET=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
fi

if [[ -n "${TELEGRAM_TOKEN:-}" && "${TELEGRAM_TOKEN:-}" != "" ]]; then
    echo ">>> Step 11: Configuring Telegram bot..."

    # Generate a new webhook secret if not found in .env
    if [[ -z "${TELEGRAM_SECRET:-}" ]]; then
        TELEGRAM_SECRET="opencopilot-$(openssl rand -hex 8)"
    fi

    # Set Telegram secrets on container app
    az containerapp secret set \
        --resource-group "$RESOURCE_GROUP" \
        --name "$CONTAINER_APP_NAME" \
        --secrets \
            "telegram-token=${TELEGRAM_TOKEN}" \
            "telegram-secret=${TELEGRAM_SECRET}" \
        --output none 2>/dev/null

    az containerapp update \
        --resource-group "$RESOURCE_GROUP" \
        --name "$CONTAINER_APP_NAME" \
        --set-env-vars \
            "TELEGRAM_BOT_TOKEN=secretref:telegram-token" \
            "TELEGRAM_WEBHOOK_SECRET=secretref:telegram-secret" \
        --output none 2>/dev/null

    # Wait for container to restart with new secrets
    echo "    Waiting for container to restart..."
    sleep 15

    # Register webhook with Telegram
    WEBHOOK_URL="https://${APP_URL}/api/telegram/webhook"
    WEBHOOK_RESULT=$(curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setWebhook?url=${WEBHOOK_URL}&secret_token=${TELEGRAM_SECRET}")
    WEBHOOK_OK=$(echo "$WEBHOOK_RESULT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('ok', False))" 2>/dev/null || echo "False")

    if [[ "$WEBHOOK_OK" == "True" ]]; then
        # Get bot username for display
        BOT_USERNAME=$(curl -s "https://api.telegram.org/bot${TELEGRAM_TOKEN}/getMe" | python3 -c "import sys,json; print(json.load(sys.stdin)['result']['username'])" 2>/dev/null || echo "unknown")
        TELEGRAM_BOT_INFO="@${BOT_USERNAME} (https://t.me/${BOT_USERNAME})"

        # Set bot commands
        curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setMyCommands" \
            -H "Content-Type: application/json" \
            -d '{"commands": [{"command": "start", "description": "Show help and usage info"},{"command": "agent", "description": "Run an agent: /agent name prompt"},{"command": "higgsfield", "description": "Connect Higgsfield for pictures and videos"},{"command": "clear", "description": "Forget the conversation and start fresh"}]}' > /dev/null 2>&1

        echo "    Telegram webhook registered: ${WEBHOOK_URL}"
        echo "    Bot: @${BOT_USERNAME}"
    else
        TELEGRAM_BOT_INFO="(webhook failed — run setup-telegram.sh manually)"
        echo "    ⚠ Webhook registration failed: $WEBHOOK_RESULT"
        echo "    Run setup-telegram.sh manually after deployment."
    fi
else
    echo ">>> Step 11: Skipping Telegram (no TELEGRAM_BOT_TOKEN in backend/.env)"
    echo "    To add Telegram later: APP_URL=https://$APP_URL ./setup-telegram.sh"
fi

# ---------- Step 12: Keep book files, and lock the app to its owner ----------
echo ">>> Step 12: Keeping book files and locking the app..."
"$(dirname "$0")/persist-books.sh" "$RESOURCE_GROUP" "$CONTAINER_APP_NAME" "$STORAGE_ACCOUNT_NAME"
"$(dirname "$0")/secure-app.sh" "$RESOURCE_GROUP" "$CONTAINER_APP_NAME"
"$(dirname "$0")/apply-scale.sh" \
    "$RESOURCE_GROUP" "$CONTAINER_APP_NAME" "$STORAGE_ACCOUNT_NAME" "$AGENT_QUEUE"

echo ""
echo "============================================"
echo "  DEPLOYMENT COMPLETE!"
echo "============================================"
echo ""
echo "  App URL:  https://$APP_URL"
echo ""
echo "  Resource Group:     $RESOURCE_GROUP"
echo "  Container Registry: $ACR_NAME"
echo "  Storage Account:    $STORAGE_ACCOUNT_NAME"
echo "  Function App:       $FUNC_APP_NAME"
echo "  Email Sender:       $EMAIL_SENDER"
echo "  Telegram Bot:       $TELEGRAM_BOT_INFO"
echo ""
echo "  To update after code changes:  ./update.sh"
echo ""
echo "  To tear down everything:"
echo "    az group delete --name $RESOURCE_GROUP --yes --no-wait"
echo ""
