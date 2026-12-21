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
# Written through the query builder, not OCA\OAuth2\Db\Client: that entity is
# an Entity with setters up to Nextcloud 34 and a final class with public
# properties from 35 on, while the oauth2_clients table is the same in both.
# Removing the old row also drops its access tokens (oauth2_access_tokens);
# the app passwords those tokens map to are left for the per-run container to
# discard.
php -r '
require "/var/www/html/lib/base.php";
$id = getenv("STATELESS_NC_OAUTH2_CLIENT_ID");
$secret = getenv("STATELESS_NC_OAUTH2_CLIENT_SECRET");
$db = \OCP\Server::get(\OCP\IDBConnection::class);
$crypto = \OCP\Server::get(\OCP\Security\ICrypto::class);

$qb = $db->getQueryBuilder();
$qb->select("id")->from("oauth2_clients")
    ->where($qb->expr()->eq("client_identifier", $qb->createNamedParameter($id)));
$old = $qb->executeQuery()->fetchOne();
if ($old !== false) {
    $qb = $db->getQueryBuilder();
    $qb->delete("oauth2_access_tokens")
        ->where($qb->expr()->eq("client_id", $qb->createNamedParameter((int)$old, \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT)))
        ->executeStatement();
    $qb = $db->getQueryBuilder();
    $qb->delete("oauth2_clients")
        ->where($qb->expr()->eq("id", $qb->createNamedParameter((int)$old, \OCP\DB\QueryBuilder\IQueryBuilder::PARAM_INT)))
        ->executeStatement();
}

// Hashed exactly as ClientService::addClient does (hex HMAC via ICrypto).
$qb = $db->getQueryBuilder();
$qb->insert("oauth2_clients")->values([
    "name" => $qb->createNamedParameter("Nextcloud MCP Server (stateless, dev)"),
    "redirect_uri" => $qb->createNamedParameter($argv[1]),
    "client_identifier" => $qb->createNamedParameter($id),
    "secret" => $qb->createNamedParameter(bin2hex($crypto->calculateHMAC($secret))),
])->executeStatement();
' "${SERVER_URL}/oauth/callback"

echo "Stateless nc_oauth2 client ready: ${STATELESS_NC_OAUTH2_CLIENT_ID} (redirect ${SERVER_URL}/oauth/callback)"
