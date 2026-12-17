# Cost optimization

Open **Savings** in the top navigation. The page is titled **Cost optimization**.
You can also reach it from **Evaluations** or **Reports**.
The page uses saved results across your visible projects. Opening or refreshing
it makes no provider requests and leaves routing unchanged.

## Try it with the support desk

1. [Run the simulated comparison](replay-evaluation.md#compare-two-models-together)
   for **demo-fast** and **demo-balanced**, then open
   [Cost optimization](http://127.0.0.1:8097/app#/evaluations?view=savings).
2. Find **Support desk**. The original passes all three tasks at $0.003072
   each. **demo-fast** costs 90% less per attempt but only passes the delivery
   question. Select **Open report** for that model to inspect its return
   deadline and refund mistakes.
3. **demo-balanced** passes all three at $0.0012288 per successful task,
   saving 60%. Expand its confidence interval. Three cases leave considerable
   uncertainty. Test more orders, especially exceptions, before a live trial.
4. Expand **Estimate monthly savings**. Enter 10,000 comparable tasks and
   move the trial share from 10% to 100%. The simulated monthly estimate
   changes from about $1.84 to $18.43. These controls stay in your browser.

## Reading the numbers

One task here is one verified, linked call. A multi-step customer request
can contain several calls. Cost per successful task divides the cost of
all evaluated attempts, including failed checks, by the number that passed.
Zero passes gives no rate. Unknown prices remain unknown.

For each current dataset version the report uses the latest visible retained
attempt per model and provider. A failed retry supersedes an earlier success.
A running replay pauses ranking for that dataset. Refresh when it finishes.
Missing source calls, unverified critical cases or a new version require
review or fresh evidence. Drafts and standalone questions do not contribute.

A trial candidate must cover every verified linked case, have complete,
priced responses, pass every required check, meet any configured thresholds
and cost less than the original. Candidates using the same model and provider
as every original call are ineligible. The lowest cost per success wins,
including ties. Optional semantic reviews have no vote in this ranking.

Datasets are ordered by recorded dollar savings on the evaluated sample.
A larger sample can rank higher even if it saves less per call. The monthly
estimate multiplies savings per attempted case by comparable monthly volume
and trial share. It assumes similar inputs, outputs and prices and excludes
changes in retries, tool expenses and other operating costs. Datasets can
share calls, so adding estimates together can double-count savings.

## API

`GET /api/replay/opportunities` requires viewer access and returns a
`datasets` array. Each entry identifies the project, dataset and version,
with `status` of `trial`, `review`, `running` or `unavailable`.
Only trials have dataset-level `savings_usd` and `savings_pct`.
`best_job_ids` identifies the winners among `candidates`. Each candidate
has a `job_id` for the [saved report](evaluation-datasets.md) and metrics
when available. The response excludes prompts, answers and case checks.
Project access applies to both the source dataset and the replay copy.
