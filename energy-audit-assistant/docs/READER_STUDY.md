# Reader study: AI summary vs template summary

**Status: not yet run.** The scripts are tested; there are no results. Nothing in this repository should be read as a reader-study finding.

## Question

For the same building day, do facilities staff find the AI-written summary clearer and more useful than the plain template summary?

## Design

- 30 held-out days (2026-09-11 to 2026-10-10), the same days used in the hallucination evaluation.
- For each day the reader sees two summaries, A and B, in identical layout, with the day's headline figures. Which one is AI is randomised per day and hidden.
- Two readers rate independently and do not confer until both have finished. Ideally they are people who would use the report (facilities staff), not the developer.
- For each summary: **clarity** 1 to 5 (1 confusing, 5 instantly clear) and **usefulness** 1 to 5 (1 nothing to act on, 5 exactly what I need). Then the preferred summary: A, B or tie.
- Days where the AI draft failed verification and the template was shown instead are excluded, because both sides would be the same text. The count is reported.

## Steps

1. Set the key: `export ANTHROPIC_API_KEY=...`
2. Prepare: `python eval/make_reader_sheet.py` (writes `eval/results/reader_study/`).
3. Give both readers `summaries_for_readers.md` and one blank sheet each (`ratings_reader1.csv`, `ratings_reader2.csv`). Keep `key.json` away from them.
4. When both are done: `python eval/analyse_ratings.py`.

To rehearse the process without a key: `python eval/make_reader_sheet.py --allow-simulated --days 6`. The key file records that the AI was simulated and the analysis prints a warning. Delete the rehearsal folder afterwards.

## What the analysis reports

- Mean clarity and usefulness per condition, per reader and pooled.
- The paired difference (AI minus template) with a bootstrap 95% interval.
- Preference counts with an exact two-sided sign test (ties excluded).
- Agreement between readers: percent agreement and Cohen's kappa on preference; Spearman correlation on scores.

## Limits to state when reporting

- Two readers and about 30 days can show a clear difference or fail to; they cannot prove the two are equal.
- The readers know a study is happening, and may guess which is the AI.
- Results apply to this data, this model version and these prompts.
- Tell the readers nothing about which is which, and report the model name and date.
