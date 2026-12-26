#!/bin/bash
# Keep the containers away from Secrets Manager. They share the server's role,
# which can read every secret, and only Django may have the recovery token. The
# role can read secrets only through Secrets Manager's private endpoint, so every
# address in this network is closed to them, whatever address that endpoint gets.
# The services below stay open in case they have private endpoints here too.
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

metadata=http://169.254.169.254/latest
token="$(curl -sSf -m 5 -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" \
    "$metadata/api/token")"
describe() {
    curl -sSf -m 5 -H "X-aws-ec2-metadata-token: $token" \
        "$metadata/meta-data/network/interfaces/macs/$1"
}
mac="$(describe "" | head -n 1)"
ranges="$(describe "${mac%/}/vpc-ipv4-cidr-blocks")"
[[ -n $ranges ]]
for range in $ranges; do
    rules+=("-A EVALAI-CONTAINERS -d $range -j REJECT")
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
