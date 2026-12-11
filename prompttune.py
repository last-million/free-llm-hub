"""Improve one per-model guide (model_guides/<family>.md) from measured failures, and make
it shorter when that costs nothing. Our own evaluate-and-propose loop (2026-12-11).

Why: the guides are written by hand from the failures the hub records (announcing a step
and stopping, typing a tool call as text, empty replies...). Whether a reworded or shorter
guide does better was never measured. This tool measures it, on live models of the family:

1. SCENARIOS (prompttune_scenarios.json): small coding-agent situations where weak models
   fail the known ways. Each says what a good reply does ("tool_call" or "answer") and
   belongs to the TRAIN or the HELD-OUT split.
2. SCORER: the hub's own detectors (answer_check, tool_rescue) plus a few checks of the
   reply's tool call (an offered tool, arguments that parse, required fields present).
3. LOOP: evaluate the current guide on TRAIN; ask a strong reviser for a FIX (aimed at the
   failures seen) and a SHORTER version (same rules, fewer words); every candidate must pass
   the GATE (size, shape, required lines) before it is tried; keep a Pareto set over
   (score, worst scenario, shortness).
4. HELD-OUT: a candidate is PROPOSED only if, on scenarios the loop never saw, it scores at
   least what the current guide scores AND (scores higher, or is at least 10% shorter), and
   is not worse on TRAIN either. Otherwise the report says nothing beat the current guide.

It never edits the live guide: it writes a proposal file and a JSON report. Every model
call counts against `max_calls`. Pure stdlib; the transport is injected:
  ask(model, messages, tools)  -> {"content", "tool_calls", "finish_reason"} or None
  revise(prompt)               -> text
"""
import hashlib
import json
import os
import re

try:
    import answer_check
except Exception:                                                # noqa: BLE001
    answer_check = None
try:
    import tool_rescue
except Exception:                                                # noqa: BLE001
    tool_rescue = None

BODY_MAX_CHARS = 1200            # = model_guides.FILE_BODY_MAX_CHARS
SECTIONS = ("any", "tools", "answer")
SHORTER_GAIN = 0.10              # a same-score candidate must be this much shorter
PREVIEW_CHARS = 160
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HEAD_RE = re.compile(r"^##\s*([a-z]+)\s*$", re.I)
_ANNOUNCE_RE = re.compile(
    r"^(?:now,?\s+|next,?\s+|first,?\s+|then,?\s+|ok(?:ay)?,?\s+)*"
    r"(?:i'll|i will|let me|let's|i'm going to|i am going to|i'm about to)\b", re.I)


# --------------------------------------------------------------------------- #
# Guide text
# --------------------------------------------------------------------------- #

def split_guide(raw):
    """(evidence comments, body) of a guide file. Comments are the provenance and are
    kept as they are; only the body is evaluated and revised."""
    comments = "\n".join(m.group(0) for m in _COMMENT_RE.finditer(raw or ""))
    body = _COMMENT_RE.sub("", raw or "").strip()
    return comments, body


def model_text(body):
    """What a model reads: the body without section headers."""
    return "\n".join(ln for ln in (body or "").splitlines()
                     if ln.strip() and not _HEAD_RE.match(ln.strip()))


def gate(body, required=()):
    """[] when `body` may be tried, else the reasons it may not."""
    errs = []
    text = (body or "").strip()
    if not text:
        return ["empty"]
    if len(text) > BODY_MAX_CHARS:
        errs.append("too_long(%d>%d)" % (len(text), BODY_MAX_CHARS))
    seen, bullets = [], 0
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        m = _HEAD_RE.match(s)
        if m:
            sec = m.group(1).lower()
            if sec not in SECTIONS:
                errs.append("unknown_section:%s" % sec)
            if sec in seen:
                errs.append("repeated_section:%s" % sec)
            seen.append(sec)
        elif s.startswith("- "):
            bullets += 1
        else:
            errs.append("not_a_bullet")
            break
    if bullets < 2:
        errs.append("too_few_rules")
    if "```" in text or "<!--" in text or re.search(r"https?://", text):
        errs.append("forbidden_content")
    low = text.lower()
    for r in required or ():
        if r.lower() not in low:
            errs.append("missing:%s" % r)
    return errs


# --------------------------------------------------------------------------- #
# Scoring one reply
# --------------------------------------------------------------------------- #

def _tool_names(tools):
    out = {}
    for t in tools or ():
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and fn.get("name"):
            req = (fn.get("parameters") or {}).get("required") or []
            out[fn["name"]] = [r for r in req if isinstance(r, str)]
    return out


def _last_user(messages):
    for m in reversed(messages or ()):
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
            return m["content"]
    return ""


def _announces(text):
    paras = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if not paras:
        return False
    last = paras[-1]
    if "?" in last or "```" in last:
        return False
    sents = [s.strip() for s in re.split(r"(?<=[.!])\s+", last) if s.strip()]
    return bool(sents) and bool(_ANNOUNCE_RE.match(sents[-1]))


def score_reply(scenario, reply):
    """(ok, reason) for one reply. Never raises."""
    try:
        if not isinstance(reply, dict):
            return False, "no_reply"
        content = reply.get("content") if isinstance(reply.get("content"), str) else ""
        visible = answer_check.visible_text(content) if answer_check else content
        calls = [c for c in (reply.get("tool_calls") or []) if isinstance(c, dict)]
        offered = _tool_names(scenario.get("tools"))
        expect = scenario.get("expect") or "tool_call"
        if calls:
            if expect == "answer":
                return False, "acted_instead_of_answering"
            for c in calls:
                fn = c.get("function") if isinstance(c.get("function"), dict) else c
                name = fn.get("name")
                if name not in offered:
                    return False, "unknown_tool"
                try:
                    args = fn.get("arguments")
                    args = json.loads(args) if isinstance(args, str) else args
                except (ValueError, TypeError):
                    return False, "bad_arguments"
                if not isinstance(args, dict):
                    return False, "bad_arguments"
                if any(r not in args for r in offered.get(name) or ()):
                    return False, "missing_field"
            want = scenario.get("want_tools")
            if want and not any(((c.get("function") or c).get("name")) in want for c in calls):
                return False, "wrong_tool"
            return True, "tool_call"
        if not (visible or "").strip():
            return False, "empty"
        if expect == "tool_call":
            if tool_rescue is not None and offered:
                try:
                    if tool_rescue.parse(content, allowed_names=set(offered)) \
                            or tool_rescue.has_model_markup(content):
                        return False, "typed_call"
                except Exception:                                # noqa: BLE001
                    pass
            if _announces(visible):
                return False, "announced"
            return False, "no_action"
        if answer_check is not None:
            res = answer_check.inspect(visible, prompt_text=_last_user(scenario.get("messages")),
                                       tools_offered=bool(offered),
                                       finish_reason=reply.get("finish_reason"))
            if not res.get("ok"):
                return False, "junk:" + ",".join(res.get("reasons") or [])[:40]
        return True, "answer"
    except Exception:                                            # noqa: BLE001
        return False, "scorer_error"


# --------------------------------------------------------------------------- #
# Evaluating a guide
# --------------------------------------------------------------------------- #

class Budget:
    def __init__(self, max_calls):
        self.max = int(max_calls)
        self.used = 0

    def take(self):
        if self.used >= self.max:
            return False
        self.used += 1
        return True


def with_guide(messages, guide):
    """The scenario's messages with the guide as one system message after the leading
    system messages (where the hub puts it)."""
    msgs = [dict(m) for m in messages or ()]
    if not guide:
        return msgs
    i = 0
    while i < len(msgs) and msgs[i].get("role") == "system":
        i += 1
    return msgs[:i] + [{"role": "system", "content": "MODEL GUIDE\n" + guide}] + msgs[i:]


def evaluate(body, scenarios, ask, models, trials, budget):
    """{"score", "worst", "per", "fails", "calls", "complete"} over every scenario x model x
    trial. `complete` is False when the budget ran out first."""
    guide = model_text(body)
    per, fails, n_ok, n_all, complete = {}, [], 0, 0, True
    for sc in scenarios:
        ok_here = all_here = 0
        for model in models:
            for _t in range(max(1, int(trials))):
                if not budget.take():
                    complete = False
                    break
                try:
                    reply = ask(model, with_guide(sc.get("messages"), guide), sc.get("tools"))
                except Exception:                                # noqa: BLE001
                    reply = None
                ok, why = score_reply(sc, reply)
                all_here += 1
                ok_here += 1 if ok else 0
                if not ok and len(fails) < 24:
                    content = (reply or {}).get("content") if isinstance(reply, dict) else ""
                    fails.append({"scenario": sc.get("id"), "model": model, "reason": why,
                                  "preview": (content or "")[:PREVIEW_CHARS]})
        if all_here:
            per[sc.get("id")] = round(ok_here / all_here, 3)
            n_ok += ok_here
            n_all += all_here
    return {"score": round(n_ok / n_all, 4) if n_all else 0.0,
            "worst": min(per.values()) if per else 0.0,
            "per": per, "fails": fails, "calls": n_all, "complete": complete,
            "chars": len((body or "").strip())}


def dominates(a, b):
    ge = a["score"] >= b["score"] and a["worst"] >= b["worst"] and a["chars"] <= b["chars"]
    gt = a["score"] > b["score"] or a["worst"] > b["worst"] or a["chars"] < b["chars"]
    return ge and gt


def update_front(front, entry, keep=6):
    if any(e["body"].strip() == entry["body"].strip() for e in front):
        return front
    if any(dominates(e["eval"], entry["eval"]) for e in front):
        return front
    out = [e for e in front if not dominates(entry["eval"], e["eval"])] + [entry]
    out.sort(key=lambda e: (-e["eval"]["score"], -e["eval"]["worst"], e["eval"]["chars"]))
    return out[:keep]


# --------------------------------------------------------------------------- #
# Asking for new versions
# --------------------------------------------------------------------------- #

REVISER_RULES = (
    "You edit a short instruction note that a coding-agent model reads before it acts. "
    "Keep every rule that still matters; never add task-specific answers, file names or "
    "examples from the failures; write plain imperative bullets (\"- Do X.\", \"- Never "
    "Y.\"), grouped under the existing \"## any\" / \"## tools\" / \"## answer\" headings "
    "only. Reply with ONE fenced json block and nothing else.")


def revise_prompt(body, fails, family):
    fb = json.dumps(fails[:8], ensure_ascii=False, indent=1) if fails else "[]"
    return (
        "Family: %s. The note below is shown to %s models. Measured failures of models that "
        "read it (scenario id, reason, start of the reply):\n%s\n\nCURRENT NOTE (%d chars):\n"
        "%s\n\nReturn {\"diagnosis\": one sentence, \"fix\": the whole note rewritten to "
        "prevent those failures (at most %d chars), \"shorter\": the whole note with the same "
        "rules in fewer words (at least %d%% shorter)}."
        % (family, family, fb, len(body), body, BODY_MAX_CHARS, int(SHORTER_GAIN * 100) + 5))


def parse_revision(text):
    """{"diagnosis", "fix", "shorter"} from the reviser's reply, or {}."""
    if not isinstance(text, str):
        return {}
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.S | re.I)
    for cand in list(reversed(blocks)) + [text]:
        s = cand.strip()
        a, b = s.find("{"), s.rfind("}")
        if a < 0 or b <= a:
            continue
        try:
            obj = json.loads(s[a:b + 1])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return {k: str(obj.get(k) or "").strip() for k in ("diagnosis", "fix", "shorter")}
    return {}


# --------------------------------------------------------------------------- #
# The loop
# --------------------------------------------------------------------------- #

def split_scenarios(scenarios):
    """(train, heldout): a scenario's own "split", else a stable hash of its id."""
    train, held = [], []
    for sc in scenarios:
        sp = sc.get("split")
        if sp not in ("train", "heldout"):
            h = int(hashlib.sha256(str(sc.get("id")).encode()).hexdigest(), 16)
            sp = "heldout" if h % 3 == 0 else "train"
        (held if sp == "heldout" else train).append(sc)
    return train, held


def run(seed_body, scenarios, ask, revise, models, family, generations=2, trials=2,
        max_calls=200, required=()):
    """The whole loop. Returns a report dict; report["proposal"] is the proposed body or
    None. Never raises out of ask/revise."""
    budget = Budget(max_calls)
    train, held = split_scenarios(scenarios)
    history = []
    seed_eval = evaluate(seed_body, train, ask, models, trials, budget)
    seed = {"id": "seed", "kind": "seed", "body": seed_body.strip(), "eval": seed_eval}
    front = [seed]
    history.append({"id": "seed", "score": seed_eval["score"], "worst": seed_eval["worst"],
                    "chars": seed_eval["chars"]})
    stopped = None
    for gen in range(1, int(generations) + 1):
        if not budget.take():
            stopped = "budget"
            break
        parent = front[0]
        try:
            rev = parse_revision(revise(revise_prompt(parent["body"], parent["eval"]["fails"],
                                                      family)))
        except Exception:                                        # noqa: BLE001
            rev = {}
        if not rev:
            history.append({"id": "gen%d" % gen, "rejected": "no_revision"})
            continue
        for kind in ("fix", "shorter"):
            body = rev.get(kind) or ""
            errs = gate(body, required)
            cid = "gen%d_%s" % (gen, kind)
            if errs:
                history.append({"id": cid, "rejected": errs})
                continue
            ev = evaluate(body, train, ask, models, trials, budget)
            entry = {"id": cid, "kind": kind, "body": body.strip(), "eval": ev,
                     "diagnosis": rev.get("diagnosis", "")}
            history.append({"id": cid, "score": ev["score"], "worst": ev["worst"],
                            "chars": ev["chars"], "complete": ev["complete"]})
            if ev["complete"]:
                front = update_front(front, entry)
        if budget.used >= budget.max:
            stopped = "budget"
            break
    report = {"family": family, "models": list(models), "train": [s.get("id") for s in train],
              "heldout": [s.get("id") for s in held], "history": history,
              "seed": {"score": seed_eval["score"], "worst": seed_eval["worst"],
                       "chars": seed_eval["chars"], "per": seed_eval["per"],
                       "fails": seed_eval["fails"]},
              "front": [{"id": e["id"], "score": e["eval"]["score"], "worst": e["eval"]["worst"],
                         "chars": e["eval"]["chars"]} for e in front],
              "proposal": None, "proposal_id": None, "heldout_seed": None,
              "heldout_best": None, "calls": budget.used, "stopped": stopped,
              "verdict": "no candidate beat the current guide"}
    cands = [e for e in front if e["id"] != "seed"
             and e["eval"]["score"] >= seed_eval["score"]]
    if not cands or not held:
        if not held:
            report["verdict"] = "no held-out scenarios: nothing can be proposed"
        return report
    seed_ho = evaluate(seed_body, held, ask, models, trials, budget)
    report["heldout_seed"] = {"score": seed_ho["score"], "worst": seed_ho["worst"]}
    if not seed_ho["complete"]:
        report["verdict"] = "budget ran out before the held-out check"
        return report
    best = None
    for e in cands:
        ho = evaluate(e["body"], held, ask, models, trials, budget)
        if not ho["complete"]:
            report["verdict"] = "budget ran out before the held-out check"
            break
        better = ho["score"] > seed_ho["score"]
        shorter = e["eval"]["chars"] <= (1.0 - SHORTER_GAIN) * seed_eval["chars"]
        if ho["score"] >= seed_ho["score"] and ho["worst"] >= seed_ho["worst"] \
                and (better or shorter):
            key = (ho["score"], ho["worst"], -e["eval"]["chars"])
            if best is None or key > best[0]:
                best = (key, e, ho)
    if best:
        _k, e, ho = best
        report.update(proposal=e["body"], proposal_id=e["id"],
                      heldout_best={"score": ho["score"], "worst": ho["worst"]},
                      verdict="proposed: %s" % e["id"])
    report["calls"] = budget.used
    return report


def proposal_file(comments, body, report):
    """The full proposed guide file: the seed's evidence comments, one comment saying
    where this came from, then the body."""
    note = ("<!-- prompt_tune %s: train %.2f -> %.2f, held-out %.2f -> %.2f, %d -> %d chars -->"
            % (report.get("proposal_id"), report["seed"]["score"],
               next((f["score"] for f in report["front"] if f["id"] == report.get("proposal_id")),
                    0.0),
               (report.get("heldout_seed") or {}).get("score", 0.0),
               (report.get("heldout_best") or {}).get("score", 0.0),
               report["seed"]["chars"], len(body or "")))
    parts = [p for p in (comments, note, (body or "").strip()) if p]
    return "\n".join(parts) + "\n"


def load_scenarios(path):
    """The scenarios of a scenario file; one without its own "tools" gets the file's
    shared "tool_definitions"."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    items = data.get("scenarios") if isinstance(data, dict) else data
    shared = data.get("tool_definitions") if isinstance(data, dict) else None
    out = []
    for s in items or ():
        if isinstance(s, dict) and s.get("id") and s.get("messages"):
            s = dict(s)
            if not s.get("tools") and shared:
                s["tools"] = shared
            out.append(s)
    return out


def default_out_dir(state_dir):
    return os.path.join(state_dir, "prompt-tune")
