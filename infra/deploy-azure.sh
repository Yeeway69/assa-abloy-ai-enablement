#!/usr/bin/env bash
# Provision & deploy AccessCore to Microsoft Azure (zero local Docker required).
#
# Resources created in a single resource group (easy 1-command teardown):
#   - Azure Resource Group
#   - Azure Log Analytics Workspace (end-to-end execution logs)
#   - Azure Database for PostgreSQL Flexible Server (B1ms Free Tier, 32 GB)
#   - Azure Key Vault (RBAC, stores ANTHROPIC_API_KEY & DATABASE_URL)
#   - Azure Container Apps Environment + Container App (cloud-built via ACR Tasks)
#   - System-Assigned Managed Identity with least-privilege Key Vault Secrets User role
#
# Usage:
#   bash infra/deploy-azure.sh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

: "${ANTHROPIC_API_KEY:?ANTHROPIC_API_KEY must be set in .env or environment}"
LOCATION="${AZURE_LOCATION:-swedencentral}"
RG="${AZURE_RESOURCE_GROUP:-rg-accesscore-eval}"
SUFFIX="${AZURE_SUFFIX:-$(python3 -c 'import hashlib,os; print(hashlib.sha256(os.environ.get("AZURE_SUBSCRIPTION_ID","accesscore").encode()).hexdigest()[:6])')}"

LAW_NAME="law-accesscore-${SUFFIX}"
KV_NAME="kv-accesscore-${SUFFIX}"
PG_SERVER="pg-accesscore-${SUFFIX}"
PG_ADMIN="acadmin"
PG_DB="accesscore"
ENV_NAME="cae-accesscore-${SUFFIX}"
APP_NAME="ca-accesscore"

echo "=== Deploying AccessCore to Azure ($LOCATION / $RG) ==="

if [[ -n "${AZURE_SUBSCRIPTION_ID:-}" ]]; then
  az account set --subscription "$AZURE_SUBSCRIPTION_ID"
fi

echo "1/7 Creating Resource Group ($RG)..."
az group create --name "$RG" --location "$LOCATION" --output none

echo "2/7 Registering required Azure resource providers (idempotent)..."
for ns in Microsoft.App Microsoft.OperationalInsights Microsoft.ContainerRegistry Microsoft.KeyVault Microsoft.DBforPostgreSQL; do
  az provider register --namespace "$ns" --wait --output none || true
done

echo "3/7 Creating Log Analytics Workspace ($LAW_NAME)..."
az monitor log-analytics workspace create \
  --resource-group "$RG" \
  --workspace-name "$LAW_NAME" \
  --location "$LOCATION" \
  --output none

LAW_ID=$(az monitor log-analytics workspace show \
  --resource-group "$RG" --workspace-name "$LAW_NAME" --query customerId -o tsv)
LAW_KEY=$(az monitor log-analytics workspace get-shared-keys \
  --resource-group "$RG" --workspace-name "$LAW_NAME" --query primarySharedKey -o tsv)

echo "4/7 Provisioning Azure Key Vault ($KV_NAME, RBAC-enabled)..."
az keyvault create \
  --name "$KV_NAME" \
  --resource-group "$RG" \
  --location "$LOCATION" \
  --enable-rbac-authorization true \
  --output none

KV_ID=$(az keyvault show --name "$KV_NAME" --resource-group "$RG" --query id -o tsv)
SIGNED_IN_OID=$(az ad signed-in-user show --query id -o tsv)
az role assignment create \
  --role "Key Vault Secrets Officer" \
  --assignee-object-id "$SIGNED_IN_OID" \
  --assignee-principal-type User \
  --scope "$KV_ID" \
  --output none || true

echo "5/7 Provisioning Azure Database for PostgreSQL Flexible Server ($PG_SERVER, B1ms Free Tier)..."
PG_PASSWORD="${AZURE_PG_PASSWORD:-$(python3 -c 'import secrets; print("Ac!" + secrets.token_urlsafe(18))')}"
if ! az postgres flexible-server show --resource-group "$RG" --name "$PG_SERVER" >/dev/null 2>&1; then
  az postgres flexible-server create \
    --resource-group "$RG" \
    --name "$PG_SERVER" \
    --location "$LOCATION" \
    --tier Burstable \
    --sku-name Standard_B1ms \
    --storage-size 32 \
    --version 16 \
    --admin-user "$PG_ADMIN" \
    --admin-password "$PG_PASSWORD" \
    --public-access 0.0.0.0 \
    --yes \
    --output none
fi

az postgres flexible-server db create \
  --resource-group "$RG" \
  --server-name "$PG_SERVER" \
  --database-name "$PG_DB" \
  --output none || true

PG_HOST=$(az postgres flexible-server show \
  --resource-group "$RG" --name "$PG_SERVER" --query fullyQualifiedDomainName -o tsv)
DATABASE_URL_AZURE="postgresql://${PG_ADMIN}:${PG_PASSWORD}@${PG_HOST}:5432/${PG_DB}?sslmode=require"

echo "6/7 Storing secrets in Azure Key Vault (waiting briefly for RBAC propagation)..."
sleep 10
az keyvault secret set --vault-name "$KV_NAME" --name "anthropic-api-key" --value "$ANTHROPIC_API_KEY" --output none
az keyvault secret set --vault-name "$KV_NAME" --name "database-url" --value "$DATABASE_URL_AZURE" --output none

KV_URI=$(az keyvault show --name "$KV_NAME" --resource-group "$RG" --query properties.vaultUri -o tsv)
ANTHROPIC_SECRET_URI="${KV_URI}secrets/anthropic-api-key"
DATABASE_SECRET_URI="${KV_URI}secrets/database-url"

echo "7/7 Building container image in Azure Cloud (ACR Tasks) and deploying Container App..."
if ! az containerapp env show --name "$ENV_NAME" --resource-group "$RG" >/dev/null 2>&1; then
  az containerapp env create \
    --name "$ENV_NAME" \
    --resource-group "$RG" \
    --location "$LOCATION" \
    --logs-workspace-id "$LAW_ID" \
    --logs-workspace-key "$LAW_KEY" \
    --output none
fi

az containerapp up \
  --name "$APP_NAME" \
  --resource-group "$RG" \
  --location "$LOCATION" \
  --environment "$ENV_NAME" \
  --source . \
  --ingress external \
  --target-port 8000 \
  --output none

echo "Configuring System-Assigned Managed Identity + Key Vault secret references..."
PRINCIPAL_ID=$(az containerapp identity assign \
  --name "$APP_NAME" \
  --resource-group "$RG" \
  --system-assigned \
  --query principalId -o tsv)

az role assignment create \
  --role "Key Vault Secrets User" \
  --assignee-object-id "$PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --scope "$KV_ID" \
  --output none || true

sleep 10

az containerapp secret set \
  --name "$APP_NAME" \
  --resource-group "$RG" \
  --secrets \
    "anthropic-api-key=keyvaultref:${ANTHROPIC_SECRET_URI},identityref:system" \
    "database-url=keyvaultref:${DATABASE_SECRET_URI},identityref:system" \
  --output none

az containerapp update \
  --name "$APP_NAME" \
  --resource-group "$RG" \
  --min-replicas 0 \
  --max-replicas 3 \
  --set-env-vars \
    "ANTHROPIC_API_KEY=secretref:anthropic-api-key" \
    "DATABASE_URL=secretref:database-url" \
    "MODEL_PROFILE=optimized" \
    "SPEND_CAP_USD=15.00" \
    "LOG_LEVEL=INFO" \
  --output none

FQDN=$(az containerapp show --name "$APP_NAME" --resource-group "$RG" --query properties.configuration.ingress.fqdn -o tsv)
LIVE_URL="https://${FQDN}"

echo ""
echo "=== Deployment Complete ==="
echo "Live Control Plane URL: ${LIVE_URL}"
echo "Health check:           ${LIVE_URL}/health"
echo "OpenAPI docs:           ${LIVE_URL}/docs"
echo ""
echo "Verifying /health..."
curl -fsS "${LIVE_URL}/health" && echo ""
