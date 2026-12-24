#!/bin/bash
# Keep the containers away from Secrets Manager. They share the server's role,
# which can read every secret, and only Django may have the recovery token.
# Their traffic leaves the server as evalai-run.
#
# start-server.sh runs this before any website container starts, then every
# minute, because a private endpoint that is replaced or gains a subnet answers
# on new addresses. Earlier rules stay.
set -euo pipefail

mapfile -t addresses < <(getent ahostsv4 \
    "secretsmanager.$AWS_DEFAULT_REGION.amazonaws.com" | awk '{print $1}' | sort -u)
[[ ${#addresses[@]} -gt 0 ]]
for address in "${addresses[@]}"; do
    rule=(OUTPUT -d "$address" -m owner --uid-owner evalai-run -j REJECT)
    iptables -w 5 -C "${rule[@]}" 2>/dev/null || iptables -w 5 -I "${rule[@]}"
done
