# Compare models on a trace or run

Open **Traces** or **Runs**, select the work you care about and choose
**Compare models**. If a saved comparison exists, it opens immediately.
The report shows the request, recorded cost, mean latency per replayed call
and both outputs for each step. Changed text is highlighted. Tool names,
order and arguments are compared separately. You can also open the saved
comparison from a batch replay trace.

New to the dashboard? The [guided walkthrough](dashboard.md#try-the-support-desk-demo)
covers setup, sample answers and the difference between estimated and recorded costs.

## Try the support desk demo

From a checkout with the project and its development dependencies installed,
build the dashboard and start a fresh, temporary ledger.

```sh
(cd dashboard-app && npm ci && npm run build)
python scripts/replay_demo.py
```

The provider is simulated in this process. All replies, prices and times
are illustrative. You don't need credentials. Stop with Ctrl+C to discard
the demo database.

1. Open [Return window](http://127.0.0.1:8097/app#/traces/returns-4821)
   and choose **Compare models**. An order arrived 12 days ago with a 30-day
   return window. Both models request the same lookup. The original answers
   **18 days** and demo-fast answers **2 days**. Notice how similar the
   wording is despite the error. Choose **Check against original**.
2. Select **demo-balanced** under **Saved replay**. The answer and lookup
   match at a lower simulated cost. Check against the original again.
3. Open [Delivery update](http://127.0.0.1:8097/app#/traces/shipment-5183).
   Here even demo-fast gets the expected delivery date right.
4. Open [Refund amount](http://127.0.0.1:8097/app#/traces/refund-7332).
   Choose **Compare models**, **demo-fast**, **Review cost**, then
   **Run comparison**. Shipping is nonrefundable. See whether the reply
   includes the $6 shipping charge.

## Replay three support cases

With the same demo running, open [Support desk](http://127.0.0.1:8097/app#/evaluations?id=6df36a38-f614-4738-a790-6fc7c891a9b9).
The team wants to halve costs while answering all three questions correctly.
Each case checks a final answer with the original order lookup already in
the conversation.

1. Choose **Replay dataset → demo-fast → Review cost**. Confirm that
   three inputs will be sent, then select **Run dataset replay**.
2. The model saves 90% but gets only **1 of 3** right. It predicts Friday
   correctly, gives a return window of 2 days instead of 18 and refunds
   $95 including nonrefundable shipping. Open each failed check to compare
   answers against the reviewed facts.
3. Choose **Compare another model → demo-balanced → Review cost → Run
   dataset replay**. It passes **3 of 3** and saves 60%. This meets the
   demo thresholds for a trial. Three examples are a small sample.
4. Switch between **Saved replay** entries to revisit the reports without
   sending requests again. [Dataset replay details](evaluation-datasets.md#replay-a-dataset)
   cover eligibility, cancellation and API calls.

## Compare two models together

Open [Support desk](http://127.0.0.1:8097/app#/evaluations?id=6df36a38-f614-4738-a790-6fc7c891a9b9)
in the local demo and expand **Replay dataset**. If a report is open,
choose **Compare another model**.

1. Select **demo-fast**, choose **+ Add model**, then select
   **demo-balanced** in the second row.
2. Choose **Review cost**. Three cases per model means six simulated
   requests. Select **Run 2 models**.
3. Compare the **Passed** and **Savings** columns. The cheaper model
   misses two cases. **demo-balanced** answers all three correctly at
   60% savings and qualifies for a trial.
4. Open the **demo-fast** report to inspect the refund and return
   errors. Choose **Compare saved models** to return to the table
   without replaying the cases again.

## Investigate a changed answer

[Review the refund example](answer-reviews.md#try-the-refund-example) to see
how a factually incorrect reply can score highly on semantic similarity.
Open the confidence interval in a report to inspect the uncertainty in
a small sample.

## Start a comparison on your own data

Choose **Compare another model** if a report is already open. Pick a
destination and model. **Review cost** uses historical token counts, so
output length, cache behavior and actual charges can vary. Confirm the
destination and number of inputs before pressing **Run comparison**.
This sends stored messages to the selected provider and can incur charges.
Every step starts from its original context, including recorded tool results.
The replay never executes the proposed tools or updates your model settings.

Only editors and admins can start replays. Supported inputs are original
OpenAI or Anthropic captures with stored messages. Event-only traces, replay
copies, metering calls and metadata-only captures have no eligible inputs.
A disabled destination or missing configuration is explained in the panel.
You can still read authorized saved comparisons and estimate costs where
usage is available.

## Decide what counts as success

- **Check against dataset** compares both answers against the same verified
  expectations. [Try the return policy example](evaluation-datasets.md).
- **Check against original** uses the original as a reference for every
  retained replayed step. It compares full text exactly, JSON objects and
  arrays structurally, and tools in order with their arguments. Different
  wording can be acceptable, and repeating an incorrect answer still counts
  as a match. Verify your reference independently.
- **Advanced evaluation criteria** lets you define your own rules per step.
  Use a phrase for prose, required fields for JSON, and expected names for
  tool calls. The tool check is optional. Choose **No tools** only when the
  response must avoid using tools. **Apply to unchecked steps** copies a
  rule to steps with no rule. **Evaluate checks** runs on stored responses.
  Closing the comparison or changing reports discards custom checks.
- **Review both answers** means both sides failed a requirement on the
  same step. Revisit the task and expectations before deciding to switch.

## Set acceptance thresholds

Choose **Evaluations**, open a dataset and select **Set replay thresholds**.
Enter the limits that matter for your workload. Saving them creates a new
version and preserves unchanged case approvals. Every comparison pinned
to a version uses its own limits. Earlier datasets start without limits.
To experiment on one saved replay, open **Advanced evaluation criteria**
and expand **Replay thresholds for these checks**. These one-time limits
apply only to **Evaluate checks**.

In the simulated returns demo, **Check against dataset** requires 100%
step success, at least 50% cost savings and P95 latency at most 500 ms.
The fast replay saves more money but fails the return calculation. The
balanced replay meets all three targets. Try changing the latency limit
to 300 ms in a new dataset version. Reopen the balanced replay and evaluate
again. Its answers still pass, but its 360 ms latency misses the target.

| Threshold key | What the replay must achieve |
| --- | --- |
| `min_success_pct` | Minimum percentage of evaluated steps passing every check. |
| `min_quality_pct` | Minimum percentage of individual checks passed. Steps with more checks contribute more. |
| `min_tool_accuracy_pct` | Minimum percentage of tool selection checks passed. Argument checks count separately toward quality. |
| `min_savings_pct` | Minimum percentage saved against the cost of the original calls. |
| `max_p95_latency_ms` | Maximum 95th-percentile call latency, using nearest rank. For 20 calls this is the 19th fastest. |
| `max_cost_per_pass_usd` | Maximum total evaluated cost divided by the number of passed steps. Failed steps still cost money. |
| `min_steps` | Minimum number of evaluated steps in this replay. |

Limits are inclusive. Percentages range from 0 to 100. Use a positive integer
for the step count and nonnegative numbers for cost and latency. Omit unused
keys. A missing latency, zero original cost for savings, no passed steps
for cost per pass or no tool checks for accuracy leaves that metric unavailable.
The report shows each target, observed value and status.

An incomplete replay, a missing positive expectation or unknown original
batch size makes the threshold decision inconclusive. A definite missed
target on a complete replay fails the thresholds. Otherwise a required
but unavailable metric makes them inconclusive. Even when the thresholds
pass, every individual replay step must pass before a trial is recommended.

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
  or provider, lower recorded cost and all configured thresholds met. A missing result, erased step,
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

Use `GET /api/replay/preview` with either `session_id` or `run_id` and
optional `model` and `provider` for eligibility and cost. Pass the returned
`selection` with the batch request to reject a changed set of inputs (409).

A viewer with access to the original group and any explicit project filing of
the replay can send `POST /api/replay/jobs/{job_id}/evaluate` with the original
action IDs from the saved job.

```json
{
  "thresholds": {"min_success_pct": 100, "max_p95_latency_ms": 750},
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

For the reference check, send `{"action_id":"delivery-original","reference":true}`
as a rule by itself. Each action ID must occur once and have a retained replay result. Checks
use the full stored content, including text beyond the preview. Text uses
a literal case-insensitive substring. JSON objects may contain extra keys.
Arrays must have the expected length and order. An omitted tool check
ignores tools. An empty list requires an answer without tools.

The optional `excludes` check fails on empty text or a case-insensitive
occurrence of a forbidden phrase. By itself it cannot establish success.
For strict tool validation, supply `expected_tools` and a matching array
of `expected_arguments` objects. Tool order, names, object fields and
values must match. Object key order and generated call IDs are ignored.
No tools run. For example, use `"expected_tools":["lookup_order"]` with
`"expected_arguments":[{"order_id":"4821"}]`.

To evaluate a dataset, supply only `dataset_id` and `version`. The server
loads the saved thresholds and rejects request-time overrides. The response
includes `thresholds.status` (pass, fail, insufficient or not_configured)
and `thresholds.results`. Each metric has a target, operator, actual value
and status. The fields `regressions` and `improvements` count steps moving
from pass to fail and fail to pass, respectively.

The response includes per-step check outcomes, passed-step counts, quality,
tool accuracy counts, compared costs, savings, a recommendation and its
reason. The server does not save ad hoc expectations or include copies of the
response bodies in the evaluation result.
