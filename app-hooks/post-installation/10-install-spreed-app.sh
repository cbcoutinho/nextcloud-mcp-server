#!/bin/bash

set -euox pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

# Talk (spreed) ships its appstore release on demand: on a fresh container the
# app is not on disk yet, so app:install pulls it. On rebuilds where the volume
# already has it, app:install would fail with "already installed", so it only
# runs when the app is missing. app:enable then runs separately, and it is the
# step that actually has to succeed.
#  - `--keep-disabled` keeps install side-effects strictly to fetching/extracting
#    the app, so the enable step is the single source of truth for whether the
#    app is active.
#  - `--force` skips the compatibility check, locking the script to spreed's
#    current behaviour rather than the appstore's view of NC compatibility.
#  - The install is retried (occ_retry) and no longer `|| true`: a download
#    that still fails after the retries now fails here with its own error
#    instead of surfacing later as app:enable's "app not found".
if ! app_on_disk spreed; then
    occ_retry app:install spreed --keep-disabled --force
fi
occ_retry app:enable spreed
