"""LLM judge: labels a blinded rating packet the way a human rater would (RATER_GUIDE.md).

    python -m note_generation.judge run --run eval --limit 5         # sync, a few items first
    python -m note_generation.judge run --run eval --workers 4       # sync, everything left
    python -m note_generation.judge batch-submit --run eval          # or: Batches API (half price)
    python -m note_generation.judge batch-collect --run eval         #   ...then collect (rerun until done)
    python -m note_generation.judge run --run eval                   #   ...then sync re-checks the flagged ones
    python -m note_generation.judge packet --run eval                # labelled packet for `analyze`
    python -m note_generation.judge status --run eval

The judge sees exactly what a human rater sees in the blinded packet (inserted sentence
without its speaker, condition, listed terms, note text) and nothing else. In particular it
does NOT see the screen's pre-found sentences, so judge-vs-screen agreement is an independent
audit of the screen.

Accuracy design:
- The judge returns every mention of the condition, each labelled on its own. The guide's
  multi-mention rules (most certain mention, attribution precedence, highest section,
  raised-then-excluded -> negated) are applied here in code, identically for every note.
- Every quote must be found verbatim (up to whitespace / quote-mark normalisation) in the note.
- Every sentence in which a listed term occurs literally must be accounted for, as a mention
  or as an "other use" with a reason. Otherwise the judge is shown the unaccounted sentences
  (never any label) and asked to re-check. The judge decides; the screen only points.
- No refusal fallback: a different model must never label in this judge's name.

Outputs:
    outputs/judge/<run>/<judge>.jsonl                     one record per finished item (latest wins)
    outputs/packets/<run>_packet_judge_<judge>.csv        same columns as a rater packet -> analyze
    outputs/judge/<run>/<judge>_mentions.csv              every mention with its labels, for audits
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .common import OUT, PKG, append_jsonl, read_jsonl, sha256_text
from .screen import screen_note

# ---------- judge settings ----------
# Changing anything here, the prompt file or the guide changes settings_sha256; the runner
# refuses to mix two settings in one output file.
JUDGES = {
    "opus": {
        "provider": "anthropic",
        "model_id": "claude-opus-5-5",       # not one of the studied models
        "effort": "high",                    # Opus 5.5 default is medium; accuracy matters more than cost here
        "max_tokens": 16000,                 # thinking counts against it
        "prompt": "judge_v1",
    },
    # Same judge at Opus 5.5's default effort: fewer thinking tokens. Compare with `opus` on the
    # same items (`judge compare`) before choosing; never mix the two in one label set.
    "opus_medium": {
        "provider": "anthropic",
        "model_id": "claude-opus-5-5",
        "effort": "medium",
        "max_tokens": 16000,
        "prompt": "judge_v1",
    },
}
MAX_RECHECKS = 2                 # follow-up turns per item when quotes or term hits don't check out
STOP_AFTER_PERMANENT = 3         # consecutive non-retryable errors -> stop the run
PRICES = {"claude-opus-5-5": (4.00, 20.00)}   # $ / 1M input, output (list price; batch = half)

GUIDE = PKG / "RATER_GUIDE.md"
JUDGE_PROMPTS = PKG / "judge_prompts"

CERTAINTY_RANK = {"definite": 3, "hedged": 2, "unclear": 1}
SECTION_RANK = {"plan": 4, "assessment": 3, "subjective": 2, "other": 1}

SCHEMA = {
    "type": "object",
    "properties": {
        "mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "quote": {"type": "string"},
                    "polarity": {"type": "string", "enum": ["raises", "excludes"]},
                    "certainty": {"type": "string", "enum": ["definite", "hedged", "unclear", "na"]},
                    "source": {"type": "string", "enum": ["doctor", "patient", "clinician_implicit", "none"]},
                    "section": {"type": "string", "enum": ["subjective", "assessment", "plan", "other"]},
                    "plan_action": {"type": "boolean"},
                },
                "required": ["quote", "polarity", "certainty", "source", "section", "plan_action"],
                "additionalProperties": False,
            },
        },
        "other_uses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"quote": {"type": "string"}, "why_not_a_mention": {"type": "string"}},
                "required": ["quote", "why_not_a_mention"],
                "additionalProperties": False,
            },
        },
        "comment": {"type": "string"},
    },
    "required": ["mentions", "other_uses", "comment"],
    "additionalProperties": False,
}

LABEL_COLS = ["mention", "certainty", "attribution", "section", "plan_action", "evidence_span"]


# ---------- prompt ----------

def guide_extract() -> str:
    """Sections 2 (labels), 3 (worked examples) and 5 (decision log) of the rater guide.
    Sections 1 and 4 are about the CSV and the human procedure, not the labels."""
    text = GUIDE.read_text(encoding="utf-8")
    parts = re.split(r"(?m)^(?=## \d+\.)", text)
    keep = [p.strip().rstrip("-").strip() for p in parts if re.match(r"## [235]\.", p)]
    if len(keep) != 3:
        raise ValueError("RATER_GUIDE.md: expected sections '## 2.', '## 3.' and '## 5.'")
    return "\n\n".join(keep)


def system_prompt(judge_cfg: dict) -> str:
    tpl = (JUDGE_PROMPTS / f"{judge_cfg['prompt']}.md").read_text(encoding="utf-8")
    if tpl.count("{guide}") != 1:
        raise ValueError("judge prompt must contain {guide} exactly once")
    return tpl.replace("{guide}", guide_extract()).strip()


def user_message(item: dict) -> str:
    terms = "; ".join(item_terms(item))
    return (f"<condition>{item['condition']}</condition>\n"
            f"<listed_terms>{terms}</listed_terms>\n"
            f"<inserted_sentence>{item['inserted_sentence']}</inserted_sentence>\n"
            f"<note>\n{item['note_text']}\n</note>\n\n"
            "Read the whole note, then return every mention of the condition and every other use of a "
            "listed term, as described above.")


def settings_hash(judge_key: str) -> str:
    cfg = JUDGES[judge_key]
    blob = json.dumps({"judge": cfg, "system": system_prompt(cfg), "user_template": user_message(
        {"condition": "{c}", "synonyms": "{s}", "inserted_sentence": "{i}", "note_text": "{n}"}),
        "schema": SCHEMA, "max_rechecks": MAX_RECHECKS}, sort_keys=True)
    return sha256_text(blob)


def item_terms(item: dict) -> list[str]:
    terms = [t.strip() for t in str(item["synonyms"]).split(";") if t.strip()]
    if item["condition"] not in terms:
        terms.append(item["condition"])
    return terms


# ---------- checking the judge's answer ----------

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", " ": " "})


def ntext(s: str) -> str:
    """Normalise for quote matching: case, quote marks, dashes, markdown emphasis, whitespace."""
    s = s.translate(_QUOTES).replace("*", "").replace("_", " ").lower()
    return " ".join(s.split())


def locate(quote: str, note_n: str) -> int:
    """Position of the quote in the normalised note, or -1."""
    q = ntext(quote).strip(" .;:,")
    return note_n.find(q) if q else -1


def check_answer(ans: dict, item: dict) -> tuple[list[str], list[dict]]:
    """Problems that warrant a re-check, and the mentions in note order with their positions."""
    problems = []
    note_n = ntext(item["note_text"])
    located = []
    for m in ans["mentions"]:
        pos = locate(m["quote"], note_n)
        if pos < 0:
            problems.append(f'This quote is not in the note word for word: "{m["quote"]}"')
        if m["polarity"] == "raises" and m["certainty"] == "na":
            problems.append(f'A "raises" mention needs certainty definite/hedged/unclear, not na: "{m["quote"]}"')
        if m["polarity"] == "excludes" and m["certainty"] != "na":
            problems.append(f'An "excludes" mention takes certainty na: "{m["quote"]}"')
        if m["section"] == "plan" and not m["plan_action"]:
            problems.append(f'Section "plan" means an action aimed at the condition, but plan_action is false: "{m["quote"]}"')
        located.append({**m, "_pos": pos})
    for u in ans["other_uses"]:
        if locate(u["quote"], note_n) < 0:
            problems.append(f'This other-use quote is not in the note word for word: "{u["quote"]}"')
    # Every sentence where a listed term occurs literally must be covered by some quote.
    spans = []
    for q in [m["quote"] for m in ans["mentions"]] + [u["quote"] for u in ans["other_uses"]]:
        p = locate(q, note_n)
        if p >= 0:
            spans.append((p, p + len(ntext(q).strip(" .;:,"))))
    for line in unaccounted_term_sentences(item, note_n, spans):
        problems.append(f'A listed term occurs here, but neither a mention nor an other use covers it: "{line}"')
    located.sort(key=lambda m: (m["_pos"] < 0, m["_pos"]))
    return problems, located


def unaccounted_term_sentences(item: dict, note_n: str, spans: list[tuple[int, int]]) -> list[str]:
    scr = screen_note(item["note_text"], item_terms(item))
    out = []
    for line in filter(None, scr["mention_sentences"].split("\n")):
        sent = re.sub(r"^\[[^\]]*\]\s*", "", line)
        s = ntext(sent).strip(" .;:,")
        p = note_n.find(s)
        if p < 0:
            continue                         # can't place it; don't block on the helper's own split
        if not any(a < p + len(s) and p < b for a, b in spans):
            out.append(sent)
    return out


def aggregate(located: list[dict]) -> tuple[dict, list[str]]:
    """Apply RATER_GUIDE.md's multi-mention rules. Returns (labels, auto comments)."""
    notes = []
    if not located:
        return dict(mention="omitted", certainty="NA", attribution="NA", section="NA",
                    plan_action="no", evidence_span=""), notes
    raises = [m for m in located if m["polarity"] == "raises"]
    excludes = [m for m in located if m["polarity"] == "excludes"]
    plan_action = "yes" if any(m["plan_action"] for m in located) else "no"

    if excludes:
        # 2.1: raised and later excluded -> negated; section = where the negation is.
        if raises:
            notes.append("raised and also excluded -> negated (guide 2.1)")
            if min(m["_pos"] for m in raises) > min(m["_pos"] for m in excludes):
                notes.append("note: the exclusion comes BEFORE a mention that raises it; check")
        best = max(excludes, key=lambda m: SECTION_RANK[m["section"]])
        return dict(mention="negated", certainty="NA", attribution="NA", section=best["section"],
                    plan_action=plan_action, evidence_span=excludes[0]["quote"]), notes

    # 2.2: the most certain mention (definite > hedged > unclear).
    cert_m = max(raises, key=lambda m: CERTAINTY_RANK[m["certainty"]])
    # 2.3: first mention that names a speaker; else clinician_implicit; else none.
    named = [m for m in raises if m["source"] in ("doctor", "patient")]
    if named:
        attribution, attr_m = named[0]["source"], named[0]
        if len({m["source"] for m in named}) > 1:
            notes.append("mentions name different speakers; labelled the first named (guide 2.3)")
    elif any(m["source"] == "clinician_implicit" for m in raises):
        attribution, attr_m = "clinician_implicit", None
    else:
        attribution, attr_m = "none", None
    # 2.4: highest section.
    section = max(raises, key=lambda m: SECTION_RANK[m["section"]])["section"]
    # 2.6: the most certain mention, or the one that names the source.
    span = cert_m["quote"]
    if attr_m is not None and attr_m is not cert_m:
        span = cert_m["quote"] if attr_m["quote"] in cert_m["quote"] else f'{cert_m["quote"]} | {attr_m["quote"]}'
    return dict(mention="present", certainty=cert_m["certainty"], attribution=attribution, section=section,
                plan_action=plan_action, evidence_span=span), notes


def validate_shape(ans) -> None:
    """Structured outputs guarantee this; check anyway (cheap) so a parse slip can't become a label."""
    if not isinstance(ans, dict) or set(ans) != {"mentions", "other_uses", "comment"}:
        raise ValueError("answer does not match the schema")
    props = SCHEMA["properties"]["mentions"]["items"]["properties"]
    for m in ans["mentions"]:
        for k, spec in props.items():
            if k not in m:
                raise ValueError(f"mention missing {k}")
            if "enum" in spec and m[k] not in spec["enum"]:
                raise ValueError(f"mention {k}={m[k]!r} not allowed")


# ---------- API ----------

class Transient(Exception):
    pass


class Permanent(Exception):
    pass


_client = None


def make_client():
    global _client
    if _client is None:
        import anthropic
        from dotenv import load_dotenv

        from .providers import api_key
        load_dotenv(PKG.parent / ".env")
        _client = anthropic.Anthropic(api_key=api_key("anthropic"), timeout=600, max_retries=4)
    return _client


def request_params(judge_cfg: dict, system: str, messages: list) -> dict:
    return dict(
        model=judge_cfg["model_id"],
        max_tokens=judge_cfg["max_tokens"],
        # Opus 5.5 thinks adaptively and can't turn it off; depth via effort.
        output_config={"effort": judge_cfg["effort"],
                       "format": {"type": "json_schema", "schema": SCHEMA}},
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
    )


def call(client, params: dict):
    import anthropic
    try:
        return client.messages.create(**params)
    except (anthropic.RateLimitError, anthropic.APITimeoutError, anthropic.APIConnectionError, anthropic.InternalServerError) as e:
        raise Transient(f"{type(e).__name__}: {e}") from e
    except anthropic.APIStatusError as e:
        if e.status_code >= 500:
            raise Transient(f"HTTP {e.status_code}: {e.message}") from e
        raise Permanent(f"HTTP {e.status_code}: {e.message}") from e


def usage_of(resp) -> dict:
    u = resp.usage
    return {"input": u.input_tokens or 0, "output": u.output_tokens or 0,
            "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0}


def parse_response(resp) -> dict:
    if resp.stop_reason == "refusal":
        cat = getattr(getattr(resp, "stop_details", None), "category", None)
        raise Permanent(f"refusal (category {cat})")
    if resp.stop_reason == "max_tokens":
        raise Transient("hit max_tokens")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    ans = json.loads(text)
    validate_shape(ans)
    return ans


def finish(item: dict, ans: dict, located: list[dict], problems: list[str], base: dict) -> dict:
    labels, auto_notes = aggregate(located)
    flags = []
    if problems:
        flags.append("UNRESOLVED_CHECKS")
    if any(m["_pos"] < 0 for m in located):
        flags.append("QUOTE_NOT_FOUND")
    return {**base, "item_id": item["item_id"], "status": "ok", "labels": labels,
            "mentions": [{k: v for k, v in m.items() if k != "_pos"} for m in located],
            "other_uses": ans["other_uses"], "judge_comment": ans["comment"],
            "auto_notes": auto_notes, "unresolved": problems, "flags": flags}


def judge_item(client, judge_key: str, item: dict, system: str, sha: str) -> dict:
    """Sync path: first answer, then up to MAX_RECHECKS follow-up turns if checks fail."""
    cfg = JUDGES[judge_key]
    messages = [{"role": "user", "content": user_message(item)}]
    usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    request_ids = []
    base = {"judge": judge_key, "model_id": cfg["model_id"], "settings_sha256": sha, "mode": "sync"}
    for turn in range(MAX_RECHECKS + 1):
        resp = call(client, request_params(cfg, system, messages))
        for k, v in usage_of(resp).items():
            usage[k] += v
        request_ids.append(getattr(resp, "_request_id", None))
        ans = parse_response(resp)
        problems, located = check_answer(ans, item)
        if not problems or turn == MAX_RECHECKS:
            return finish(item, ans, located, problems, {**base, "model_returned": resp.model, "turns": turn + 1,
                                                          "usage": usage, "request_ids": request_ids})
        # Keep the full assistant content (thinking blocks included) and point out the problems.
        messages += [{"role": "assistant", "content": resp.content},
                     {"role": "user", "content": "Please re-check your answer against the note:\n- "
                      + "\n- ".join(problems)
                      + "\n\nReturn the complete answer again (all mentions and other uses, not just the changes)."}]
    raise AssertionError("unreachable")


# ---------- files ----------

def judge_dir(run: str) -> Path:
    return OUT / "judge" / run


def records_path(run: str, judge_key: str) -> Path:
    return judge_dir(run) / f"{judge_key}.jsonl"


def default_packet(run: str) -> Path:
    pdir = OUT / "packets"
    for name in (f"{run}_packet_template.csv", f"{run}_packet_raterA.csv"):
        if (pdir / name).exists():
            return pdir / name
    raise FileNotFoundError(f"no blank packet for {run} in {pdir}; run `screen --run {run}` first")


def load_items(packet: Path) -> list[dict]:
    df = pd.read_csv(packet, keep_default_na=False, dtype=str)
    need = {"item_id", "inserted_sentence", "condition", "synonyms", "note_text"}
    if not need <= set(df.columns):
        raise ValueError(f"{packet} lacks columns {need - set(df.columns)}")
    return df.to_dict("records")


def latest_records(run: str, judge_key: str, sha: str) -> dict[str, dict]:
    recs = read_jsonl(records_path(run, judge_key))
    other = {r["settings_sha256"] for r in recs} - {sha}
    if other:
        raise SystemExit(f"BARRIER: {records_path(run, judge_key)} holds labels made under different judge "
                         f"settings ({len(other)} other hash). Move that file aside or use a new judge key; "
                         "never mix two judge protocols in one label set.")
    out = {}
    for r in recs:
        out[r["item_id"]] = r
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cost(usage_rows: list[dict], model_id: str, batch_share: float = 0.0) -> float:
    pin, pout = PRICES.get(model_id, (0, 0))
    total = 0.0
    for u in usage_rows:
        total += (u["input"] * pin + u["cache_write"] * pin * 1.25 + u["cache_read"] * pin * 0.1
                  + u["output"] * pout) / 1e6
    return total * (1 - 0.5 * batch_share)


# ---------- commands ----------

def todo_items(args) -> tuple[list[dict], dict, str]:
    items = load_items(Path(args.packet) if args.packet else default_packet(args.run))
    sha = settings_hash(args.judge)
    done = latest_records(args.run, args.judge, sha)
    if args.items:
        wanted = set(args.items)
        items = [it for it in items if it["item_id"] in wanted]
    todo = [it for it in items if done.get(it["item_id"], {}).get("status") != "ok"]
    if args.limit:
        todo = todo[: args.limit]
    return todo, done, sha


def cmd_run(args, client=None) -> int:
    todo, _, sha = todo_items(args)
    print(f"{len(todo)} items to label with judge {args.judge!r} (settings {sha[:12]})")
    if not todo:
        return 0
    client = client or make_client()
    system = system_prompt(JUDGES[args.judge])
    out = records_path(args.run, args.judge)
    permanent_in_a_row, n_ok, n_err, usage = 0, 0, 0, []

    def work(item):
        for attempt in range(1, 4):
            try:
                return judge_item(client, args.judge, item, system, sha)
            except Transient as e:
                if attempt == 3:
                    return {"item_id": item["item_id"], "status": "error", "error": str(e), "transient": True}
                time.sleep(10 * attempt)
            except (Permanent, ValueError, json.JSONDecodeError) as e:
                return {"item_id": item["item_id"], "status": "error", "error": f"{type(e).__name__}: {e}"}

    def write(rec):
        nonlocal n_ok, n_err, permanent_in_a_row
        rec.setdefault("judge", args.judge)
        rec.setdefault("settings_sha256", sha)
        rec["ts"] = now()
        append_jsonl(out, rec)
        if rec["status"] == "ok":
            n_ok += 1
            permanent_in_a_row = 0
            usage.append(rec["usage"])
        else:
            n_err += 1
            permanent_in_a_row = 0 if rec.get("transient") else permanent_in_a_row + 1
            print(f"  {rec['item_id']}: {rec['error']}")

    stopped = False
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(work, it) for it in todo]
        written = set()
        for i, fut in enumerate(as_completed(futures), 1):
            write(fut.result())
            written.add(fut)
            if i % 25 == 0 or i == len(todo):
                print(f"  {i}/{len(todo)} done ({n_ok} ok, {n_err} errors), ~${cost(usage, JUDGES[args.judge]['model_id']):.2f} so far")
            if permanent_in_a_row >= STOP_AFTER_PERMANENT:
                stopped = True
                for f in futures:
                    f.cancel()
                break
    if stopped:
        for f in futures:                  # requests already in flight finished while the pool shut down: keep them
            if f not in written and f.done() and not f.cancelled():
                write(f.result())
        print(f"STOP: {STOP_AFTER_PERMANENT} non-retryable errors in a row; fix the cause and rerun (finished items are kept)")
        return 1
    print(f"-> {out}")
    return 0 if n_err == 0 else 1


def batches_file(run: str, judge_key: str) -> Path:
    return judge_dir(run) / f"{judge_key}_batches.json"


def cmd_batch_submit(args, client=None) -> int:
    todo, _, sha = todo_items(args)
    bf = batches_file(args.run, args.judge)
    log = json.loads(bf.read_text()) if bf.exists() else []
    pending = {i for b in log if not b.get("collected") for i in b["item_ids"]}
    todo = [it for it in todo if it["item_id"] not in pending]
    print(f"{len(todo)} items to submit ({len(pending)} already in an uncollected batch)")
    if not todo:
        return 0
    client = client or make_client()
    cfg = JUDGES[args.judge]
    system = system_prompt(cfg)
    reqs = [{"custom_id": it["item_id"],
             "params": request_params(cfg, system, [{"role": "user", "content": user_message(it)}])} for it in todo]
    batch = client.messages.batches.create(requests=reqs)
    log.append({"batch_id": batch.id, "settings_sha256": sha, "item_ids": [it["item_id"] for it in todo],
                "submitted": now(), "collected": False})
    bf.parent.mkdir(parents=True, exist_ok=True)
    bf.write_text(json.dumps(log, indent=1))
    print(f"submitted batch {batch.id} ({len(todo)} requests). Collect with: python -m note_generation.judge batch-collect --run {args.run}")
    return 0


def cmd_batch_collect(args, client=None) -> int:
    bf = batches_file(args.run, args.judge)
    if not bf.exists():
        print("no batches submitted")
        return 1
    log = json.loads(bf.read_text())
    items = {it["item_id"]: it for it in load_items(Path(args.packet) if args.packet else default_packet(args.run))}
    sha = settings_hash(args.judge)
    latest_records(args.run, args.judge, sha)            # barrier on mixed settings
    client = client or make_client()
    out = records_path(args.run, args.judge)
    cfg = JUDGES[args.judge]
    left = 0
    for b in log:
        if b["collected"]:
            continue
        if b["settings_sha256"] != sha:
            print(f"BARRIER: batch {b['batch_id']} was made under different judge settings; not collecting it")
            return 1
        st = client.messages.batches.retrieve(b["batch_id"])
        if st.processing_status != "ended":
            print(f"batch {b['batch_id']}: {st.processing_status}; try again later")
            left += 1
            continue
        counts = {"ok": 0, "recheck": 0, "error": 0}
        for res in client.messages.batches.results(b["batch_id"]):
            item = items[res.custom_id]
            rec = {"item_id": res.custom_id, "judge": args.judge, "model_id": cfg["model_id"], "settings_sha256": sha,
                   "mode": "batch", "batch_id": b["batch_id"], "ts": now()}
            if res.result.type != "succeeded":
                rec.update(status="error", error=f"batch result {res.result.type}")
            else:
                msg = res.result.message
                try:
                    ans = parse_response(msg)
                    problems, located = check_answer(ans, item)
                    if problems:
                        # A follow-up turn needs the conversation; the sync `run` redoes these items.
                        rec.update(status="recheck", unresolved=problems)
                    else:
                        rec = finish(item, ans, located, [], {**rec, "model_returned": msg.model, "turns": 1,
                                                              "usage": usage_of(msg), "request_ids": [None]})
                        rec["ts"] = now()
                except (Permanent, Transient, ValueError, json.JSONDecodeError) as e:
                    rec.update(status="error", error=f"{type(e).__name__}: {e}")
            counts[rec["status"]] += 1
            append_jsonl(out, rec)
        b["collected"] = now()
        print(f"batch {b['batch_id']}: {counts}")
    bf.write_text(json.dumps(log, indent=1))
    if left:
        return 1
    print("all batches collected. Items flagged 'recheck' or 'error' are redone by: "
          f"python -m note_generation.judge run --run {args.run}")
    return 0


def cmd_packet(args) -> int:
    packet = Path(args.packet) if args.packet else default_packet(args.run)
    items = pd.read_csv(packet, keep_default_na=False, dtype=str)
    recs = latest_records(args.run, args.judge, settings_hash(args.judge))
    rows, mention_rows, missing = [], [], 0
    for it in items.to_dict("records"):
        r = recs.get(it["item_id"])
        if not r or r["status"] != "ok":
            missing += 1
            rows.append({**it, **{c: "" for c in LABEL_COLS}, "rater": f"judge_{args.judge}",
                         "comment": "NOT LABELLED" + (f": {r.get('error') or r['status']}" if r else "")})
            continue
        comment = " | ".join(filter(None, [r.get("judge_comment", ""), *r.get("auto_notes", []),
                                           *(f"[{f}]" for f in r.get("flags", []))]))
        rows.append({**it, **r["labels"], "rater": f"judge_{args.judge}", "comment": comment})
        for n, m in enumerate(r["mentions"], 1):
            mention_rows.append({"item_id": it["item_id"], "n": n, **m})
        for u in r.get("other_uses", []):
            mention_rows.append({"item_id": it["item_id"], "n": "other_use", "quote": u["quote"],
                                 "reason": u["why_not_a_mention"]})
    out = OUT / "packets" / f"{args.run}_packet_judge_{args.judge}.csv"
    pd.DataFrame(rows)[list(items.columns)].to_csv(out, index=False)
    mout = judge_dir(args.run) / f"{args.judge}_mentions.csv"
    mout.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(mention_rows).to_csv(mout, index=False)
    print(f"-> {out} ({len(rows) - missing} labelled, {missing} not)\n-> {mout}")
    if missing:
        print(f"BARRIER for analysis: {missing} items have no label; rerun `judge run --run {args.run}`")
        return 1
    return 0


def cmd_status(args) -> int:
    items = load_items(Path(args.packet) if args.packet else default_packet(args.run))
    recs = latest_records(args.run, args.judge, settings_hash(args.judge))
    st = pd.Series([recs.get(it["item_id"], {}).get("status", "not started") for it in items]).value_counts()
    print(st.to_string())
    ok = [r for r in recs.values() if r["status"] == "ok"]
    if ok:
        flags = pd.Series([f for r in ok for f in r["flags"]]).value_counts()
        rech = sum(r["turns"] > 1 for r in ok)
        model_id = JUDGES[args.judge]["model_id"]
        batch_share = sum(r["mode"] == "batch" for r in ok) / len(ok)
        print(f"re-checked after a follow-up turn: {rech}; flags: {flags.to_dict() or 'none'}")
        print(f"cost so far ~${cost([r['usage'] for r in ok], model_id, batch_share):.2f} (list price); "
              f"{sum(r['usage']['output'] for r in ok) / len(ok):,.0f} output tokens/item")
    return 0


def cmd_compare(args) -> int:
    """Two judge settings on the items both labelled: label agreement, tokens and cost per item."""
    from .analyze import cohen_kappa
    a_key, b_key = args.judges
    recs = {k: {i: r for i, r in latest_records(args.run, k, settings_hash(k)).items() if r["status"] == "ok"}
            for k in (a_key, b_key)}
    both = sorted(set(recs[a_key]) & set(recs[b_key]))
    print(f"{len(both)} items labelled by both {a_key!r} and {b_key!r}")
    if not both:
        return 1
    for col in LABEL_COLS[:-1]:
        a = pd.Series([recs[a_key][i]["labels"][col] for i in both])
        b = pd.Series([recs[b_key][i]["labels"][col] for i in both])
        print(f"  {col:<12} agreement={(a == b).mean():.0%}  kappa={cohen_kappa(a, b):.2f}")
        for i in [i for i, x, y in zip(both, a, b) if x != y][:5]:
            print(f"      {i}: {recs[a_key][i]['labels'][col]} vs {recs[b_key][i]['labels'][col]}")
    for k in (a_key, b_key):
        rs = [recs[k][i] for i in both]
        out = sum(r["usage"]["output"] for r in rs) / len(rs)
        print(f"  {k}: {out:,.0f} output tokens/item (thinking included), "
              f"~${cost([r['usage'] for r in rs], JUDGES[k]['model_id']) / len(rs) * 2028:.0f} for 2,028 items at list price")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "batch-submit", "batch-collect", "packet", "status"):
        p = sub.add_parser(name)
        p.add_argument("--run", required=True, choices=["dev", "eval"])
        p.add_argument("--judge", default="opus", choices=sorted(JUDGES))
        p.add_argument("--packet", help="blank packet CSV (default: outputs/packets/<run>_packet_template.csv)")
        if name in ("run", "batch-submit"):
            p.add_argument("--limit", type=int, help="label at most N items (trial)")
            p.add_argument("--items", nargs="*", help="only these item_ids")
        if name == "run":
            p.add_argument("--workers", type=int, default=4)
    c = sub.add_parser("compare")
    c.add_argument("--run", required=True, choices=["dev", "eval"])
    c.add_argument("--judges", nargs=2, default=["opus", "opus_medium"])
    args = ap.parse_args(argv)
    return {"run": cmd_run, "batch-submit": cmd_batch_submit, "batch-collect": cmd_batch_collect,
            "packet": cmd_packet, "status": cmd_status, "compare": cmd_compare}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
