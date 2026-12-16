# Compare models on a trace or run

Open **Traces** or **Runs**, select the work you care about and choose
**Compare models**. If a saved comparison exists, it opens immediately.
The report shows the request, recorded cost, mean latency per replayed call
and both outputs for each step. Changed text is highlighted. Tool names,
order and arguments are compared separately. You can also open the saved
comparison from a batch replay trace.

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

Use `GET /api/replay/preview` with either `session_id` or `run_id` and
optional `model` and `provider` for eligibility and cost. Pass the returned
`selection` with the batch request to reject a changed set of inputs (409).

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

For the reference check, send `{"action_id":"delivery-original","reference":true}`
as a rule by itself. Each action ID must occur once and have a retained replay result. Checks
use the full stored content, including text beyond the preview. Text uses
a literal case-insensitive substring. JSON objects may contain extra keys.
Arrays must have the expected length and order. An omitted tool check
ignores tools. An empty list requires an answer without tools.

The response includes per-step check outcomes, passed-step counts, quality,
tool accuracy counts, compared costs, savings, a recommendation and its
reason. The server does not save expectations or include copies of the
response bodies in the evaluation result.
