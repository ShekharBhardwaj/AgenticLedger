"""Render a fleet of tenant deployments or verify a downloaded usage statement."""
import argparse
import hmac
import json
from pathlib import Path

from .auth import secret_env
from .kubernetes import manifest
from .platform_admin import signature, validate


def fleet(config):
    if (not isinstance(config, dict) or set(config) != {"image", "tenants"}
            or not isinstance(config["image"], str) or not isinstance(config["tenants"], list)
            or not config["tenants"]):
        raise ValueError("Supply a pinned image and a nonempty list of tenants.")
    items, seen = [], set()
    for tenant in config["tenants"]:
        if (not isinstance(tenant, dict) or tenant.keys() - {"id", "billing", "queue"}
                or type(tenant.get("queue", False)) is not bool):
            raise ValueError("Expected tenant id with optional billing and queue.")
        name = tenant.get("id")
        resources = manifest(name, config["image"])["items"]
        if name in seen:
            raise ValueError("Duplicate tenant.")
        seen.add(name)
        replica = resources.pop()
        container = replica["spec"]["template"]["spec"]["containers"][0]
        container["envFrom"].append({"secretRef": {"name": "ledger-agent-secrets", "optional": True}})
        secrets = []
        if "billing" in tenant:
            prices = tenant["billing"]
            if not isinstance(prices, dict) or "account" in prices:
                raise ValueError("The tenant ID determines the billing account.")
            plan = dict(prices, account=name)
            validate(plan)
            container["env"].append({"name": "AGENTICLEDGER_BILLING", "value": json.dumps(plan)})
            secrets.append("BILLING_KEY")
        if tenant.get("queue"):
            secrets.append("HANDOFF_KEY")
        for key in secrets:
            container["env"].append({"name": "AGENTICLEDGER_" + key, "valueFrom": {
                "secretKeyRef": {"name": "ledger-credentials", "key": key}}})
        items.extend(resources)
        items.append({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "gateway-only", "namespace": replica["metadata"]["namespace"]},
            "spec": {
                "podSelector": {"matchLabels": {"agenticledger.io/backend": "true"}},
                "policyTypes": ["Ingress"],
                "ingress": [{"from": [{"podSelector": replica["spec"]["selector"]}],
                             "ports": [{"protocol": "TCP", "port": p} for p in (443, 8443)]}],
            },
        })
        items.append(replica)
    return {"apiVersion": "v1", "kind": "List", "items": items}


def verify(data, key):
    return (isinstance(data, dict) and set(data) == {"document", "hmac_sha256"}
            and isinstance(data["document"], dict) and isinstance(data["hmac_sha256"], str)
            and len(key.encode()) >= 32
            and hmac.compare_digest(signature(data["document"], key).encode(), data["hmac_sha256"].encode()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--fleet", type=Path)
    group.add_argument("--verify-statement", type=Path)
    args = parser.parse_args()
    try:
        if args.fleet:
            print(json.dumps(fleet(json.loads(args.fleet.read_text())), indent=2))
        elif verify(json.loads(args.verify_statement.read_text()), secret_env("AGENTICLEDGER_BILLING_KEY") or ""):
            print("Statement signature verified.")
        else:
            parser.error("Invalid statement signature or missing AGENTICLEDGER_BILLING_KEY.")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
