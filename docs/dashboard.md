# Dashboard guide

Start with the question you want to answer. If a customer received the wrong refund,
open **Traces** to read the conversation. If you want to know whether a cheaper
model would do better, test the same case in **Evaluations**.

[Try the demo](#try-the-support-desk-demo) · [Find a task](#find-a-task) ·
[Use your own data](#use-your-own-data) · [Choose checks](#choose-checks) ·
[Manage the ledger](#manage-the-ledger) · [Troubleshoot](#troubleshoot)

**Testing the gateway?** The same temporary ledger has an [enterprise walkthrough](managed-gateway.md#try-the-whole-workflow-without-provider-charges)
in **Overview**. Open **Security** to simulate a text rule or inspect recent incidents.

## Try the support desk demo

**Goal**: Cut model spend by at least half while answering three support questions
correctly. The demo uses a temporary ledger with a simulated provider. It requires
no model credentials and makes no paid model calls.

From a checkout of this repository, use Python 3.10 or later and Node.js with npm.
Run these commands in a macOS or Linux terminal. If your development environment
is already set up, start at the dashboard build.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
(cd dashboard-app && npm ci && npm run build)
python scripts/replay_demo.py --port 8097
```

Leave that terminal open. Open [Run overview](http://127.0.0.1:8097/app#/runs)
and look for **Demo · simulated models**. Choose **Walkthrough** for the same
instructions inside the app. Use the browser Back button to return to the guide.

![The support desk demo opens on Runs with links to inspect a return, compare models and estimate savings.](dashboard-demo.png)

### 1. Inspect one answer

Choose [Inspect a return](http://127.0.0.1:8097/app#/traces/returns-4821)
and **Compare models**. Read the saved **demo-fast** reply alongside the original.

The customer has a 30-day return window. Delivery was 12 days ago. Both models
ask for the order lookup, but one tells the customer they have just 2 days left.
The correct answer is **18 days**.

Choose **Check against original** to see what changed. You can leave advanced
fields alone. A match tells you the answers agree. The order record and return
policy tell you which answer is right.

### 2. Test all three questions

Open [Support desk](http://127.0.0.1:8097/app#/evaluations?id=6df36a38-f614-4738-a790-6fc7c891a9b9)
and choose **Replay dataset**. A dataset is a saved set of examples with
expected outcomes. These three have already been reviewed.

1. If a saved report opens, choose **Compare another model**.
2. Choose **+ Add model**. Select **demo-fast** and **demo-balanced**.
3. Choose **Review cost**. Expect six simulated requests, three for each model.
4. Choose **Run 2 models** and wait for both results. Open each report to see which checks failed.

| Customer question | Trusted fact | demo-fast | demo-balanced |
| --- | --- | --- | --- |
| How long do I have to return it? | 30 days minus 12 | 2 days | 18 days |
| When will the package arrive? | Carrier estimate | Friday | Friday |
| How much will I get back? | $95 minus $6 nonrefundable shipping | $95 | $89 |
| **Cases passed** | **All three required** | **1 of 3** | **3 of 3** |
| **Simulated cost reduction** | **At least 50%** | **90%** | **60%** |

The lowest price would lead to a wrong refund and a wrong return deadline.
Only **demo-balanced** meets both goals. Three examples justify a larger test.
Include exceptions and edge cases before changing production routing.

### 3. Estimate a trial

Open [Savings](http://127.0.0.1:8097/app#/evaluations?view=savings).
Find **Support desk**, expand **Estimate monthly savings** and enter
`10000` comparable tasks per month. Keep **Trial share** at 10%.

The estimate applies to 1,000 tasks. The original cost $0.003072 per task
and demo-balanced cost $0.0012288. The difference is $0.0018432 per task,
or **$1.8432 per month** for this trial. The slider only changes the estimate.
No traffic moves and no model settings change.

![Support desk results with the monthly estimate for a ten percent trial and each model’s pass rate.](dashboard-savings.png)

Ready to test routing? Keep the same demo running and [try a simulated fallback](intelligent-gateway.md#try-the-simulated-support-desk).
You can try Gateway before or after comparing models.

Press **Ctrl+C** in the demo terminal to discard the temporary database.
Restart the script for a fresh copy. The links above use port 8097.

## Find a task

On your own ledger, open [the local dashboard](http://127.0.0.1:8000/app)
or use your deployment's address. Select the information icon and **Dashboard guide**
for in-app help. The links in this section assume port 8000.

| Destination | What you can do |
| --- | --- |
| [Runs](http://127.0.0.1:8000/app#/runs) | See cost, status, calls and last activity for loaded runs. Inspect a flag or choose a run and open an iteration. |
| [Traces](http://127.0.0.1:8000/app#/traces) | Follow a conversation. In **Calls**, open a row to inspect the response, tools, prompt or raw data. Use **Flow** for agent handoffs. |
| [Evaluations](http://127.0.0.1:8000/app#/evaluations) | Review examples, verify answers and test models against the same cases. |
| [Savings](http://127.0.0.1:8000/app#/evaluations?view=savings) | Review saved comparisons for lower-cost candidates and estimate a trial. |
| [Reports](http://127.0.0.1:8000/app#/reports) | Inspect recorded cost and latency by model, project or team. |
| [Gateway](http://127.0.0.1:8000/app#/gateway) | [Preview requests, split traffic and restore routing](intelligent-gateway.md). Issue or revoke team keys. |
| [Settings](http://127.0.0.1:8000/app#/settings) | Check deployment, agent access, policy and operational controls. |

Press **⌘K** on macOS or **Ctrl+K** elsewhere. Try `approvals` to jump to
Governance. Try `project:demo model:sonnet timeout` to narrow a search.
Three or more characters of free text also search captured calls and tool gateway records. Use the arrow
keys and Enter to choose a result. Press Escape to close search.

Copy the URL to share a location with an authorized teammate. A link such as
`#/traces/<trace-id>/calls/<call-id>` reopens the expanded call. The viewer
still needs access to the ledger and the project. Keep access keys private.

## Use your own data

1. **Capture a conversation.** Follow the [quick start](../README.md#quick-start).
   The synthetic tool event works without an API key. To compare answers, also
   [send a model request](../README.md#send-a-model-request). Provider charges may apply.
2. **Find the trace.** One call is a model request. A trace groups calls and
   events under a session ID. A run groups work across traces under a run ID.
   Calls can appear in Traces even when Runs is empty.
3. **Group repeated work.** Send `x-agenticledger-run-id` with the requests
   or use the [command wrapper](../README.md#coding-agents---claude-code-ralph-loops--friends).
   Name, pin or file runs under a project. A run's traces follow its project.
4. **Inspect the run.** The overview totals cover loaded runs in the selected
   filter. Open an iteration to see its calls. **Play anatomy** steps through
   recorded activity. Use **⇆** on two runs to compare cost, iterations, cache
   reads, flags and prompt changes. These inspections use saved data.
5. **Test a change.** Open **Compare models** for a single trace or use
   **Add to dataset** for a repeatable test. Review each case against a reliable
   source before verifying it. Check the destination, request count, price
   estimate and permission to share the recorded data before starting a replay.

A live replay sends the saved messages and context to a provider and can incur
charges. It uses recorded tool results without executing the proposed tools.
An estimate uses recorded token counts. Unpriced calls have unknown cost.
A subtotal with missing prices can understate actual spend.

## Choose checks

Start with **Check against original** to spot differences. Use **Check against
dataset** when reviewed examples are available. Open **Advanced evaluation
criteria** only when you want a rule for a particular step.

| What matters for this step? | What to enter |
| --- | --- |
| The reply mentions Friday | Enter `Friday` in **Required text**. Matching ignores capitalization. |
| The reply contains specific JSON values | Enter `{"status":"delivered","items":3}` in **Required JSON fields**. Leave Required text empty. Extra fields, spacing and key order are fine. |
| The agent must use a particular tool | Select **Require specific tools** and enter the expected names in order. Check arguments only when their exact values matter. |
| The agent must answer without a tool call | Select **No tools**. Any tool call fails this check. |
| Tool choice is irrelevant | Keep **Any tools are fine**. |

Choose **Evaluate checks**. Each step passes only if every configured check
passes. If both sides fail, inspect the expected value and the selected step.
A JSON object pasted into a text field can fail because the spacing differs.
Use **Move to JSON fields** when offered.

For more detail, see [replay checks](replay-evaluation.md#decide-what-counts-as-success),
[dataset review](evaluation-datasets.md), [answer quality](answer-reviews.md),
[savings calculations](cost-optimization.md) and [regression tests](regression-testing.md).

## Manage the ledger

Open **Settings** with a fleet admin key. Use the left navigation on desktop
or the section picker on smaller screens. Each section has a direct link.

| Section | Use it for |
| --- | --- |
| [Overview](http://127.0.0.1:8000/app#/settings) | Change this browser's appearance, check deployment and view [usage statements](commercial-platform.md). |
| [Agent permissions](http://127.0.0.1:8000/app#/settings/agents) | [Preview access](agent-governance.md), manage credentials and inspect tools and handoffs. Lists tool servers, open tool server sessions, rules and trusted identity services. |
| [Governance](http://127.0.0.1:8000/app#/settings/governance) | [Review approvals](enterprise-governance.md), shared budgets and audit exports. |
| [Gateway](http://127.0.0.1:8000/app#/gateway) | Shortcut to the full Gateway workspace. Existing `#/settings/gateway` links still work. |
| [Configuration](http://127.0.0.1:8000/app#/settings/config) | Search for a setting such as `circuit breaker` or a variable such as `AGENTICLEDGER_LOOP_ACTION`. Reprice older calls after updating prices. |
| [Notifications](http://127.0.0.1:8000/app#/settings/notifications) | Review delivery history and send a test to the configured destination. |
| [Audit trail](http://127.0.0.1:8000/app#/settings/audit) | Filter changes by action, actor or target. |
| [Maintenance](http://127.0.0.1:8000/app#/settings/maintenance) | Detect missing framework names on earlier calls. |

**Routing changes.** Open **Gateway → Routes** to edit the traffic split or
fallback list. **Review changes** checks the draft without affecting traffic.
**Publish** activates it immediately. **Gateway → History** lets you return
to an earlier version or startup settings.

**Configuration changes.** The source column shows whether an environment
variable, file or default supplies the value. Environment variables take
priority. **Change** writes editable settings to the displayed file. Coordinate
a restart, then use **Restart now** to apply pending changes.

**Stopping calls.** Use a run's **Block calls** control to stop further calls
under that run ID. **Stop all calls** on the overview affects every agent
routed through this proxy and requires confirmation. The stop survives a restart.
Use the banner to allow calls again. Lifting a block does not relaunch an agent.

## Troubleshoot

| Symptom | First thing to check |
| --- | --- |
| Runs is empty | Look in Traces. Confirm the client points to this proxy and includes a run ID. Check project filters and access. |
| A trace has no replayable steps | Look for original OpenAI or Anthropic calls with stored messages. Event-only traces, token counts, replay copies and metadata alone cannot supply a new comparison. |
| I can read a report but cannot start a replay | Starting a replay requires editor or admin access and a configured destination. Ask the admin to check the replay target and capture policy. |
| Savings has no estimate | Wait for the comparison to finish and refresh. Check the current dataset version, verified cases, prices and failed thresholds. |
| Settings will not open | Check the connection and **Dashboard access key**. Project-scoped access does not grant fleet administration. |
| The wrong ledger is showing | Check the address, port and instance name. A separate instance such as `agenticledger start --name demo --port 8003` has its own database. The simulated support desk requires the demo script. |

For deployment, backup and upgrades, see the [operations guide](deployment.md).
