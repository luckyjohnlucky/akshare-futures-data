import csv
import json
import tempfile
import unittest
from pathlib import Path

from apply_main_contract_markers import apply_markers

SYMBOLS = ("V0", "PP0", "L0", "TA0", "MA0", "SA0", "FG0", "RB0", "HC0")


def make_state():
    contracts = {symbol: symbol[:-1] + "2705" for symbol in SYMBOLS}
    contracts["RB0"] = "RB2709"
    return {
        "schema_version": 1,
        "baseline_observed_at": "2026-12-17T09:00:00+08:00",
        "contracts": contracts,
        "rollovers": [{
            "observed_at": "2026-12-18T10:02:00+08:00",
            "symbol": "RB0",
            "previous_main_contract": "RB2705",
            "new_main_contract": "RB2709",
            "marker": "ROLLOVER",
            "detection_method": "first_observed_website_change",
            "exchange_verification": {"market": "SHFE", "trade_date": "20261217"},
        }],
    }


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path):
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class MainContractMarkerTests(unittest.TestCase):
    def test_daily_leaves_baseline_and_rollover_days_unassigned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_state()), encoding="utf-8")
            path = root / "output" / "RB0_daily_bars.csv"
            write_csv(path, ["symbol", "date", "open", "close"], [
                {"symbol": "RB0", "date": "2026-12-16", "open": "1", "close": "2"},
                {"symbol": "RB0", "date": "2026-12-17", "open": "2", "close": "3"},
                {"symbol": "RB0", "date": "2026-12-18", "open": "3", "close": "4"},
                {"symbol": "RB0", "date": "2026-12-21", "open": "4", "close": "5"},
            ])
            apply_markers(state, root / "output")
            rows = read_csv(path)
            self.assertEqual(rows[0]["main_contract"], "")
            self.assertEqual(rows[1]["main_contract"], "")
            self.assertEqual(rows[2]["rollover"], "1")
            self.assertEqual(rows[2]["main_contract"], "")
            self.assertEqual(rows[2]["previous_main_contract"], "RB2705")
            self.assertEqual(rows[2]["rollover_verified"], "true")
            self.assertEqual(rows[3]["main_contract"], "RB2709")
            self.assertEqual(rows[3]["rollover"], "0")

    def test_daily_accepts_production_trading_date_column(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_state()), encoding="utf-8")
            path = root / "output" / "RB0_daily_bars.csv"
            write_csv(path, ["symbol", "trading_date", "open", "close"], [
                {"symbol": "RB0", "trading_date": "2026-12-17", "open": "1", "close": "2"},
                {"symbol": "RB0", "trading_date": "2026-12-19", "open": "2", "close": "3"},
            ])
            apply_markers(state, root / "output")
            rows = read_csv(path)
            self.assertEqual(rows[0]["main_contract"], "")
            self.assertEqual(rows[1]["main_contract"], "RB2709")
            self.assertEqual(rows[1]["rollover"], "0")

    def test_minute_switches_at_first_available_bar_after_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_state()), encoding="utf-8")
            path = root / "output" / "RB0_minute_bars.csv"
            write_csv(path, ["symbol", "datetime", "close"], [
                {"symbol": "RB0", "datetime": "2026-12-17 08:59:00", "close": "1"},
                {"symbol": "RB0", "datetime": "2026-12-18 10:01:00", "close": "2"},
                {"symbol": "RB0", "datetime": "2026-12-18 10:03:00", "close": "3"},
            ])
            apply_markers(state, root / "output")
            rows = read_csv(path)
            self.assertEqual(rows[0]["main_contract"], "")
            self.assertEqual(rows[0]["rollover"], "")
            self.assertEqual(rows[1]["main_contract"], "RB2705")
            self.assertEqual(rows[1]["rollover"], "0")
            self.assertEqual(rows[2]["main_contract"], "RB2709")
            self.assertEqual(rows[2]["rollover"], "1")

    def test_rerun_is_idempotent_and_prices_are_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_state()), encoding="utf-8")
            path = root / "output" / "RB0_minute_bars.csv"
            write_csv(path, ["symbol", "datetime", "open", "high", "low", "close"], [
                {"symbol": "RB0", "datetime": "2026-12-18 10:03:00", "open": "1", "high": "3", "low": "1", "close": "2"},
            ])
            apply_markers(state, root / "output")
            first = path.read_text(encoding="utf-8")
            apply_markers(state, root / "output")
            self.assertEqual(path.read_text(encoding="utf-8"), first)
            row = read_csv(path)[0]
            self.assertEqual((row["open"], row["high"], row["low"], row["close"]), ("1", "3", "1", "2"))

    def test_event_chain_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state_data = make_state()
            state_data["contracts"]["RB0"] = "RB2710"
            state = root / "state.json"
            state.write_text(json.dumps(state_data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "事件链"):
                apply_markers(state, root / "output")


if __name__ == "__main__":
    unittest.main()
