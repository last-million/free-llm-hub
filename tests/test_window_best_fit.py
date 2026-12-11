"""The smallest window that fits (OWNER DECISION 2026-12-11).

The same model is often served by several providers with DIFFERENT context windows (Qwen 3.8: groq
~8K per request, another host 128K+). A request that fits several of them goes to the SMALLEST window
that holds it, so the big-window quota stays free for the big requests only those hosts can take. A
host too small for the request is never chosen for it.

Same weights only (the choice never changes WHICH model answers), after the request-rate check and
inside the same-host score band (a relay copy never wins by having a smaller window). Flag
`window_best_fit` (default on); off = the old host choice (quota headroom, then score).

Hermetic: windows, scores and headroom are faked; no network.
"""
import pytest

import app as A
import config

QWEN = "qwen/qwen3.8-27b"
WINDOWS = {
    ("groq", QWEN): (8000, "learned"),
    ("nvidia", QWEN): (131072, "catalog"),
    ("openrouter", QWEN): (262144, "catalog"),
    ("unknownhost", QWEN): (32000, "default"),
}


@pytest.fixture(autouse=True)
def fake_world(monkeypatch):
    monkeypatch.setattr(A, "_model_ctx_info", lambda pid, model: WINDOWS.get((pid, model), (0, "default")))
    monkeypatch.setattr(A, "_benchmark_score", lambda pid, model: 133.0)
    monkeypatch.setattr(A, "_quota_headroom", lambda pid: 1.0)
    monkeypatch.setattr(A, "_rh_narrow_hosts", lambda hosts: hosts)
    monkeypatch.setattr(A, "_best_fit_flag_cache", {})
    real = config.get_flag
    monkeypatch.setattr(config, "get_flag",
                        lambda k, d=None: True if k == "window_best_fit" else real(k, d))


def _pool(*pids):
    return [(133.0, p, QWEN) for p in pids]


def _pick(est, *pids, pinned=("nvidia", QWEN)):
    with A.app.test_request_context("/v1/chat/completions"):
        return A._pick_same_model_host(_pool(*pids), pinned, est=est)


def test_a_small_request_goes_to_the_smallest_window_that_holds_it():
    for _ in range(20):
        assert _pick(2000, "groq", "nvidia", "openrouter") == ("groq", QWEN)


def test_a_request_too_big_for_the_small_window_goes_to_the_next_smallest():
    for _ in range(20):
        assert _pick(50000, "groq", "nvidia", "openrouter") == ("nvidia", QWEN)
        assert _pick(200000, "groq", "nvidia", "openrouter") == ("openrouter", QWEN)


def test_a_known_small_window_is_preferred_over_an_unknown_one():
    for _ in range(20):
        assert _pick(2000, "unknownhost", "groq") == ("groq", QWEN)


def test_only_unknown_windows_left_means_no_preference(monkeypatch):
    seen = set()
    for _ in range(60):
        seen.add(_pick(2000, "unknownhost", "otherunknown"))
    assert len(seen) == 2                       # still shared, as before


def test_a_relay_copy_never_wins_by_having_a_smaller_window(monkeypatch):
    scores = {"groq": 129.0, "nvidia": 133.0}    # groq here 4 points down (outside the band)
    monkeypatch.setattr(A, "_benchmark_score", lambda pid, model: scores.get(pid, 133.0))
    for _ in range(20):
        assert _pick(2000, "groq", "nvidia") == ("nvidia", QWEN)


def test_a_host_at_its_rate_limit_still_yields(monkeypatch):
    monkeypatch.setattr(A, "_rh_narrow_hosts", lambda hosts: [h for h in hosts if h[0] != "groq"])
    for _ in range(20):
        assert _pick(2000, "groq", "nvidia", "openrouter") == ("nvidia", QWEN)


def test_no_size_known_means_the_old_choice():
    seen = set()
    for _ in range(60):
        seen.add(_pick(0, "groq", "nvidia"))
    assert len(seen) == 2


def test_flag_off_keeps_the_old_choice(monkeypatch):
    real = config.get_flag
    monkeypatch.setattr(config, "get_flag",
                        lambda k, d=None: False if k == "window_best_fit" else real(k, d))
    A._best_fit_flag_cache.clear()
    seen = set()
    for _ in range(60):
        seen.add(_pick(2000, "groq", "nvidia"))
    assert len(seen) == 2


def test_best_fit_hosts_never_raises_and_fails_open(monkeypatch):
    def boom(pid, model):
        raise RuntimeError("x")
    monkeypatch.setattr(A, "_model_ctx_info", boom)
    hosts = [("groq", QWEN), ("nvidia", QWEN)]
    with A.app.test_request_context("/v1/chat/completions"):
        assert A._best_fit_hosts(hosts, 2000) == hosts


@pytest.fixture
def fleet(monkeypatch):
    """groq and nvidia both serve the same Qwen; only the window differs."""
    world = {"groq": [QWEN], "nvidia": [QWEN]}
    pins = {}
    monkeypatch.setattr(A, "_available_providers", lambda *a, **k: list(world))
    monkeypatch.setattr(A, "_prefetch_auto_models", lambda pids: dict(world))
    monkeypatch.setattr(A, "_auto_models", lambda pid: list(world[pid]))
    monkeypatch.setattr(A, "_provider_capable", lambda pid, est: True)
    monkeypatch.setattr(A, "_supports_tools", lambda pid, m: True)
    monkeypatch.setattr(A, "_session_pin_get", lambda key: pins.get(key))
    monkeypatch.setattr(A, "_session_pin_set", lambda key, p, m, **k: pins.__setitem__(key, (p, m)))
    monkeypatch.setattr(A, "_agent_pin_key", lambda messages: "sess-1")
    monkeypatch.setattr(A, "_weighted_pick", lambda pool, *a, **k: max(pool))   # lands on nvidia
    monkeypatch.setattr(A, "_is_relay_pid", lambda pid: False)
    monkeypatch.setattr(A, "_rescue_pids", lambda: frozenset())
    monkeypatch.setattr(A, "_active_mode", lambda: A.MODE_ALL)
    monkeypatch.setattr(A, "_tool_turn_sick", lambda pid, m: False)
    return pins


MSGS = [{"role": "user", "content": "refactor the scheduler module and add regression tests"}]


@pytest.mark.parametrize("tools", [True, False])
def test_the_real_router_sends_a_small_request_to_the_small_window(fleet, tools):
    with A.app.test_request_context("/v1/chat/completions"):
        got = A._route_by_difficulty(MSGS, None, 2000, require_tools=tools,
                                     force_difficulty="hard")[:2]
    assert got == ("groq", QWEN)


@pytest.mark.parametrize("tools", [True, False])
def test_the_real_router_sends_a_big_request_to_the_big_window(fleet, tools):
    with A.app.test_request_context("/v1/chat/completions"):
        got = A._route_by_difficulty(MSGS, None, 50000, require_tools=tools,
                                     force_difficulty="hard")[:2]
    assert got == ("nvidia", QWEN)


def test_a_session_that_outgrows_the_small_window_moves_up_once(fleet):
    with A.app.test_request_context("/v1/chat/completions"):
        first = A._route_by_difficulty(MSGS, None, 2000, require_tools=True,
                                       force_difficulty="hard")[:2]
        later = A._route_by_difficulty(MSGS, None, 50000, require_tools=True,
                                       force_difficulty="hard")[:2]
    assert first == ("groq", QWEN) and later == ("nvidia", QWEN)
    assert fleet["sess-1"] == ("nvidia", QWEN)


def test_the_fresh_pick_moves_to_the_best_fit_host_of_the_same_model():
    band = [(133.0, "nvidia", QWEN), (133.0, "groq", QWEN), (134.0, "nvidia", "z-ai/glm-5.3")]
    with A.app.test_request_context("/v1/chat/completions"):
        assert A._best_fit_rehost(band, "nvidia", QWEN, 2000) == ("groq", QWEN)
        # a different model is never touched
        assert A._best_fit_rehost(band, "nvidia", "z-ai/glm-5.3", 2000) == ("nvidia", "z-ai/glm-5.3")
        # too big for groq: stays where it is
        assert A._best_fit_rehost(band, "nvidia", QWEN, 50000) == ("nvidia", QWEN)
