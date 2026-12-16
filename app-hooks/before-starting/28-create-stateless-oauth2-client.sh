#!/bin/bash
# Nextcloud OAuth2 client for the mcp-stateless-oauth2 dev/test service
# (MCP_STATELESS_UPSTREAM=nc_oauth2, port 8007, ADR-045).
#
# `occ oauth2:add-client` always generates a random id and secret, but the MCP
# container needs both at startup. So the client is inserted with the
# per-run values CI generates, hashing the secret exactly as the oauth2 app
# does (ClientService::addClient: hex HMAC via ICrypto).
#
# Opt-in: runs only when STATELESS_NC_OAUTH2_CLIENT_ID and _SECRET are set (see
# .github/workflows/test.yml). The same values reach mcp-stateless-oauth2 as
# NC_OAUTH2_CLIENT_ID/_SECRET.
#
# Dev/CI only: the values are passed through the environment of a per-run
# container. The redirect URI is the one the server advertises (its
# NEXTCLOUD_MCP_SERVER_URL), because Nextcloud always returns to the
# registered URI.

set -e

if [[ -z "${STATELESS_NC_OAUTH2_CLIENT_ID:-}" || -z "${STATELESS_NC_OAUTH2_CLIENT_SECRET:-}" ]]; then
  echo "STATELESS_NC_OAUTH2_CLIENT_ID/_SECRET not set, skipping the stateless nc_oauth2 client"
  exit 0
fi

SERVER_URL="${STATELESS_NC_OAUTH2_MCP_SERVER_URL:-http://localhost:8007}"

# Recreated on every start so a changed secret or URL always takes effect.
php -r '
require "/var/www/html/lib/base.php";
$id = getenv("STATELESS_NC_OAUTH2_CLIENT_ID");
$secret = getenv("STATELESS_NC_OAUTH2_CLIENT_SECRET");
$mapper = \OCP\Server::get(\OCA\OAuth2\Db\ClientMapper::class);
try {
    \OCP\Server::get(\OCA\OAuth2\Service\ClientService::class)
        ->deleteClient($mapper->getByIdentifier($id)->getId());
} catch (\OCA\OAuth2\Exceptions\ClientNotFoundException $e) {
}
$client = new \OCA\OAuth2\Db\Client();
$client->setName("Nextcloud MCP Server (stateless, dev)");
$client->setRedirectUri($argv[1]);
$client->setClientIdentifier($id);
$client->setSecret(bin2hex(\OCP\Server::get(\OCP\Security\ICrypto::class)->calculateHMAC($secret)));
$mapper->insert($client);
' "${SERVER_URL}/oauth/callback"

echo "Stateless nc_oauth2 client ready: ${STATELESS_NC_OAUTH2_CLIENT_ID} (redirect ${SERVER_URL}/oauth/callback)"
