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


def make_historical_state():
    state = make_state()
    state["baseline_observed_at"] = "2026-12-17T12:39:26+08:00"
    state["contracts"]["TA0"] = "TA2703"
    state["historical_rollovers"] = [{
        "effective_date": "2026-12-16",
        "symbol": "TA0",
        "previous_main_contract": "TA2701",
        "new_main_contract": "TA2703",
        "marker": "ROLLOVER",
        "detection_method": "historical_published_reports",
        "evidence": [
            {
                "source": "MySteel / 隆众资讯",
                "published_at": "2026-12-15T15:02:00+08:00",
                "trade_date": "2026-12-15",
                "main_contract": "PTA2701",
                "url": "https://www.mysteel.com/oilchem/a/26121515/F3B21D584CD9A732.html",
            },
            {
                "source": "MySteel / 隆众资讯",
                "published_at": "2026-12-16T15:03:00+08:00",
                "trade_date": "2026-12-16",
                "main_contract": "PTA2703",
                "url": "https://www.mysteel.com/oilchem/a/26121615/FCBD1A6B86AB498E.html",
            },
        ],
    }]
    return state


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

    def test_historical_date_only_event_marks_daily_without_fake_observation_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_historical_state()), encoding="utf-8")
            path = root / "output" / "TA0_daily_bars.csv"
            write_csv(path, ["symbol", "trading_date", "open", "close"], [
                {"symbol": "TA0", "trading_date": "2026-12-15", "open": "10", "close": "11"},
                {"symbol": "TA0", "trading_date": "2026-12-16", "open": "11", "close": "12"},
                {"symbol": "TA0", "trading_date": "2026-12-17", "open": "12", "close": "13"},
                {"symbol": "TA0", "trading_date": "2026-12-18", "open": "13", "close": "14"},
            ])

            first = apply_markers(state, root / "output")
            rows = read_csv(path)
            self.assertEqual(first["daily_files_updated"], 1)
            self.assertEqual(rows[0]["main_contract"], "")
            self.assertEqual(rows[0]["rollover"], "")
            self.assertEqual(rows[1]["main_contract"], "")
            self.assertEqual(rows[1]["previous_main_contract"], "TA2701")
            self.assertEqual(rows[1]["rollover"], "1")
            self.assertEqual(rows[1]["rollover_observed_at"], "")
            self.assertEqual(rows[1]["rollover_verified"], "true")
            self.assertEqual(rows[2]["main_contract"], "TA2703")
            self.assertEqual(rows[2]["rollover"], "0")
            self.assertEqual(rows[3]["main_contract"], "TA2703")

            snapshot = path.read_text(encoding="utf-8")
            second = apply_markers(state, root / "output")
            self.assertEqual(second["daily_files_updated"], 0)
            self.assertEqual(path.read_text(encoding="utf-8"), snapshot)

    def test_historical_date_only_event_leaves_transition_day_minutes_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state = root / "state.json"
            state.write_text(json.dumps(make_historical_state()), encoding="utf-8")
            path = root / "output" / "TA0_minute_bars.csv"
            write_csv(path, ["symbol", "datetime", "open", "close"], [
                {"symbol": "TA0", "datetime": "2026-12-16 09:01:00", "open": "10", "close": "11"},
                {"symbol": "TA0", "datetime": "2026-12-16 14:59:00", "open": "11", "close": "12"},
                {"symbol": "TA0", "datetime": "2026-12-17 09:01:00", "open": "12", "close": "13"},
                {"symbol": "TA0", "datetime": "2026-12-17 12:39:00", "open": "13", "close": "14"},
                {"symbol": "TA0", "datetime": "2026-12-17 12:40:00", "open": "14", "close": "15"},
            ])

            first = apply_markers(state, root / "output")
            rows = read_csv(path)
            self.assertEqual(first["minute_files_updated"], 1)
            self.assertEqual(rows[0]["main_contract"], "")
            self.assertEqual(rows[0]["rollover"], "")
            self.assertEqual(rows[1]["main_contract"], "")
            self.assertEqual(rows[1]["rollover"], "")
            for row in rows[2:]:
                self.assertEqual(row["main_contract"], "TA2703")
                self.assertEqual(row["rollover"], "0")
            snapshot = path.read_text(encoding="utf-8")
            second = apply_markers(state, root / "output")
            self.assertEqual(second["minute_files_updated"], 0)
            self.assertEqual(path.read_text(encoding="utf-8"), snapshot)

    def test_historical_event_chain_must_match_baseline_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "output").mkdir()
            state_data = make_historical_state()
            state_data["contracts"]["TA0"] = "TA2705"
            state = root / "state.json"
            state.write_text(json.dumps(state_data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "历史换月事件链与首次基准合约不一致"):
                apply_markers(state, root / "output")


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
