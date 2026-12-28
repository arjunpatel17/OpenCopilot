#!/bin/bash
# Locks the deployed app to its owner. deploy.sh and update.sh run this, and it
# is safe to re-run.
#
#   Telegram     - only the usernames in backend/.env may use the bot.
#   Web and API  - Microsoft sign-in (Container Apps built-in authentication),
#                  limited to the Azure account that runs this script.
#
# Without it, anyone who finds the address can run agents, which have full tool
# access, the app's GitHub tokens and, once signed in, Higgsfield credits.
#
# Changing the Telegram list restarts the app with default scale settings, so
# callers must run apply-scale.sh afterwards.
set -euo pipefail

RESOURCE_GROUP="${1:-opencopilot-rg}"
APP_NAME="${2:-opencopilot}"
SIGN_IN_NAME="OpenCopilot sign-in"
SECRET_NAME="web-sign-in-secret"
RENEW_WITHIN_DAYS=90
ENV_FILE="$(dirname "$0")/backend/.env"

# These paths check a secret of their own (Telegram's token header,
# X-Cron-Secret, and the single-use state of a Higgsfield sign-in), and the
# health check reveals nothing.
OPEN_PATHS='["/api/telegram/webhook", "/api/cron/*", "/api/higgsfield/callback", "/api/health"]'

# `az containerapp` can report "already exists" after applying a change; see
# the same helper in update.sh.
az_tolerant() {
    local out
    if out=$(az "$@" 2>&1); then
        return 0
    fi
    if grep -q "already exists" <<< "$out"; then
        return 0
    fi
    echo "$out" >&2
    return 1
}

# ---------- Telegram ----------
ALLOWED_USERS=""
BOT_TOKEN_SET=""
if [[ -f "$ENV_FILE" ]]; then
    ALLOWED_USERS=$(sed -n 's/^TELEGRAM_ALLOWED_USERS=//p' "$ENV_FILE" | tail -1)
    BOT_TOKEN_SET=$(grep -c '^TELEGRAM_BOT_TOKEN=..*' "$ENV_FILE" || true)
fi

if [[ -n "$ALLOWED_USERS" && "$ALLOWED_USERS" != "[]" ]]; then
    CURRENT_USERS=$(az containerapp show \
        --resource-group "$RESOURCE_GROUP" \
        --name "$APP_NAME" \
        --query "properties.template.containers[0].env[?name=='TELEGRAM_ALLOWED_USERS'].value | [0]" \
        -o tsv 2>/dev/null || true)
    if [[ "$CURRENT_USERS" != "$ALLOWED_USERS" ]]; then
        az_tolerant containerapp update \
            --resource-group "$RESOURCE_GROUP" \
            --name "$APP_NAME" \
            --set-env-vars "TELEGRAM_ALLOWED_USERS=$ALLOWED_USERS" \
            --output none
    fi
    echo "    Telegram: limited to the accounts in backend/.env"
elif [[ "${BOT_TOKEN_SET:-0}" -gt 0 ]]; then
    echo "WARNING: TELEGRAM_ALLOWED_USERS is empty in backend/.env, so ANYONE can use the bot."
    echo "         Set it to [\"your_telegram_username\"] and run ./secure-app.sh again."
fi

# ---------- Web and API ----------
APP_JSON=$(az containerapp show \
    --resource-group "$RESOURCE_GROUP" \
    --name "$APP_NAME" \
    --query "{id:id, fqdn:properties.configuration.ingress.fqdn}" -o json 2>/dev/null)
APP_RESOURCE_ID=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<< "$APP_JSON")
APP_URL="https://$(python3 -c 'import json,sys; print(json.load(sys.stdin)["fqdn"])' <<< "$APP_JSON")"
CALLBACK_URL="$APP_URL/.auth/login/aad/callback"
TENANT_ID=$(az account show --query tenantId -o tsv)
OWNER_ID=$(az ad signed-in-user show --query id -o tsv)

CLIENT_ID=$(az ad app list --display-name "$SIGN_IN_NAME" \
    --query "[?displayName=='$SIGN_IN_NAME'].appId | [0]" -o tsv)
if [[ -z "$CLIENT_ID" ]]; then
    CLIENT_ID=$(az ad app create \
        --display-name "$SIGN_IN_NAME" \
        --sign-in-audience AzureADMyOrg \
        --enable-id-token-issuance true \
        --web-redirect-uris "$CALLBACK_URL" \
        --query appId -o tsv)
else
    az ad app update \
        --id "$CLIENT_ID" \
        --enable-id-token-issuance true \
        --web-redirect-uris "$CALLBACK_URL"
fi

SP_ID=$(az ad sp show --id "$CLIENT_ID" --query id -o tsv 2>/dev/null || true)
if [[ -z "$SP_ID" ]]; then
    SP_ID=$(az ad sp create --id "$CLIENT_ID" --query id -o tsv)
fi

# Only assigned accounts can sign in, and only the owner is assigned.
GRAPH="https://graph.microsoft.com/v1.0/servicePrincipals/$SP_ID"
az ad sp update --id "$SP_ID" --set appRoleAssignmentRequired=true
ASSIGNED=$(az rest --method get --url "$GRAPH/appRoleAssignedTo" \
    --query "value[?principalId=='$OWNER_ID'] | length(@)" -o tsv)
if [[ "$ASSIGNED" == "0" ]]; then
    az rest --method post --url "$GRAPH/appRoleAssignedTo" --output none --body \
        "{\"principalId\":\"$OWNER_ID\",\"resourceId\":\"$SP_ID\",\"appRoleId\":\"00000000-0000-0000-0000-000000000000\"}"
fi

# Create the sign-in secret once and renew it well before it expires.
SECRET_STORED=$(az containerapp secret list \
    --resource-group "$RESOURCE_GROUP" \
    --name "$APP_NAME" \
    --query "[?name=='$SECRET_NAME'] | length(@)" -o tsv 2>/dev/null || echo 0)
NEWEST_EXPIRY=$(az ad app credential list --id "$CLIENT_ID" \
    --query "max([].endDateTime) || ''" -o tsv)
RENEW=$(python3 - "$NEWEST_EXPIRY" "$RENEW_WITHIN_DAYS" <<'PY'
import sys
from datetime import datetime, timedelta, timezone
expiry, days = sys.argv[1], int(sys.argv[2])
if not expiry:
    print("yes")
else:
    end = datetime.fromisoformat(expiry[:19]).replace(tzinfo=timezone.utc)
    print("yes" if end - datetime.now(timezone.utc) < timedelta(days=days) else "no")
PY
)
if [[ "$SECRET_STORED" != "1" || "$RENEW" == "yes" ]]; then
    SIGN_IN_SECRET=$(az ad app credential reset \
        --id "$CLIENT_ID" \
        --display-name "container-app" \
        --years 2 \
        --query password -o tsv 2>/dev/null)
    az_tolerant containerapp secret set \
        --resource-group "$RESOURCE_GROUP" \
        --name "$APP_NAME" \
        --secrets "$SECRET_NAME=$SIGN_IN_SECRET" \
        --output none
    unset SIGN_IN_SECRET
fi

AUTH_JSON=$(mktemp)
trap 'rm -f "$AUTH_JSON"' EXIT
cat > "$AUTH_JSON" <<EOF
{
  "properties": {
    "platform": { "enabled": true },
    "globalValidation": {
      "unauthenticatedClientAction": "RedirectToLoginPage",
      "redirectToProvider": "azureactivedirectory",
      "excludedPaths": $OPEN_PATHS
    },
    "identityProviders": {
      "azureActiveDirectory": {
        "enabled": true,
        "registration": {
          "clientId": "$CLIENT_ID",
          "clientSecretSettingName": "$SECRET_NAME",
          "openIdIssuer": "https://login.microsoftonline.com/$TENANT_ID/v2.0"
        }
      }
    },
    "httpSettings": { "requireHttps": true }
  }
}
EOF
az rest --method put \
    --url "https://management.azure.com${APP_RESOURCE_ID}/authConfigs/current?api-version=2024-03-01" \
    --body "@$AUTH_JSON" \
    --output none

# ---------- Verify ----------
# A lock that silently isn't on is the failure this script exists to prevent.
status_of() { curl -s -o /dev/null -m 60 -w '%{http_code}' "$@" || true; }
LOCKED=""
for _ in $(seq 1 24); do
    if [[ "$(status_of "$APP_URL/api/agents")" =~ ^(302|401|403)$ ]]; then
        LOCKED=yes
        break
    fi
    sleep 5
done
if [[ -z "$LOCKED" ]]; then
    echo "ERROR: $APP_URL still answers requests without a sign-in."
    exit 1
fi
HEALTH=$(status_of "$APP_URL/api/health")
CRON=$(status_of -X POST -H "X-Cron-Secret: not-the-secret" "$APP_URL/api/cron/run/lock-check")
HOOK=$(status_of -X POST -H "X-Telegram-Bot-Api-Secret-Token: not-the-secret" -d '{}' "$APP_URL/api/telegram/webhook")
echo "    Web and API: Microsoft sign-in required, limited to your account"
if [[ "$HEALTH" != "200" || "$CRON" != "403" || ! "$HOOK" =~ ^(403|503)$ ]]; then
    echo "ERROR: a path that must stay reachable isn't (health $HEALTH, cron $CRON, Telegram $HOOK)."
    echo "       Scheduled jobs or the bot may stop working; check excludedPaths in secure-app.sh."
    exit 1
fi
echo "    Telegram, scheduled jobs and the health check still reach the app"
