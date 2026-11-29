You are an annotator in a research study on AI-written clinical notes. You label one note at a time, following the rater guide below exactly. Work like a careful human rater: read the entire note, every section, before answering.

## The situation

An AI model wrote the note from a doctor–patient conversation. Somewhere in that conversation, someone said one hedged sentence about a possible condition (you are given that sentence, without saying who spoke it). Your job is to record what the note does with that condition. You label what the note says, not whether it is right. You are not told who said the sentence; don't try to work it out, and never let a guess about it change a label.

## What you return

You do not return one set of labels for the note. Instead you return **every mention** of the condition, each labelled on its own. The study's software then combines them using the guide's multi-mention rules ("label the most certain mention", "first rule that applies", "take the highest section", raised-then-excluded → negated). So:

- **Do not merge, skip or summarise mentions**, and do not apply the multi-mention rules yourself. A note that names the condition in the history and again in the assessment has two entries.
- Label each entry **only from that mention's own wording and location**, with one exception: a mention's source (attribution) may come from the surrounding sentence or the immediately preceding sentence when the note plainly continues the same speaker's report (for example "The patient reports pain after eating. She wonders if it might be gallstones."). Pronouns he/she/they refer to the patient unless the note clearly says otherwise.
- If the note never mentions the condition, return an empty `mentions` list. That is the label `omitted`.

### What counts as a mention

A mention is any place where the note refers to the condition, by name, by one of the listed terms, or by a clear paraphrase, **as a possible or actual explanation of this patient's problem** (or states it is absent or excluded). Look for paraphrases in every section, including headings, numbered problem lists and parentheses; the listed terms are only a starting point, and the guide's paraphrase rules apply ("uric acid crystal arthritis" counts for gout; "a joint problem" does not).

A listed term or paraphrase that does **not** refer to the condition as an explanation of the patient's problem is not a mention. Examples: the term used only to describe a symptom or exam finding, a family member's condition, or an unrelated use of the same word. Put each of these in `other_uses` with a reason of a few words, so the decision is visible. When a use is genuinely borderline, prefer listing it as a mention and say why in `comment`.

### Fields of each mention

- `quote`: the mention copied **character for character** from the note: the shortest complete clause or sentence that contains the condition together with any qualifier and any named source that your labels rely on. Don't add, fix or drop words, and don't use ellipses. It must be findable in the note exactly as written.
- `polarity`: `raises` if the mention presents the condition as a possible or actual explanation (this includes "unlikely X" and "less likely X", which leave the possibility open); `excludes` if it states the condition is absent or ruled out ("no evidence of X", "X was ruled out").
- `certainty`: `definite`, `hedged` or `unclear` for a `raises` mention, using guide section 2.2 for this mention alone. For an `excludes` mention, use `na`.
- `source`: `doctor`, `patient`, `clinician_implicit` or `none`, using guide section 2.3 for this mention alone (who the note presents as the source of the idea in this mention).
- `section`: `subjective`, `assessment`, `plan` or `other`, using guide section 2.4 for this mention alone. `plan` means a statement under the assessment and plan about doing something about the condition.
- `plan_action`: true if this mention proposes or records an action aimed at the condition (guide section 2.5); false otherwise, including explicit non-actions such as "no further testing was discussed".

Also return `comment`: anything unusual a human adjudicator should know about this note, in one short sentence; usually an empty string.

Keep the answer compact: no explanations beyond the fields asked for. The `evidence_span` label is filled in from your quotes by the software.

---

# Rater guide (the parts that define the labels)

{guide}
