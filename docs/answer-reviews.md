# Review meaning and confidence

Use verified checks for release decisions. Use **Review meaning** to
investigate a specific replayed answer. A high similarity score, a human
opinion or a model verdict never overrides a check, changes a recommendation,
runs tools or alters routing. Opening a review and viewing confidence
intervals make no model requests.

## Try the refund example

Start the [local demo](replay-evaluation.md#try-the-support-desk-demo) and
open [Support desk](http://127.0.0.1:8097/app#/evaluations?id=6df36a38-f614-4738-a790-6fc7c891a9b9).
All answers, usage, vectors and verdicts in this demo are simulated.

1. Choose **Replay dataset → demo-fast → Review cost → Run dataset replay**.
   If a comparison is already saved, open the individual demo-fast report.
2. Expand **95% confidence interval**. The model passed one of three cases.
   Three cases provide little precision, even when a model passes all three.
3. On the refund step, select **Review meaning**. The verified refund is
   $89. The candidate includes $6 of nonrefundable shipping. Choose **Mark
   fail** to record a human decision before asking a judge.
4. Select **Judge against rubric → Review additional cost → Run judge**.
   The scripted judge reports **Contradiction**. One agreement out of one
   reviewed answer is too little evidence to validate a judge.
5. Select **Semantic similarity → Review additional cost → Measure
   similarity**. The simulated cosine is about 0.954. Both answers discuss
   the same refund, but the amounts differ. The release remains blocked.
6. Reopen the report and check the receipts. Reopening never bills another
   request. Try **Mark pass** to see a disagreement, then restore **Mark fail**.

## Prepare your own review

Choose a linked dataset case with a text or JSON expectation. Under
**Meaning and grading rubric**, specify which facts, units or conditions
must be preserved and what paraphrases are acceptable. Review any redaction,
then **Verify and save**. Changing or clearing the rubric requires renewed
verification. Rubrics are versioned, limited to 1,600 characters and
included in exports. Imports require fresh verification.

Use a dataset replay from that version. Completed textual answers with
verified expectations are eligible. Tool-only steps continue to use
deterministic tool checks. Editors and admins with full capture can add
reviews. Viewers can inspect reviews within their existing project scope.

- **Human review** records a pass or fail against the answer. Review
  independently before seeing the model's assessment when possible.
  Existing reviews are visible, so this is not a blinded study.
- **Judge against rubric** uses an explicitly configured OpenAI-compatible
  chat or Anthropic Messages replay destination. The judge receives a fixed
  grading instruction, the text or JSON requirements, optional rubric and
  replayed answer. It can return pass, contradiction, omission or uncertain.
  Contradiction and omission count as fail. Unexpected output, refusals,
  tool requests and truncated replies yield no verdict.
- **Semantic similarity** needs an OpenAI-compatible embeddings destination
  and model. One request embeds the expected full text (or required phrase)
  and the replayed answer. Cosine similarity ranges from −1 to 1. It measures
  vector alignment and can miss changed quantities or negations. It has no
  universal pass threshold.

Use a model ID supported by the selected destination. Configure
`AGENTICLEDGER_REPLAY_OPENAI_KEY` and optionally `AGENTICLEDGER_REPLAY_OPENAI_URL`
or their `ANTHROPIC` equivalents. The generic same-provider replay key
alone does not enable these extra requests. Add rates for unpriced models
using [pricing overrides](pricing.md).

## Consent, privacy and costs

Each model review requires a separate single-use confirmation tied to the
reviewer, case, replay, destination, model, payload, estimate and fleet
stop generation. A preview expires after at most ten minutes and is local
to the proxy process. A fleet stop prevents pending dispatch. An in-flight
request can still complete. There are no automatic retries.

The estimate approximates tokens from serialized request size and allows up
to 80 output tokens for the judge. Tokenization and actual charges can vary.
Receipts use reported token counts and configured rates. Missing prices or
usage stay unknown. Check receipts before retrying a failed request. Review
spend is displayed separately from agent spend, replay savings and production
budgets. The estimate is not a spending cap.

Built-in and configured redaction apply before sending review text.
Inspect the displayed content before confirming. Redaction can miss secrets
or change the meaning of a response. Conversation history, private review
notes, tools and identity are omitted. Treat model outputs as untrusted.
The ledger retains the reviewer identity, method, model, destination, time,
costs and result or generic failure. It discards raw judge output and
embedding vectors. Deleting the source, replay result or dataset removes
the corresponding reviews.

## Interpreting confidence

Each complete comparison uses one binary outcome per evaluated case,
regardless of the number of checks. The report shows separate 95%
[Wilson score intervals](https://www.itl.nist.gov/div898/handbook/prc/section2/prc241.htm)
for each success rate. For example, 3/3 has a lower bound of about 44%.
Unknown coverage, incomplete responses or missing positive expectations
suppress the estimates.

The [exact McNemar test](https://www.statsmodels.org/stable/generated/statsmodels.stats.contingency_tables.mcnemar.html)
compares paired outcomes using the cases that changed from pass to fail
or fail to pass. The two-sided p-value uses a binomial null probability
of 1/2 for either direction. No p-value is shown without discordant
pairs or above 10,000 discordant pairs. A large p-value does not establish
equivalence. Results are exploratory and unadjusted across candidates.
Correlated steps and unrepresentative samples limit inference.

Judge agreement compares the latest human decision and latest judge
attempt for each answer within one job, grouped by provider, host and
model. Uncertain or failed attempts are counted separately and excluded
from the denominator. Repeating a rating never increases the sample size.
Inspect disagreements and test representative positive and negative cases
before relying on a judge. Agreement does not prove correctness.

## API

Use the prefix `/api/replay/jobs/{job_id}/reviews` for a finished dataset
job. The original `action_id` identifies a step.

| Request | Purpose |
| --- | --- |
| `GET ?action_id=ID` | Read redacted evidence, destinations, saved reviews, costs and agreement. |
| `POST /human` | Send `action_id` and a `verdict` of `pass` or `fail`. |
| `POST /preview` | Send `action_id`, `method` (`judge` or `similarity`), `provider` and `model`. |
| `POST /run` | Send the same fields and the preview's `selection`. Check the receipt for `error` before interpreting a score. |

The existing evaluation, comparison and regression APIs include
`confidence` for eligible results. Interval bounds are fractions from 0 to 1.
