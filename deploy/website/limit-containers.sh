#!/bin/bash
# Let the containers reach only the private AWS endpoints that they use. They
# share the server's role, which can read every secret, and only Django may have
# the recovery token. Secrets Manager is not in the list, so any private address
# it ever gets is closed. The role cannot read secrets through a public one.
# The containers' traffic leaves the server as evalai-run.
#
# start-server.sh runs this before any website container starts, then every
# minute, because an endpoint that is replaced or gains a subnet answers on new
# addresses. If a lookup fails, the last list stays.
set -euo pipefail

names=("$REGISTRY")
for service in api.ecr application-autoscaling ecs email logs monitoring sqs sts; do
    names+=("$service.$AWS_DEFAULT_REGION.amazonaws.com")
done

rules=()
for name in "${names[@]}"; do
    addresses="$(getent ahostsv4 "$name" | awk '{print $1}' | sort -u)"
    for address in $addresses; do
        rules+=("-A EVALAI-CONTAINERS -d $address -j RETURN")
    done
done
for private in 10.0.0.0/8 100.64.0.0/10 172.16.0.0/12 192.168.0.0/16; do
    rules+=("-A EVALAI-CONTAINERS -d $private -j REJECT")
done

# This replaces the whole list in one step, so it is never open in between.
iptables-restore -w 5 --noflush <<RULES
*filter
:EVALAI-CONTAINERS - [0:0]
$(printf '%s\n' "${rules[@]}")
COMMIT
RULES
use=(OUTPUT -p tcp --dport 443 -m owner --uid-owner evalai-run -j EVALAI-CONTAINERS)
iptables -w 5 -C "${use[@]}" 2>/dev/null || iptables -w 5 -I "${use[@]}"
