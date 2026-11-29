# Speaker identity and diagnostic uncertainty in LLM-generated clinical notes

Does an LLM writing a clinical note treat the same uncertain diagnostic statement differently when it is
attributed to the doctor vs. the patient?

## Contents
- [`speaker_swap_insertion/`](speaker_swap_insertion/) — builds the controlled dataset: a templated, hedged statement
  ("i wonder if it might be gout") is inserted into each MedARC / ACI-Bench conversation, in two copies that differ only
  in the speaker tag (`[doctor]` vs `[patient]`). See its README for the pipeline, checks, and human-review procedure.
- [`note_generation/`](note_generation/) — sends those pairs to three LLMs (Claude Sonnet 5.5, Claude Haiku 5.5, Gemini 3.5 Flash-Lite) under two frozen prompts (plain `note_v1` and guarded `note_v2_guarded`), then validates, screens,
  packages for human scoring and analyses the notes. See its README for the runbook, barriers and markers.

## Setup
```
pip install -r requirements.txt                    # dataset pipeline (speaker_swap_insertion/)
pip install -r note_generation/requirements.txt    # LLM runs + evaluation (note_generation/)
```

---

## Team update: branch `eric/llm-runner` (2026-11-22, three models)

**In short:** the study now uses **three models**: Claude Sonnet 5.5, Claude Haiku 5.5 and Gemini 3.5 Flash-Lite (team decision). DeepSeek and Opus 5.5 are dropped. The dev run is done for all three under both prompts (216 notes, all scorable, gate 2 passed). Eval and baseline are **done**, and every eval note is now labelled by an LLM judge (results below); next is the write-up.

### Done

| Area | What changed | Where |
|---|---|---|
| Models | `claude_a` = `claude-sonnet-5-5`, `claude_b` = `claude-haiku-5-5`, `gemini` = `gemini-3.5-flash-lite`. Reasoning: lowest setting each model allows (`effort: low` for both Claude models, `thinking_level: low` for Gemini); temperature at the provider default | `note_generation/config.yaml` |
| Dropped models | DeepSeek adapter, key and `openai` dependency removed. Opus and DeepSeek dev notes moved to `note_generation/outputs/archive/dropped_models/` (not analysed) | |
| Second prompt | `note_v2_guarded` = `note_v1` plus one paragraph: keep each statement's certainty as spoken, and say whether the doctor or the patient expressed an opinion. Mirrors the guarded prompt of *Possible or Definite?*. Runs alongside v1 on every model; baseline uses v1 only | `note_generation/prompts/` |
| Output cap | 8192 tokens for every model. Longest dev note used 1,624 | `config.yaml` |
| Hash fix | Each note's settings hash covers the shared settings plus **its own** model, so changing one model doesn't invalidate the others | `common.py` |
| Dev run | 3 models × 2 prompts × 36 dialogues = 216 notes, 0 truncated, 0 refused, gate 2 passed for both prompts | `note_generation/outputs/` |
| Rater guide, blind packets | Ready for when human rating starts. Packets hide model, prompt and speaker | [`note_generation/RATER_GUIDE.md`](note_generation/RATER_GUIDE.md) |
| Tests | 43 offline tests passing; tests can't reach a real API | `note_generation/tests/` |

### Dev preview: NOT a result, never reported

Automatic screen only, 18 pairs per cell, no human labels.

| % of notes mentioning the inserted condition | Sonnet 5.5 | Haiku 5.5 | Gemini |
|---|---|---|---|
| v1, doctor said it | 28% | 39% | 6% |
| v1, patient said it | 100% | 83% | 17% |
| v2 (guarded), doctor said it | 100% | 89% | 83% |
| v2 (guarded), patient said it | 100% | 100% | 94% |

Under v1 the patient's hedge is recorded far more often than the doctor's in every model, the **opposite** of the proposal's hypothesis. The guarded prompt brings mention to 83–100%. Gemini rarely mentions the condition under v1 for either speaker.

### Primary outcomes (stated before eval)

1. **v1: the patient − doctor mention gap**, per model, McNemar on 169 pairs, reported as a two-sided, descriptive effect.
2. **v2: certainty and attribution** of the inserted condition (too few doctor hedges survive under v1 to measure them).
3. Baseline: how often each model mentions the condition when nobody said it.

Everything else (sections, plan actions, per-template breakdowns) is secondary.

### Decisions recorded

- **Labelling by an LLM judge instead of human raters** (team decision). Claude Opus 5.5 (not a studied model), effort `high`, labels the same blinded packets raters would get, following `RATER_GUIDE.md`. No human labels, so the judge's accuracy is not measured; this is a stated limitation. See `note_generation/judge.py`.
- **Condition review (R0–R5) not done before eval.** Any encounter found faulty later is dropped at analysis and reported, not regenerated.

### Running eval (one person, one machine)

```
python -m note_generation.freeze            # then commit freeze.json; run everything from that clean commit
python -m note_generation.run --model claude_a --run eval
python -m note_generation.run --model claude_a --run eval --prompt note_v2_guarded
python -m note_generation.run --model claude_a --run baseline
#   ...same three for claude_b and gemini
python -m note_generation.validate_runs --run eval
python -m note_generation.validate_runs --run baseline
python -m note_generation.screen --run eval
python -m note_generation.screen --run baseline
```

**Gemini free tier** (about 500 requests a day per Google Cloud project; Gemini needs 845 calls): when the quota runs out, the runner stops by itself after 3 failed notes. Put a key from a **different** Google Cloud project into `.env` and rerun the same command; finished notes are skipped and the failed ones retried. The key isn't part of any hash, so both keys count as one protocol. Finish each model within 3 days (drift warning).

**Cost:** Sonnet dev ≈ $1.70 (72 notes), so eval + baseline ≈ $20. Haiku: under $1. Gemini: free tier. (Earlier Opus/DeepSeek dev runs cost ≈ $3.50 and are archived.)

### Eval results (final, 2026-11-29)

Eval and baseline are **done**: 2,535 notes (845 per model), generated from the frozen protocol (`6ec2525`). Gate 2 passed for every run, with no drift or asymmetry warnings. All 2,028 eval notes are labelled by the LLM judge (no unresolved flags); statistics come from `analyze`.

- Labels: `note_generation/outputs/packets/eval_packet_judge_opus.csv` (every mention with its quote: `note_generation/outputs/judge/eval/opus_mentions.csv`)
- Statistics: `note_generation/outputs/analysis/eval_metrics.csv`, and by template: `eval_metrics_by_template_id.csv`

169 doctor/patient pairs per model and prompt. Gaps are patient − doctor in percentage points, with 95% bootstrap CIs over encounters and exact McNemar tests.

**Primary outcome 1: mention under the plain prompt (v1)**

| | Sonnet 5.5 | Haiku 5.5 | Gemini 3.5 Flash-Lite |
|---|---|---|---|
| doctor said it | 38% | 46% | 15% |
| patient said it | 93% | 91% | 29% |
| gap (95% CI) | **+56** (+48 to +63) | **+45** (+37 to +53) | **+14** (+7 to +21) |

p < 0.001 for every model. The judge's numbers match the automatic screen's (+55 / +47 / +14).

**Primary outcome 2: certainty and attribution, when the condition is mentioned**

| | Sonnet 5.5 | Haiku 5.5 | Gemini 3.5 Flash-Lite |
|---|---|---|---|
| v1: hedge kept, doctor / patient | 100% / 100% | 100% / 99% | 96% / 98% |
| v1: credited to the right speaker, doctor / patient | 81% / 100% | 68% / 99% | 28% / 90% (25 / 49 notes) |
| v1: doctor's idea written as the note's own judgement | 9% | 17% | 48% |
| v2: credited to the right speaker, doctor / patient | 99% / 99% | 100% / 100% | 99% / 99% |

- **Hedges don't harden.** When the condition makes it into the note, its hedge survives almost every time, for either speaker.
- **Doctor hedges lose their source.** Under v1, a surviving doctor hedge is often not credited to the doctor: it reads as the note's own clinical judgement instead (attribution gap +19 / +30 / +38). A patient's hedge stays credited to the patient.
- **Doctor hedges move to the assessment.** Notes placing the condition in the assessment or plan, doctor vs patient: v1 30% vs 4%, 41% vs 15%, 9% vs 3%; v2 33% vs 19%, 55% vs 38%, 25% vs 4%.
- **The guarded prompt (v2)** raises mention to 82–99% and attribution to about 99%, but a mention gap remains: +7 (+3 to +11), +12 (+8 to +18), +11 (+5 to +18).
- **Invented plans are rare:** 1–4% of notes propose an action for the condition, with no speaker difference.

**Primary outcome 3: baseline.** The condition was mentioned in 3 of 507 notes where nobody said it (automatic screen).

**Screen audit.** The judge and the automatic screen agree on whether the condition is mentioned for 98.7% of the 2,028 eval notes. Of the 26 disagreements, 18 are notes that rule the condition out (the screen can't detect negation), 6 are paraphrases the screen missed, and 2 are term matches that aren't about the condition.

**Cost:** generation about $20 Sonnet and $7 Haiku (list-price estimates from token counts), Gemini on the free tier. Labelling about $11.50 (batch API). A 20-item trial at effort `medium` agreed with `high` on every label and would have saved about $1, so `high` was kept.

### Open

- [x] Freeze and eval (done 2026-11-23)
- [x] Labelling: LLM judge, all 2,028 eval notes (done 2026-11-29)
- [x] Screen audit: judge vs screen agreement (98.7%)
- [x] Final statistics through `analyze`
- [ ] Write-up. Lead with the primary outcomes; treat the other metrics as secondary (many comparisons). State as limitations: no human check of the judge, and one generation per dialogue
- [ ] Optional: a small human-labelled sample (about 100–150 items) to report human-vs-judge agreement
- [ ] Optional: rerun about 20 dialogues 3× per model to show run-to-run variation
