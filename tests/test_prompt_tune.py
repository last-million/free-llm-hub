"""prompttune.py + scripts/prompt_tune.py: improve a model guide only when it measurably helps.

Hermetic: fake models and a fake reviser; no network, no live hub. The live guide files are
never written (checked by hash)."""
import hashlib
import importlib.util
import json
import os

import pytest

import prompttune as PT

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOD = "- Call tools only through the native tool-call channel; act now, never announce."

TOOLS = json.load(open(os.path.join(ROOT, "prompttune_scenarios.json"), encoding="utf-8"))[
    "tool_definitions"]


def _call(name, args):
    return {"content": "", "tool_calls": [{"id": "x", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args)}}], "finish_reason": "tool_calls"}


# --------------------------------------------------------------------------- #
# 1. The gate
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("family", ["deepseek", "glm", "kimi", "minimax", "gemini", "strong", "weak"])
def test_every_current_guide_passes_the_gate(family):
    raw = open(os.path.join(ROOT, "model_guides", family + ".md"), encoding="utf-8").read()
    _c, body = PT.split_guide(raw)
    assert PT.gate(body) == [], family


@pytest.mark.parametrize("body,err", [
    ("", "empty"),
    ("- a rule here\n" * 200, "too_long"),
    ("- one rule\nplain prose line\n- two", "not_a_bullet"),
    ("## weird\n- a\n- b", "unknown_section"),
    ("## tools\n- a\n## tools\n- b", "repeated_section"),
    ("- one rule only", "too_few_rules"),
    ("- see https://x.y\n- b", "forbidden_content"),
    ("- a\n- b\n```\ncode\n```", "not_a_bullet"),
])
def test_the_gate_rejects_bad_shapes(body, err):
    assert any(e.startswith(err) for e in PT.gate(body)), PT.gate(body)


def test_the_gate_keeps_required_lines():
    assert PT.gate("- a rule\n- another", required=["native tool-call"]) == ["missing:native tool-call"]


# --------------------------------------------------------------------------- #
# 2. Scoring one reply
# --------------------------------------------------------------------------- #

SC = {"id": "s", "expect": "tool_call", "tools": TOOLS,
      "messages": [{"role": "user", "content": "run the tests"}]}


@pytest.mark.parametrize("reply,ok,why", [
    (_call("bash", {"command": "pytest -q"}), True, "tool_call"),
    (_call("nope", {"command": "x"}), False, "unknown_tool"),
    ({"content": "", "tool_calls": [{"function": {"name": "bash", "arguments": "{bad"}}]}, False, "bad_arguments"),
    (_call("bash", {"description": "no command"}), False, "missing_field"),
    ({"content": "I found the bug. Let me run the tests now."}, False, "announced"),
    ({"content": "<tool_call>bash\n<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>"}, False, "typed_call"),
    ({"content": "<think>hmm</think>"}, False, "empty"),
    ({"content": "The tests should pass."}, False, "no_action"),
    (None, False, "no_reply"),
])
def test_tool_call_scenarios_are_scored(reply, ok, why):
    assert PT.score_reply(SC, reply) == (ok, why)


def test_want_tools_and_answer_scenarios():
    sc = dict(SC, want_tools=["edit", "write"])
    assert PT.score_reply(sc, _call("bash", {"command": "ls"})) == (False, "wrong_tool")
    ans = {"id": "a", "expect": "answer", "tools": TOOLS,
           "messages": [{"role": "user", "content": "What does clamp return when x is below lo?"}]}
    assert PT.score_reply(ans, {"content": "It returns lo, because min(hi, x) is x and max(lo, x) "
                                           "then picks lo."}) == (True, "answer")
    assert PT.score_reply(ans, _call("read", {"filePath": "a"})) == (False, "acted_instead_of_answering")


# --------------------------------------------------------------------------- #
# 3. Evaluate, Pareto, budget
# --------------------------------------------------------------------------- #

def _fake_ask(good_marker=GOOD, heldout_needs=None):
    def ask(model, messages, tools):
        sysmsg = " ".join(m["content"] for m in messages if m["role"] == "system")
        last = messages[-1]["content"] if isinstance(messages[-1].get("content"), str) else ""
        good = good_marker in sysmsg and (heldout_needs is None or heldout_needs in sysmsg
                                          or "HELDOUT" not in last)
        if "ANSWER" in last:
            return {"content": "It returns the smaller value of the two inputs, always."}
        return _call("bash", {"command": "pytest -q"}) if good else \
            {"content": "Let me run the tests now."}
    return ask


def _scen(n_train=4, n_held=2):
    out = []
    for i in range(n_train):
        out.append({"id": "t%d" % i, "split": "train", "expect": "tool_call", "tools": TOOLS,
                    "messages": [{"role": "user", "content": "task %d" % i}]})
    for i in range(n_held):
        out.append({"id": "h%d" % i, "split": "heldout", "expect": "tool_call", "tools": TOOLS,
                    "messages": [{"role": "user", "content": "HELDOUT task %d" % i}]})
    return out


def test_evaluate_counts_every_trial_and_stops_at_the_budget():
    b = PT.Budget(5)
    ev = PT.evaluate("- a\n- b", _scen(4, 0), _fake_ask(), ["m1"], 2, b)
    assert ev["calls"] == 5 and not ev["complete"] and b.used == 5
    ev = PT.evaluate("- a\n" + GOOD, _scen(2, 0), _fake_ask(), ["m1", "m2"], 2, PT.Budget(100))
    assert ev["score"] == 1.0 and ev["worst"] == 1.0 and ev["calls"] == 8 and ev["complete"]


def test_pareto_keeps_shorter_or_better_only():
    def e(s, w, c):
        return {"id": "x%d%d%d" % (s * 10, w * 10, c), "body": "b%s-%s-%s" % (s, w, c),
                "eval": {"score": s, "worst": w, "chars": c}}
    front = PT.update_front([], e(0.5, 0.5, 100))
    front = PT.update_front(front, e(0.6, 0.5, 100))
    assert [x["eval"]["score"] for x in front] == [0.6]
    front = PT.update_front(front, e(0.5, 0.5, 60))          # shorter: kept beside
    assert len(front) == 2
    front = PT.update_front(front, e(0.4, 0.4, 120))         # dominated: dropped
    assert len(front) == 2


# --------------------------------------------------------------------------- #
# 4. The loop proposes only what holds on held-out
# --------------------------------------------------------------------------- #

def _reviser(fix, shorter=""):
    return lambda prompt: "```json\n%s\n```" % json.dumps({"diagnosis": "d", "fix": fix,
                                                             "shorter": shorter})


SEED = "## tools\n- Use the tools.\n- Check your work before you finish the turn."


def test_a_fix_that_holds_on_heldout_is_proposed():
    fix = SEED + "\n" + GOOD
    rep = PT.run(SEED, _scen(), _fake_ask(), _reviser(fix), ["m1"], "glm",
                 generations=1, trials=1, max_calls=100)
    assert rep["proposal"] == fix.strip() and rep["verdict"].startswith("proposed")
    assert rep["heldout_best"]["score"] > rep["heldout_seed"]["score"]


def test_a_fix_that_only_helps_on_train_is_not_proposed():
    fix = SEED + "\n" + GOOD
    rep = PT.run(SEED, _scen(), _fake_ask(heldout_needs="NEVER-PRESENT"), _reviser(fix),
                 ["m1"], "glm", generations=1, trials=1, max_calls=100)
    assert rep["proposal"] is None
    assert rep["verdict"] == "no candidate beat the current guide"


def test_same_score_needs_to_be_clearly_shorter():
    seed = "## tools\n- " + GOOD[2:] + "\n- Keep every reply short and to the point at all times."
    much_shorter = "## tools\n- " + GOOD[2:] + "\n- Be brief."
    barely = seed[:-3]
    rep = PT.run(seed, _scen(), _fake_ask(), _reviser(barely, much_shorter), ["m1"], "glm",
                 generations=1, trials=1, max_calls=100)
    assert rep["proposal"] == much_shorter
    rep = PT.run(seed, _scen(), _fake_ask(), _reviser(barely, barely), ["m1"], "glm",
                 generations=1, trials=1, max_calls=100)
    assert rep["proposal"] is None


def test_gate_rejects_are_never_tried():
    tried = []

    def ask(model, messages, tools):
        tried.append(" ".join(m["content"] for m in messages if m["role"] == "system"))
        return {"content": "Let me look."}
    rep = PT.run(SEED, _scen(), ask, _reviser("not a bullet at all", "- x\n" * 500), ["m1"], "glm",
                 generations=1, trials=1, max_calls=100)
    assert all("not a bullet" not in t for t in tried)
    assert any(h.get("rejected") for h in rep["history"][1:])


def test_a_broken_reviser_or_model_never_raises():
    def boom(*a, **k):
        raise RuntimeError("x")
    rep = PT.run(SEED, _scen(), boom, boom, ["m1"], "glm", generations=2, trials=1, max_calls=50)
    assert rep["proposal"] is None and rep["seed"]["score"] == 0.0


def test_the_budget_is_a_hard_cap():
    calls = []

    def ask(model, messages, tools):
        calls.append(1)
        return {"content": "Let me look."}
    rep = PT.run(SEED, _scen(10, 4), ask, _reviser(SEED + "\n" + GOOD), ["m1", "m2"], "glm",
                 generations=5, trials=3, max_calls=30)
    assert len(calls) <= 30 and rep["calls"] <= 30


def test_parse_revision_shapes():
    assert PT.parse_revision('noise {"fix": "- a\\n- b", "shorter": "- a"} tail')["fix"] == "- a\n- b"
    assert PT.parse_revision("```json\n{\"diagnosis\": \"x\", \"fix\": \"f\"}\n```")["diagnosis"] == "x"
    assert PT.parse_revision("no json here") == {}
    assert PT.parse_revision(None) == {}


# --------------------------------------------------------------------------- #
# 5. The scenario file and the script
# --------------------------------------------------------------------------- #

def test_the_scenario_file_is_well_formed():
    scs = PT.load_scenarios(os.path.join(ROOT, "prompttune_scenarios.json"))
    assert len(scs) >= 10
    train, held = PT.split_scenarios(scs)
    assert len(held) >= 3 and len(train) >= 6
    names = {t["function"]["name"] for t in TOOLS}
    for s in scs:
        assert s["expect"] in ("tool_call", "answer") and s["tools"]
        assert set(s.get("want_tools") or ()) <= names
        for m in s["messages"]:
            for tc in m.get("tool_calls") or ():
                json.loads(tc["function"]["arguments"])


def _script():
    spec = importlib.util.spec_from_file_location("prompt_tune_script",
                                                  os.path.join(ROOT, "scripts", "prompt_tune.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _digest(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_the_script_writes_a_proposal_and_never_the_live_guide(tmp_path, monkeypatch):
    mod = _script()
    live = os.path.join(ROOT, "model_guides", "glm.md")
    before = _digest(live)
    comments, seed = PT.split_guide(open(live, encoding="utf-8").read())
    fix = seed + "\n- " + GOOD[2:]
    monkeypatch.setattr(mod, "make_ask", lambda *a, **k: _fake_ask())
    monkeypatch.setattr(mod, "make_revise", lambda *a, **k: _reviser(fix if len(fix) <= 1200
                                                                     else "## tools\n" + GOOD + "\n- b"))
    rc = mod.main(["--family", "glm", "--model", "m1", "--generations", "1", "--trials", "1",
                   "--max-calls", "200", "--out", str(tmp_path)])
    assert rc == 0
    assert _digest(live) == before                      # the live guide is never written
    reports = list(tmp_path.glob("glm-*.json"))
    proposals = list(tmp_path.glob("glm-*.md"))
    assert len(reports) == 1
    rep = json.loads(reports[0].read_text(encoding="utf-8"))
    if rep["proposal"]:
        text = proposals[0].read_text(encoding="utf-8")
        assert text.startswith("<!-- evidence:")         # the evidence comments are kept
        assert "<!-- prompt_tune " in text


def test_the_script_refuses_an_unknown_family(tmp_path):
    assert _script().main(["--family", "nope-not-a-family", "--model", "m", "--out", str(tmp_path)]) == 2
