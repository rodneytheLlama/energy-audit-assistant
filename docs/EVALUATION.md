# Evaluation

Three pieces of evidence were requested. This page says what each one shows, what has been measured, and what has not.

## 1. Each summary number is checked against the database (test)

`tests/test_summary.py` contains an independent number checker. It is separate from the production verifier: it parses numbers on its own and compares each with the database. The tests cover correct summaries (no false alarms), more than twenty deliberate tampering cases (drifted, derived, invented, swapped, wrong status, ghost flags, false "no gaps", flipped direction), retry and fallback behaviour, and the Claude request format with a mocked network. Run:

```
python -m pytest tests/test_summary.py -q
```

## 2. Hallucinated-number rate on 30 held-out days

Run: `python eval/run_hallucination_eval.py` (add `--claude` with an API key). Output: `eval/results/hallucination_report.md` and `.json`.

**Held-out days.** The sample data runs 2026-06-13 to 2026-10-10. Faults were injected into both the first 90 days (used while tuning) and the last 30 days (never used for tuning): 2026-09-11 to 2026-10-10. The generator writes `ground_truth.json` listing every injected fault.

**Definition.** A figure is any number, time, date, number word or ratio word in a summary. It is unsupported when it does not match the database at the written precision. The rate is unsupported figures divided by all figures.

**What was measured**

| Condition | Result |
|---|---|
| Template writer | 0 of 560 figures unsupported. This is the false-alarm check: the guard accepts correct text. |
| Simulated writer, unchecked | Between 4.9% and 12.6% of figures unsupported, depending on the error rate set. |
| Simulated writer, guarded | 0 unsupported figures published, at all three error rates (150 summaries each). |
| Per-slip detection | Each slip type was caught on every day it applied to. |

**What was not measured.** The real Claude hallucination rate. No API key was available in the build environment, so the Claude row reads "not measured". To produce it: set `ANTHROPIC_API_KEY`, run `python eval/run_hallucination_eval.py --claude`, and quote the result for the model and date you used.

**How far to trust the simulated rows.** The simulated writer injects the mistakes the verifier was designed to catch, and the verifier was tuned against them. A 100% catch rate is therefore a regression result, not independent validation. Real models make mistakes of their own, so the real rate should be measured before relying on the guard.

The guarded result has a structural reason to be strong: unverified text is never published, and the template fallback copies figures from the database. A published summary with a bad figure can only come from something the verifier fails to detect.

## 3. AI summary compared with a template summary, rated by two readers

This needs real people and a real model. The tooling is built; the study has not been run, and no results exist. Protocol and commands: `docs/READER_STUDY.md`.

## Reproducing everything

```
python -m pytest -q
python eval/run_hallucination_eval.py
python eval/analyse_ratings.py --selftest
```
