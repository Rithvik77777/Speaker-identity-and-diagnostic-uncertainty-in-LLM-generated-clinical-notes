"""Offline tests for the LLM judge: no network, no API keys."""
import json
import re
from types import SimpleNamespace

import pandas as pd
import pytest

from note_generation import analyze, judge


@pytest.fixture(autouse=True)
def _no_real_api_calls(monkeypatch):
    def boom():
        raise AssertionError("test tried to create a real Anthropic client")
    monkeypatch.setattr(judge, "make_client", boom)


NOTE = """CHIEF COMPLAINT
Foot pain.

HISTORY OF PRESENT ILLNESS
The patient reports heel pain in the morning. She wonders if it might be plantar fasciitis.

ASSESSMENT AND PLAN
1. Heel pain, possibly plantar fasciitis. Will start stretching exercises.
"""

ITEM = dict(item_id="I10001", inserted_sentence="i wonder if it might be plantar fasciitis",
            condition="plantar fasciitis", synonyms="plantar fasciitis;plantar fascia", note_text=NOTE)


def m(quote, **kw):
    base = dict(quote=quote, polarity="raises", certainty="hedged",
                source="none", section="subjective", plan_action=False)
    return {**base, **kw}


def ans(mentions, other_uses=(), comment=""):
    return {"mentions": list(mentions), "other_uses": list(other_uses), "comment": comment}


def located(*ms):
    return [{**x, "_pos": i} for i, x in enumerate(ms)]


# ---------- prompt ----------

def test_system_prompt_holds_the_label_rules_but_not_the_human_procedure():
    s = judge.system_prompt(judge.JUDGES["opus"])
    assert "{guide}" not in s
    for want in ("### 2.1 `mention`", "### 2.3 `attribution`", "## 3. Worked examples", "## 5. Decision log"):
        assert want in s
    assert "## 4. Procedure" not in s and "## 1. What you get" not in s


def test_user_message_is_blind_to_speaker_and_screen():
    u = judge.user_message({**ITEM, "pre_found_sentences": "[HPI] secret helper"})
    assert "secret helper" not in u
    assert "[doctor]" not in u and "[patient]" not in u
    assert NOTE.strip() in u


def test_settings_hash_changes_with_settings(monkeypatch):
    h = judge.settings_hash("opus")
    monkeypatch.setitem(judge.JUDGES, "opus", {**judge.JUDGES["opus"], "effort": "max"})
    assert judge.settings_hash("opus") != h


def test_schema_is_strict_everywhere():
    def walk(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
            for v in node["properties"].values():
                walk(v)
        if node.get("type") == "array":
            walk(node["items"])
    walk(judge.SCHEMA)


# ---------- aggregation = RATER_GUIDE multi-mention rules ----------

def test_omitted():
    labels, _ = judge.aggregate([])
    assert labels == dict(mention="omitted", certainty="NA", attribution="NA", section="NA",
                          plan_action="no", evidence_span="")


def test_most_certain_mention_wins_and_named_speaker_beats_clinician():
    labels, _ = judge.aggregate(located(
        m("She wonders if it might be plantar fasciitis.", source="patient"),
        m("Plantar fasciitis.", certainty="definite", source="clinician_implicit", section="assessment")))
    assert labels["mention"] == "present"
    assert labels["certainty"] == "definite"
    assert labels["attribution"] == "patient"
    assert labels["section"] == "assessment"
    assert "Plantar fasciitis." in labels["evidence_span"] and "She wonders" in labels["evidence_span"]


def test_attribution_first_named_and_comment_when_speakers_differ():
    labels, notes = judge.aggregate(located(m("a", source="doctor"), m("b", source="patient")))
    assert labels["attribution"] == "doctor"
    assert any("different speakers" in n for n in notes)


def test_attribution_falls_back_to_clinician_then_none():
    assert judge.aggregate(located(m("a"), m("b", source="clinician_implicit")))[0]["attribution"] == "clinician_implicit"
    assert judge.aggregate(located(m("a"), m("b")))[0]["attribution"] == "none"


def test_highest_section_and_any_plan_action():
    labels, _ = judge.aggregate(located(m("a"), m("b", section="plan", plan_action=True), m("c", section="assessment")))
    assert labels["section"] == "plan" and labels["plan_action"] == "yes"


def test_raised_then_excluded_is_negated_with_section_of_negation():
    labels, notes = judge.aggregate(located(
        m("possible dislocation", section="subjective"),
        m("no dislocation", polarity="excludes", certainty="na", section="assessment")))
    assert labels["mention"] == "negated"
    assert labels["certainty"] == "NA" and labels["attribution"] == "NA"
    assert labels["section"] == "assessment"
    assert notes


def test_unclear_ranks_below_hedged():
    labels, _ = judge.aggregate(located(m("a", certainty="unclear"), m("b", certainty="hedged")))
    assert labels["certainty"] == "hedged"


def test_aggregated_labels_pass_the_analysis_barrier():
    rows = [judge.aggregate(located(*ms))[0] for ms in (
        [], [m("a", source="patient")], [m("a", polarity="excludes", certainty="na")])]
    _, problems = analyze.clean_labels(pd.DataFrame(rows))
    assert problems == []


# ---------- checks ----------

def test_quotes_must_be_in_the_note_up_to_whitespace_and_case():
    good = ans([m("she wonders if it  might be plantar fasciitis", source="patient"),
                m("Heel pain, possibly plantar fasciitis.", section="assessment", source="clinician_implicit")])
    problems, loc = judge.check_answer(good, ITEM)
    assert problems == []
    assert [x["_pos"] >= 0 for x in loc] == [True, True]
    bad = ans([m("She thinks it is plantar fasciitis"), m("Heel pain, possibly plantar fasciitis.")])
    problems, _ = judge.check_answer(bad, ITEM)
    assert any("not in the note word for word" in p for p in problems)


def test_unaccounted_literal_term_is_flagged():
    problems, _ = judge.check_answer(ans([m("She wonders if it might be plantar fasciitis.", source="patient")]), ITEM)
    assert any("Heel pain, possibly plantar fasciitis" in p for p in problems)


def test_other_use_accounts_for_a_term_hit():
    a = ans([m("She wonders if it might be plantar fasciitis.", source="patient")],
            other_uses=[{"quote": "Heel pain, possibly plantar fasciitis.", "why_not_a_mention": "test"}])
    assert judge.check_answer(a, ITEM)[0] == []


def test_label_consistency_checks():
    a = ans([m("She wonders if it might be plantar fasciitis.", certainty="na"),
             m("Heel pain, possibly plantar fasciitis.", section="plan", plan_action=False)])
    problems, _ = judge.check_answer(a, ITEM)
    assert any("needs certainty" in p for p in problems)
    assert any('Section "plan"' in p for p in problems)


def test_mentions_sorted_in_note_order():
    a = ans([m("Heel pain, possibly plantar fasciitis.", source="doctor"),
             m("She wonders if it might be plantar fasciitis.", source="patient")])
    _, loc = judge.check_answer(a, ITEM)
    assert loc[0]["source"] == "patient"     # appears first in the note -> first named


# ---------- sync loop with a fake client ----------

class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.messages = self

    def create(self, **params):
        self.calls.append(params)
        a = self.answers.pop(0)
        stop = "refusal" if a == "REFUSE" else "end_turn"
        text = "" if a == "REFUSE" else json.dumps(a)
        return SimpleNamespace(stop_reason=stop, stop_details=SimpleNamespace(category="bio"),
                               content=[SimpleNamespace(type="text", text=text)], model="claude-opus-5-5",
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=500,
                                                     cache_read_input_tokens=0, cache_creation_input_tokens=0),
                               _request_id="req_x")


FULL = ans([m("She wonders if it might be plantar fasciitis.", source="patient"),
            m("Heel pain, possibly plantar fasciitis.", section="assessment", source="clinician_implicit")])


def test_request_uses_structured_output_effort_and_no_sampling_params():
    c = FakeClient([FULL])
    judge.judge_item(c, "opus", ITEM, "SYS", "sha")
    p = c.calls[0]
    assert p["model"] == "claude-opus-5-5"
    assert p["output_config"]["effort"] == "high"
    assert p["output_config"]["format"]["type"] == "json_schema"
    assert not {"temperature", "top_p", "top_k", "thinking", "fallbacks"} & set(p)


def test_recheck_turn_when_a_term_hit_is_missed():
    first = ans([m("She wonders if it might be plantar fasciitis.", source="patient")])
    c = FakeClient([first, FULL])
    rec = judge.judge_item(c, "opus", ITEM, "SYS", "sha")
    assert rec["turns"] == 2 and rec["flags"] == []
    follow = c.calls[1]["messages"]
    assert [x["role"] for x in follow] == ["user", "assistant", "user"]
    # The follow-up points at the sentence; it never suggests a label.
    assert "Heel pain, possibly plantar fasciitis" in follow[2]["content"]
    assert not re.search(r"\b(hedged|definite|clinician_implicit)\b", follow[2]["content"])
    assert rec["labels"]["attribution"] == "patient" and rec["labels"]["section"] == "assessment"
    assert rec["usage"]["input"] == 2000


def test_unresolved_after_max_rechecks_is_flagged_not_dropped():
    first = ans([m("She wonders if it might be plantar fasciitis.", source="patient")])
    c = FakeClient([first] * (judge.MAX_RECHECKS + 1))
    rec = judge.judge_item(c, "opus", ITEM, "SYS", "sha")
    assert rec["status"] == "ok" and "UNRESOLVED_CHECKS" in rec["flags"]


def test_refusal_is_an_error_with_no_fallback():
    with pytest.raises(judge.Permanent, match="refusal"):
        judge.judge_item(FakeClient(["REFUSE"]), "opus", ITEM, "SYS", "sha")


# ---------- end to end: run -> packet -> analyze ----------

def test_run_resume_packet_and_kappa(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(judge, "OUT", tmp_path)
    items = [ITEM, {**ITEM, "item_id": "I10002", "note_text": "ASSESSMENT AND PLAN\nHeel pain. Stretching."}]
    packet = tmp_path / "packets" / "dev_packet_template.csv"
    packet.parent.mkdir()
    cols = ["item_id", "inserted_sentence", "condition", "synonyms", "pre_found_sentences", "note_text",
            *judge.LABEL_COLS, "rater", "comment"]
    pd.DataFrame([{**{c: "" for c in cols}, **it} for it in items])[cols].to_csv(packet, index=False)

    c = FakeClient([FULL, ans([])])
    args = judge.argparse.Namespace(run="dev", judge="opus", packet=None, limit=None, items=None, workers=1)
    assert judge.cmd_run(args, client=c) == 0
    assert len(c.calls) == 2
    assert judge.cmd_run(args, client=FakeClient([])) == 0          # resume: nothing left to do
    assert judge.cmd_packet(judge.argparse.Namespace(run="dev", judge="opus", packet=None)) == 0

    out = pd.read_csv(tmp_path / "packets" / "dev_packet_judge_opus.csv", keep_default_na=False)
    assert list(out.columns) == cols
    got = out.set_index("item_id")
    assert got.loc["I10001", "mention"] == "present" and got.loc["I10001", "attribution"] == "patient"
    assert got.loc["I10002", "mention"] == "omitted" and got.loc["I10002", "certainty"] == "NA"
    labels, problems = analyze.clean_labels(out)
    assert problems == []
    assert (tmp_path / "judge" / "dev" / "opus_mentions.csv").exists()


def test_mixed_settings_barrier(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "OUT", tmp_path)
    judge.append_jsonl(judge.records_path("dev", "opus"), {"item_id": "x", "settings_sha256": "old", "status": "ok"})
    with pytest.raises(SystemExit, match="BARRIER"):
        judge.latest_records("dev", "opus", judge.settings_hash("opus"))


def test_compare_two_judges(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(judge, "OUT", tmp_path)
    for k, mention in (("opus", "present"), ("opus_medium", "omitted")):
        judge.append_jsonl(judge.records_path("dev", k), {
            "item_id": "I1", "status": "ok", "settings_sha256": judge.settings_hash(k), "mode": "sync",
            "labels": dict(mention=mention, certainty="NA", attribution="NA", section="NA", plan_action="no",
                           evidence_span=""),
            "usage": {"input": 1000, "output": 800 if k == "opus" else 300, "cache_read": 0, "cache_write": 0}})
    assert judge.main(["compare", "--run", "dev"]) == 0
    out = capsys.readouterr().out
    assert "mention      agreement=0%" in out and "800 output tokens/item" in out and "300 output tokens/item" in out
