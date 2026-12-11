"""Fair chances for every model (OWNER DECISION 2026-12-11: "each provider has many models,
so give chances for all models each 15 minutes").

MEASURED (hub.log + perf-stats, 2026-12-11): nvidia rested 30 min, then 1 h, then 2 h, and took
Kimi K3.1 Pro (the best model) with it. The trigger was nvidia/mistral-large-4 "only reasoning for
~107 s" plus a slow Kimi K3.1 Pro cut by the hub -- although Mistral Large 4 answered 28 of its last
35 requests and Kimi 12 of 23.

THE RULE (flag `fair_model_chances`, default on; off = the rules before it):

* a reasoning stall (the gateway streamed) and a hop the hub cut before that pair's own median
  first-content time never count toward the PROVIDER-wide rest -- each still sends that one model to
  the tail for ten minutes;
* no rest -- a provider's or one model's -- lasts more than 15 minutes, saved ones included;
* on probation one failed test request frees the test slot (the next request tries another model);
  two different models failing again rest the provider 15 more minutes.

Hermetic: a fake wall clock, fresh ledgers, no network, no sleeping.
"""
import logging
import time

import pytest

import app as A
import config

FAIR = A._FAIR_REST_S
TTL = A._RECENT_FAIL_TTL

MISTRAL = "mistralai/mistral-large-4-1t-a52b"
KIMI = "moonshotai/kimi-k3.1-pro"
MINIMAX = "minimaxai/minimax-m3.1-flash"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("_recent_hop_fail", "_hub_cut_marks", "_pair_rest", "_empty_200",
                 "_chain_seen", "_outcomes", "_tool_outcomes", "_latencies",
                 "_provider_rest", "_psr_flag_cache", "_fair_flag_cache",
                 "_quiet_skip_logged"):
        monkeypatch.setattr(A, name, {})
    monkeypatch.setattr(A.perfstats, "save", lambda *a, **k: False)
    monkeypatch.setattr(A, "_save_learned_state", lambda *a, **k: False)


@pytest.fixture
def clock(monkeypatch):
    c = {"t": time.time()}
    monkeypatch.setattr(A.time, "time", lambda: c["t"])
    return c


def _flags(monkeypatch, **over):
    real = config.get_flag
    monkeypatch.setattr(config, "get_flag",
                        lambda k, d=None: over[k] if k in over else real(k, d))
    A._fair_flag_cache.clear()
    A._psr_flag_cache.clear()


def _probation(clock):
    """Two real timeouts rest nvidia; then the rest runs out."""
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
    assert A._provider_rest["nvidia"]["until"] == clock["t"] + FAIR
    clock["t"] += FAIR + 1


# --------------------------------------------------------------------------- #
# 1. Only provider evidence rests the provider
# --------------------------------------------------------------------------- #

def test_a_reasoning_stall_never_rests_the_whole_provider(clock):
    A._note_recent_hop_failure("nvidia", MISTRAL, "reasoning_stall")
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    assert A._provider_rest == {}
    assert not A._provider_stalling("nvidia")
    # ...but each model still goes to the tail on its own
    assert A._recent_hop_failure("nvidia", MISTRAL) == "reasoning_stall"
    assert A._recent_hop_failure("nvidia", KIMI) == "timeout"


def test_a_hop_the_hub_cut_short_never_rests_the_whole_provider(clock):
    A._note_recent_hop_failure("nvidia", KIMI, "deadline", streak=False)
    A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
    assert A._provider_rest == {}
    assert not A._provider_stalling("nvidia")
    assert A._recent_hop_failure("nvidia", KIMI) == "deadline"


def test_a_real_stall_after_a_hub_cut_counts_again(clock):
    A._note_recent_hop_failure("nvidia", KIMI, "deadline", streak=False)
    clock["t"] += 5
    A._note_recent_hop_failure("nvidia", KIMI, "deadline")          # a fair wait this time
    assert ("nvidia", KIMI) not in A._hub_cut_marks
    A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
    assert A._provider_rest["nvidia"]["until"] == clock["t"] + FAIR


def test_an_answer_clears_the_hub_cut_mark(clock):
    A._note_recent_hop_failure("nvidia", KIMI, "deadline", streak=False)
    A._clear_recent_hop_failure("nvidia", KIMI)
    assert ("nvidia", KIMI) not in A._hub_cut_marks
    assert A._recent_hop_failure("nvidia", KIMI) is None


def test_two_real_timeouts_rest_the_provider_fifteen_minutes(clock):
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    A._note_recent_hop_failure("nvidia", MINIMAX, "deadline")
    assert FAIR == 900
    assert A._provider_rest["nvidia"] == {"until": clock["t"] + FAIR, "n": 1, "probe": None}
    assert A._provider_stalling("nvidia")
    clock["t"] += FAIR + 1
    assert not A._psr_holds("nvidia")                  # every model gets its chance again


# --------------------------------------------------------------------------- #
# 2. Probation: one failed test request lets the next model try
# --------------------------------------------------------------------------- #

def test_one_failed_test_request_frees_the_slot_for_another_model(clock):
    _probation(clock)
    tok = A._psr_claim_probe("nvidia")
    assert tok is not None
    assert A._psr_holds("nvidia")                      # the others wait for this test
    clock["t"] += 120
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    rec = A._provider_rest["nvidia"]
    assert rec["probe"] is None                        # slot freed
    assert rec["n"] == 1                               # not rested again
    assert not A._psr_holds("nvidia")
    assert A._recent_hop_failure("nvidia", KIMI) == "timeout"   # Kimi alone goes to the tail
    assert A._psr_claim_probe("nvidia") is not None    # the next request is the next test


def test_two_different_models_failing_on_probation_rest_it_fifteen_more_minutes(clock):
    _probation(clock)
    A._psr_claim_probe("nvidia")
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    A._psr_claim_probe("nvidia")
    A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
    rec = A._provider_rest["nvidia"]
    assert rec["n"] == 2
    assert rec["until"] == clock["t"] + FAIR
    assert A._psr_holds("nvidia")


def test_a_reasoning_stall_on_probation_frees_the_slot_and_rests_nothing(clock):
    _probation(clock)
    A._psr_claim_probe("nvidia")
    A._note_recent_hop_failure("nvidia", MISTRAL, "reasoning_stall")
    rec = A._provider_rest["nvidia"]
    assert rec["probe"] is None and rec["n"] == 1
    assert not A._psr_holds("nvidia")


def test_repeated_rests_never_grow_past_fifteen_minutes(clock):
    for n in range(1, 6):
        A._psr_claim_probe("nvidia")
        A._note_recent_hop_failure("nvidia", KIMI, "timeout")
        A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
        assert A._provider_rest["nvidia"]["until"] == clock["t"] + FAIR
        assert A._psr_rest_seconds(n) == FAIR
        clock["t"] += FAIR + 1


def test_an_answer_still_lifts_the_rest_at_once(clock):
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")
    A._note_recent_hop_failure("nvidia", MINIMAX, "timeout")
    A._psr_note_answer("nvidia")
    assert A._provider_rest == {}


# --------------------------------------------------------------------------- #
# 3. One model's own rest is capped too
# --------------------------------------------------------------------------- #

def test_one_models_failure_streak_rests_it_at_most_fifteen_minutes(clock):
    for _ in range(3):
        A._note_pair_failure("nvidia", MINIMAX, "http4xx")
    r = A._pair_rest[("nvidia", MINIMAX)]
    assert r["level"] == 1 and r["until"] == clock["t"] + FAIR
    clock["t"] += FAIR + 1
    assert not A._pair_resting("nvidia", MINIMAX)
    A._note_pair_failure("nvidia", MINIMAX, "http4xx")              # a repeat: level 2
    r = A._pair_rest[("nvidia", MINIMAX)]
    assert r["level"] == 2 and r["until"] == clock["t"] + FAIR


# --------------------------------------------------------------------------- #
# 4. Saved rests come back no longer than 15 minutes
# --------------------------------------------------------------------------- #

def test_saved_long_rests_come_back_capped(clock):
    now = clock["t"]
    blob = {
        "provider_rest": [["provider", "nvidia", {"until": now + 7200, "n": 3}]],
        "pair_rest": [["groq", "qwen/qwen3.8-27b",
                       {"until": now + 21000, "level": 4, "cls": "exc"}]],
    }
    A._ls_restore(blob, now=now)
    assert A._provider_rest["nvidia"]["until"] == now + FAIR
    assert A._pair_rest[("groq", "qwen/qwen3.8-27b")]["until"] == now + FAIR


# --------------------------------------------------------------------------- #
# 5. Flag off = the rules before it, exactly
# --------------------------------------------------------------------------- #

def test_flag_off_keeps_the_old_rules(clock, monkeypatch):
    _flags(monkeypatch, fair_model_chances=False)
    monkeypatch.setattr(A, "_psr_escalates_on", lambda: True)   # conftest turns it off
    A._note_recent_hop_failure("nvidia", MISTRAL, "reasoning_stall")
    A._note_recent_hop_failure("nvidia", KIMI, "deadline", streak=False)
    rec = A._provider_rest["nvidia"]
    assert rec["until"] == clock["t"] + A._PROVIDER_STALL_REST_S        # 30 min
    clock["t"] += A._PROVIDER_STALL_REST_S + 1
    A._psr_claim_probe("nvidia")
    A._note_recent_hop_failure("nvidia", KIMI, "timeout")                # one probe stall
    assert A._provider_rest["nvidia"]["n"] == 2
    assert A._provider_rest["nvidia"]["until"] == clock["t"] + 2 * A._PROVIDER_STALL_REST_S
    for _ in range(3):
        A._note_pair_failure("nvidia", MINIMAX, "http4xx")
    assert A._pair_rest[("nvidia", MINIMAX)]["until"] == clock["t"] + A._STREAK_REST_BASE


def test_a_flag_read_that_raises_counts_as_off(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("config unreadable")
    monkeypatch.setattr(config, "get_flag", boom)
    A._fair_flag_cache.clear()
    assert A._fair_on() is False


# --------------------------------------------------------------------------- #
# 6. Quieter log
# --------------------------------------------------------------------------- #

def test_hard_cap_line_only_when_clearing_makes_it_fit(monkeypatch, caplog):
    monkeypatch.setattr(A, "_hard_cap_provider_usable", lambda: True)
    monkeypatch.setattr(A, "_rr_compute_sent_est", lambda m, t, e: e)
    with A.app.test_request_context("/v1/chat/completions"):
        with caplog.at_level(logging.INFO, logger=A._log.name):
            monkeypatch.setattr(A, "_rr_hardcap_fit_est", lambda m, t, e: 47000)
            A._rr_set_request_fit([], None, 48000)           # still far over ~8K: quiet
            assert "hard-cap fit" not in caplog.text
            monkeypatch.setattr(A, "_rr_hardcap_fit_est", lambda m, t, e: 5000)
            A._rr_set_request_fit([], None, 30000)           # now it fits: say so once
            assert caplog.text.count("hard-cap fit") == 1


def test_quiet_return_skip_is_logged_once_per_few_minutes(monkeypatch, caplog, clock):
    monkeypatch.setattr(A, "_orch_effective", lambda key: ("auto", "global"))
    monkeypatch.setattr(A.orchestrator, "split_choice", lambda choice: None)
    monkeypatch.setattr(A, "_orch_key", lambda body, messages: "k")
    monkeypatch.setattr(A, "_agent_pin_key", lambda messages: "k")
    monkeypatch.setattr(A, "_session_return_pair",
                        lambda key: ("openrouter", "nvidia/nemotron-3.5-super-vl:free"))
    monkeypatch.setattr(A, "_orch_unusable", lambda *a, **k: "it is rate-limited")
    with A.app.test_request_context("/v1/chat/completions"):
        with caplog.at_level(logging.INFO, logger=A._log.name):
            for _ in range(5):
                assert A._apply_orchestrator("dahl", "m", []) == ("dahl", "m")
            assert caplog.text.count("[quiet] returning to") == 1
            clock["t"] += A._QUIET_SKIP_LOG_S + 1
            A._apply_orchestrator("dahl", "m", [])
            assert caplog.text.count("[quiet] returning to") == 2
