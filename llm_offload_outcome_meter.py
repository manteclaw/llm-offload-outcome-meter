#!/usr/bin/env python3
"""Measure cheap-model offload honestly.

Aggregates a JSONL usage log per lane AND per model: calls, success,
tokens in/out, prompt/output chars, plus human verification outcomes
(kept/fixed/discarded). Outcome rows are not calls; successes without
an outcome row are "unrecorded", never inferred.

The counterfactual "primary-model tokens saved" is NOT measured and
this tool refuses to claim it: chars/4 is shown only as a labelled
estimate of text volume moved, never as a savings figure. Judge a
model switch on rework rate ((fixed+discarded) / recorded outcomes)
and cost-per-finished-run, not on the cheap model's sticker price.

Retries are grouped into logical calls: attempts sharing a
``logical_call_id`` count as ONE logical call (success if any attempt
succeeded; rescued = success after >1 attempt). Rows without an id
each count as their own logical call (labelled legacy attempts).
Test rows (``test: true``) are excluded and counted separately.
Optional ``ab_variant`` values split attempt success + latency, for
A/B-ing e.g. output-token floors.

Every non-success row is classified by error cause
(empty|timeout|gate|http_429|other) per lane AND per model, so a
timeout rescue, a pre-send gate refusal (nothing was sent), and a
429 hard stop are not blended into one failure rate. Gate refusals
are logged before any model is chosen (``model: null``): they stay
in lane/total calls for visibility but are EXCLUDED from model stats
and logical attempts — they are not model failures.

Usage: llm_offload_outcome_meter.py [--days 7] [--log PATH] [--json]
Log path defaults to $OFFLOAD_USAGE_LOG or ./offload-usage.jsonl.
"""
import argparse, collections, json, os, re, sys
from datetime import datetime, timedelta, timezone

OUTCOMES = ("kept", "fixed", "discarded")
CAUSES = ("empty", "timeout", "gate", "http_429", "other")


def classify(r):
    """Failure cause for a non-success row; None for success/outcome."""
    if r.get("status") in ("success", "outcome"):
        return None
    if r.get("status") == "gate_refusal":
        return "gate"
    e = str(r.get("error") or "").lower()
    if re.search(r"\b429\b|rate.?limit|too many requests", e):
        return "http_429"
    if "empty" in e:
        return "empty"
    if "timeout" in e or "timed out" in e:
        return "timeout"
    return "other"


def _blank():
    return {"calls": 0, "success": 0, "tokens_in": 0, "tokens_out": 0,
            "prompt_chars": 0, "output_chars": 0,
            "kept": 0, "fixed": 0, "discarded": 0,
            "error_causes": {c: 0 for c in CAUSES}}


def _finish(d):
    recorded = d["kept"] + d["fixed"] + d["discarded"]
    return {**d, "failures": sum(d["error_causes"].values()),
            "est_text_tokens_moved": round((d["prompt_chars"] + d["output_chars"]) / 4),
            "outcomes_recorded": recorded,
            "outcomes_unrecorded": max(d["success"] - recorded, 0),
            "kept_rate": round(d["kept"] / recorded, 4) if recorded else None,
            "rework_rate": round((d["fixed"] + d["discarded"]) / recorded, 4) if recorded else None}


def measure(rows, cutoff):
    """Aggregate parsed log rows at/after ``cutoff`` (aware datetime)."""
    lanes, models = collections.defaultdict(_blank), collections.defaultdict(_blank)
    logical, legacy_attempts, excluded_test = {}, 0, 0
    unknown_gate = unknown_nongate = 0
    ab = collections.defaultdict(
        lambda: {"attempts": 0, "success": 0, "attempt_ms": 0, "timed": 0})
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["ts"]).replace("Z", "+00:00"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        if r.get("test"):
            excluded_test += 1
            continue
        lane = lanes[r.get("lane", "?")]
        gate = r.get("status") == "gate_refusal"
        if not r.get("model") and r.get("status") != "outcome":
            if gate:
                unknown_gate += 1
            else:
                unknown_nongate += 1
        # Gate refusals never reached a model: lane/total only.
        model = None if gate else models[r.get("model") or "unknown"]
        if r.get("status") == "outcome":
            if r.get("outcome") in OUTCOMES:
                lane[r["outcome"]] += 1
                model[r["outcome"]] += 1
            continue
        cause = classify(r)
        for d in (lane, model):
            if d is None:
                continue
            d["calls"] += 1
            d["success"] += r.get("status") == "success"
            if cause:
                d["error_causes"][cause] += 1
            for k in ("tokens_in", "tokens_out", "prompt_chars", "output_chars"):
                d[k] += int(r.get(k) or 0)
        if not gate:  # gate refusals are not attempts; nothing was sent
            lid = r.get("logical_call_id")
            if not lid:
                legacy_attempts += 1
                lid = "legacy-%d" % legacy_attempts
            g = logical.setdefault(
                lid, {"attempts": 0, "success": False, "lane": r.get("lane", "?")})
            g["attempts"] += 1
            g["success"] = g["success"] or r.get("status") == "success"
        if r.get("ab_variant"):
            v = ab[str(r["ab_variant"])]
            v["attempts"] += 1
            v["success"] += r.get("status") == "success"
            if r.get("attempt_duration_ms") is not None:
                v["attempt_ms"] += int(r["attempt_duration_ms"])
                v["timed"] += 1
    out = {k: _finish(v) for k, v in sorted(lanes.items(), key=lambda kv: -kv[1]["calls"])}
    mods = {k: _finish(v) for k, v in sorted(models.items(), key=lambda kv: -kv[1]["calls"])}
    tot = {k: sum(v[k] for v in out.values()) for k in
           ("calls", "success", "tokens_in", "tokens_out", "est_text_tokens_moved",
            "kept", "fixed", "discarded", "outcomes_recorded", "outcomes_unrecorded")}
    tot["error_causes"] = {c: sum(v["error_causes"][c] for v in out.values()) for c in CAUSES}
    tot["failures"] = sum(tot["error_causes"].values())
    lg = list(logical.values())
    lsucc = sum(g["success"] for g in lg)
    attempts = sum(g["attempts"] for g in lg)
    return {
        "total": tot,
        "logical": {
            "logical_calls": len(lg), "logical_success": lsucc,
            "logical_success_rate": round(lsucc / len(lg), 4) if lg else None,
            "attempts": attempts,
            "attempt_success_rate": round(tot["success"] / attempts, 4) if attempts else None,
            "avg_attempts_per_logical": round(attempts / len(lg), 3) if lg else None,
            "rescued": sum(1 for g in lg if g["success"] and g["attempts"] > 1),
            "multi_attempt": sum(1 for g in lg if g["attempts"] > 1),
            "legacy_attempts": legacy_attempts,
            "excluded_test_rows": excluded_test},
        "ab_variants": {k: {**v,
                            "success_rate": round(v["success"] / v["attempts"], 4) if v["attempts"] else None,
                            "avg_attempt_ms": round(v["attempt_ms"] / v["timed"]) if v["timed"] else None}
                        for k, v in sorted(ab.items())},
        "unknown_model": {
            "rows": unknown_gate + unknown_nongate,
            "gate_refusal_excluded_from_models": unknown_gate,
            "non_gate_unknown_model": unknown_nongate,
            "note": "gate_refusal rows have model=null because they are logged "
                    "before any model is chosen and nothing is sent; excluded "
                    "from model stats + logical attempts, kept in lane/total "
                    "calls. Non-gate model=null rows are legacy/missing-model, "
                    "bucketed model=unknown."},
        "lanes": out, "models": mods,
        "note": "est_text_tokens_moved=chars/4 estimate of text volume moved, "
                "not measured primary-model savings; outcomes_unrecorded="
                "successes with no recorded verification outcome, never "
                "inferred; error_causes per lane+model (gate excluded from "
                "models, see unknown_model)"}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--log", default=os.environ.get("OFFLOAD_USAGE_LOG",
                                                   "./offload-usage.jsonl"))
    p.add_argument("--json", action="store_true")
    x = p.parse_args(argv)
    cutoff = datetime.now(timezone.utc) - timedelta(days=x.days)
    try:
        lines = open(os.path.expanduser(x.log)).read().splitlines()
    except FileNotFoundError:
        lines = []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    m = measure(rows, cutoff)
    tot, lo = m["total"], m["logical"]
    if x.json:
        print(json.dumps({"days": x.days, **m}, indent=1))
        return 0
    def failstr(v):
        nz = [f"{c}={n}" for c, n in v["error_causes"].items() if n]
        return " fail[" + " ".join(nz) + "]" if nz else ""
    print(f"Offload {x.days}d: calls={tot['calls']} success={tot['success']} "
          f"offload_tokens={tot['tokens_in'] + tot['tokens_out']} "
          f"est_text_moved~{tot['est_text_tokens_moved']}tok "
          f"(chars/4 estimate, NOT measured primary-model savings)")
    print(f"  failures={tot['failures']} " +
          " ".join(f"{c}={tot['error_causes'][c]}" for c in CAUSES))
    um = m["unknown_model"]
    if um["rows"]:
        print(f"  unknown-model rows={um['rows']}: "
              f"gate_refusal={um['gate_refusal_excluded_from_models']} "
              f"(model=null, nothing sent, excluded from model stats/logical "
              f"attempts) non_gate={um['non_gate_unknown_model']} "
              f"(legacy/missing model, bucketed unknown)")
    print(f"  outcomes: kept={tot['kept']} fixed={tot['fixed']} "
          f"discarded={tot['discarded']} unrecorded={tot['outcomes_unrecorded']}")
    print(f"  logical calls={lo['logical_calls']} success={lo['logical_success']} "
          f"({(lo['logical_success_rate'] or 0):.0%}) attempts={lo['attempts']} "
          f"avg_attempts={lo['avg_attempts_per_logical']} rescued={lo['rescued']} "
          f"multi_attempt={lo['multi_attempt']} legacy_attempts={lo['legacy_attempts']} "
          f"excluded_test={lo['excluded_test_rows']}")
    for k, v in m["ab_variants"].items():
        print(f"  AB {k}: attempts={v['attempts']} ok={v['success']} "
              f"({(v['success_rate'] or 0):.0%}) avg_attempt_ms={v['avg_attempt_ms']}")
    for k, v in m["models"].items():
        oc = (f"kept {v['kept']}/fixed {v['fixed']}/discarded {v['discarded']} "
              f"rework={v['rework_rate']:.0%}" if v["outcomes_recorded"]
              else "no outcomes recorded")
        print(f"  model {k}: calls={v['calls']} ok={v['success']} "
              f"tok={v['tokens_in'] + v['tokens_out']} {oc} "
              f"unrecorded={v['outcomes_unrecorded']}{failstr(v)}")
    for k, v in m["lanes"].items():
        print(f"  {k}: calls={v['calls']} ok={v['success']} "
              f"tok={v['tokens_in'] + v['tokens_out']} "
              f"est_moved~{v['est_text_tokens_moved']} kept={v['kept']} "
              f"fixed={v['fixed']} discarded={v['discarded']}{failstr(v)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
