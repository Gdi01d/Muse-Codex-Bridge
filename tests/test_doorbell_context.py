import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_context as context


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def observe(self, count, thread="thread"):
        for number in range(count):
            result = context.observe(self.root, thread, str(number))
        return result

    def test_unknown_defaults_and_dedup(self):
        initial = context.snapshot(self.root, "thread")
        self.assertFalse(initial["known_total"])
        self.assertEqual(initial["count_basis"], "observed_since")
        result = self.observe(10)
        self.assertEqual((result["count"], result["observed"]), (10, 10))
        self.assertEqual([r["threshold"] for r in result["reminders"]], [5, 10])
        self.assertEqual(result["reminders"][-1]["strength"], "strong")
        self.assertTrue(context.observe(self.root, "thread", "9")["duplicate"])
        self.assertEqual(context.snapshot(self.root, "other")["count"], 0)

    def test_calibration_no_backfill_and_no_repeat(self):
        result = context.calibrate(self.root, "thread", 9)
        self.assertTrue(result["known_total"])
        self.assertEqual(result["reminders"], [])
        result = context.observe(self.root, "thread", "a")
        self.assertEqual(result["count"], 10)
        self.assertEqual(result["observed"], 1)
        self.assertEqual(len(result["reminders"]), 1)
        context.calibrate(self.root, "thread", 9)
        self.assertEqual(len(context.observe(self.root, "thread", "b")["reminders"]), 1)

    def test_settings_explicit_thresholds_and_strong(self):
        context.configure(self.root, {"thresholds": [2, 7]})
        result = self.observe(10)
        self.assertEqual([r["threshold"] for r in result["reminders"]], [2, 7, 10])
        self.assertEqual(result["reminders"][-1]["strength"], "strong")
        self.assertEqual(context.snapshot(self.root, "thread"),
                         {k: v for k, v in result.items() if k != "duplicate"})

    def test_disabled_and_manual(self):
        context.configure(self.root, {"enabled": False})
        self.assertEqual(self.observe(5)["reminders"], [])
        context.configure(self.root, {"enabled": True, "counting_mode": "manual"})
        result = context.observe(self.root, "thread", "manual")
        self.assertEqual(result["count"], 5)
        context.configure(self.root, {"counting_mode": "auto"})
        self.assertTrue(context.observe(self.root, "thread", "manual")["duplicate"])
        self.assertEqual(context.observe(self.root, "thread", "next")["reminders"], [])

    def test_strict_inputs(self):
        for settings in ({"enabled": 1}, {"interval": True}, {"interval": 0},
                         {"strong_at": 0}, {"counting_mode": "guess"},
                         {"thresholds": [2, 1]}, {"thresholds": [1, 1]},
                         {"thresholds": [False]}, {"unknown": 1}, []):
            with self.assertRaises(ValueError):
                context.configure(self.root, settings)
        for count in (-1, True, 1.5, 1_000_001):
            with self.assertRaises(ValueError):
                context.calibrate(self.root, "thread", count)
        for identifier in ("", " ", "a" * 1025, None):
            with self.assertRaises(ValueError):
                context.snapshot(self.root, identifier)
        context.calibrate(self.root, "thread", context.MAX_COUNT)
        with self.assertRaises(ValueError):
            context.observe(self.root, "thread", "overflow")
        self.assertEqual(context.snapshot(self.root, "thread")["observed"], 0)

    def test_concurrent_atomic_claim_and_private_paths(self):
        thread = "../../private-thread"
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda _: context.observe(self.root, thread, "private-event"), range(16)))
        result = context.snapshot(self.root, thread)
        self.assertEqual(result["count"], 1)
        files = list((self.root / "context-counts").glob("*.json"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertNotIn("private-thread", text + files[0].name)
        self.assertNotIn("private-event", text)
        self.assertEqual(json.loads(text)["count"], 1)
        self.assertTrue((self.root / "context-counts" / "mutation.claim").is_file())
        from chief_cat_doorbell import claim
        with claim(self.root / "context-counts" / "mutation.claim"):
            pass


if __name__ == "__main__":
    unittest.main()
