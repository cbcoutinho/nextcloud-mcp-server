#!/bin/bash
#
# Install Nextcloud Full Text Search and point it at the `elasticsearch` service.
#
# Runs only when the `fulltextsearch` docker-compose profile is active (the
# `elasticsearch` hostname resolves), so it is a no-op for every other lane.
# Used by tests/integration/test_unified_search_fulltextsearch.py, which indexes
# the files it creates with `occ fulltextsearch:index`. Adapted from PR #2152.
#
# Idempotent: app:install skips installed apps and config:app:set overwrites.
#

set -euo pipefail

# shellcheck source=../lib/occ.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib/occ.sh"

ELASTIC_URL=http://elasticsearch:9200

echo "===================================================================="
echo "Configuring Full Text Search with Elasticsearch..."
echo "===================================================================="

if ! getent hosts elasticsearch >/dev/null 2>&1; then
    echo "  Elasticsearch service not detected (fulltextsearch profile not active)"
    echo "  Skipping Full Text Search setup"
    exit 0
fi

# The app container starts as soon as the service exists, not when it is ready.
for attempt in $(seq 1 60); do
    if curl -fsS "${ELASTIC_URL}/_cluster/health?wait_for_status=yellow&timeout=5s" >/dev/null 2>&1; then
        echo "  Elasticsearch is ready (attempt ${attempt})"
        break
    fi
    if [[ "${attempt}" -eq 60 ]]; then
        echo "  Elasticsearch did not become ready at ${ELASTIC_URL}" >&2
        exit 1
    fi
    sleep 5
done

for app in fulltextsearch files_fulltextsearch fulltextsearch_elasticsearch; do
    if ! app_on_disk "${app}"; then
        occ_retry app:install "${app}"
    fi
    occ_retry app:enable "${app}"
done

php "$OCC" config:app:set fulltextsearch search_platform \
    --value='OCA\FullTextSearch_Elasticsearch\Platform\ElasticSearchPlatform'
php "$OCC" config:app:set fulltextsearch_elasticsearch elastic_host --value="${ELASTIC_URL}"
php "$OCC" config:app:set fulltextsearch_elasticsearch elastic_index --value=nextcloud
php "$OCC" config:app:set fulltextsearch_elasticsearch analyzer_tokenizer --value=standard
php "$OCC" config:app:set files_fulltextsearch files_local --value=1

# Creates the index and fails loudly if the platform cannot reach Elasticsearch.
php "$OCC" fulltextsearch:check
php "$OCC" fulltextsearch:test

echo "Full Text Search configured against ${ELASTIC_URL}"
