#!/bin/bash
# Lets the deployed app add finished books to the ChildrensBooks test store.
#
# Gives the app its own Azure identity with two narrow permissions: items in
# the store's catalogue, and files in its cover-picture container. It can't
# read orders, customers or payments, and it can't change the store's app.
# Run it once; it is safe to re-run. To undo it:
#   az containerapp identity remove -g opencopilot-rg -n opencopilot --system-assigned
set -euo pipefail

RESOURCE_GROUP="${1:-opencopilot-rg}"
APP_NAME="${2:-opencopilot}"
STORE_GROUP="rg-little-story-store"
COSMOS_ACCOUNT="cosmos-little-story-test-e2"
CATALOG_SCOPE="/dbs/storefront/colls/catalog"
MEDIA_ACCOUNT="stlilstorytest6bb27"
MEDIA_CONTAINER="product-media"
COSMOS_DATA_CONTRIBUTOR="00000000-0000-0000-0000-000000000002"

az containerapp identity assign \
    --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" \
    --system-assigned --output none 2>/dev/null
PRINCIPAL=$(az containerapp identity show \
    --resource-group "$RESOURCE_GROUP" --name "$APP_NAME" \
    --query principalId -o tsv 2>/dev/null)

COSMOS_ID=$(az cosmosdb show -g "$STORE_GROUP" -n "$COSMOS_ACCOUNT" --query id -o tsv)
GRANTED=$(az cosmosdb sql role assignment list -g "$STORE_GROUP" --account-name "$COSMOS_ACCOUNT" \
    --query "[?principalId=='$PRINCIPAL' && ends_with(scope, '$CATALOG_SCOPE')] | length(@)" -o tsv)
if [[ "$GRANTED" == "0" ]]; then
    az cosmosdb sql role assignment create \
        --resource-group "$STORE_GROUP" --account-name "$COSMOS_ACCOUNT" \
        --role-definition-id "$COSMOS_ID/sqlRoleDefinitions/$COSMOS_DATA_CONTRIBUTOR" \
        --principal-id "$PRINCIPAL" \
        --scope "$CATALOG_SCOPE" --output none
fi

MEDIA_SCOPE="$(az storage account show -g "$STORE_GROUP" -n "$MEDIA_ACCOUNT" --query id -o tsv)/blobServices/default/containers/$MEDIA_CONTAINER"
GRANTED=$(az role assignment list --assignee "$PRINCIPAL" --scope "$MEDIA_SCOPE" \
    --query "[?roleDefinitionName=='Storage Blob Data Contributor'] | length(@)" -o tsv)
if [[ "$GRANTED" == "0" ]]; then
    az role assignment create \
        --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
        --role "Storage Blob Data Contributor" \
        --scope "$MEDIA_SCOPE" --output none
fi

echo "The app can now write to the test store's catalogue and cover pictures only."
echo "New permissions can take a few minutes to work."
