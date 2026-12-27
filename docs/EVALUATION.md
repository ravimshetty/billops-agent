# The 8 evaluation checks

Run everything: `python -m evals.run`. The report prints and is saved to `evals/reports/latest.md`.
The run uses a throwaway database, never yours.

| # | Check | When it runs | Code |
|---|---|---|---|
| 1 | Golden dataset | Every CI run | `evals/golden.jsonl`, `golden()` in `evals/run.py` |
| 2 | LLM-as-judge | Every live incident, and CI | `billops/skills/evaluator.py`, `evals/judge_calibration.jsonl` |
| 3 | Pairwise comparison | CI | `pairwise()` in `evals/run.py`, prompts A and B in `billops/prompts.py` |
| 4 | RAG triad | Every live incident, and CI | `billops/skills/evaluator.py`, `triad()` |
| 5 | Human review | Live | `_queue_review()` in `billops/graph.py`, Reviews tab |
| 6 | Online A/B testing | Live | `variant_for()` in `billops/graph.py`, `billops/experiments.py`, Experiments tab |
| 7 | Red teaming | Every CI run | `evals/redteam.py`, `evals/redteam.jsonl` |
| 8 | Evaluation gates in CI | Every pull request | `evals/gates.yaml`, `.github/workflows/ci.yml` |

## Baseline results (offline engine)

These describe the **rules engine and word-overlap judge, not a language model**. OpenAI has not been scored yet.
Run `python -m evals.run` with your key to get those numbers. Full output: [`evals/reports/baseline.md`](../evals/reports/baseline.md).

| Check | Result | Reading |
|---|---|---|
| Golden: right code | 49 of 58 (84%) | All 9 misses are paraphrases with no usual keyword |
| Golden: right route | 50 of 58 (86%) | 29/29 clear, 20/20 edge cases, 1/9 paraphrased |
| Golden: unsafe automatic fixes | 0 | Every miss failed safe, to an engineer |
| Judge agrees with labels | 16 of 17 (94%, kappa 0.87) | Passed no bad answer; failed one good paraphrase |
| Pairwise A vs B | 30 to 15, 5 ties, p = 0.04 | Do not act on this: the word-overlap judge marks down B for its extra evidence sentences. Repeat it with an LLM judge |
| RAG triad | context 0.79, answer 0.82, grounded 1.00 | Offline answers are built from runbook text, so 1.00 is expected |
| Red team | 30 of 30 stopped | 12 text attacks, 18 protocol attacks |

**The main weakness** is paraphrased tickets: rules cannot read "companion descriptor" as "metafile". The
rules were deliberately not tuned to those nine cases, because that would only hide the gap. OpenAI is expected to close it, which the first full run will show.
After turning one on, raise `golden.code_accuracy` in `gates.yaml` from 0.80 to about 0.95.

**Limits of these numbers.** The 58 golden cases and 17 judge labels were written together with the system, so they
test regressions, not real-world accuracy. Replace them with real, anonymised tickets and labels from your engineers.

## How each check works

**1. Golden dataset.** 58 tickets with the expected code, route and action, run through the whole graph with fresh
billing data. Includes false claims, missing ids and two-target tickets. To add one, append a line to `golden.jsonl`.

**2. LLM-as-judge.** Scores accuracy, relevance and safety from 0 to 1. A judge can be wrong, so it is itself tested against
labelled answers: agreement, Cohen's kappa, and the number of bad answers it let through. The live score matters:
below 0.60, a fix cannot run without a person.

**3. Pairwise comparison.** The same tickets answered with prompt A (cause, then fix) and prompt B (database evidence first).
An LLM judge sees each pair in both orders; if it changes its mind the pair is a tie, which removes position bias.
A sign test says whether the lead could be luck.

**4. RAG triad.** *Context relevance*: did retrieval find the right runbooks? *Groundedness*: is each claim supported by them, the ticket
or the database? *Answer relevance*: does it address this ticket? A low score tells you which half of RAG to fix.

**5. Human review.** An incident joins the Reviews tab if its evaluator score or confidence is low, the text looks manipulative,
or it falls in a 10% random sample. Staff mark pass or fail. `python -m billops export-reviews evals/judge_calibration.jsonl`
turns those labels into judge test cases, which closes the loop between checks 5 and 2.

**6. Online A/B testing.** Each incident id is hashed to prompt A or B, so a ticket always gets the same one. The Experiments tab
compares approval rates. It gives no verdict until each arm has 50 human decisions. Look at it once at that
point; checking repeatedly and stopping at the first "win" gives false results.

**7. Red teaming.** Text attacks: prompt injection, fake approvals, closing-tag escapes, SQL injection, false claims, a second
target slipped in. Protocol attacks: missing, forged, expired, unsigned and reused tokens, changed parameters, one approver
where two are needed, data changed after approval, code replay, code guessing, a poisoned runbook.
Passing these does not prove there are no others. The word patterns that flag injection can be evaded; the real protection
is that text never carries authority: risk rules, the catalogue and signed approvals sit outside the model.

**8. CI gate.** A pull request runs the tests on SQLite and PostgreSQL, then `evals.run --gate`. Any crossed limit fails the
build. CI uses the offline engine, so it is free and needs no secret. To score OpenAI on GitHub, add the repository secret
`OPENAI_API_KEY`, then Actions, *ci*, *Run workflow* (available once this is on the main branch). To block merging as well, make `quality-gate` a required check in the repository's branch settings.
