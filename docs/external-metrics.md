# Internal vs external metrics

Lecturer's A33: internal metrics are heuristics that guide development;
external metrics say whether the system does anything useful for the
person who asked. We report both.

**Internal** (describe the build): new lines of code, tokens in and out,
dollar cost, clock time, crashes, and the scorer's Q (a per-skill number
scaled so a no-effort answer earns the baseline). See
[assessment.md](assessment.md) and `results/report.md`.

**External** (describe what the customer gets): one to three per skill,
listed below. They are measured by `python rig/score.py --external` on the
same held-out test cases as Q, written to `results/external.jsonl`, and
ranked across treatments 1 to 7 with `same` (Cliff's delta, KS, Cohen at
0.35) in `results/report.md`, section "External metrics". No LLM is called:
the 3,660 programs already generated are re-run locally.

A program that crashes or breaks the rules is charged what a **no-effort
stub** earns on the same cases (e.g. "always guess the training mean",
"always say same", "pick row 0"). The stub's value is printed beside every
metric as the floor: a treatment near it is producing rubbish.

| skill | the customer asks | external metric | better | what it means for them |
|---|---|---|---|---|
| remember | short-list the unusually good rows | precision_top10 | higher | of the rows it returned, how many really are in the best 10% of the held-out rows |
| guess | an estimate before measuring | mae | lower | mean gap between guess and truth, in the goal's own units (per domain only) |
| | | hit10 | higher | share of guesses within 10% of the goal's range |
| | | spearman | higher | does it order the rows correctly, so the customer still picks the right one |
| certify | is this difference real or noise | false_alarm | lower | says "different" when both samples came from the same place (A/A) |
| | | miss | lower | says "same" when one sample was shifted by 0.5, 1 or 2 sd |
| flow | approve or reject each row as it arrives | pick_pct | lower | share of the stream that was better than the row it accepted |
| | | top10 | higher | share of streams where it accepted a row in the best 10% |
| blame | which inputs make bad rows bad | improved | higher | share of bad rows helped more by fixing the blamed columns than random ones |
| | | gain | higher | estimated drop in badness when the blamed columns are reset to typical good values |
| justify | how good is this row, and why | pct_err | lower | gap between the percentile it claims and the true one |
| | | within10 | higher | share of claims within 10 percentile points |
| choose | the best row, measuring only 50 | pick_pct | lower | share of the 150-row pool better than its pick |
| | | top5 | higher | share of runs where the pick is in the pool's best 5% |
| | | labels | lower | how much of the 50-label budget it spent |
| fix | a change that rescues a bad row | valid | higher | share of changes that use only allowed columns and values |
| | | helps | higher | share of changes that are allowed and also lower the row's estimated badness |
| spot | which entries look wrong | precision20 | higher | of its 20 suspects, how many were the planted errors |
| | | recall | higher | of the 10 planted errors, how many it caught |
| race | which strategy wins on one budget | pick_pct | lower | share of the pool better than the winner's row |
| | | beat_random | higher | share of runs beating the best of 50 random rows |
| | | valid | higher | share of runs that kept the rules (3+ strategies incl. random, 50 labels) |

MAE is in each domain's goal units, so it is only compared within a
domain; every other metric is a share or a percentile and is also pooled
across the three domains.
