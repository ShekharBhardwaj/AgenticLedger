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
| `POST /api/replay/jobs/{job_id}/evaluate` | Send `dataset_id` and integer `version` together to pin a review. |

A case has either an `action_id` or standalone `input`. Supported checks are
`contains`, `excludes`, `exact`, `expected_tools`, `expected_arguments` and
`expected_json`. Sources are
`human`, `business_rule`, `outcome`, `external` and `import`. Send
`verify: true` to approve or `verify: false` to revoke. Omit it to preserve
an unchanged review. The server supplies the reviewer and timestamp.
