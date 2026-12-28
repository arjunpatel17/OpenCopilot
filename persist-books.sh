#!/bin/bash
# Keeps the book engine's working files when the app scales to zero.
#
# The container's disk is wiped at every start. Most of the workspace is copied
# to and from blob storage, but a book's paid pictures, voices and clips run to
# hundreds of megabytes, so the engine's dist/ folder is an Azure Files share.
#
# deploy.sh and update.sh run this, and it is safe to re-run. Callers must run
# apply-scale.sh afterwards.
set -euo pipefail

RESOURCE_GROUP="${1:?usage: persist-books.sh <resource-group> <app-name> <storage-account>}"
APP_NAME="${2:?missing app name}"
STORAGE_ACCOUNT="${3:?missing storage account name}"
NAME="book-files"
MOUNT_PATH="/workspace/tools/childrens-books/dist"
API="api-version=2024-03-01"

APP_ID=$(az containerapp show -g "$RESOURCE_GROUP" -n "$APP_NAME" --query id -o tsv 2>/dev/null)
APP_URL="https://management.azure.com${APP_ID}?${API}"
ENV_NAME=$(az containerapp show -g "$RESOURCE_GROUP" -n "$APP_NAME" \
    --query "properties.managedEnvironmentId" -o tsv 2>/dev/null | awk -F/ '{print $NF}')

az storage share-rm create \
    --resource-group "$RESOURCE_GROUP" \
    --storage-account "$STORAGE_ACCOUNT" \
    --name "$NAME" \
    --quota 100 \
    --output none

STORAGE_KEY=$(az storage account keys list \
    --resource-group "$RESOURCE_GROUP" \
    --account-name "$STORAGE_ACCOUNT" \
    --query "[0].value" -o tsv)
az containerapp env storage set \
    --resource-group "$RESOURCE_GROUP" \
    --name "$ENV_NAME" \
    --storage-name "$NAME" \
    --azure-file-account-name "$STORAGE_ACCOUNT" \
    --azure-file-account-key "$STORAGE_KEY" \
    --azure-file-share-name "$NAME" \
    --access-mode ReadWrite \
    --output none 2>/dev/null
unset STORAGE_KEY

PATCH=$(mktemp)
trap 'rm -f "$PATCH"' EXIT
az rest --method get --url "$APP_URL" --query "properties.template" -o json |
    python3 -c '
import json, sys
template, (name, path) = json.load(sys.stdin), sys.argv[1:]
container = template["containers"][0]
mounts = container.get("volumeMounts") or []
if any(mount["mountPath"] == path for mount in mounts):
    sys.exit()
container["volumeMounts"] = [*mounts, {"volumeName": name, "mountPath": path}]
template["volumes"] = [*(template.get("volumes") or []), {
    "name": name, "storageType": "AzureFile", "storageName": name,
    # The app runs as uid 1000, and Azure Files has no Unix permissions of its own.
    "mountOptions": "uid=1000,gid=1000,dir_mode=0755,file_mode=0755,nobrl,mfsymlinks",
}]
template["revisionSuffix"] = None
json.dump({"properties": {"template": template}}, sys.stdout)
' "$NAME" "$MOUNT_PATH" > "$PATCH"

if [[ -s "$PATCH" ]]; then
    az rest --method patch --url "$APP_URL" --body "@$PATCH" --output none
    for _ in $(seq 1 60); do
        STATE=$(az rest --method get --url "$APP_URL" --query "properties.provisioningState" -o tsv)
        [[ "$STATE" == "InProgress" ]] || break
        sleep 5
    done
    if [[ "$STATE" != "Succeeded" ]]; then
        echo "ERROR: mounting the book files ended as $STATE."
        exit 1
    fi
fi
echo "    Book files are kept in the '$NAME' share of $STORAGE_ACCOUNT"
