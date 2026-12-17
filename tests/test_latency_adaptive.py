"""Tests for P0 adaptive post-action verification polling."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_policy import FastVisualPointer, GroundingHit

from tests.test_vision_policy import FakeExecutor, ScriptedGrounder, SleepRecorder, hit, make_frame


class AdaptiveVerifyTests(unittest.TestCase):
    def _run(self, change_after_polls: int):
        before = make_frame((20, 40, 60))
        after = make_frame((240, 200, 60))
        sleep = SleepRecorder()

        def frames():
            # frame_provider is called only after each polling sleep.
            return after if len(sleep.calls) >= change_after_polls else before

        grounder = ScriptedGrounder([hit()])
        executor = FakeExecutor()
        pointer = FastVisualPointer(
            grounder,
            executor,
            frame_provider=frames,
            sleep=sleep,
            preview=False,
            confirm_preview=False,
            verify="change",
            settle_delay=0.25,
            verify_delays=(0.10, 0.12, 0.14),
        )
        result = pointer.click(before, "按钮")
        return result, sleep.calls, executor.names

    def test_first_poll_change_stops_immediately(self):
        result, sleeps, names = self._run(change_after_polls=1)
        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertEqual(names, ["click"])
        self.assertEqual(sleeps, [0.10])

    def test_second_poll_change_stops_before_third(self):
        result, sleeps, _ = self._run(change_after_polls=2)
        self.assertTrue(result.verified)
        self.assertEqual(sleeps, [0.10, 0.12])

    def test_no_change_uses_full_schedule_and_stays_unverified(self):
        result, sleeps, _ = self._run(change_after_polls=99)
        self.assertTrue(result.ok)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason, "clicked_no_visible_change")
        self.assertEqual(sleeps, [0.10, 0.12, 0.14])

    def test_grounding_hit_extra_survives_to_dict(self):
        hit_obj = GroundingHit(ok=True, center=(10.0, 20.0), extra={"speculative_hit": True})
        self.assertTrue(hit_obj.to_dict()["extra"]["speculative_hit"])


if __name__ == "__main__":
    unittest.main()
