"""Render one namespace per tenant as a Kubernetes List. No cluster access required."""
import argparse
import json
import re

from .cluster import database_name

_NAME = "agenticledger"


def manifest(tenant, image):
    database_name(tenant)
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", image):
        raise ValueError("Specify a registry image pinned by sha256 digest.")
    namespace = "ledger-" + tenant
    labels = {"app.kubernetes.io/name": _NAME, "app.kubernetes.io/instance": tenant}
    selector = {"matchLabels": labels}

    def resource(version, kind, spec):
        return {"apiVersion": version, "kind": kind, "spec": spec,
                "metadata": {"namespace": namespace, "name": _NAME, "labels": labels}}

    def probe(path, period, failures):
        return {"httpGet": {"path": path, "port": "http"}, "periodSeconds": period,
                "timeoutSeconds": 4, "failureThreshold": failures}

    env = [{"name": "AGENTICLEDGER_TENANT", "value": tenant},
           {"name": "AGENTICLEDGER_INSTANCE", "value": tenant},
           {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}]
    for key in ("DSN", "API_KEY", "INGEST_KEY", "AUDIT_HMAC_KEY"):
        env.append({"name": "AGENTICLEDGER_" + key, "valueFrom": {
            "secretKeyRef": {"name": "ledger-credentials", "key": key}}})

    container = {
        "name": _NAME, "image": image, "ports": [{"name": "http", "containerPort": 8000}],
        "env": env, "envFrom": [{"configMapRef": {"name": "ledger-settings", "optional": True}}],
        "startupProbe": probe("/health", 5, 30), "livenessProbe": probe("/health", 10, 3),
        "readinessProbe": probe("/readyz", 2, 1),
        "resources": {"requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {"memory": "1Gi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
    }
    pod = {
        "automountServiceAccountToken": False, "terminationGracePeriodSeconds": 150,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [container],
        "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": "128Mi"}}],
        "affinity": {"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [
            {"weight": 100, "podAffinityTerm": {"labelSelector": selector, "topologyKey": "kubernetes.io/hostname"}}
        ]}},
    }
    # A standby intentionally never becomes Ready. A ReplicaSet keeps both
    # processes alive without waiting for two Ready pods during a rollout.
    return {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace,
         "labels": {"pod-security.kubernetes.io/enforce": "restricted"}}},
        resource("networking.k8s.io/v1", "NetworkPolicy", {
            "podSelector": selector, "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"podSelector": {}}], "ports": [{"port": 8000, "protocol": "TCP"}]}],
        }),
        resource("v1", "Service", {
            "type": "ClusterIP", "selector": labels, "ports": [{"name": "http", "port": 8000, "targetPort": "http"}],
        }),
        resource("policy/v1", "PodDisruptionBudget", {"minAvailable": 1, "selector": selector}),
        resource("apps/v1", "ReplicaSet", {
            "replicas": 2, "selector": selector, "template": {"metadata": {"labels": labels}, "spec": pod},
        }),
    ]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(manifest(args.tenant, args.image), indent=2))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
