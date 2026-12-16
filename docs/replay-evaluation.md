# Evaluate a saved replay

Open a run or trace with a completed replay, expand the replay panel and
choose **Saved replay**. In **Evaluate task success, quality and cost**,
select a step and enter the outcome you require. **Apply to unchecked steps**
copies that rule to steps without a rule. **Evaluate checks** reads the
retained responses and makes no provider request. Changing the report or
closing the panel discards the checks.

Starting a new replay sends the recorded inputs to the configured provider
and can incur charges. Each step starts from the original recorded context.
Replays do not execute tools or carry out external actions.

## Try the example locally

From a source checkout with the Python development dependencies installed
and the dashboard built, use an empty temporary directory. The seed script
replaces the file it receives. These commands keep the example separate
from the normal ledger.

```sh
demo_dir="$(mktemp -d)" || exit 1
python scripts/seed_smoke_ledger.py "$demo_dir/demo.db"
HOME="$demo_dir" AGENTICLEDGER_CONFIG="$demo_dir/config.toml" \
  AGENTICLEDGER_DSN="sqlite:///$demo_dir/demo.db" \
  AGENTICLEDGER_HOST=127.0.0.1 AGENTICLEDGER_PORT=8098 \
  python -m agenticledger.proxy
```

Open [the delivery example](http://127.0.0.1:8098/app#/traces/delivery-check)
and expand the trace tools and the evaluation panel. Choose **No tools**
and enter `{"status":"delivered"}` in **Required JSON fields**. Both answers
pass and the replay costs less. Change the expected status to `pending`
and evaluate again. Both fail. Stop the example with Ctrl+C.

## What the results mean

- A step passes if its response passes every supplied check. Failed and
  explicitly truncated responses fail the checks. A missing legacy status
  is accepted when there is no failure signal.
- Quality is the fraction of individual checks that pass. A step with
  three checks contributes three observations to quality and one to task
  success. The result measures only the criteria supplied.
- Tool selection accuracy compares expected and observed names, including
  repetitions. Order does not affect this check. The report separately
  compares sequence and parsed JSON arguments to the original.
- Evaluated cost sums only the steps you selected. Each side needs a known
  cost for every selected step to show its total. A missing price suppresses
  the savings calculation. An explicit zero is a known cost.
- A trial recommendation requires a complete batch of known size, a positive
  expectation for every step, all replay checks passing, a different model
  or provider, and lower recorded cost. A missing result, erased step,
  unknown charge or incomplete response prevents a trial recommendation.
  Older jobs with no original step count can still be inspected and scored.
  No setting is changed automatically.

The basic report still compares the set of tool names and whether a reply
was produced. Text overlap counts shared case-folded word and punctuation
tokens, including repetitions, divided by the average token count of both
responses. It measures wording, so identical overlap can hide different
meanings. Use checks drawn from the actual task and validate any proposed
switch on a representative sample.

## API

A viewer with access to the original group and any explicit project filing of
the replay can send `POST /api/replay/jobs/{job_id}/evaluate` with the original
action IDs from the saved job.

```json
{
  "checks": [
    {
      "action_id": "delivery-original",
      "contains": "delivered",
      "expected_tools": [],
      "expected_json": {"status": "delivered"}
    }
  ]
}
```

Each action ID must occur once and have a retained replay result. Checks
use the full stored content, including text beyond the preview. Text uses
a literal case-insensitive substring. JSON objects may contain extra keys.
Arrays must have the expected length and order. An omitted tool check
ignores tools. An empty list requires an answer without tools.

The response includes per-step check outcomes, passed-step counts, quality,
tool accuracy counts, compared costs, savings, a recommendation and its
reason. The server does not save expectations or include copies of the
response bodies in the evaluation result.
