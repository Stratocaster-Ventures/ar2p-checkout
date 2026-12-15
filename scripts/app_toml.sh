#!/usr/bin/env bash
# Fill shopify.app.example.toml from a deployed stack and point the Thank-you block at it.
# Usage: scripts/app_toml.sh <stage> <config-name> <client_id>
#   writes shopify.app.<config-name>.toml; then: shopify app deploy --config <config-name> --allow-updates
set -euo pipefail
stage=${1:?stage}; name=${2:?config name}; client_id=${3:?client_id}
cd "$(dirname "$0")/.."
out() { aws cloudformation describe-stacks --stack-name "AR2PCheckoutApp-$stage" \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
home=$(out AppHomeUrl); ext=$(out ExtApiUrl)
[[ $home == https://*/app && $ext == https://* ]] || { echo "stack AR2PCheckoutApp-$stage has no AppHomeUrl/ExtApiUrl outputs" >&2; exit 1; }
api=${home%/app}
sed -e "s|__CLIENT_ID__|$client_id|" -e "s|__API__|$api|g" shopify.app.example.toml > "shopify.app.$name.toml"
sed -i.bak -E "s|^export const API_URL = '.*';|export const API_URL = '$ext';|" extensions/thank-you-codi/src/config.ts
rm extensions/thank-you-codi/src/config.ts.bak
echo "wrote shopify.app.$name.toml and set API_URL in extensions/thank-you-codi/src/config.ts"
