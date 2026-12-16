# Regression testing and CI

Check a release against a **specific dataset version**. The ledger compares
the previous and current answers on the same reviewed cases. It never calls
a model, executes a tool, deploys code or changes routing during this check.

## Try a blocked release

1. Start the [support desk demo](replay-evaluation.md#try-the-support-desk-demo).
   Open [Support desk](http://127.0.0.1:8097/app#/evaluations?id=6df36a38-f614-4738-a790-6fc7c891a9b9).
2. Choose **Replay dataset**, select **demo-fast**, then **+ Add model**.
   Pick **demo-balanced**, **Review cost** and **Run 2 models**. These six
   requests use a simulated provider.
3. Open **Check for regressions**. Keep **Original recorded calls** as
   the previous result and choose **demo-fast** as the release candidate.
   Select **Check release**. Two cases fail. The refund case is critical
   because refunding the $6 shipping charge violates policy.
4. Select **demo-balanced** as the candidate and check again. All three
   cases pass. To compare two saved attempts directly, choose a saved
   replay under **Previous result**. Both jobs can use the same model.
5. Expand **Use in CI** for the command with these exact IDs. Saved results
   are specific to this ledger. The temporary demo discards them on shutdown.

## What blocks a release

- The report covers every verified case linked to a captured request.
  Noncritical drafts and standalone questions are counted as exclusions.
  Mark a linked case **Critical case** and **Verify and save** to require it
  even when the baseline already fails. Changing critical status requires
  fresh review. A critical draft makes a release check unavailable.
- Any previously passing check that now fails blocks release. Improvements
  elsewhere cannot cancel it out. The report counts affected cases once,
  even if several checks fail. Follow the case numbers to the reviewed rules.
- By default every evaluated case must pass. An explicit **Minimum step
  success** threshold permits existing noncritical failures within that
  limit. At least one case must pass. Incomplete responses still block.
- All [dataset thresholds](replay-evaluation.md#set-acceptance-thresholds)
  must be met. Missing required metrics block release. Cost savings always
  use the recorded original as the reference. The previous/current columns
  compare the two results you selected. A release can pass without savings
  if the dataset has no savings requirement.
- Expired sources, missing results, pending or cancelled jobs, wrong
  versions and unverified critical cases cannot produce a passing report.
  The CLI exits nonzero. Check access and coverage before retrying.

## Run from a terminal

Install the CLI and point `AGENTICLEDGER_URL` at the trusted ledger that owns
the dataset. Use a viewer token in `AGENTICLEDGER_API_KEY` when authentication
is enabled. For the local demo, use the included [example outputs](../examples/support-outputs.json).

```sh
export AGENTICLEDGER_URL=http://127.0.0.1:8097
agenticledger regression --dataset 6df36a38-f614-4738-a790-6fc7c891a9b9 \
  --version 1 --outputs examples/support-outputs.json --json
```

Use `--candidate JOB_ID` in place of `--outputs FILE` for a saved dataset
replay. Optionally specify `--baseline JOB_ID` to compare against a previous
dataset job. Omit `--json` for a human-readable summary. Exit codes are
**0** for pass, **1** for block and **2** for errors or unavailable evidence.
Only exit 0 should allow a release.

### Test the current build

A saved replay verifies those saved responses. To test a change to a
prompt, model, provider, tools or configuration, run your test harness
against the new build. Have it emit a JSON object containing `dataset_id`,
integer `version` and an `outputs` array. These must match the independently
pinned CLI arguments. Each verified linked case needs one entry.

| Output field | Meaning |
| --- | --- |
| `action_id` | Original call ID from the pinned dataset. Use each ID once. |
| `complete` | Boolean indicating whether the response finished successfully. Use false for errors and truncation. |
| `content` | Answer text, including serialized JSON for structured responses. |
| `tool_calls` | Optional array of objects such as `{"name":"lookup_order","arguments":{"order_id":"4821"}}`. |
| `cost_usd`, `latency_ms` | Optional measured nonnegative numbers. Missing values remain unknown. |

Completed outputs require content or a tool call. The CLI sends the file
contents to the configured ledger for transient grading. The request limit
is 4 MiB. Omit secrets and sensitive data. The ledger stores no new calls
or output bodies from this check. It can audit the dataset, version,
decision and case count. Reports omit answer text, tool arguments and
prompts. Output files and measurements are assertions by the test harness.
Use a trusted runner and pin the expected dataset outside the tested code.

## GitHub Actions

After installing the CLI and producing a fresh file in a trusted build,
add this step before deployment. Configure the ledger URL, dataset ID and
version as repository variables and the viewer token as a secret. Keep
deployment dependent on the check's success.

```yaml
- name: Check agent regressions
  env:
    AGENTICLEDGER_URL: ${{ vars.LEDGER_URL }}
    AGENTICLEDGER_API_KEY: ${{ secrets.LEDGER_VIEWER_TOKEN }}
    DATASET: ${{ vars.LEDGER_DATASET_ID }}
    VERSION: ${{ vars.LEDGER_DATASET_VERSION }}
  run: |
    agenticledger regression --dataset "$DATASET" --version "$VERSION" \
      --outputs build/outputs.json --json > regression-report.json
```

The [repository CI workflow](../.github/workflows/ci.yml) exercises the
installed CLI with a simulated passing release and an incorrect refund.
It needs no external model credentials.

## HTTP API

`POST /api/replay/regression` accepts the same file object or a JSON object
with `dataset_id`, integer `version` and `candidate_job_id`. Either form accepts
an optional `baseline_job_id`. A completed check returns HTTP 200 with
`status` equal to `pass` or `block`, previous and current metrics, reasons,
threshold results and failed case numbers. Check the status field explicitly.
Any other response should stop the pipeline.
