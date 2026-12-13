# Evaluation

Three pieces of evidence were requested. This page says what each one shows, what has been measured, and what has not.

## 1. Each summary number is checked against the database (test)

`tests/test_summary.py` contains an independent number checker. It is separate from the production verifier: it parses numbers on its own and compares each with the database. The tests cover correct summaries (no false alarms), more than twenty deliberate tampering cases (drifted, derived, invented, swapped, wrong status, ghost flags, false "no gaps", flipped direction), retry and fallback behaviour, and the Claude and Gemini request formats with a mocked network. (These unit tests run on a tiny three-meter fixture to stay fast; the evaluation below uses University of Nairobi Towers.) Run:

```
python -m pytest tests/test_summary.py -q
```

## 2. Hallucinated-number rate on 30 held-out days

Run: `python eval/run_hallucination_eval.py` (add `--claude` and/or `--gemini` with the matching API key; `--pause 6` waits between calls on a rate-limited free key). Output: `eval/results/hallucination_report.md` and `.json`, plus a kept run folder (see "What is recorded" below).

To limit real-model API usage, pass `--days 1` for a small check. For example, `python eval/run_hallucination_eval.py --gemini --days 1 --rates 0.2 --seeds 1` evaluates one held-out day instead of 30, so Gemini gets one raw summary and one guarded summary (with possible retries). This is a smoke test, not a statistically representative evaluation. The default remains 30 days.

**Data.** University of Nairobi Towers: 30 meters, each with its own KPLC account, eight months of KPLC bills and 60 days of half-hourly smart-meter readings (2026-09-14 to 2026-11-12), built by `energyaudit/sampledata_uon.py` and imported exactly as `python -m energyaudit demo` does. The data is synthetic; the generator writes `ground_truth_uon.json` listing every planted fault. Each run keeps a copy.

**Held-out days.** The last 30 days of readings: 2026-10-14 to 2026-11-12. In snapshot 10 no verifier rule, threshold or prompt was changed after looking at results on these days. Earlier development used the small three-meter fixture and the earlier Towers days, so treat the held-out label as "not tuned against in this snapshot", not as a blind test.

**Definition.** A figure is any number, time, date, number word or ratio word in a summary. It is unsupported when it does not match the database at the written precision. The rate is unsupported figures divided by all figures.

**What was measured**

| Condition | Result |
|---|---|
| Template writer | 0 of 731 figures unsupported. This is the false-alarm check: the guard accepts correct text. |
| Simulated writer, unchecked | 5.5%, 9.4% and 13.3% of figures unsupported at error rates 0.2, 0.35 and 0.6 (150 summaries each, five seeds pooled). |
| Simulated writer, guarded | 0 unsupported figures published, at all three error rates (150 summaries each). |
| Per-slip detection | Each slip type was caught on every day it applied to (two slip types applied on only 4 and 2 days). |

**What was not measured.** The real Claude hallucination rate. No API key was available in the build environment, so the Claude row reads "not measured". To produce it: set `ANTHROPIC_API_KEY` (or `GEMINI_API_KEY`), run `python eval/run_hallucination_eval.py --claude` (or `--gemini`), and quote the result for the model and date you used.

**How far to trust the simulated rows.** The simulated writer injects the mistakes the verifier was designed to catch, and the verifier was tuned against them. A 100% catch rate is therefore a regression result, not independent validation. Real models make mistakes of their own, so the real rate should be measured before relying on the guard.

The guarded result has a structural reason to be strong: unverified text is never published, and the template fallback copies figures from the database. A published summary with a bad figure can only come from something the verifier fails to detect.

## 3. AI summary compared with a template summary, rated by two readers

This needs real people and a real model. The tooling is built; the study has not been run, and no results exist. Protocol and commands: `docs/READER_STUDY.md`.

## What is recorded (snapshot 10)

Nothing is thrown away any more. Each evaluation run keeps its own folder, `eval/results/runs/<time>_hallucination/` (or `_reader`):

| File | Contents |
|---|---|
| `instance/audit.db` | A normal application database: readings, metrics, flags, plus every summary and every draft (tables `summaries` and `summary_attempts`). Anyone can re-check a number against the readings later. |
| `run_meta.json` | Snapshot number, code version, models, **prompt fingerprint**, attempt limit, fallback setting, held-out period, command-line arguments. |
| `hallucination_results.json`, `hallucination_report.md` | The aggregate result of that run. |
| `export/*.csv` | The four flat tables below. |

`python eval/export_log.py` merges all runs into `eval/results/export/`. The same exporter works on the live application: `python -m energyaudit export-summaries --out DIR` (add `--label` or `--from-day/--to-day` to narrow it).

| CSV | One row per | Use it for |
|---|---|---|
| `summaries.csv` | stored summary (the text finally used) | the text itself, plus headline, overview, flag notes, actions; writer, model, tokens |
| `attempts.csv` | draft, including failed AI drafts and the template fallback | what the model wrote first, what the checker said, retries, latency, errors, prompt fingerprint |
| `figures.csv` | number, time or date the checker examined, per draft | **which** figures were wrong and why: classify the hallucinations by field and kind |
| `conditions.csv` | (run, condition, mode) | the results table: first-draft figure rate, first-draft pass rate, fall-backs, mean attempts, latency, tokens |

**Reading `conditions.csv`.** *First draft* means attempt 1. In `guarded` mode attempt 1 is exactly what a user with no guard would have received, so the guarded runs give the raw hallucination rate too (the `raw` runs are the same measurement repeated). *Final* columns describe what was published after retries and fall-back. The `condition` column is the writer (`template`, `claude`, `gemini`, `simulated|rate=..|seed=..`, `reader|ai`, `reader|template`). Provider errors (for example a rate limit that outlasted the retries) are counted separately and excluded from the first-draft rate, so say how many there were.

**Quote with each result:** the model identifier, the date, `prompt_sha` from `run_meta.json`, and the snapshot number. Change the rules, style notes or form and the fingerprint changes, so results from different prompts cannot be mixed up by accident.

## Reproducing everything

```
python -m pytest -q
python eval/run_hallucination_eval.py
python eval/analyse_ratings.py --selftest
```
