# shellcheck shell=bash
# Shared helpers for the app-hooks. Source, don't execute:
#
#   source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"
#
# The Nextcloud image only runs *.sh files inside the named hook folders
# (post-installation/, before-starting/, ...), so this lib/ directory is never
# run as a hook itself.

OCC=/var/www/html/occ

# Run an occ command, retrying with backoff.
#
# For the app-store downloads behind `app:install` and `app:enable` (enable also
# downloads an app that is not on disk yet). One failed hook makes the image's
# entrypoint skip every later script in the same folder, so a single DNS blip
# fetching notes used to leave the keycloak provider unconfigured and fail the
# whole lane with 401s (Deck #1685).
#
# Every failure is retried, not only network ones. Telling the two apart would
# mean parsing occ's error text. A permanent failure (say, an app that is
# incompatible with this server version) costs ~30s of retries and then fails
# exactly as before.
occ_retry() {
    local attempt=1 max=${OCC_RETRY_ATTEMPTS:-5} delay=2
    until php "$OCC" "$@"; do
        if ((attempt >= max)); then
            echo "occ $* failed after $max attempts" >&2
            return 1
        fi
        echo "occ $* failed (attempt $attempt/$max); retrying in ${delay}s" >&2
        sleep "$delay"
        attempt=$((attempt + 1))
        delay=$((delay * 2))
    done
}

# True when the app is on disk, whether shipped with the server, installed
# from the store or symlinked in from /opt/apps.
app_on_disk() {
    php "$OCC" app:getpath "$1" >/dev/null 2>&1
}
