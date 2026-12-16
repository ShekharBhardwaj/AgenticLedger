# Evaluation datasets

Use an evaluation dataset to record what a correct response should do. Each
case has a source, checks, an optional review note and a review status. A
recorded answer is a reference until a reviewer sets and verifies an
expectation. Both models can fail the same check.

## Try a verified comparison

Start the [offline support desk demo](replay-evaluation.md#try-the-support-desk-demo).
All model calls, reviewers, prices and orders in this demo are simulated.

1. Open **Evaluations → Return window**. The first case requires a
   `lookup_order` tool request. Select case 2. The policy grants 30 days
   and delivery was 12 days ago, so the answer should include **18 days left**.
2. Choose **Open trace → Compare models → Check against dataset**.
   With **demo-fast**, open **Step results**. The lookup passes, but the
   answer says 2 days. The cheaper model passes only one of two steps.
3. Choose **demo-balanced** under **Saved replay** and check against the
   same dataset again. Both steps pass. Neither action contacts a model,
   runs a tool or changes routing.

## Build your own

1. In **Traces**, open a trace and choose **Add to dataset**. Select one
   or more calls. OpenAI and Anthropic originals with stored messages
   qualify. Replay copies and token-counting calls are excluded.
2. Name the dataset and add tags, or append to a dataset in the same project.
   New cases start unverified. Duplicates are skipped when appending.
3. Review the request and answer alongside independent evidence.
   Choose a distinctive phrase for flexible wording, or match the full
   answer for stricter checks. Full JSON answers ignore key order and
   formatting. To require only particular fields, use **Tools and structured
   fields**. A phrase can also occur in a denial or a longer number.
   Use structured fields or exact answers when those differences matter.
4. For a tool step, leave the answer blank and require the specific tool
   names. The check counts duplicates and ignores order. It does not
   validate arguments or execute tools. Requiring no tools on its own
   cannot establish a successful outcome.
5. Record how you know. Business rules, confirmed outcomes and external
   validation require an evidence note. These are reviewer declarations.
   The ledger does not contact an external validator. **Copy answer for
   review** fills the editor without granting approval.
6. **Save draft** removes approval. **Verify and save** records the current
   identity and time. With open access or a shared key the identity represents
   that access method. Use individual accounts for attributable reviews.
7. Open **Compare models** on a trace or run containing those calls. The
   dataset picker shows matching latest versions with verified cases.
   Each evaluation uses the selected version and only matching, completed
   steps. Full replay coverage is required for a trial recommendation.

## Replay a dataset

Open **Evaluations**, choose a dataset and version, then select **Replay
dataset**. Editors and admins with full capture and a configured replay
destination can choose one model and **Review cost**. Check the destination,
number of inputs and exclusions. Estimates use historical tokens. An
unavailable estimate does not mean the replay is free.

**Run dataset replay** sends each verified linked request to that provider
in dataset order. A real provider may charge for every request. Each step
uses its own recorded conversation, including any tool results. Tools never
run. Unverified cases and standalone questions are skipped. An expired
source blocks the version until you save a new version.

Cancel to stop unsent requests. An in-flight request may still finish and
incur charges. Failed or interrupted calls are never retried automatically.
Open a saved replay to see the original and candidate scored against that
version's checks and thresholds. The report is rebuilt from retained calls,
including after a restart. Missing results prevent a trial recommendation.
No replay changes traffic routing.

[Try three support cases across separate traces](replay-evaluation.md#replay-three-support-cases).

## Compare multiple models

In **Replay dataset**, select a model, then **+ Add model**. Choose two
to four distinct model and provider pairs. **Review cost** shows each
destination, its estimate, the combined estimate and total requests.
If a price is missing, the total is unknown. With real providers, each
model receives the recorded conversations and can incur charges.

**Run 2 models** starts two independent jobs. Each uses the same verified
cases and version. Cancel one model to stop its pending calls while others
continue. If a connection drops, check **Saved replay** before submitting
again. The proxy runs up to four dataset calls concurrently per process.

The comparison waits for all jobs to finish. It shows case success, check
quality, tool accuracy, cost, cost per pass, P95 latency and savings against
the original. Use **Open report** to see individual failures. A trial requires
complete results, every required check, all configured thresholds and a
lower recorded cost. Among eligible trials, the lowest cost per passed case
wins. Exact ties are shown together. Incomplete candidates show coverage
without projecting partial savings. Nothing changes model settings.

Use **Saved replay** to reopen a group. **Compare saved models** selects
the latest replay for each of up to four recent model and provider pairs.
Expand **Choose saved replays** to select different attempts from that
version. This also works with previously saved single-model jobs and
requires no provider requests.

[Try the two-model demo](replay-evaluation.md#compare-two-models-together).

## Review meaning

Use the optional `rubric` field for grading guidance. Changing the rubric
requires new verification. [Review a replayed answer](answer-reviews.md)
to compare human decisions, judge verdicts and semantic similarity. The
original verified checks continue to control release decisions.

## Check a release

Mark a linked case **Critical case** to block releases whenever it fails.
The API accepts a boolean `critical` flag on linked cases. Save and verify
the new version. Use **Replay dataset → Check for regressions** on saved
jobs or [check fresh outputs in CI](regression-testing.md).

## Decide when to trial a replay

Use **Set replay thresholds** on a dataset to save limits for quality,
cost, latency and sample size. The [threshold guide](replay-evaluation.md#set-acceptance-thresholds)
walks through a replay that passes every correctness check and misses a
latency target. Each version keeps its own thresholds, including on export
and import. When updating a dataset via API, omit `thresholds` to preserve
the current limits or send `{}` to clear them.

## Versioning and data handling

- Each save creates a snapshot. Select an older version to inspect or
  export it. Concurrent edits to a stale version return a conflict.
  Changing an expectation, input, source or note requires fresh review.
- Viewers can read and export authorized versions. Editors and admins can
  create, verify, import and delete datasets. Saving requires full capture.
  Access follows the dataset project and current project visibility of its
  linked calls across versions.
- Linked cases store call IDs. Deleting or expiring a call removes its cases
  from **every** version. The version retains its original count. Save a new
  version before evaluating remaining cases. Deleting a dataset removes all
  versions and leaves the source calls in place.
- **New dataset** creates a standalone question. Standalone cases are
  available for review and export. They have no linked replay to score.
  Standalone content, names and tags persist until the dataset is deleted.
- Built-in and configured redaction patterns apply to entered text. They
  cannot detect all sensitive values. Keep identifiers, notes, tags and
  expectations free of private information. Check files before sharing.
  Exports omit review identities, approval and raw linked messages. They
  include user-entered expectations and notes. Linked IDs must resolve on
  the importing ledger. Every import creates an unverified copy.
- The limits are 1,000 cases, 20 tags and 4 MiB per write request.

## API

| Request | Purpose |
| --- | --- |
| `GET /api/datasets` | List visible latest versions. |
| `POST /api/datasets` | Create with `name`, optional `tags` and `project`, and `cases`. |
| `GET /api/datasets/{id}?version=2` | Read a snapshot. Omit the version for the latest. |
| `PUT /api/datasets/{id}` | Save all cases with the current `version` and dataset details. |
| `DELETE /api/datasets/{id}?version=2` | Delete all versions if 2 is current. |
| `GET /api/datasets/{id}/export?version=2` | Download the interchange document. |
| `POST /api/datasets/import` | Import a document with `format` set to `agenticledger.dataset.v1`. |
| `POST /api/datasets/matches` | Find latest verified datasets for an `action_ids` array. |
| `GET /api/replay/preview?dataset_id=ID&version=1&model=MODEL&provider=openai` | Review eligible cases, exclusions, destination and estimated cost. |
| `POST /api/replay/batch` | Send the same `dataset_id`, integer `version`, `model`, `provider` and the preview's `selection` to start one job. |
| `POST /api/replay/compare/preview` | Send `dataset_id`, integer `version` and `candidates`, an array of two to four objects with `model` and optional `provider`. |
| `POST /api/replay/compare` | Submit the reviewed preview including its single-use `selection`. Returns `comparison_id` and `jobs` in candidate order. |
| `POST /api/replay/compare/results` | Send `dataset_id`, integer `version` and two to four `job_ids`. Poll until `status` is `done`. The `best_job_ids` array is empty if no model qualifies. |
| `GET /api/replay/jobs?scope=dataset&ref_id=ID&version=1` | List saved and running jobs for the selected version. |
| `GET /api/replay/jobs/{job_id}` | Poll progress. Completed dataset reports include `evaluation` or an `evaluation_error` when grading is unavailable. |
| `POST /api/replay/jobs/{job_id}/cancel` | Stop the remaining steps in an active dataset replay. |
| `POST /api/replay/jobs/{job_id}/evaluate` | Send `dataset_id` and integer `version` together to pin a review. |

The dataset preview returns a single-use confirmation tied to the caller,
version, calls, destination, model and estimate. It lasts up to ten minutes.
Each proxy process keeps the latest 256 pending confirmations in memory.
Use the same process for preview, dispatch, progress and cancellation.
After a restart, a fleet stop or a stale confirmation, review the cost again.

A case has either an `action_id` or standalone `input`. Supported checks are
`contains`, `excludes`, `exact`, `expected_tools`, `expected_arguments` and
`expected_json`. Sources are
`human`, `business_rule`, `outcome`, `external` and `import`. Send
`verify: true` to approve or `verify: false` to revoke. Omit it to preserve
an unchanged review. The server supplies the reviewer and timestamp.
