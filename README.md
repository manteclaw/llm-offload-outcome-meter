# llm-offload-outcome-meter

Measure cheap-model offload honestly. If you route draft/review/
summary work from a primary model to cheaper models, the sticker
price tells you almost nothing: what matters is how often the cheap
output survives human verification, how often a retry rescues a
failed attempt, and *why* attempts fail. This tool aggregates your
offload usage log per lane and per model and reports exactly that.

## What it refuses to claim

"Tokens saved" is a counterfactual — you never ran the primary model,
so you cannot measure what it would have cost. This meter shows
`chars/4` only as a labelled estimate of text volume moved, never as
savings. Judge a model switch on **rework rate**
((fixed + discarded) / recorded verification outcomes) and
**cost-per-finished-run**, not on the cheap model's price alone.
Successes with no recorded outcome are "unrecorded", never inferred
as kept.

## Log format (JSONL, one row per attempt or outcome)

```json
{"ts": "2027-01-01T12:00:00Z", "lane": "draft-summary", "model": "cheap-model-a", "status": "error", "error": "empty response", "logical_call_id": "call-1", "tokens_in": 800, "tokens_out": 0, "prompt_chars": 3200, "output_chars": 0, "attempt_duration_ms": 9000}
{"ts": "2027-01-01T12:00:20Z", "lane": "draft-summary", "model": "cheap-model-b", "status": "success", "logical_call_id": "call-1", "tokens_in": 800, "tokens_out": 400, "prompt_chars": 3200, "output_chars": 1600}
{"ts": "2027-01-01T12:05:00Z", "lane": "draft-summary", "model": "cheap-model-b", "status": "outcome", "outcome": "kept"}
```

- `status`: `success`, `error`, `gate_refusal` (a pre-send gate
  refused the input; nothing was sent, `model` is null), or
  `outcome` (a verification verdict: `kept` / `fixed` / `discarded`).
- Attempts sharing a `logical_call_id` group into one logical call;
  success after >1 attempt is a *rescue*. Rows without an id are
  legacy attempts, each its own logical call.
- Gate refusals stay in lane/total counts but are excluded from
  model stats and logical attempts — they are not model failures.
- Failures are classified `empty | timeout | gate | http_429 | other`
  per lane and per model, so a timeout rescue, a gate refusal, and a
  429 hard stop never blend into one failure rate.
- `test: true` rows are excluded and counted. Optional `ab_variant`
  splits attempt success/latency (e.g. A/B-ing output-token floors).

A fictional sample log is in `examples/sample-usage.jsonl`.

## Usage

```sh
python3 llm_offload_outcome_meter.py --days 7 --log offload-usage.jsonl
python3 llm_offload_outcome_meter.py --days 30 --json   # machine-readable
# sample (fictional timestamps, so use a wide window):
python3 llm_offload_outcome_meter.py --days 3650 --log examples/sample-usage.jsonl
```

Log path defaults to `$OFFLOAD_USAGE_LOG` or `./offload-usage.jsonl`.
Wire your offload helper to append one row per attempt, record an
outcome row after a human (or primary model) verifies each draft,
and read the weekly report before switching models or lanes.

## Tests

```sh
python3 -m unittest discover tests
```

Standard library only. MIT licensed.
