import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock
from threading import Barrier

from track_main_contract_rollovers import (
    EXPECTED,
    extract_main_contracts,
    fetch_exchange_verification,
    fetch_current_main_contracts,
    find_contract_changes,
    update_rollover_state,
    _exchange_symbol_matches,
)


def sample_frames():
    return {
        "dce": "V2701,PP2701,L2701",
        "czce": "TA2701,MA2701,SA2701,FG2701",
        "shfe": "RB2701,HC2701",
    }



def sample_contracts(month="2701"):
    return {symbol: prefix + month for symbol, prefix in EXPECTED.items()}


class FakeFrame:
    def __init__(self, records):
        self.records = records
        self.empty = not records
        self.columns = set(records[0]) if records else set()

    def to_dict(self, orient="records"):
        if orient != "records":
            raise ValueError("unsupported orientation")
        return self.records


class MainContractSiteRolloverTests(unittest.TestCase):
    def test_sina_exchange_lists_are_fetched_concurrently(self):
        barrier = Barrier(3)
        ak = Mock()

        def fetch(*, symbol):
            barrier.wait(timeout=2)
            return sample_frames()[symbol]

        ak.futures_main_contract_sina.side_effect = fetch
        result = fetch_current_main_contracts(ak_module=ak)

        self.assertEqual(set(result), set(EXPECTED))
        self.assertEqual(ak.futures_main_contract_sina.call_count, 3)
        self.assertEqual(
            {call.kwargs["symbol"] for call in ak.futures_main_contract_sina.call_args_list},
            {"dce", "czce", "shfe"},
        )

    def test_sina_exchange_request_failure_rejects_entire_snapshot(self):
        ak = Mock()

        def fetch(*, symbol):
            if symbol == "czce":
                raise TimeoutError("simulated Sina timeout")
            return sample_frames()[symbol]

        ak.futures_main_contract_sina.side_effect = fetch
        with self.assertRaisesRegex(RuntimeError, "拒绝使用不完整快照"):
            fetch_current_main_contracts(ak_module=ak)
        self.assertEqual(ak.futures_main_contract_sina.call_count, 3)

    def test_sina_empty_exchange_response_rejects_entire_snapshot(self):
        ak = Mock()
        frames = sample_frames()
        frames["shfe"] = None
        ak.futures_main_contract_sina.side_effect = lambda *, symbol: frames[symbol]

        with self.assertRaisesRegex(ValueError, "shfe 主力合约数据为空"):
            fetch_current_main_contracts(ak_module=ak)
        self.assertEqual(ak.futures_main_contract_sina.call_count, 3)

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
            first = sample_contracts()
            self.assertEqual(update_rollover_state(first, path, "2026-12-17T09:00:00+08:00"), 0)
            before = path.read_text(encoding="utf-8")
            self.assertEqual(update_rollover_state(first, path, "2026-12-17T09:30:00+08:00"), 0)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            state = json.loads(before)
            self.assertEqual(state["rollovers"], [])

    def test_changed_contract_requires_exchange_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = sample_contracts()
            second = dict(first)
            second["RB0"] = "RB2705"
            update_rollover_state(first, path, "2026-12-17T09:00:00+08:00")
            with self.assertRaisesRegex(ValueError, "缺少交易所官方核验"):
                update_rollover_state(second, path, "2026-12-17T09:30:00+08:00")
            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(state["contracts"]["RB0"], "RB2701")
            self.assertEqual(state["rollovers"], [])

    def test_verified_change_creates_rollover_marker_with_official_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = sample_contracts()
            second = dict(first)
            second["RB0"] = "RB2705"
            update_rollover_state(first, path, "2026-12-17T09:00:00+08:00")
            verification = {
                "RB0": {
                    "source": "Official exchange daily quotes via AKShare futures_daily",
                    "market": "SHFE",
                    "trade_date": "20261216",
                    "volume": 12345.0,
                    "open_interest": 67890.0,
                    "check": "contract_present_with_positive_volume_and_open_interest",
                }
            }
            count = update_rollover_state(
                second, path, "2026-12-17T09:30:00+08:00", verification
            )
            state = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            self.assertEqual(len(state["rollovers"]), 1)
            event = state["rollovers"][0]
            self.assertEqual(event["symbol"], "RB0")
            self.assertEqual(event["previous_main_contract"], "RB2701")
            self.assertEqual(event["new_main_contract"], "RB2705")
            self.assertEqual(event["marker"], "ROLLOVER")
            self.assertEqual(event["exchange_verification"]["market"], "SHFE")
            self.assertEqual(event["observed_at"], "2026-12-17T09:30:00+08:00")

    def test_exchange_verification_rejects_inactive_contract(self):
        ak = Mock()
        ak.futures_daily.return_value = FakeFrame([
            {"symbol": "RB2705", "date": "20261216", "volume": 0, "open_interest": 100}
        ])
        with self.assertRaisesRegex(ValueError, "成交量或持仓量为零"):
            fetch_exchange_verification(
                [("RB0", "RB2701", "RB2705")], ak_module=ak, today=date(2026, 12, 17)
            )

    def test_exchange_verification_accepts_active_contract_and_records_metrics(self):
        ak = Mock()
        ak.futures_daily.return_value = FakeFrame([
            {"symbol": "TA703", "date": "20261216", "volume": 123, "open_interest": 456}
        ])
        result = fetch_exchange_verification(
            [("TA0", "TA2701", "TA2703")], ak_module=ak, today=date(2026, 12, 17)
        )
        self.assertEqual(result["TA0"]["market"], "CZCE")
        self.assertEqual(result["TA0"]["trade_date"], "20261216")
        self.assertEqual(result["TA0"]["exchange_contract"], "TA703")
        self.assertEqual(result["TA0"]["volume"], 123)
        self.assertEqual(result["TA0"]["open_interest"], 456)

    def test_czce_three_digit_exchange_code_matches_sina_four_digit_code(self):
        self.assertTrue(_exchange_symbol_matches("czce", "TA703", "TA2703"))
        self.assertTrue(_exchange_symbol_matches("czce", "MA703", "MA2703"))
        self.assertFalse(_exchange_symbol_matches("czce", "TA803", "TA2703"))
        self.assertFalse(_exchange_symbol_matches("shfe", "RB705", "RB2705"))

    def test_find_contract_changes_only_returns_differences(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = sample_contracts()
            second = dict(first)
            second["TA0"] = "TA2705"
            update_rollover_state(first, path, "2026-12-17T09:00:00+08:00")
            self.assertEqual(
                find_contract_changes(second, path),
                [("TA0", "TA2701", "TA2705")],
            )

    def test_corrupt_state_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            before = path.read_text(encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
                update_rollover_state(sample_contracts(), path, "2026-12-17T09:30:00+08:00")
            self.assertEqual(path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
