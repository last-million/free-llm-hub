"""Parallel helpers never edit the same part of a file (OWNER DECISION 2026-12-11).

* a whole-file write (write / create / delete / an apply_patch Add or Delete) to a file another
  RUNNING helper owns in the plan or has edited is blocked;
* an exact edit into such a file is allowed when the text it replaces does not overlap text that
  helper wrote ("the same file, never the same part");
* a helper that is not running holds nothing;
* streamed: decided as soon as the path (and an edit's old text) is known, so ordinary calls pass
  with no wait; a block ends the stream with the retryable error (twice per file), then a plain
  message; the next hop's note names the busy files and what was stopped.

Hermetic: fake runs and streams, no network, no CLI.
"""
import json
import os

import pytest

import app as A
import config
import fileguard as FG

BASE = os.path.abspath("proj")


def _view(others, me=1, run="run-1"):
    return {"run_id": run, "project_dir": BASE, "me": me, "others": others}


def _write(path, content="x = 1\n"):
    return {"function": {"name": "write", "arguments": json.dumps({"filePath": path, "content": content})}}


def _edit(path, old, new):
    return {"function": {"name": "edit",
                         "arguments": json.dumps({"filePath": path, "oldString": old, "newString": new})}}


# --------------------------------------------------------------------------- #
# 1. Reading tool calls (every CLI's shapes)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name,args,kind,path", [
    ("write", {"filePath": "a.py", "content": "x"}, "write", "a.py"),                 # opencode
    ("edit", {"filePath": "a.py", "oldString": "o", "newString": "n"}, "edit", "a.py"),
    ("Write", {"file_path": "/p/a.py", "content": "x"}, "write", "/p/a.py"),          # Claude Code
    ("Edit", {"file_path": "a.py", "old_string": "o", "new_string": "n"}, "edit", "a.py"),
    ("MultiEdit", {"file_path": "a.py", "edits": [{"old_string": "o1", "new_string": "n1"}]},
     "edit", "a.py"),
    ("mcp__fs__write_file", {"path": "a.py", "content": "x"}, "write", "a.py"),
    ("str_replace_based_edit_tool", {"command": "create", "path": "a.py", "file_text": "x"},
     "write", "a.py"),
    ("str_replace_based_edit_tool", {"command": "str_replace", "path": "a.py",
                                     "old_str": "o", "new_str": "n"}, "edit", "a.py"),
])
def test_file_changing_calls_are_read(name, args, kind, path):
    t = FG.edit_targets(name, json.dumps(args))
    assert [(x["kind"], x["path"]) for x in t] == [(kind, path)]


def test_codex_apply_patch_is_read():
    patch = ("*** Begin Patch\n*** Add File: new.py\n+print(1)\n"
             "*** Update File: app/main.py\n@@\n-old line here\n+new line here\n"
             "*** Delete File: gone.py\n*** End Patch\n")
    got = [(t["kind"], t["path"]) for t in FG.edit_targets("apply_patch", patch)]
    assert got == [("write", "new.py"), ("edit", "app/main.py"), ("delete", "gone.py")]
    upd = FG.edit_targets("apply_patch", json.dumps({"input": patch}))[1]
    assert upd["old"] == ["old line here"]


@pytest.mark.parametrize("name,args", [
    ("read", {"filePath": "a.py"}), ("bash", {"command": "cat > a.py"}),
    ("grep", {"pattern": "x", "path": "a.py"}), ("glob", {"pattern": "*.py"}),
])
def test_reads_and_commands_are_not_file_changes(name, args):
    assert FG.edit_targets(name, json.dumps(args)) == []


def test_bad_input_never_raises():
    assert FG.edit_targets(None, None) == []
    assert FG.edit_targets("edit", "{not json") == []


# --------------------------------------------------------------------------- #
# 2. The rules
# --------------------------------------------------------------------------- #

def test_a_whole_file_write_to_a_file_another_running_helper_owns_is_blocked():
    led = FG.Ledger()
    v = _view([{"holder": 2, "title": "API", "files": ["src/api.py"]}])
    hit = FG.check({"path": "src/api.py", "kind": "write", "old": [], "new": []}, 1, v, led)
    assert hit and hit["holder"] == 2 and hit["why"] == "rewrite"
    assert FG.check({"path": "src/other.py", "kind": "write", "old": [], "new": []}, 1, v, led) is None


def test_an_edit_to_a_different_part_of_a_shared_file_is_allowed():
    led = FG.Ledger()
    v2 = _view([{"holder": 1, "title": "UI", "files": []}], me=2)
    led.record("run-1", 2, {"path": "src/api.py", "kind": "edit", "old": [],
                            "new": ["def get_user(user_id):", "    return db.load(user_id)"]}, BASE)
    v = _view([{"holder": 2, "title": "API", "files": ["src/api.py"]}])
    other_part = {"path": "src/api.py", "kind": "edit", "old": ["def list_orders(limit):"], "new": []}
    same_part = {"path": "src/api.py", "kind": "edit", "old": ["    return db.load(user_id)"], "new": []}
    assert FG.check(other_part, 1, v, led) is None
    hit = FG.check(same_part, 1, v, led)
    assert hit and hit["why"] == "same_part"
    assert v2  # (the other helper's own view is not needed for this rule)


def test_a_file_another_helper_only_edited_cannot_be_rewritten_whole():
    led = FG.Ledger()
    led.record("run-1", 2, {"path": "README.md", "kind": "edit", "old": [],
                            "new": ["## Install with pip install calvoun"]}, BASE)
    v = _view([{"holder": 2, "title": "Docs", "files": []}])
    assert FG.check({"path": "README.md", "kind": "write", "old": [], "new": []}, 1, v, led)["why"] == "rewrite"


def test_a_helper_that_finished_holds_nothing():
    led = FG.Ledger()
    v = _view([])                                    # helper 2 no longer running
    led.record("run-1", 2, {"path": "src/api.py", "kind": "write", "old": [],
                            "new": ["def get_user(user_id):"]}, BASE)
    assert FG.check({"path": "src/api.py", "kind": "write", "old": [], "new": []}, 1, v, led) is None


def test_my_own_file_and_my_own_text_never_block_me():
    led = FG.Ledger()
    led.record("run-1", 1, {"path": "a.py", "kind": "write", "old": [], "new": ["value = compute(1)"]}, BASE)
    v = _view([{"holder": 2, "title": "", "files": []}])
    assert FG.check({"path": "a.py", "kind": "write", "old": [], "new": []}, 1, v, led) is None
    assert FG.check({"path": "a.py", "kind": "edit", "old": ["value = compute(1)"], "new": []}, 1, v, led) is None


def test_short_lines_never_prove_an_overlap():
    led = FG.Ledger()
    led.record("run-1", 2, {"path": "a.py", "kind": "edit", "old": [], "new": ["}", "return", "  "]}, BASE)
    v = _view([{"holder": 2, "title": "", "files": ["a.py"]}])
    assert FG.check({"path": "a.py", "kind": "edit", "old": ["}", "return"], "new": []}, 1, v, led) is None


def test_paths_are_compared_in_one_spelling():
    led = FG.Ledger()
    v = _view([{"holder": 2, "title": "", "files": ["src/api.py"]}])
    for spelling in (os.path.join(BASE, "src", "api.py"), "./src/api.py", "src/./api.py"):
        assert FG.check({"path": spelling, "kind": "write", "old": [], "new": []}, 1, v, led)


def test_the_busy_note_names_the_files_and_the_stopped_change():
    led = FG.Ledger()
    led.record("run-1", 3, {"path": "docs/guide.md", "kind": "edit", "old": [], "new": ["Install the tool"]}, BASE)
    v = _view([{"holder": 2, "title": "API", "files": ["src/api.py"]},
               {"holder": 3, "title": "Docs", "files": []}])
    note = FG.busy_note(v, led, 1, blocked="src/api.py is held by helper 2 (a whole-file rewrite)")
    assert note.startswith("Your last change was stopped")
    assert "src/api.py -- helper 2 (API)" in note and "docs/guide.md -- helper 3 (Docs)" in note
    assert FG.busy_note(_view([]), led, 1) == ""
    assert len(note) <= FG.NOTE_MAX_CHARS


# --------------------------------------------------------------------------- #
# 3. The stream holder
# --------------------------------------------------------------------------- #

def _sse(obj):
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def _tc_frames(name, args_text, step=7):
    out = [_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "id": "c1", "function": {"name": name, "arguments": ""}}]}}]})]
    for i in range(0, len(args_text), step):
        out.append(_sse({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": args_text[i:i + step]}}]}}]}))
    out.append(_sse({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}))
    out.append(b"data: [DONE]\n\n")
    return out


def _run(frames, decide, on_block=lambda hit: [b"BLOCKED"], on_allow=None):
    return list(FG.guard_stream(iter(frames), "frames", decide, on_block, on_allow))


def test_an_allowed_call_passes_byte_for_byte():
    frames = [_sse({"choices": [{"index": 0, "delta": {"content": "Writing it."}}]})] + \
        _tc_frames("write", json.dumps({"filePath": "a.py", "content": "print(1)\n" * 50}))
    seen = []
    out = _run(frames, lambda t: None, on_allow=lambda n, a: seen.append((n, json.loads(a)["filePath"])))
    assert b"".join(out) == b"".join(frames)
    assert seen == [("write", "a.py")]


def test_a_write_is_decided_as_soon_as_its_path_is_known():
    args = json.dumps({"filePath": "a.py", "content": "y" * 5000})
    frames = _tc_frames("write", args)
    consumed = [0]

    def source():
        for f in frames:
            consumed[0] += 1
            yield f
    decided_at = []

    def decide(t):
        decided_at.append(t["path"])
        return None
    gen = FG.guard_stream(source(), "frames", decide, lambda h: [b"X"])
    next(gen)                                # the first frame the client gets
    assert decided_at == ["a.py"]
    assert consumed[0] < 10 < len(frames)    # long before the 5000-char content ended


def test_a_blocked_call_never_reaches_the_client():
    frames = _tc_frames("write", json.dumps({"filePath": "src/api.py", "content": "z"}))
    out = _run(frames, lambda t: {"path": t["path"], "holder": 2, "why": "rewrite"})
    assert out == [b"BLOCKED"]
    assert not any(b"src/api.py" in f for f in out)


def test_a_shell_command_is_never_held():
    args = json.dumps({"command": "npm test"})
    frames = _tc_frames("bash", args)
    calls = []
    out = _run(frames, lambda t: calls.append(t))
    assert b"".join(out) == b"".join(frames) and calls == []


def test_an_edit_waits_for_its_old_text_then_passes():
    args = json.dumps({"filePath": "a.py", "oldString": "alpha beta gamma", "newString": "delta"})
    frames = _tc_frames("edit", args)
    seen = []
    out = _run(frames, lambda t: seen.append(t["old"]))
    assert b"".join(out) == b"".join(frames)
    assert seen == [["alpha beta gamma"]]


# --------------------------------------------------------------------------- #
# 4. The hub side
# --------------------------------------------------------------------------- #

@pytest.fixture
def helper(monkeypatch):
    """This request is helper 1's; helper 2 runs and owns src/api.py."""
    view = _view([{"holder": 2, "title": "API", "files": ["src/api.py"]}])
    monkeypatch.setattr(A, "_build_sid", lambda: "sess-helper-1")
    monkeypatch.setattr(A.swarm_windows, "peers", lambda sid: view if sid == "sess-helper-1" else None)
    monkeypatch.setattr(A, "_FG_LEDGER", FG.Ledger())
    monkeypatch.setattr(A, "_FG_RETRIES", {})
    monkeypatch.setattr(A, "_FG_LAST_BLOCK", {})
    real = config.get_flag
    monkeypatch.setattr(config, "get_flag",
                        lambda k, d=None: True if k == "parallel_file_guard" else real(k, d))
    return view


def test_a_blocked_stream_asks_the_cli_to_retry_twice_then_says_why(helper):
    frames = _tc_frames("write", json.dumps({"filePath": "src/api.py", "content": "z"}))
    with A.app.test_request_context("/v1/chat/completions"):
        for _ in range(2):
            out = list(A._fg_guard_stream(iter(frames), "frames", []))
            body = json.loads(out[0][6:].strip())
            assert body["error"]["code"] == "ECONNRESET" and "choices" not in body
            assert b"[DONE]" not in b"".join(out)
        out = list(A._fg_guard_stream(iter(frames), "frames", []))
    text = b"".join(out).decode()
    assert "The hub stopped this change" in text and "helper 2 (API)" in text
    assert text.rstrip().endswith("data: [DONE]")


def test_the_next_hop_carries_the_note(helper):
    frames = _tc_frames("write", json.dumps({"filePath": "src/api.py", "content": "z"}))
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "build the UI"}]
    with A.app.test_request_context("/v1/chat/completions"):
        list(A._fg_guard_stream(iter(frames), "frames", msgs))
        got = A._fg_apply_note(msgs)
    assert got[0]["content"] == "sys" and got[1]["role"] == "system"
    assert got[1]["content"].startswith("Your last change was stopped: src/api.py is held by helper 2")
    assert got[2:] == msgs[1:]


def test_allowed_changes_are_recorded_and_then_protected(helper, monkeypatch):
    frames = _tc_frames("edit", json.dumps({"filePath": "src/ui.py", "oldString": "old",
                                            "newString": "render_dashboard(user)"}))
    with A.app.test_request_context("/v1/chat/completions"):
        list(A._fg_guard_stream(iter(frames), "frames", []))
    # helper 2 now asks to rewrite src/ui.py whole: blocked, helper 1 edited it
    view2 = _view([{"holder": 1, "title": "UI", "files": []}], me=2)
    t = {"path": "src/ui.py", "kind": "write", "old": [], "new": []}
    assert FG.check(t, 2, view2, A._FG_LEDGER)["why"] == "rewrite"


def test_non_stream_reply_is_replaced_by_a_message(helper):
    data = {"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {
                "name": "write", "arguments": json.dumps({"filePath": "src/api.py", "content": "z"})}}]}}]}
    with A.app.test_request_context("/v1/chat/completions"):
        assert A._scope_guard_data(data, []) is True
    msg = data["choices"][0]["message"]
    assert "tool_calls" not in msg and "helper 2 (API)" in msg["content"]
    assert data["choices"][0]["finish_reason"] == "stop"


def test_a_request_that_is_no_helpers_is_untouched(monkeypatch):
    monkeypatch.setattr(A, "_build_sid", lambda: None)
    frames = _tc_frames("write", json.dumps({"filePath": "src/api.py", "content": "z"}))
    it = iter(frames)
    with A.app.test_request_context("/v1/chat/completions"):
        assert A._fg_guard_stream(it, "frames", []) is it
        assert A._fg_apply_note([{"role": "user", "content": "x"}]) == [{"role": "user", "content": "x"}]


def test_flag_off_touches_nothing(helper, monkeypatch):
    real = config.get_flag
    monkeypatch.setattr(config, "get_flag",
                        lambda k, d=None: False if k == "parallel_file_guard" else real(k, d))
    frames = _tc_frames("write", json.dumps({"filePath": "src/api.py", "content": "z"}))
    it = iter(frames)
    with A.app.test_request_context("/v1/chat/completions"):
        assert A._fg_guard_stream(it, "frames", []) is it


def test_peers_names_the_other_running_helpers(monkeypatch):
    SW = A.swarm_windows
    run = SW._Run("goal", BASE, "opencode", SW.clean_phases({"phases": [
        {"title": "API", "task": "t", "files": ["src/api.py"]},
        {"title": "UI", "task": "t", "files": ["src/ui.py"]},
        {"title": "Docs", "task": "t"}]}))
    a1, a2, a3 = run.agents[:3]
    a1.session_id, a2.session_id, a3.session_id = "s1", "s2", "s3"
    a1.state, a2.state, a3.state = SW.RUNNING, SW.RUNNING, SW.DONE
    SW._remember(run)
    try:
        v = SW.peers("s1")
        assert v["me"] == a1.index and v["run_id"] == run.id
        assert [(o["holder"], o["files"]) for o in v["others"]] == [(a2.index, ["src/ui.py"])]
        assert SW.peers("nobody") is None
    finally:
        with SW._LOCK:
            SW._RUNS.pop(run.id, None)
