from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doorbell_rotation as rotation


class RotationTests(unittest.TestCase):
    def card(self):
        return {field: f"原話 {field}\n  不要改寫  " for field in rotation.CARD_FIELDS}

    def test_complete_and_verbatim(self):
        card = self.card()
        original = deepcopy(card)
        validated = rotation.validate_card(card)
        self.assertEqual(validated, card)
        self.assertIsNot(validated, card)
        rendered = rotation.render_card(card)
        self.assertEqual(rendered, "\n\n".join(
            f"## {field}\n{card[field]}" for field in rotation.CARD_FIELDS))
        self.assertEqual(card, original)

    def test_exact_fields_and_nonempty_strings(self):
        for field in rotation.CARD_FIELDS:
            missing = self.card()
            del missing[field]
            with self.assertRaises(ValueError):
                rotation.validate_card(missing)
            for value in ("", " \n\t", None, 12, True, []):
                invalid = {**self.card(), field: value}
                with self.assertRaises(ValueError):
                    rotation.validate_card(invalid)
        for invalid in (None, [], {**self.card(), "extra": "no"}):
            with self.assertRaises(ValueError):
                rotation.render_card(invalid)

    def test_length_boundaries(self):
        card = {field: "x" for field in rotation.CARD_FIELDS}
        card["goal"] = "字" * 4000
        rotation.validate_card(card)
        with self.assertRaises(ValueError):
            rotation.validate_card({**card, "goal": "x" * 4001})
        card = {field: "x" * 2000 for field in rotation.CARD_FIELDS}
        card["goal"] = "x" * 4000
        rotation.validate_card(card)  # Exactly 16000.
        with self.assertRaises(ValueError):
            rotation.validate_card({**card, "completed": "x" * 2001})

    def test_unknown_running_and_malformed_rejected_without_mutation(self):
        for submission in (None, {}, "completed", {"state": []},
                           *({"state": state} for state in
                             ("unknown", "running", "intent", "queued", "inProgress", "done"))):
            record = {"thread_id": "old", "native_submission": submission}
            original = deepcopy(record)
            with self.assertRaises(ValueError):
                rotation.prepare_new_record(record)
            self.assertEqual(record, original)

    def test_terminal_receipts_and_history_preserved_deeply(self):
        for state in rotation.NATIVE_TERMINAL_STATES:
            record = {"thread_id": "old", "time": "original-time", "turn_id": "turn",
                      "status": "done", "payload": {"items": [1]},
                      "native_submission": {"state": state, "extra": [2]},
                      "history": [{"thread_id": "older", "time": "earlier"}]}
            original = deepcopy(record)
            result = rotation.prepare_new_record(record)
            self.assertEqual(record, original)
            for field in ("thread_id", "turn_id", "native_submission", "status"):
                self.assertNotIn(field, result)
            self.assertEqual(result["history"], [original["history"][0],
                {"thread_id": "old", "time": "original-time",
                 "native_submission": original["native_submission"]}])
            result["history"][-1]["native_submission"]["extra"].append(3)
            result["history"][0]["thread_id"] = "changed"
            result["payload"]["items"].append(2)
            self.assertEqual(record, original)

    def test_legacy_no_receipt_and_no_invented_time(self):
        result = rotation.prepare_new_record({"thread_id": "legacy", "status": "done"})
        self.assertEqual(result, {"history": [{"thread_id": "legacy", "time": None}]})
        record = {"payload": 1}
        result = rotation.prepare_new_record(record)
        self.assertEqual(result, {"payload": 1, "history": [{"thread_id": None, "time": None}]})
        self.assertEqual(len(result["history"]), 1)
        self.assertEqual(record, {"payload": 1})
        self.assertEqual(rotation.prepare_new_record({})["history"],
                         [{"thread_id": None, "time": None}])
        timed = rotation.prepare_new_record({"time": "caller-time", "history": []})
        self.assertEqual(timed["history"], [{"thread_id": None, "time": "caller-time"}])
        for record in (None, [], {"history": None}, {"history": [1]}):
            with self.assertRaises(ValueError):
                rotation.prepare_new_record(record)


if __name__ == "__main__":
    unittest.main()
