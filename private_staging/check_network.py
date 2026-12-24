"""Validate the web bridge from nerdctl's native network inspection."""

import json
import sys


def isolated_backend(networks):
    # The Docker-compatible view of nerdctl 2.3 omits the internal flag.
    # Check the CNI configuration produced by network create --internal.
    try:
        (network,) = networks
        cni = network["CNI"]
        bridge, firewall, tuning = cni["plugins"]
        ipam = bridge["ipam"]
        return (
            cni["name"] == "evalai-staging_backend"
            and bridge["type"] == "bridge"
            and not bridge.get("isGateway")
            and not bridge.get("isDefaultGateway")
            and not bridge.get("ipMasq")
            and ipam["type"] == "host-local"
            and not ipam.get("routes")
            and firewall["type"] == "firewall"
            and firewall["ingressPolicy"] == "same-bridge"
            and tuning["type"] == "tuning"
        )
    except (KeyError, TypeError, ValueError):
        return False


if __name__ == "__main__":
    try:
        valid = isolated_backend(json.load(sys.stdin))
    except ValueError:
        valid = False
    sys.exit(0 if valid else 1)
