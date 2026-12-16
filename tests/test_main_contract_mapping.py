import csv
import unittest
from unittest.mock import Mock, patch

import pandas as pd

import build_main_contract_rollovers as module


def self_continuous_rows():
    return [{
        "trade_date": "2026-12-15", "quality_status": "valid",
        "open": "100", "high": "105", "low": "98", "close": "103",
        "volume": "1200", "open_interest": "4500",
    }]


class ContractCodeEnumerationTests(unittest.TestCase):
    def test_all_supported_exchanges_use_four_digit_year_month(self):
        self.assertEqual(
            module.candidate_contract_codes("V", "DCE", 2025, 2025)[:2],
            ["V2501", "V2502"],
        )
        self.assertIn("RB2512", module.candidate_contract_codes("RB", "SHFE", 2025, 2025))
        self.assertEqual(
            module.candidate_contract_codes("TA", "CZCE", 2025, 2025)[:2],
            ["TA2501", "TA2502"],
        )
        self.assertIn("TA2612", module.candidate_contract_codes("TA", "CZCE", 2026, 2026))

    def test_czce_years_do_not_collapse_to_one_digit(self):
        codes = module.candidate_contract_codes("TA", "CZCE", 2017, 2027)
        self.assertEqual(len(codes), 132)
        self.assertIn("TA1701", codes)
        self.assertIn("TA2701", codes)


class LifecycleEligibilityTests(unittest.TestCase):
    def test_czce_three_digit_contract_code_resolves_from_last_trade_date(self):
        from contract_lifecycle import czce_code_to_sina
        from datetime import date
        self.assertEqual(
            czce_code_to_sina("TA712", "TA", date(2026, 12, 15), date(2027, 12, 15)),
            "TA2712",
        )

    def test_hc2712_is_excluded_before_its_exchange_listing_date(self):
        class FakeAK:
            def futures_contract_info_shfe(self, date):
                return pd.DataFrame([
                    {"合约代码": "HC2612", "上市日": "2025-12-15", "到期日": "2026-12-15"},
                    {"合约代码": "HC2712", "上市日": "2026-12-16", "到期日": "2027-12-15"},
                ])
        result = module.load_product_lifecycle(
            FakeAK(), "HC0", "HC", "SHFE", ["2026-12-15"]
        )
        self.assertEqual(result["candidate_codes"], ["HC2612"])
        self.assertEqual(result["eligible_candidates_by_date"]["2026-12-15"], ["HC2612"])
        self.assertTrue(any(
            row["candidate_contract"] == "HC2712"
            and row["exclusion_reason"] == "before_first_trade_date"
            for row in result["exclusions"]
        ))

    def test_ta2712_becomes_eligible_on_its_listing_date(self):
        class FakeAK:
            def futures_contract_info_czce(self, date):
                return pd.DataFrame([
                    {"合约代码": "TA612", "产品代码": "TA", "第一交易日": "2025-12-15", "最后交易日": "2026-12-15"},
                    {"合约代码": "TA712", "产品代码": "TA", "第一交易日": "2026-12-15", "最后交易日": "2027-12-15"},
                ])
        result = module.load_product_lifecycle(
            FakeAK(), "TA0", "TA", "CZCE", ["2026-12-14", "2026-12-15"]
        )
        self.assertEqual(result["eligible_candidates_by_date"]["2026-12-14"], ["TA2612"])
        self.assertEqual(
            result["eligible_candidates_by_date"]["2026-12-15"],
            ["TA2612", "TA2712"],
        )

    def test_dce_future_contract_is_not_a_candidate_before_first_trade_date(self):
        class FakeAK:
            def futures_contract_info_dce(self):
                return pd.DataFrame([
                    {"合约": "V2601", "开始交易日": "20261215", "最后交易日": "20270115"},
                    {"合约": "V2701", "开始交易日": "20261216", "最后交易日": "20271215"},
                ])
        result = module.load_product_lifecycle(
            FakeAK(), "V0", "V", "DCE", ["2026-12-15"]
        )
        self.assertEqual(result["candidate_codes"], ["V2601"])
        self.assertEqual(result["eligible_candidates_by_date"]["2026-12-15"], ["V2601"])
        self.assertTrue(any(
            row["candidate_contract"] == "V2701"
            and row["exclusion_reason"] == "before_first_trade_date"
            for row in result["exclusions"]
        ))


class DailyMappingTests(unittest.TestCase):
    def setUp(self):
        self.continuous = [{
            "trade_date": "2026-12-14",
            "quality_status": "valid",
            "open": "100", "high": "105", "low": "98", "close": "103",
            "volume": "1200", "open_interest": "4500",
        }]
        self.contract = pd.DataFrame([{
            "trade_date": "2026-12-14",
            "open": 100.0, "high": 105.0, "low": 98.0, "close": 103.0,
            "volume": 1200, "hold": 4500,
        }])

    def test_unique_exact_six_field_match_is_confirmed(self):
        rows = module.build_daily_observations(
            "RB0", self.continuous, {"RB2701": self.contract}, 24
        )
        self.assertEqual(rows[0]["mapping_status"], "confirmed")
        self.assertEqual(rows[0]["main_contract"], "RB2701")
        self.assertEqual(rows[0]["matched_contract_count"], 1)

    def test_multiple_exact_matches_are_ambiguous(self):
        rows = module.build_daily_observations(
            "RB0",
            self.continuous,
            {"RB2701": self.contract, "RB2705": self.contract.copy()},
            24,
        )
        self.assertEqual(rows[0]["mapping_status"], "ambiguous")
        self.assertEqual(rows[0]["main_contract"], "")
        self.assertEqual(rows[0]["matched_contract_count"], 2)

    def test_source_failure_prevents_claiming_unique_mapping(self):
        rows = module.build_daily_observations(
            "RB0", self.continuous, {"RB2701": self.contract}, 24, ["RB2705"]
        )
        self.assertEqual(rows[0]["mapping_status"], "incomplete_source")
        self.assertEqual(rows[0]["main_contract"], "")
        self.assertEqual(rows[0]["matched_contracts"], "RB2701")

    def test_non_matching_bar_is_not_guessed_from_open_interest(self):
        wrong = self.contract.copy()
        wrong.loc[0, "close"] = 104
        rows = module.build_daily_observations(
            "RB0", self.continuous, {"RB2701": wrong}, 24
        )
        self.assertEqual(rows[0]["mapping_status"], "unmatched")
        self.assertEqual(rows[0]["main_contract"], "")

    def test_invalid_continuous_bar_is_not_mapped(self):
        row = {**self.continuous[0], "quality_status": "invalid_ohlc"}
        rows = module.build_daily_observations(
            "RB0", [row], {"RB2701": self.contract}, 24
        )
        self.assertEqual(rows[0]["mapping_status"], "invalid_continuous_bar")
        self.assertEqual(rows[0]["main_contract"], "")

    def test_missing_match_field_is_not_treated_as_match(self):
        row = {**self.continuous[0], "open_interest": ""}
        rows = module.build_daily_observations(
            "RB0", [row], {"RB2701": self.contract}, 24
        )
        self.assertEqual(rows[0]["mapping_status"], "insufficient_continuous_data")


class RolloverEventTests(unittest.TestCase):
    def _row(self, day, contract, status="confirmed"):
        return {
            "trade_date": day,
            "symbol": "RB0",
            "main_contract": contract if status == "confirmed" else "",
            "mapping_status": status,
        }

    def test_adjacent_confirmed_contract_change_has_exact_date(self):
        rows = [
            self._row("2026-12-14", "RB2701"),
            self._row("2026-12-15", "RB2705"),
        ]
        events = module.derive_rollover_events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["rollover_status"], "confirmed")
        self.assertEqual(events[0]["rollover_trade_date"], "2026-12-15")
        self.assertEqual(events[0]["previous_contract"], "RB2701")
        self.assertEqual(events[0]["new_contract"], "RB2705")

    def test_unknown_day_produces_bounded_not_fabricated_date(self):
        rows = [
            self._row("2026-12-14", "RB2701"),
            self._row("2026-12-15", "", "unmatched"),
            self._row("2026-12-16", "RB2705"),
        ]
        events = module.derive_rollover_events(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["rollover_status"], "bounded")
        self.assertEqual(events[0]["rollover_trade_date"], "")
        self.assertEqual(events[0]["lower_bound_trade_date"], "2026-12-14")
        self.assertEqual(events[0]["upper_bound_trade_date"], "2026-12-16")
        self.assertEqual(events[0]["unknown_observation_days"], 1)

    def test_unknown_gap_with_same_contract_does_not_create_rollover(self):
        rows = [
            self._row("2026-12-14", "RB2701"),
            self._row("2026-12-15", "", "unmatched"),
            self._row("2026-12-16", "RB2701"),
        ]
        self.assertEqual(module.derive_rollover_events(rows), [])


class FetchHandlingTests(unittest.TestCase):
    def test_invalid_contract_code_is_expected_not_found(self):
        class InvalidParameterError(Exception):
            pass

        fake = Mock()
        fake.futures_zh_daily_sina.side_effect = InvalidParameterError("no such contract")
        code, status, frame, error = module.fetch_one_contract("RB2602", fake)
        self.assertEqual((code, status, frame, error), ("RB2602", "not_found", None, None))
        self.assertEqual(fake.futures_zh_daily_sina.call_count, 1)

    def test_key_error_is_retried_and_reported_as_failure(self):
        fake = Mock()
        fake.futures_zh_daily_sina.side_effect = KeyError("empty history has no columns")
        code, status, frame, error = module.fetch_one_contract(
            "RB2602", fake, retries=2, retry_delay=0
        )
        self.assertEqual(code, "RB2602")
        self.assertEqual(status, "failed")
        self.assertIsNone(frame)
        self.assertIn("KeyError", error)
        self.assertEqual(fake.futures_zh_daily_sina.call_count, 2)

    def test_empty_dataframe_is_no_data_not_proof_of_absent_contract(self):
        fake = Mock()
        fake.futures_zh_daily_sina.return_value = pd.DataFrame()
        code, status, frame, error = module.fetch_one_contract("RB2602", fake)
        self.assertEqual((code, status, frame), ("RB2602", "no_data", None))
        self.assertIn("returned no rows", error)
        self.assertEqual(fake.futures_zh_daily_sina.call_count, 1)

    def test_known_empty_sina_payload_keyerror_is_recorded_as_no_data(self):
        fake = Mock()
        fake.futures_zh_daily_sina.side_effect = KeyError(
            "None of [Index(['date', 'open', 'high', 'low', 'close', 'volume', 'hold', 'settle'], dtype='str')] are in the [columns]"
        )
        code, status, frame, error = module.fetch_one_contract(
            "TA2712", fake, retries=3, retry_delay=0
        )
        self.assertEqual(code, "TA2712")
        self.assertEqual(status, "no_data")
        self.assertIsNone(frame)
        self.assertIn("empty Sina payload", error)
        self.assertIn("original error: KeyError:", error)
        self.assertIn("settle", error)
        self.assertEqual(fake.futures_zh_daily_sina.call_count, 1)

    def test_no_data_status_is_preserved_in_match_evidence(self):
        evidence = module.build_daily_match_evidence(
            "TA0", self_continuous_rows(), ["TA2712"], {},
            no_data_contracts=["TA2712"],
        )
        self.assertEqual(evidence[0]["candidate_request_status"], "no_data")
        self.assertEqual(evidence[0]["contract_bar_status"], "not_available")
        self.assertEqual(evidence[0]["exact_six_field_match"], "false")


class BuildAllTests(unittest.TestCase):
    EXPECTED_CONTRACTS = {
        "V0": "V2601", "PP0": "PP2601", "L0": "L2601",
        "TA0": "TA2601", "MA0": "MA2601", "SA0": "SA2601", "FG0": "FG2601",
        "RB0": "RB2601", "HC0": "HC2601",
    }

    def _write_daily_inputs(self, directory):
        import csv
        from pathlib import Path

        values = {
            "open": "100", "high": "105", "low": "98", "close": "103",
            "volume": "1200", "open_interest": "4500",
        }
        for symbol in module.PRODUCTS:
            path = Path(directory) / f"{symbol}_daily_bars.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(
                    handle,
                    fieldnames=[
                        "symbol", "trading_date", "open", "high", "low",
                        "close", "volume", "open_interest", "quality_status",
                    ],
                )
                writer.writeheader()
                writer.writerow({
                    "symbol": symbol, "trading_date": "2026-12-15",
                    **values, "quality_status": "valid",
                })

    def _fake_ak(self, failing_code=None, no_data_code=None):
        expected = self.EXPECTED_CONTRACTS

        class FakeAK:
            def __init__(self):
                self.timeout = None

            def set_timeout(self, value):
                self.timeout = value

            def futures_contract_info_dce(self):
                return pd.DataFrame([
                    {"合约": "V2601", "开始交易日": "20260101", "最后交易日": "20270115"},
                    {"合约": "PP2601", "开始交易日": "20260101", "最后交易日": "20270115"},
                    {"合约": "L2601", "开始交易日": "20260101", "最后交易日": "20270115"},
                ])

            def futures_contract_info_czce(self, date):
                return pd.DataFrame([
                    {"合约代码": "TA2601", "产品代码": "TA", "第一交易日": "20260101", "最后交易日": "20270115"},
                    {"合约代码": "MA2601", "产品代码": "MA", "第一交易日": "20260101", "最后交易日": "20270115"},
                    {"合约代码": "SA2601", "产品代码": "SA", "第一交易日": "20260101", "最后交易日": "20270115"},
                    {"合约代码": "FG2601", "产品代码": "FG", "第一交易日": "20260101", "最后交易日": "20270115"},
                ])

            def futures_contract_info_shfe(self, date):
                return pd.DataFrame([
                    {"合约代码": "RB2601", "上市日": "2026-01-01", "到期日": "2027-01-15"},
                    {"合约代码": "HC2601", "上市日": "2026-01-01", "到期日": "2027-01-15"},
                ])

            def futures_zh_daily_sina(self, symbol):
                if symbol == failing_code:
                    raise RuntimeError("simulated network failure")
                if symbol == no_data_code:
                    raise KeyError(
                        "None of [Index(['date', 'open', 'high', 'low', 'close', 'volume', 'hold', 'settle'], dtype='str')] are in the [columns]"
                    )
                if symbol not in expected.values():
                    class InvalidParameterError(Exception):
                        pass
                    raise InvalidParameterError("no such contract")
                return pd.DataFrame([{
                    "date": "2026-12-15",
                    "open": 100, "high": 105, "low": 98, "close": 103,
                    "volume": 1200, "hold": 4500,
                }])

        return FakeAK()

    def test_build_all_writes_nine_confirmed_rows_without_network(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            self._write_daily_inputs(directory)
            fake_ak = self._fake_ak()
            manifest = module.build_all(
                output_dir=Path(directory), workers=1, retries=1,
                ak_module=fake_ak,
            )
            self.assertEqual(fake_ak.timeout, (10, 30))
            with (Path(directory) / "main_contract_observations.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 9)
            self.assertTrue(all(row["mapping_status"] == "confirmed" for row in rows))
            self.assertEqual(
                {row["symbol"]: row["main_contract"] for row in rows},
                self.EXPECTED_CONTRACTS,
            )
            with (Path(directory) / "main_contract_rollovers.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                self.assertEqual(list(csv.DictReader(handle)), [])
            self.assertTrue(manifest["complete"])
            self.assertTrue(manifest["source_requests_complete"])
            self.assertTrue(manifest["mapping_coverage_complete"])
            self.assertTrue(manifest["outputs_written"])
            evidence_path = Path(directory) / module.MATCH_EVIDENCE_PATH.name
            with evidence_path.open("r", encoding="utf-8-sig", newline="") as handle:
                evidence = list(csv.DictReader(handle))
            self.assertEqual(len(evidence), 9)
            self.assertEqual(
                sum(row["exact_six_field_match"] == "true" for row in evidence), 9
            )
            matched = next(row for row in evidence if row["exact_six_field_match"] == "true")
            self.assertEqual(matched["continuous_open"], "100")
            self.assertEqual(matched["contract_open"], "100")
            self.assertEqual(matched["contract_open_interest"], "4500")
            self.assertEqual(manifest["match_evidence"]["covered_observation_days"], 9)
            self.assertEqual(manifest["match_evidence"]["uncovered_observation_days"], 0)
            saved_manifest = json.loads(
                (Path(directory) / "main_contract_mapping_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(saved_manifest["failed_candidate_requests"], 0)

    def test_transaction_rolls_back_all_three_csvs_if_evidence_replace_fails(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {
                module.OBSERVATIONS_PATH.name: root / module.OBSERVATIONS_PATH.name,
                module.ROLLOVERS_PATH.name: root / module.ROLLOVERS_PATH.name,
                module.MATCH_EVIDENCE_PATH.name: root / module.MATCH_EVIDENCE_PATH.name,
            }
            for name, path in paths.items():
                path.write_text(f"previous {name}\\n", encoding="utf-8")
            before = {name: path.read_bytes() for name, path in paths.items()}
            original_replace = Path.replace

            def fail_on_evidence_stage(source, target):
                if source.name == f".{module.MATCH_EVIDENCE_PATH.name}.staged":
                    raise OSError("simulated evidence replace failure")
                return original_replace(source, target)

            with patch.object(Path, "replace", autospec=True, side_effect=fail_on_evidence_stage):
                with self.assertRaisesRegex(OSError, "evidence replace failure"):
                    module._write_outputs_transactionally(
                        root, [], [], []
                    )
            self.assertEqual(
                {name: path.read_bytes() for name, path in paths.items()},
                before,
            )

    def test_no_data_candidate_fails_closed_and_preserves_all_outputs(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            self._write_daily_inputs(directory)
            root = Path(directory)
            observations = root / "main_contract_observations.csv"
            rollovers = root / "main_contract_rollovers.csv"
            evidence = root / module.MATCH_EVIDENCE_PATH.name
            with observations.open("w", encoding="utf-8-sig", newline="") as handle:
                csv.DictWriter(handle, fieldnames=module.OBSERVATION_FIELDS).writeheader()
            rollovers.write_text("previous events\\n", encoding="utf-8")
            with evidence.open("w", encoding="utf-8-sig", newline="") as handle:
                csv.DictWriter(handle, fieldnames=module.MATCH_EVIDENCE_FIELDS).writeheader()
            paths = [observations, rollovers, evidence]
            before = [path.read_bytes() for path in paths]

            with self.assertRaisesRegex(RuntimeError, "不可用候选 1 个"):
                module.build_all(
                    output_dir=root, workers=1, retries=1,
                    ak_module=self._fake_ak(no_data_code="V2601"),
                )

            self.assertEqual([path.read_bytes() for path in paths], before)
            import json
            manifest = json.loads(
                (root / "main_contract_mapping_manifest.json").read_text(encoding="utf-8")
            )
            self.assertFalse(manifest["source_requests_complete"])
            self.assertEqual(manifest["no_data_candidate_requests"], 1)
            self.assertEqual(manifest["products"]["V0"]["no_data_contract_codes"], ["V2601"])
            self.assertEqual(len(manifest["no_data_details"]), 1)
            self.assertIn("original error: KeyError:", manifest["no_data_details"][0]["error"])
            self.assertFalse(manifest["outputs_written"])

    def test_source_failure_does_not_overwrite_previous_outputs(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            self._write_daily_inputs(directory)
            observations = Path(directory) / "main_contract_observations.csv"
            rollovers = Path(directory) / "main_contract_rollovers.csv"
            with observations.open("w", encoding="utf-8-sig", newline="") as handle:
                csv.DictWriter(handle, fieldnames=module.OBSERVATION_FIELDS).writeheader()
            rollovers.write_text("previous events\n", encoding="utf-8")
            previous_observations = observations.read_bytes()
            previous_rollovers = rollovers.read_bytes()
            evidence = Path(directory) / module.MATCH_EVIDENCE_PATH.name
            with evidence.open("w", encoding="utf-8-sig", newline="") as handle:
                csv.DictWriter(handle, fieldnames=module.MATCH_EVIDENCE_FIELDS).writeheader()
            previous_evidence = evidence.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "不可用候选"):
                module.build_all(
                    output_dir=Path(directory), workers=1, retries=1,
                    ak_module=self._fake_ak(failing_code="V2601"),
                )
            self.assertEqual(observations.read_bytes(), previous_observations)
            self.assertEqual(rollovers.read_bytes(), previous_rollovers)
            self.assertEqual(evidence.read_bytes(), previous_evidence)
            self.assertTrue((Path(directory) / "main_contract_mapping_manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
