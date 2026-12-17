import json
import tempfile
import unittest
from pathlib import Path

from track_main_contract_rollovers import (
    EXPECTED,
    extract_main_contracts,
    update_rollover_state,
)


def sample_frames():
    return {
        "dce": "V2701,PP2701,L2701",
        "czce": "TA2701,MA2701,SA2701,FG2701",
        "shfe": "RB2701,HC2701",
    }


class MainContractSiteRolloverTests(unittest.TestCase):
    def test_extracts_all_nine_products_by_code_not_row_order(self):
        result = extract_main_contracts(sample_frames())
        self.assertEqual(set(result), set(EXPECTED))
        self.assertEqual(result["V0"], "V2701")
        self.assertEqual(result["TA0"], "TA2701")
        self.assertEqual(result["RB0"], "RB2701")

    def test_missing_product_fails_closed(self):
        frames = sample_frames()
        frames["dce"] = "V2701,PP2701"
        with self.assertRaisesRegex(ValueError, "缺少"):
            extract_main_contracts(frames)

    def test_first_poll_is_baseline_and_unchanged_poll_writes_no_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = {symbol: prefix + "2701" for symbol, prefix in EXPECTED.items()}
            self.assertEqual(update_rollover_state(first, path, "2026-12-17T09:00:00+08:00"), 0)
            before = path.read_text(encoding="utf-8")
            self.assertEqual(update_rollover_state(first, path, "2026-12-17T09:30:00+08:00"), 0)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            state = json.loads(before)
            self.assertEqual(state["rollovers"], [])

    def test_changed_contract_creates_one_rollover_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = {symbol: prefix + "2701" for symbol, prefix in EXPECTED.items()}
            second = dict(first)
            second["RB0"] = "RB2705"
            update_rollover_state(first, path, "2026-12-17T09:00:00+08:00")
            count = update_rollover_state(second, path, "2026-12-17T09:30:00+08:00")
            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            self.assertEqual(len(state["rollovers"]), 1)
            event = state["rollovers"][0]
            self.assertEqual(event["symbol"], "RB0")
            self.assertEqual(event["previous_main_contract"], "RB2701")
            self.assertEqual(event["new_main_contract"], "RB2705")
            self.assertEqual(event["marker"], "ROLLOVER")
            self.assertEqual(event["observed_at"], "2026-12-17T09:30:00+08:00")

    def test_corrupt_state_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            before = path.read_text(encoding="utf-8")
            contracts = {symbol: prefix + "2701" for symbol, prefix in EXPECTED.items()}
            with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                update_rollover_state(contracts, path, "2026-12-17T09:30:00+08:00")
            self.assertEqual(path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
