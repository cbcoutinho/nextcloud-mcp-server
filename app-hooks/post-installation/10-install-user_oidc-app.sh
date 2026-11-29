#!/bin/bash

set -euox pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

echo "Installing and configuring user_oidc app for testing..."

# Enable the user_oidc app (OIDC client for bearer token validation)
occ_retry app:enable user_oidc

# Configure user_oidc to validate bearer tokens from the OIDC Identity Provider
php /var/www/html/occ config:system:set user_oidc oidc_provider_bearer_validation --value=true --type=boolean
php /var/www/html/occ config:system:set user_oidc httpclient.allowselfsigned --value=true --type=boolean

# user_oidc fetches JWKS from the internal Keycloak container, which needs
# allow_local_remote_servers. That is set in 01-disable-security-protections.sh,
# before any app download.

# Note: The user_oidc app_api session flag patch is NOT required when using the
# CORSMiddleware Bearer token patch (20-apply-cors-bearer-token-patch.sh).
# The CORSMiddleware patch fixes the root cause by allowing Bearer tokens to bypass
# CORS/CSRF checks at the framework level.
