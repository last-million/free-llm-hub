"""Measure, and maybe improve, one model guide (model_guides/<family>.md) on live models.

Run it by hand while the hub is running; it never edits the live guide:

    python scripts/prompt_tune.py --family glm --model nvidia/z-ai/glm-5.3 \
        --model dahl/zai-org/GLM-5.3-Flash --generations 2 --trials 2 --max-calls 200

Every request goes through the hub's own /v1/chat/completions with "_no_craft": true (so the
hub's own briefs and guide stay out of the measurement) and counts against --max-calls. The
reviser is --reviser-model (default "best"). Output, in <hub state>/prompt-tune/:
  <family>-<stamp>.json   the whole report (scores, failures, history)
  <family>-<stamp>.md     the proposed guide file, only when one beat the current guide on
                          the held-out scenarios -- review it, then copy it over the live file
                          yourself if you agree.
See prompttune.py for the rules.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import prompttune  # noqa: E402


def _post(hub, body, api_key, timeout):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(hub.rstrip("/") + "/v1/chat/completions", data=data,
                                 headers={"Content-Type": "application/json"})
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def make_ask(hub, api_key, timeout, max_tokens):
    def ask(model, messages, tools):
        body = {"model": model, "messages": messages, "stream": False,
                "max_tokens": max_tokens, "_no_craft": True}
        if tools:
            body["tools"] = tools
        try:
            data = _post(hub, body, api_key, timeout)
        except (urllib.error.URLError, OSError, ValueError):
            return None
        ch = (data.get("choices") or [None])[0] if isinstance(data, dict) else None
        msg = ch.get("message") if isinstance(ch, dict) else None
        if not isinstance(msg, dict):
            return None
        return {"content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or [],
                "finish_reason": ch.get("finish_reason")}
    return ask


def make_revise(hub, api_key, timeout, model):
    def revise(prompt):
        body = {"model": model, "stream": False, "max_tokens": 3000, "_no_craft": True,
                "messages": [{"role": "system", "content": prompttune.REVISER_RULES},
                             {"role": "user", "content": prompt}]}
        try:
            data = _post(hub, body, api_key, timeout)
        except (urllib.error.URLError, OSError, ValueError):
            return ""
        ch = (data.get("choices") or [None])[0] if isinstance(data, dict) else None
        msg = ch.get("message") if isinstance(ch, dict) else None
        return (msg or {}).get("content") or ""
    return revise


def _state_dir():
    try:
        import config
        return str(config.state_dir())
    except Exception:                                            # noqa: BLE001
        return os.path.join(os.path.expanduser("~"), ".free-llm-hub")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--family", required=True, help="guide file name, e.g. glm (model_guides/glm.md)")
    ap.add_argument("--model", action="append", required=True,
                    help="provider/model to test with (repeat for several)")
    ap.add_argument("--scenarios", default=os.path.join(ROOT, "prompttune_scenarios.json"))
    ap.add_argument("--generations", type=int, default=2)
    ap.add_argument("--trials", type=int, default=2)
    ap.add_argument("--max-calls", type=int, default=200)
    ap.add_argument("--required", action="append", default=[],
                    help="text every candidate must keep (repeatable)")
    ap.add_argument("--hub", default="http://127.0.0.1:8787")
    ap.add_argument("--api-key", default=os.environ.get("FREE_LLM_HUB_API_KEY", ""))
    ap.add_argument("--reviser-model", default="best")
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--max-tokens", type=int, default=800)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    path = os.path.join(ROOT, "model_guides", args.family + ".md")
    if not os.path.isfile(path):
        print("no guide file: %s" % path)
        return 2
    with open(path, encoding="utf-8") as fh:
        comments, seed = prompttune.split_guide(fh.read())
    errs = prompttune.gate(seed, args.required)
    if errs:
        print("the current guide does not pass the gate: %s" % errs)
        return 2
    scenarios = prompttune.load_scenarios(args.scenarios)
    report = prompttune.run(
        seed, scenarios,
        make_ask(args.hub, args.api_key, args.timeout, args.max_tokens),
        make_revise(args.hub, args.api_key, args.timeout, args.reviser_model),
        args.model, args.family, generations=args.generations, trials=args.trials,
        max_calls=args.max_calls, required=args.required)
    out = args.out or prompttune.default_out_dir(_state_dir())
    os.makedirs(out, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rpath = os.path.join(out, "%s-%s.json" % (args.family, stamp))
    with open(rpath, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    print("seed: train %.2f (worst %.2f), %d chars"
          % (report["seed"]["score"], report["seed"]["worst"], report["seed"]["chars"]))
    for h in report["history"][1:]:
        print("  %-14s %s" % (h["id"], h.get("rejected") or "train %.2f worst %.2f %d chars"
                              % (h["score"], h["worst"], h["chars"])))
    print("verdict: %s  (%d model calls)" % (report["verdict"], report["calls"]))
    print("report: %s" % rpath)
    if report.get("proposal"):
        ppath = os.path.join(out, "%s-%s.md" % (args.family, stamp))
        with open(ppath, "w", encoding="utf-8") as fh:
            fh.write(prompttune.proposal_file(comments, report["proposal"], report))
        print("proposal: %s  (review it; copy it over %s only if you agree)" % (ppath, path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
