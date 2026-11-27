#!/usr/bin/env bash
# Phase 2.5E — NON-PRODUCTION evidence storage for ECOHOMELY (staging + live test).
#
# DRY RUN BY DEFAULT: prints every Azure CLI command and changes nothing.
# Creating these resources incurs charges — run with --apply ONLY after the
# project owner has approved it (see docs/phase2_5e_azure_device_validation.md).
#
#   deploy/azure/provision_evidence_staging.sh                 # print the plan
#   deploy/azure/provision_evidence_staging.sh --apply         # create (needs `az login` + approval)
#
# Required (export before running):
#   AZ_SUBSCRIPTION_ID   the NON-PRODUCTION subscription
#   AZ_STORAGE_ACCOUNT   3-24 lowercase letters/digits, globally unique (e.g. stecohomelystg01)
# Optional:
#   AZ_LOCATION (centralindia) · AZ_RESOURCE_GROUP (rg-ecohomely-staging)
#   AZ_IDENTITY (id-ecohomely-api-staging) · AZ_LOG_WORKSPACE (log-ecohomely-staging)
#   AZ_DEVELOPER_OBJECT_ID  Entra object id of the person running the live test
#                           (granted rights on the TEST container only)
# Required with --apply only (Phase 2.9B, owner decision D1):
#   AZ_BUDGET_ALERT_VERIFIED=yes  a budget alert on the target subscription /
#                           resource group was configured AND verified in the
#                           Azure portal, and pricing was checked, before any
#                           paid resource is created. The script does not
#                           create or check the budget itself.
#
# Creates: resource group, StorageV2 account (no public blob access, NO shared
# key, TLS 1.2, HTTPS only, OAuth by default, 14-day soft delete), private
# containers `evidence` and `evidence-it`, the generated lifecycle backstop
# policy, a user-assigned managed identity with Storage Blob Delegator
# (account) + Storage Blob Data Contributor on the APP container `evidence`
# only (Phase 2.9B, D7: no app access to the test container `evidence-it`),
# a Log Analytics workspace and blob diagnostic logs. It never creates keys,
# SAS tokens or connection strings, and never touches production.
set -euo pipefail

APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1
if [[ $APPLY -eq 1 && "${AZ_BUDGET_ALERT_VERIFIED:-}" != "yes" ]]; then
  echo "Refusing --apply: configure and verify the budget alert in the Azure portal first," >&2
  echo "then set AZ_BUDGET_ALERT_VERIFIED=yes (docs/phase2_9b_staging_assessment.md §5)." >&2
  exit 2
fi

: "${AZ_SUBSCRIPTION_ID:?set AZ_SUBSCRIPTION_ID to the NON-PRODUCTION subscription}"
: "${AZ_STORAGE_ACCOUNT:?set AZ_STORAGE_ACCOUNT (3-24 lowercase letters/digits)}"
LOCATION="${AZ_LOCATION:-centralindia}"
RG="${AZ_RESOURCE_GROUP:-rg-ecohomely-staging}"
IDENTITY="${AZ_IDENTITY:-id-ecohomely-api-staging}"
WORKSPACE="${AZ_LOG_WORKSPACE:-log-ecohomely-staging}"
CONTAINERS=(evidence evidence-it)
APP_CONTAINER=evidence  # the only container the app identity may use (D7)
TAGS=(environment=staging app=ecohomely purpose=evidence)

if [[ ! "$AZ_STORAGE_ACCOUNT" =~ ^[a-z0-9]{3,24}$ ]]; then
  echo "AZ_STORAGE_ACCOUNT must be 3-24 lowercase letters/digits" >&2; exit 2
fi
if [[ "$RG" == *prod* || "$AZ_STORAGE_ACCOUNT" == *prod* ]]; then
  echo "Refusing: this script is for NON-PRODUCTION resources only." >&2; exit 2
fi

run() {
  echo "+ $*"
  if [[ $APPLY -eq 1 ]]; then "$@"; fi
}

[[ $APPLY -eq 1 ]] && echo "APPLYING to subscription $AZ_SUBSCRIPTION_ID" || echo "DRY RUN — nothing will be created."

SCOPE_RG="/subscriptions/$AZ_SUBSCRIPTION_ID/resourceGroups/$RG"
SCOPE_ACCOUNT="$SCOPE_RG/providers/Microsoft.Storage/storageAccounts/$AZ_STORAGE_ACCOUNT"

run az account set --subscription "$AZ_SUBSCRIPTION_ID"
run az group create --name "$RG" --location "$LOCATION" --tags "${TAGS[@]}"

# 1. Storage account: private, Entra-only (shared key disabled => only user-delegation SAS can exist).
run az storage account create --name "$AZ_STORAGE_ACCOUNT" --resource-group "$RG" --location "$LOCATION" \
  --kind StorageV2 --sku Standard_LRS --access-tier Hot \
  --https-only true --min-tls-version TLS1_2 \
  --allow-blob-public-access false --allow-shared-key-access false --default-to-oauth-authentication true \
  --tags "${TAGS[@]}"
run az storage account blob-service-properties update --account-name "$AZ_STORAGE_ACCOUNT" --resource-group "$RG" \
  --enable-delete-retention true --delete-retention-days 14 \
  --enable-container-delete-retention true --container-delete-retention-days 14

# 2. Private containers (Entra auth; no public access level).
for c in "${CONTAINERS[@]}"; do
  run az storage container create --account-name "$AZ_STORAGE_ACCOUNT" --name "$c" --auth-mode login --public-access off
done

# 3. Lifecycle backstop for RAW uploads only, generated from the application's own limits.
POLICY_FILE="$(mktemp)"
echo "+ python -m app.evidence.ops lifecycle-policy --container evidence --container evidence-it > $POLICY_FILE"
python -m app.evidence.ops lifecycle-policy --container evidence --container evidence-it > "$POLICY_FILE"
python -m app.evidence.ops check-policy "$POLICY_FILE" --container evidence --container evidence-it
run az storage account management-policy create --account-name "$AZ_STORAGE_ACCOUNT" --resource-group "$RG" \
  --policy "@$POLICY_FILE"

# 4. The backend's user-assigned managed identity and its two roles (nothing broader).
run az identity create --name "$IDENTITY" --resource-group "$RG" --location "$LOCATION" --tags "${TAGS[@]}"
PRINCIPAL_ID="<principalId of $IDENTITY>"
if [[ $APPLY -eq 1 ]]; then
  PRINCIPAL_ID="$(az identity show --name "$IDENTITY" --resource-group "$RG" --query principalId -o tsv)"
fi
run az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Delegator" --scope "$SCOPE_ACCOUNT"
# D7: data access to the app container only; `evidence-it` stays test-only (step 5).
run az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" --scope "$SCOPE_ACCOUNT/blobServices/default/containers/$APP_CONTAINER"

# 5. The developer running the live test: the TEST container only (+ delegation for SAS).
if [[ -n "${AZ_DEVELOPER_OBJECT_ID:-}" ]]; then
  run az role assignment create --assignee-object-id "$AZ_DEVELOPER_OBJECT_ID" --assignee-principal-type User \
    --role "Storage Blob Delegator" --scope "$SCOPE_ACCOUNT"
  run az role assignment create --assignee-object-id "$AZ_DEVELOPER_OBJECT_ID" --assignee-principal-type User \
    --role "Storage Blob Data Contributor" --scope "$SCOPE_ACCOUNT/blobServices/default/containers/evidence-it"
fi

# 6. Diagnostic logs: who read/wrote/deleted which blob (downloads via SAS are only visible here).
run az monitor log-analytics workspace create --workspace-name "$WORKSPACE" --resource-group "$RG" \
  --location "$LOCATION" --retention-time 30 --tags "${TAGS[@]}"
WORKSPACE_ID="<id of $WORKSPACE>"
if [[ $APPLY -eq 1 ]]; then
  WORKSPACE_ID="$(az monitor log-analytics workspace show --workspace-name "$WORKSPACE" --resource-group "$RG" --query id -o tsv)"
fi
run az monitor diagnostic-settings create --name evidence-blob-logs \
  --resource "$SCOPE_ACCOUNT/blobServices/default" --workspace "$WORKSPACE_ID" \
  --logs '[{"category":"StorageRead","enabled":true},{"category":"StorageWrite","enabled":true},{"category":"StorageDelete","enabled":true}]' \
  --metrics '[{"category":"Transaction","enabled":true}]'

echo
echo "Backend settings for this account (no secrets):"
echo "  EVIDENCE_STORAGE_PROVIDER=azure_blob"
echo "  EVIDENCE_AZURE_ACCOUNT_URL=https://$AZ_STORAGE_ACCOUNT.blob.core.windows.net"
echo "  EVIDENCE_AZURE_CONTAINER=evidence"
echo "  EVIDENCE_AZURE_CREDENTIAL=managed_identity"
echo "  EVIDENCE_AZURE_MANAGED_IDENTITY_CLIENT_ID=<clientId of $IDENTITY>"
rm -f "$POLICY_FILE"
