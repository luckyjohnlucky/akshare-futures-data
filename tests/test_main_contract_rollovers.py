import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

import fetch_main_contracts as module


class MainContractMappingTests(unittest.TestCase):
    def _frames(self):
        return {
            "dce": pd.DataFrame({"合约": ["V2701", "PP2701", "L2701"]}),
            "czce": pd.DataFrame({"合约": ["TA701", "MA701", "SA701", "FG701"]}),
            "shfe": pd.DataFrame({"合约": ["RB2701", "HC2701"]}),
        }

    def test_extracts_nine_symbols_without_relying_on_row_order(self):
        frames = self._frames()
        frames["dce"] = pd.DataFrame({"合约": ["L2701", "V2701", "PP2701"]})
        result = module.extract_main_contracts(frames)
        self.assertEqual(len(result), 9)
        self.assertEqual(result["V0"], "V2701")
        self.assertEqual(result["TA0"], "TA701")
        self.assertEqual(result["RB0"], "RB2701")

    def test_supports_legacy_comma_separated_akshare_return(self):
        frames = self._frames()
        frames["dce"] = "V2701,PP2701,L2701"
        result = module.extract_main_contracts(frames)
        self.assertEqual(result["V0"], "V2701")
        self.assertEqual(result["PP0"], "PP2701")
        self.assertEqual(result["L0"], "L2701")

    def test_rejects_empty_legacy_string(self):
        frames = self._frames()
        frames["dce"] = ""
        with self.assertRaisesRegex(ValueError, "为空"):
            module.extract_main_contracts(frames)

    def test_rejects_incomplete_snapshot(self):
        frames = self._frames()
        frames["shfe"] = pd.DataFrame({"合约": ["RB2701"]})
        with self.assertRaisesRegex(ValueError, "缺少"):
            module.extract_main_contracts(frames)

    def test_rejects_duplicate_target_contract(self):
        frames = self._frames()
        frames["dce"] = pd.DataFrame({"合约": ["V2701", "V2705", "PP2701", "L2701"]})
        with self.assertRaisesRegex(ValueError, "重复"):
            module.extract_main_contracts(frames)

    def test_calls_each_exchange_once(self):
        fake_ak = Mock()
        fake_ak.futures_main_contract_sina.side_effect = [
            self._frames()["dce"],
            self._frames()["czce"],
            self._frames()["shfe"],
        ]
        result = module.fetch_current_main_contracts(fake_ak)
        self.assertEqual(len(result), 9)
        self.assertEqual(fake_ak.futures_main_contract_sina.call_count, 3)
        self.assertEqual(
            [call.kwargs["symbol"] for call in fake_ak.futures_main_contract_sina.call_args_list],
            ["dce", "czce", "shfe"],
        )

    def test_first_snapshot_has_no_false_rollover_and_second_change_is_marked(self):
        contracts = {
            "V0": "V2701", "TA0": "TA701", "MA0": "MA701",
            "PP0": "PP2701", "L0": "L2701", "SA0": "SA701",
            "FG0": "FG701", "RB0": "RB2701", "HC0": "HC2701",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main_contract_rollovers.csv"
            self.assertEqual(module.append_rollover_snapshot(contracts, path, "2026-12-15T15:00:00+08:00"), 9)
            changed = dict(contracts)
            changed["RB0"] = "RB2705"
            self.assertEqual(module.append_rollover_snapshot(changed, path, "2026-12-16T15:00:00+08:00"), 9)
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            rb_rows = [row for row in rows if row["symbol"] == "RB0"]
            self.assertEqual(rb_rows[0]["is_rollover"], "false")
            self.assertEqual(rb_rows[0]["previous_main_contract"], "")
            self.assertEqual(rb_rows[1]["is_rollover"], "true")
            self.assertEqual(rb_rows[1]["rollover_from"], "RB2701")
            self.assertEqual(rb_rows[1]["rollover_to"], "RB2705")
            self.assertEqual(rb_rows[1]["rollover_observed_at"], "2026-12-16T15:00:00+08:00")

    def test_same_observation_is_idempotent(self):
        contracts = {
            "V0": "V2701", "TA0": "TA701", "MA0": "MA701",
            "PP0": "PP2701", "L0": "L2701", "SA0": "SA701",
            "FG0": "FG701", "RB0": "RB2701", "HC0": "HC2701",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main_contract_rollovers.csv"
            timestamp = "2026-12-15T15:00:00+08:00"
            self.assertEqual(module.append_rollover_snapshot(contracts, path, timestamp), 9)
            self.assertEqual(module.append_rollover_snapshot(contracts, path, timestamp), 0)
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 9)

    def test_incomplete_input_does_not_create_or_overwrite_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main_contract_rollovers.csv"
            with self.assertRaisesRegex(ValueError, "九个品种"):
                module.append_rollover_snapshot({"V0": "V2701"}, path, "2026-12-15T15:00:00+08:00")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
