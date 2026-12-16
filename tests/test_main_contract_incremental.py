import csv
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import build_main_contract_rollovers as module


EXPECTED = {
    "V0": "V2601", "PP0": "PP2601", "L0": "L2601",
    "TA0": "TA2601", "MA0": "MA2601", "SA0": "SA2601", "FG0": "FG2601",
    "RB0": "RB2601", "HC0": "HC2601",
}
VALUES = {
    "open": "100", "high": "105", "low": "98", "close": "103",
    "volume": "1200", "open_interest": "4500",
}


class FakeAK:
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
        if symbol not in EXPECTED.values():
            class InvalidParameterError(Exception):
                pass
            raise InvalidParameterError("unlisted contract")
        return pd.DataFrame([
            {"date": "2026-12-14", "open": 100, "high": 105, "low": 98,
             "close": 103, "volume": 1200, "hold": 4500},
            {"date": "2026-12-15", "open": 100, "high": 105, "low": 98,
             "close": 103, "volume": 1200, "hold": 4500},
        ])


class IncrementalBuildTests(unittest.TestCase):
    def _prepare(self, directory, prior_contract_override=None):
        root = Path(directory)
        for symbol in module.PRODUCTS:
            path = root / f"{symbol}_daily_bars.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=[
                    "symbol", "trading_date", "open", "high", "low", "close",
                    "volume", "open_interest", "quality_status",
                ])
                writer.writeheader()
                for day in ("2026-12-14", "2026-12-15"):
                    writer.writerow({
                        "symbol": symbol, "trading_date": day, **VALUES,
                        "quality_status": "valid",
                    })

        prior = []
        for symbol in module.PRODUCTS:
            row = {field: "" for field in module.OBSERVATION_FIELDS}
            row.update({
                "trade_date": "2026-12-14", "symbol": symbol,
                "main_contract": (prior_contract_override if symbol == "V0" and prior_contract_override else EXPECTED[symbol]),
                "mapping_status": "confirmed", "matched_contract_count": "1",
                "matched_contracts": EXPECTED[symbol],
                "matched_fields": "|".join(module.MATCH_FIELDS),
                "candidate_count": "36", "successful_candidate_count": "36",
                "failed_candidate_count": "0", "source": module.SOURCE,
                "notes": "existing test observation",
            })
            prior.append(row)
        with (root / module.OBSERVATIONS_PATH.name).open(
            "w", encoding="utf-8-sig", newline=""
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=module.OBSERVATION_FIELDS)
            writer.writeheader()
            writer.writerows(prior)

    def _run(self, directory, **kwargs):
        return module.build_all(
            output_dir=Path(directory), workers=1, retries=1,
            ak_module=FakeAK(), start_date="2026-12-15",
            end_date="2026-12-15", **kwargs,
        )

    def test_date_range_adds_only_missing_rows_and_rebuilds_events(self):
        with tempfile.TemporaryDirectory() as directory:
            self._prepare(directory, prior_contract_override="V2605")
            manifest = self._run(directory)
            with (Path(directory) / module.OBSERVATIONS_PATH.name).open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 18)
            self.assertEqual(
                sum(row["trade_date"] == "2026-12-15" for row in rows), 9
            )
            self.assertEqual(manifest["inserted_observation_rows"], 9)
            self.assertEqual(manifest["preserved_existing_observation_rows"], 0)
            self.assertEqual(manifest["match_evidence"]["covered_observation_days"], 9)
            self.assertEqual(manifest["match_evidence"]["uncovered_observation_days"], 9)
            with (Path(directory) / module.MATCH_EVIDENCE_PATH.name).open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                evidence = list(csv.DictReader(handle))
            self.assertEqual(len(evidence), 9)
            with (Path(directory) / module.ROLLOVERS_PATH.name).open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                events = list(csv.DictReader(handle))
            v_events = [event for event in events if event["symbol"] == "V0"]
            self.assertEqual(len(v_events), 1)
            self.assertEqual(v_events[0]["previous_contract"], "V2605")
            self.assertEqual(v_events[0]["new_contract"], EXPECTED["V0"])
            self.assertEqual(v_events[0]["rollover_status"], "confirmed")
            self.assertEqual(v_events[0]["rollover_trade_date"], "2026-12-15")

    def test_rerun_is_idempotent_and_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            self._prepare(directory)
            self._run(directory)
            manifest = self._run(directory)
            with (Path(directory) / module.OBSERVATIONS_PATH.name).open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 18)
            self.assertEqual(manifest["inserted_observation_rows"], 0)
            self.assertEqual(manifest["preserved_existing_observation_rows"], 9)
            self.assertEqual(manifest["match_evidence"]["covered_observation_days"], 9)
            self.assertEqual(manifest["match_evidence"]["uncovered_observation_days"], 9)
            with (Path(directory) / module.MATCH_EVIDENCE_PATH.name).open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 18)

    def test_preserved_mapping_conflict_fails_without_writing_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            self._prepare(directory, prior_contract_override="V2605")
            observations = Path(directory) / module.OBSERVATIONS_PATH.name
            rollovers = Path(directory) / module.ROLLOVERS_PATH.name
            rollovers.write_text("prior events\\n", encoding="utf-8")
            before_observations = observations.read_bytes()
            before_rollovers = rollovers.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "已有映射与本次匹配证据不一致"):
                module.build_all(
                    output_dir=Path(directory), workers=1, retries=1,
                    ak_module=FakeAK(), start_date="2026-12-14",
                    end_date="2026-12-14",
                )
            self.assertEqual(observations.read_bytes(), before_observations)
            self.assertEqual(rollovers.read_bytes(), before_rollovers)
            self.assertFalse((Path(directory) / module.MATCH_EVIDENCE_PATH.name).exists())

    def test_existing_mapping_changes_only_with_explicit_replace_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            self._prepare(directory, prior_contract_override="V2605")
            self._run(directory)
            path = Path(directory) / module.OBSERVATIONS_PATH.name
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            prior = next(row for row in rows if row["symbol"] == "V0" and row["trade_date"] == "2026-12-14")
            self.assertEqual(prior["main_contract"], "V2605")

            module.build_all(
                output_dir=Path(directory), workers=1, retries=1,
                ak_module=FakeAK(), start_date="2026-12-14",
                end_date="2026-12-15", replace_existing=True,
            )
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            prior = next(row for row in rows if row["symbol"] == "V0" and row["trade_date"] == "2026-12-14")
            self.assertEqual(prior["main_contract"], EXPECTED["V0"])

    def test_invalid_date_range_is_rejected_before_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            self._prepare(directory)
            with self.assertRaisesRegex(ValueError, "must not exceed"):
                module.build_all(
                    output_dir=Path(directory), workers=1, retries=1,
                    ak_module=FakeAK(), start_date="2026-12-16",
                    end_date="2026-12-15",
                )


if __name__ == "__main__":
    unittest.main()
