"""Run a pinned regression check from a CI job, without initiating a replay."""
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx


def configure(sub):
    parser = sub.add_parser("regression", help="Check a release against a verified dataset. Exit 0 pass, 1 block, 2 error.")
    parser.add_argument("--dataset", required=True, help="Pinned dataset ID")
    parser.add_argument("--version", type=int, required=True, help="Positive dataset version")
    parser.add_argument("--baseline", help="Previous dataset replay job ID (default: captured originals)")
    candidate = parser.add_mutually_exclusive_group(required=True)
    candidate.add_argument("--candidate", help="Candidate dataset replay job ID")
    candidate.add_argument("--outputs", type=Path, help="Send a JSON file of fresh test outputs to the ledger for grading")
    parser.add_argument("--proxy", default=os.environ.get("AGENTICLEDGER_URL", "http://localhost:8000"))
    parser.add_argument("--json", action="store_true", help="Print the machine-readable report")


def _body(args):
    body = {"dataset_id": args.dataset, "version": args.version}
    if args.baseline is not None:
        body["baseline_job_id"] = args.baseline
    if args.outputs is None:
        body["candidate_job_id"] = args.candidate
    else:
        with args.outputs.open("rb") as source:
            raw = source.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError
        data = json.loads(raw)
        if (not isinstance(data, dict) or set(data) != {"dataset_id", "version", "outputs"}
                or data["dataset_id"] != args.dataset or type(data["version"]) is not int
                or data["version"] != args.version or not isinstance(data["outputs"], list)):
            raise ValueError
        body["outputs"] = data["outputs"]
    return body


def _summary(report):
    lines = [f"{report['status'].upper()} · {report['evaluated']} evaluated · {report['excluded']} excluded",
             f"{report['regressions']} newly failing · {report['improvements']} improved · "
             f"{report['critical_failures']} critical failures"]
    for key, label in (("success_rate", "Task success"), ("quality", "Quality"), ("tool_accuracy", "Tool accuracy"),
                       ("cost_usd", "Cost USD"), ("p95_latency_ms", "P95 latency ms")):
        values = []
        for side in ("previous", "current"):
            value = report[side][key]
            values.append("n/a" if value is None else
                          f"{value:.2%}" if key in ("success_rate", "quality", "tool_accuracy") else f"{value:g}")
        lines.append(f"{label}  {values[0]} → {values[1]}")
    lines.extend(report["reasons"])
    for row in report["thresholds"]["results"]:
        if row["status"] != "pass":
            lines.append(f"{row['metric']}  {row['actual']} (required {row['operator']} {row['target']})")
    for row in report["failures"]:
        kinds = ", ".join(row["failed"]) or "incomplete baseline"
        lines.append(f"Case {row['case']}  {kinds}" + (" (critical)" if row["critical"] else ""))
    return "\n".join(lines)


def run(args):
    try:
        base = urlsplit(args.proxy)
        if (base.scheme not in ("http", "https") or not base.hostname or base.username is not None
                or base.query or base.fragment or args.version < 1 or not args.dataset.strip()):
            raise ValueError
        body = _body(args)
        key = os.environ.get("AGENTICLEDGER_API_KEY")
        headers = {"x-agenticledger-api-key": key} if key else {}
        response = httpx.post(args.proxy.rstrip("/") + "/api/replay/regression", json=body,
                              headers=headers, timeout=60, follow_redirects=False)
        if response.status_code != 200:
            print(f"Release check unavailable (HTTP {response.status_code}). Check access, version and coverage.",
                  file=sys.stderr)
            return 2
        report = response.json()
        if (not isinstance(report, dict) or report["status"] not in ("pass", "block")
                or report["dataset_id"] != args.dataset or type(report["version"]) is not int
                or report["version"] != args.version or report["candidate_job_id"] != args.candidate
                or report["baseline_job_id"] != args.baseline or type(report["evaluated"]) is not int
                or report["evaluated"] <= 0 or bool(report["reasons"]) != (report["status"] == "block")):
            raise ValueError
        summary = _summary(report)
        print(json.dumps(report, allow_nan=False) if args.json else summary)
        return 0 if report["status"] == "pass" else 1
    except (OSError, httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError, RecursionError, OverflowError):
        # Do not echo URLs, keys, provider outputs or server errors into build logs.
        print("Release check failed. Check the ledger URL, dataset pin and output format.", file=sys.stderr)
        return 2
