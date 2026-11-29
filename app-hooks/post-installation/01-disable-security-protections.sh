#!/bin/bash
set -euox pipefail
echo "Disabling bruteforce protection and rate limiting for dev/CI..."
php /var/www/html/occ config:system:set auth.bruteforce.protection.enabled --value=false --type=boolean
php /var/www/html/occ config:system:set ratelimit.protection.enabled --value=false --type=boolean
echo "Bruteforce protection and rate limiting disabled."

# Must be set before the 10-install-* hooks download apps from the app store.
# Without it, Nextcloud's HTTP client resolves every host through
# DnsPinMiddleware: a single raw dns_get_record() attempt with negative caching,
# which intermittently fails behind Docker's embedded DNS with "No DNS record
# found for release-assets.githubusercontent.com". With it, curl's normal
# resolver is used. The stack also needs it at runtime to reach Keycloak and the
# other compose services. It used to be set in 10-install-user_oidc-app.sh,
# which runs after most of the app downloads (Deck #1685).
php /var/www/html/occ config:system:set allow_local_remote_servers --value=true --type=boolean

# Cheap argon2id for dev/CI. NextcloudClient strips cookies (CSRF), so every
# request authenticated with a login password re-verifies it. At the default
# cost (64 MiB, t=4) that was ~1 s per request on a loaded runner and the
# largest single cost of the integration lanes. Hashes made at install time
# are re-hashed with these settings on the user's next successful login.
# Post-installation hooks only run on a fresh install: on an existing dev
# stack, run this script by hand (docker compose exec app bash
# /docker-entrypoint-hooks.d/post-installation/01-disable-security-protections.sh).
echo "Lowering password-hashing cost for dev/CI..."
php /var/www/html/occ config:system:set hashingMemoryCost --value=8192 --type=integer
php /var/www/html/occ config:system:set hashingTimeCost --value=1 --type=integer
