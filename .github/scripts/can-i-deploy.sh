#!/usr/bin/env bash
# Gate: can this commit's version of <pacticipant> run with what is in production?
#
# Fails when a verification failed, or when the broker gives no readable answer.
# shortcut: only warns when every bad row is "unknown" (a changed pact that the
# other side's production version has not verified yet), fail on those too once a
# broker webhook triggers that verification (Deck #1462).
set -uo pipefail

pacticipant="$1"
out="$(pact broker can-i-deploy \
  --broker-base-url "$PACT_BROKER" \
  --broker-username "$PACT_USERNAME" \
  --broker-password "$PACT_PASSWORD" \
  --pacticipant "$pacticipant" \
  --version "$GITHUB_SHA" \
  --to-environment production 2>&1)"
rc=$?
printf '%s\n' "$out"
[ "$rc" -eq 0 ] && exit 0

# The table's SUCCESS? column holds true, false or unknown.
if grep -qE '┆ unknown +┆ [0-9]* *│' <<<"$out" && ! grep -qE '┆ false +┆' <<<"$out"; then
  echo "::warning title=can-i-deploy ($pacticipant)::Not verified yet against production. Not blocking, but check that the other side's released version supports this change."
  exit 0
fi
echo "::error title=can-i-deploy ($pacticipant)::Not compatible with production, or the broker gave no answer. See the table above."
exit 1
