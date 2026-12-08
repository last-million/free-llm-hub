"""Hard-request-cap providers get a chance after clearing (2026-12-08).

Owner: groq (and any future provider in _PROVIDER_HARD_REQUEST_CAP, today just
groq) caps ONE request at ~8000 tokens. The ordinary post-clear fit decision
(_rr_compute_sent_est / _rr_fit) only runs clearing above
ctxwin.OLD_RESULT_CLEAR_FROM_TOKENS (60000), so a 15K-50K-token tool turn that
is mostly stale tool output was dismissed for groq outright -- it never got
the chance clearing could have given it, even though ctxwin.clear_old_tool_
results already has an escape hatch for exactly this (`min_tokens=0`).

MEASURED (turn-roles.jsonl, this install, 2026-12-08): of 4253 real tool-turn
calls, 373 (8.8%) already had a SENT size under 8000 tokens -- proof such
turns exist and are not rare.

This file is hermetic: no network, no live hub. `_rr_hardcap_fit_est`,
`_hard_cap_provider_usable` and the `_window_fits` change are exercised
directly against fakes. Flag `hard_cap_fit_clearing` (default on); off =
byte-for-byte the old behaviour (the raw/ordinary est, nothing capped lower).
"""
import app as A


# --------------------------------------------------------------------------- #
# _hard_cap_provider_usable
# --------------------------------------------------------------------------- #

def test_hard_cap_provider_usable_true_when_groq_is_enabled_keyed(monkeypatch):
    monkeypatch.setattr(A, "_enabled_keyed", lambda: ["dahl", "groq", "nvidia"])
    assert A._hard_cap_provider_usable() is True


def test_hard_cap_provider_usable_false_when_groq_is_not(monkeypatch):
    monkeypatch.setattr(A, "_enabled_keyed", lambda: ["dahl", "nvidia"])
    assert A._hard_cap_provider_usable() is False


def test_hard_cap_provider_usable_fails_closed_on_error(monkeypatch):
    def boom():
        raise RuntimeError("no config")
    monkeypatch.setattr(A, "_enabled_keyed", boom)
    assert A._hard_cap_provider_usable() is False


# --------------------------------------------------------------------------- #
# _rr_hardcap_fit_est
# --------------------------------------------------------------------------- #

def test_hardcap_fit_est_runs_clearing_with_no_size_floor(monkeypatch):
    """The whole point: a 20000-token turn is WELL under the ordinary 60000
    clearing floor (_rr_compute_sent_est would never touch it), but this one
    must still ask ctxwin to clear it, with min_tokens=0 so the escape hatch
    is used -- never the ordinary 60000 default."""
    msgs = [{"role": "user", "content": "x"}]
    cleared = [{"role": "user", "content": "cleared"}]
    seen_kwargs = {}

    def fake_clear(m, est_tokens=None, min_tokens=None, **kw):
        seen_kwargs["min_tokens"] = min_tokens
        seen_kwargs["est_tokens"] = est_tokens
        return cleared, {"cleared": 7}

    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results", fake_clear)
    monkeypatch.setattr(A, "_est_tokens",
                        lambda m, tools=None: 4500 if m is cleared else 20000)
    out = A._rr_hardcap_fit_est(msgs, None, 20000)
    assert out == 4500
    assert seen_kwargs["min_tokens"] == 0, "must disable ctxwin's own size floor"
    assert seen_kwargs["est_tokens"] == 20000


def test_hardcap_fit_est_never_exceeds_the_original(monkeypatch):
    """Defensive: even if clearing's own estimate came back larger (should
    not happen, but never trust it blindly), the result is capped at orig."""
    msgs = [{"role": "user", "content": "x"}]
    cleared = [{"role": "user", "content": "cleared"}]
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results",
                        lambda m, **kw: (cleared, {"cleared": 1}))
    monkeypatch.setattr(A, "_est_tokens", lambda m, tools=None: 999999)
    assert A._rr_hardcap_fit_est(msgs, None, 20000) == 20000


def test_hardcap_fit_est_returns_orig_when_nothing_was_cleared(monkeypatch):
    msgs = [{"role": "user", "content": "x"}]
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results",
                        lambda m, **kw: (m, {"cleared": 0}))
    assert A._rr_hardcap_fit_est(msgs, None, 20000) == 20000


def test_hardcap_fit_est_off_when_flag_off(monkeypatch):
    msgs = [{"role": "user", "content": "x"}]
    cleared = [{"role": "user", "content": "cleared"}]
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results",
                        lambda m, **kw: (cleared, {"cleared": 7}))
    monkeypatch.setattr(A, "_est_tokens",
                        lambda m, tools=None: 1000 if m is cleared else 20000)
    monkeypatch.setattr(A.config, "get_flag",
                        lambda name, default=True: False
                        if name == "hard_cap_fit_clearing" else default)
    assert A._rr_hardcap_fit_est(msgs, None, 20000) == 20000


def test_hardcap_fit_est_off_when_clearing_master_flag_off(monkeypatch):
    msgs = [{"role": "user", "content": "x"}]
    cleared = [{"role": "user", "content": "cleared"}]
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results",
                        lambda m, **kw: (cleared, {"cleared": 7}))
    monkeypatch.setattr(A, "_est_tokens",
                        lambda m, tools=None: 1000 if m is cleared else 20000)
    monkeypatch.setattr(A.config, "get_flag",
                        lambda name, default=True: False
                        if name == "old_tool_result_clearing" else default)
    assert A._rr_hardcap_fit_est(msgs, None, 20000) == 20000


def test_hardcap_fit_est_trivial_inputs_never_raise(monkeypatch):
    assert A._rr_hardcap_fit_est([], None, 0) == 0
    assert A._rr_hardcap_fit_est(None, None, 20000) == 20000
    assert A._rr_hardcap_fit_est("not a list", None, 20000) == 20000


def test_hardcap_fit_est_fails_open_on_exception(monkeypatch):
    msgs = [{"role": "user", "content": "x"}]

    def boom(*a, **kw):
        raise RuntimeError("ctxwin exploded")
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results", boom)
    assert A._rr_hardcap_fit_est(msgs, None, 20000) == 20000


# --------------------------------------------------------------------------- #
# _rr_set_request_fit stashes g.rr_hardcap_est only when usable
# --------------------------------------------------------------------------- #

def test_set_request_fit_stashes_hardcap_est_when_usable(monkeypatch):
    monkeypatch.setattr(A, "_hard_cap_provider_usable", lambda: True)
    monkeypatch.setattr(A, "_rr_hardcap_fit_est", lambda m, t, e: 4321)
    monkeypatch.setattr(A, "_rr_compute_sent_est", lambda m, t, e: e)
    with A.app.test_request_context():
        A._rr_set_request_fit([{"role": "user", "content": "x"}], None, 20000)
        assert A.g.rr_hardcap_est == 4321


def test_set_request_fit_skips_hardcap_est_when_not_usable(monkeypatch):
    monkeypatch.setattr(A, "_hard_cap_provider_usable", lambda: False)
    monkeypatch.setattr(A, "_rr_hardcap_fit_est",
                        lambda m, t, e: (_ for _ in ()).throw(
                            AssertionError("must not run when no hard-cap provider is usable")))
    monkeypatch.setattr(A, "_rr_compute_sent_est", lambda m, t, e: e)
    with A.app.test_request_context():
        A._rr_set_request_fit([{"role": "user", "content": "x"}], None, 20000)
        assert getattr(A.g, "rr_hardcap_est", "MISSING") == "MISSING"


def test_set_request_fit_never_raises_when_hardcap_helper_errors(monkeypatch):
    monkeypatch.setattr(A, "_hard_cap_provider_usable", lambda: True)

    def boom(*a, **kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(A, "_rr_hardcap_fit_est", boom)
    monkeypatch.setattr(A, "_rr_compute_sent_est", lambda m, t, e: e)
    with A.app.test_request_context():
        sent = A._rr_set_request_fit([{"role": "user", "content": "x"}], None, 20000)
        assert sent == 20000, "the ordinary sent estimate is unaffected"


# --------------------------------------------------------------------------- #
# _window_fits uses g.rr_hardcap_est, only for a hard-cap pid
# --------------------------------------------------------------------------- #

def test_window_fits_lets_groq_take_a_turn_that_only_fits_after_clearing(monkeypatch):
    """The core behaviour the owner asked for: a 20000-token turn whose
    GROQ-known window is 8000 is dismissed on the raw size, but fits once
    g.rr_hardcap_est (what clearing would leave) is 5000."""
    monkeypatch.setattr(A, "_model_ctx_info", lambda pid, model: (8000, "learned"))
    with A.app.test_request_context():
        assert A._window_fits("groq", "qwen/qwen3.8-27b", 20000) is False, \
            "no hardcap estimate set yet -- behaves exactly as before"
        A.g.rr_hardcap_est = 5000
        assert A._window_fits("groq", "qwen/qwen3.8-27b", 20000) is True, \
            "the cleared size fits groq's known window"


def test_window_fits_only_lowers_never_raises_the_size(monkeypatch):
    """A hardcap estimate LARGER than the raw est (should not happen, but
    defend anyway) must never make the hop look bigger than it is."""
    monkeypatch.setattr(A, "_model_ctx_info", lambda pid, model: (8000, "learned"))
    with A.app.test_request_context():
        A.g.rr_hardcap_est = 90000          # larger than the raw est below
        with_bigger_hc = A._window_fits("groq", "qwen/qwen3.8-27b", 20000)
        del A.g.rr_hardcap_est
        without_hc = A._window_fits("groq", "qwen/qwen3.8-27b", 20000)
        assert with_bigger_hc == without_hc, "a larger hardcap estimate changes nothing"


def test_window_fits_hardcap_est_never_applies_to_other_providers(monkeypatch):
    """g.rr_hardcap_est exists to help ONLY a pid in _PROVIDER_HARD_REQUEST_CAP
    (groq today). A normal provider with the same small known window must
    still be judged on the raw size."""
    monkeypatch.setattr(A, "_model_ctx_info", lambda pid, model: (8000, "learned"))
    with A.app.test_request_context():
        A.g.rr_hardcap_est = 5000
        assert A._window_fits("nvidia", "some-8k-model", 20000) is False, \
            "nvidia is not a hard-request-cap provider; the cleared estimate must not apply"


def test_window_fits_flag_off_makes_the_estimate_never_stashed(monkeypatch):
    """End-to-end: with the flag off, _rr_hardcap_fit_est returns the
    original size, so even when usable, g.rr_hardcap_est never shrinks the
    fit decision below what it always was."""
    monkeypatch.setattr(A, "_hard_cap_provider_usable", lambda: True)
    monkeypatch.setattr(A, "_rr_compute_sent_est", lambda m, t, e: e)
    monkeypatch.setattr(A, "_model_ctx_info", lambda pid, model: (8000, "learned"))
    msgs = [{"role": "user", "content": "x"}]
    cleared = [{"role": "user", "content": "cleared"}]
    monkeypatch.setattr(A.ctxwin, "clear_old_tool_results",
                        lambda m, **kw: (cleared, {"cleared": 7}))
    monkeypatch.setattr(A, "_est_tokens",
                        lambda m, tools=None: 1000 if m is cleared else 20000)
    monkeypatch.setattr(A.config, "get_flag",
                        lambda name, default=True: False
                        if name == "hard_cap_fit_clearing" else default)
    with A.app.test_request_context():
        A._rr_set_request_fit(msgs, None, 20000)
        assert A._window_fits("groq", "qwen/qwen3.8-27b", 20000) is False, \
            "flag off: no fit improvement, byte-for-byte the old behaviour"
