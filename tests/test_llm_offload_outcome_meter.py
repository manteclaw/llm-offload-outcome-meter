import os, sys, unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from llm_offload_outcome_meter import classify, measure

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=7)


def row(hours_ago=1, **kw):
    r = {"ts": (NOW - timedelta(hours=hours_ago)).isoformat(),
         "lane": "draft", "model": "cheap-a", "status": "success"}
    r.update(kw)
    return r


class ClassifyTests(unittest.TestCase):
    def test_causes(self):
        self.assertIsNone(classify(row()))
        self.assertIsNone(classify(row(status="outcome")))
        self.assertEqual(classify(row(status="gate_refusal")), "gate")
        self.assertEqual(classify(row(status="error", error="HTTP 429")), "http_429")
        self.assertEqual(classify(row(status="error", error="rate limit hit")), "http_429")
        self.assertEqual(classify(row(status="error", error="empty response")), "empty")
        self.assertEqual(classify(row(status="error", error="timed out")), "timeout")
        self.assertEqual(classify(row(status="error", error="boom")), "other")


class MeasureTests(unittest.TestCase):
    def test_logical_grouping_and_rescued(self):
        m = measure([
            row(status="error", error="empty", logical_call_id="c1"),
            row(model="cheap-b", logical_call_id="c1"),
            row(logical_call_id="c2"),
        ], CUTOFF)
        self.assertEqual(m["logical"]["logical_calls"], 2)
        self.assertEqual(m["logical"]["logical_success"], 2)
        self.assertEqual(m["logical"]["rescued"], 1)
        self.assertEqual(m["logical"]["attempts"], 3)

    def test_gate_refusal_excluded_from_models_and_attempts(self):
        m = measure([
            row(status="gate_refusal", model=None, error="gate"),
            row(logical_call_id="c1"),
        ], CUTOFF)
        self.assertNotIn("unknown", m["models"])
        self.assertEqual(m["lanes"]["draft"]["error_causes"]["gate"], 1)
        self.assertEqual(m["logical"]["attempts"], 1)
        self.assertEqual(m["unknown_model"]["gate_refusal_excluded_from_models"], 1)

    def test_test_rows_excluded_and_old_rows_ignored(self):
        m = measure([row(test=True), row(hours_ago=24 * 30), row()], CUTOFF)
        self.assertEqual(m["total"]["calls"], 1)
        self.assertEqual(m["logical"]["excluded_test_rows"], 1)

    def test_outcomes_rework_and_unrecorded(self):
        m = measure([
            row(logical_call_id="c1"), row(logical_call_id="c2"),
            row(logical_call_id="c3"),
            row(status="outcome", outcome="kept"),
            row(status="outcome", outcome="fixed"),
        ], CUTOFF)
        lane = m["lanes"]["draft"]
        self.assertEqual(lane["outcomes_recorded"], 2)
        self.assertEqual(lane["outcomes_unrecorded"], 1)  # never inferred
        self.assertEqual(lane["rework_rate"], 0.5)
        self.assertEqual(lane["kept_rate"], 0.5)

    def test_no_outcomes_means_no_rework_rate(self):
        m = measure([row()], CUTOFF)
        self.assertIsNone(m["models"]["cheap-a"]["rework_rate"])

    def test_error_causes_per_model(self):
        m = measure([
            row(status="error", error="empty"),
            row(status="error", error="timeout"),
            row(model="cheap-b", status="error", error="429 too many requests"),
        ], CUTOFF)
        self.assertEqual(m["models"]["cheap-a"]["error_causes"]["empty"], 1)
        self.assertEqual(m["models"]["cheap-a"]["error_causes"]["timeout"], 1)
        self.assertEqual(m["models"]["cheap-b"]["error_causes"]["http_429"], 1)
        self.assertEqual(m["total"]["failures"], 3)

    def test_legacy_rows_are_own_logical_calls(self):
        m = measure([row(), row()], CUTOFF)
        self.assertEqual(m["logical"]["legacy_attempts"], 2)
        self.assertEqual(m["logical"]["logical_calls"], 2)

    def test_ab_variants(self):
        m = measure([
            row(status="error", error="empty", ab_variant="floor-2000",
                attempt_duration_ms=8000),
            row(ab_variant="floor-4000", attempt_duration_ms=4000),
        ], CUTOFF)
        self.assertEqual(m["ab_variants"]["floor-2000"]["success_rate"], 0.0)
        self.assertEqual(m["ab_variants"]["floor-4000"]["avg_attempt_ms"], 4000)


if __name__ == "__main__":
    unittest.main()
