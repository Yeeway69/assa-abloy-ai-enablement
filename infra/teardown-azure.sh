#!/usr/bin/env bash
# Tear down all Azure resources created for the AccessCore assessment ($0 ongoing cost).
set -euo pipefail

RG="${AZURE_RESOURCE_GROUP:-rg-accesscore-eval}"
echo "Deleting resource group '$RG' and all child resources..."
az group delete --name "$RG" --yes --no-wait
echo "Deletion initiated. Verify with: az group show --name $RG"
