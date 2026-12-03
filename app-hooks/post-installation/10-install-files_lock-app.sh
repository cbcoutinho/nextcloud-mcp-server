#!/bin/bash

set -euox pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

# Text and Office lock files through files_lock, and nc_webdav_unlock_file
# releases those locks. Nextcloud 34 and later ship the app; Nextcloud 33 gets
# it from the app store.
if ! app_on_disk files_lock; then
    occ_retry app:install files_lock
fi
occ_retry app:enable files_lock
