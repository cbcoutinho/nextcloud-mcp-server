#!/bin/bash

set -euox pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

occ_retry app:enable shopping_list
