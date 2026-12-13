"""Busy is not slow, and a DEGRADED model is skipped.

MEASURED 2026-12-13 (hub.log + /api/activity):
1. nvidia kimi-k3.1-pro (tool-turn first content p50 ~80 s, p90 ~115 s) got an
   HTTP 503 from NVIDIA; the recent-failure mark it left made _measured_patience
   and _qf_room refuse the longer wait on the next turn, so the ~108 s best/max
   mark cut it mid-reasoning and a weak model served. Now only a recent STALL
   blocks the longer wait (flag `patience_survives_busy`).
2. nvidia answered 400 "Function id '<uuid>': DEGRADED function cannot be invoked"
   for mistral-large-4 and nemotron-3.5-bolt; the router kept opening on them. Now
   that 400 is a 600 s routing skip like dahl's 60 s "not currently offered"
   (flag `degraded_model_skip`).

Fakes only; no network, no sleeping.
"""
import time

import pytest

import app as A

KIMI = ("nv", "moonshotai/kimi-k3.1-pro")
KIMI_MS = [70000, 75000, 80000, 85000, 95000, 110000, 115000]
BIG = 145671
ASK = [{"role": "system", "content": "agent"},
       {"role": "user", "content": "build it"},
       {"role": "assistant", "content": "ok"},
       {"role": "user", "content": "continue a very long and detailed instruction "
                                   "that is certainly not a trivial one-liner at all, "
                                   "it asks for several parts of work to be done."}]
DEGRADED_BODY = ('{"status":400,"title":"Bad Request","detail":"Function id '
                 "'0a1b2c3d-1111-2222-3333-444455556666': DEGRADED function cannot "
                 'be invoked"}')


class _Resp:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text


def _flags(monkeypatch, **over):
    real = A.config.get_flag

    def fake(name, default=False):
        if name in over:
            v = over[name]
            if isinstance(v, Exception):
                raise v
            return v
        return real(name, default)
    monkeypatch.setattr(A.config, "get_flag", fake)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(A, "_request_deadline_seconds", lambda: 240)
    monkeypatch.setattr(A, "_is_fast", lambda p, m: False)
    monkeypatch.setattr(A, "_chain_reliability_band", lambda p, m: 0)
    monkeypatch.setattr(A, "_pair_resting", lambda p, m: False)
    monkeypatch.setattr(A, "_is_pair_benched", lambda p, m: False)
    monkeypatch.setattr(A, "_tool_turn_sick", lambda p, m: False)
    monkeypatch.setattr(A, "_provider_stalling", lambda pid: False)
    with A._outcome_lock:
        A._tool_ttft.clear()
        A._ttft.clear()
        A._tool_ttft[KIMI] = list(KIMI_MS)
    with A._recent_fail_lock:
        A._recent_hop_fail.clear()
    with A._not_offered_lock:
        A._not_offered.clear()
    yield
    with A._outcome_lock:
        A._tool_ttft.clear()
        A._ttft.clear()
    with A._recent_fail_lock:
        A._recent_hop_fail.clear()
    with A._not_offered_lock:
        A._not_offered.clear()


def _mark(kind, pair=KIMI):
    with A._recent_fail_lock:
        A._recent_hop_fail[pair] = (time.time(), kind)


def _clock():
    clock = A._ChainClock(est=BIG, tools=True)
    clock.plan_quality_fallback("max->auto", ASK)
    clock._rest = [("fastp", "quick")]
    clock._qf["at"] = time.monotonic() + 40.0
    return clock


def _room(clock):
    return clock._qf["at"] - time.monotonic()


# --- FIX 1: a busy answer (503 / 429 / HTTP error) does not cost the patience ---

@pytest.mark.parametrize("kind", ["http-503", "429", "http-500", "exc", "announced"])
def test_a_busy_failure_keeps_the_measured_patience(kind):
    _mark(kind)
    got = A._measured_patience(*KIMI, True, 240)
    assert got == pytest.approx(A._PATIENT_MULT * A._percentile(KIMI_MS, 90) / 1000.0)


@pytest.mark.parametrize("kind", ["deadline", "timeout", "reasoning_stall"])
def test_a_stall_still_blocks_the_measured_patience(kind):
    _mark(kind)
    assert A._measured_patience(*KIMI, True, 240) is None


def test_a_stalling_provider_sibling_still_blocks(monkeypatch):
    monkeypatch.setattr(A, "_provider_stalling", lambda pid: pid == "nv")
    assert A._recent_hop_failure(*KIMI) == "timeout"
    assert A._measured_patience(*KIMI, True, 240) is None


def test_a_busy_failure_keeps_the_qf_extension():
    _mark("http-503")
    with A.app.test_request_context("/v1/chat/completions"):
        clock = _clock()
        room = _room(clock)
        assert clock._budget_for(*KIMI) > room + 30


def test_a_stall_still_blocks_the_qf_extension():
    _mark("deadline")
    with A.app.test_request_context("/v1/chat/completions"):
        clock = _clock()
        assert clock._budget_for(*KIMI) <= _room(clock) + 1.0


def test_other_guards_still_apply_after_a_busy_failure(monkeypatch):
    _mark("http-503")
    monkeypatch.setattr(A, "_chain_reliability_band", lambda p, m: 2)
    assert A._measured_patience(*KIMI, True, 240) is None
    with A.app.test_request_context("/v1/chat/completions"):
        clock = _clock()
        assert clock._budget_for(*KIMI) <= _room(clock) + 1.0


def test_flag_off_any_recent_failure_blocks_as_before(monkeypatch):
    _flags(monkeypatch, patience_survives_busy=False)
    _mark("http-503")
    assert A._measured_patience(*KIMI, True, 240) is None
    with A.app.test_request_context("/v1/chat/completions"):
        clock = _clock()
        assert clock._budget_for(*KIMI) <= _room(clock) + 1.0


def test_a_flag_read_that_raises_counts_as_off(monkeypatch):
    _flags(monkeypatch, patience_survives_busy=RuntimeError("boom"))
    _mark("http-503")
    assert A._patience_blocked_by_failure(*KIMI) is True
    assert A._measured_patience(*KIMI, True, 240) is None


def test_no_failure_is_never_blocked(monkeypatch):
    assert A._patience_blocked_by_failure(*KIMI) is False
    _flags(monkeypatch, patience_survives_busy=False)
    assert A._patience_blocked_by_failure(*KIMI) is False


# --- FIX 2: "DEGRADED function cannot be invoked" is a 600 s routing skip ---

def test_the_degraded_400_is_recognised_with_its_own_ttl():
    r = _Resp(400, DEGRADED_BODY)
    assert A._resp_not_offered(r) is True
    assert A._resp_skip_ttl(r) == A._DEGRADED_TTL == 600


def test_any_case_and_any_provider_wording():
    r = _Resp(400, "upstream said: degraded FUNCTION cannot  be invoked")
    assert A._resp_skip_ttl(r) == 600


def test_dahl_not_offered_keeps_its_60_seconds():
    r = _Resp(400, "This model is not currently offered: some-model")
    assert A._resp_skip_ttl(r) == A._NOT_OFFERED_TTL == 60
    assert A._resp_not_offered(r) is True


@pytest.mark.parametrize("status,text", [
    (500, DEGRADED_BODY),                       # only a 400 is a skip
    (400, '{"detail": "bad request: invalid tool schema"}'),
    (400, ""),
])
def test_other_responses_are_not_a_skip(status, text):
    r = _Resp(status, text)
    assert A._resp_skip_ttl(r) is None
    assert A._resp_not_offered(r) is False


def test_a_broken_response_never_raises():
    class Bad:
        status_code = 400

        @property
        def text(self):
            raise RuntimeError("read failed")
    assert A._resp_skip_ttl(Bad()) is None
    assert A._resp_not_offered(Bad()) is False


def test_note_not_offered_uses_the_given_ttl_and_routing_skips_it():
    pair = ("nv", "mistralai/mistral-large-4-1t-a52b")
    A._note_not_offered(*pair, A._resp_skip_ttl(_Resp(400, DEGRADED_BODY)))
    with A._not_offered_lock:
        until = A._not_offered[pair]
    assert 590 <= until - time.time() <= 601
    assert A._is_model_skipped(*pair) is True


def test_note_not_offered_without_ttl_is_dahls_60_seconds():
    pair = ("dahl", "x")
    A._note_not_offered(*pair)
    with A._not_offered_lock:
        until = A._not_offered[pair]
    assert 50 <= until - time.time() <= 61


def test_the_degraded_skip_is_not_a_dead_mark():
    pair = ("nv", "nvidia/nemotron-3.5-bolt-e4b")
    A._note_not_offered(*pair, 600)
    assert A._is_model_dead(*pair) is False
    with A._not_offered_lock:
        A._not_offered[pair] = time.time() - 1      # expired: back in routing
    assert A._is_model_skipped(*pair) is False


def test_the_degraded_body_never_reads_as_a_missing_model():
    assert not A._MISSING_MODEL_RE.search(DEGRADED_BODY)


def test_flag_off_degraded_is_an_ordinary_400(monkeypatch):
    _flags(monkeypatch, degraded_model_skip=False)
    r = _Resp(400, DEGRADED_BODY)
    assert A._resp_skip_ttl(r) is None
    assert A._resp_not_offered(r) is False
    # dahl's skip does not depend on the new flag
    assert A._resp_skip_ttl(_Resp(400, "model is not currently offered")) == 60


def test_degraded_flag_read_that_raises_counts_as_off(monkeypatch):
    _flags(monkeypatch, degraded_model_skip=RuntimeError("boom"))
    assert A._resp_not_offered(_Resp(400, DEGRADED_BODY)) is False


def test_upstream_chat_files_the_skip_with_its_ttl_and_no_refit():
    """_upstream_chat files the skip with the TTL the body names, and the refit
    retry is skipped for it (both read _resp_not_offered)."""
    import inspect
    src = inspect.getsource(A._upstream_chat)
    assert '_note_not_offered(pid, payload.get("model"), _resp_skip_ttl(resp))' in src
    assert "not refit_done and not _resp_not_offered(resp)" in src
