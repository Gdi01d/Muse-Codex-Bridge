import importlib.util
from pathlib import Path
import sys
import unittest

spec = importlib.util.spec_from_file_location(
    "doorbell_resident",
    Path(__file__).resolve().parent.parent / "scripts" / "doorbell_resident.py")
resident = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resident)


class ShouldStopTests(unittest.TestCase):
    def test_reconciliation_errors_stop(self):
        for text in ("interrupted execution; reconcile manually",
                     "comment outcome unknown; rerun only to reconcile",
                     "specification changed; reconcile before continuing",
                     "another doorbell owns this queue"):
            self.assertTrue(resident.should_stop(text), text)

    def test_transient_errors_retry(self):
        for text in ("gh failed (exit 1); no automatic retry",
                     "Session busy: remains queued", ""):
            self.assertFalse(resident.should_stop(text), text)


if __name__ == "__main__":
    unittest.main()
