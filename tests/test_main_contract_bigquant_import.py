import csv
import tempfile
import unittest
from pathlib import Path
import import_bigquant_main_contracts as module

class BigQuantImportTests(unittest.TestCase):
    def row(self, day="2026-12-01", product="rb", contract="rb2705.SHF", instrument="rb8888.SHF"):
        return {"date": day, "product_code": product, "dominant": contract, "instrument": instrument}

    def test_normalizes_shfe_and_preserves_source_code(self):
        row = module.normalize_rows([self.row()])[0]
        self.assertEqual((row["symbol"], row["main_contract"]), ("RB0", "RB2705"))
        self.assertEqual(row["source_main_contract"], "rb2705.SHF")
        self.assertEqual(row["mapping_status"], "source_provided")

    def test_preserves_czce_three_digit_code_without_guessing_century(self):
        row = module.normalize_rows([self.row(product="ta", contract="ta701.CZC", instrument="ta8888.CZC")])[0]
        self.assertEqual(row["main_contract"], "TA701")

    def test_accepts_v_as_pvc_alias(self):
        row = module.normalize_rows([self.row(product="v", contract="v2701.DCE", instrument="v8888.DCE")])[0]
        self.assertEqual(row["symbol"], "V0")

    def test_accepts_pvc_alias_with_native_v_contract_code(self):
        row = module.normalize_rows([self.row(product="pvc", contract="v2701.DCE", instrument="v8888.DCE")])[0]
        self.assertEqual(row["symbol"], "V0")
        self.assertEqual(row["main_contract"], "V2701")

    def test_rejects_duplicate_product_date(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            module.normalize_rows([self.row(), self.row()])

    def test_rejects_wrong_contract_product_or_exchange(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            module.normalize_rows([self.row(contract="hc2705.SHF")])

    def test_rejects_wrong_continuous_instrument(self):
        with self.assertRaisesRegex(ValueError, "unexpected continuous"):
            module.normalize_rows([self.row(instrument="rb8888.DCE")])

    def test_change_is_boundary_only_not_fabricated_exact_date(self):
        rows = module.normalize_rows([
            self.row(day="2026-11-30", contract="rb2701.SHF"),
            self.row(day="2026-12-10", contract="rb2705.SHF"),
        ])
        event = module.derive_observed_changes(rows)[0]
        self.assertEqual(event["rollover_trade_date"], "")
        self.assertEqual(event["rollover_date_status"], "boundary_only")

    def test_build_writes_isolated_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "export.csv"
            with source.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=module.INPUT_FIELDS)
                writer.writeheader()
                writer.writerow(self.row())
            output = root / "out"
            result = module.build(source, output)
            self.assertEqual(result["rows"], 1)
            self.assertTrue((output / "bigquant_main_contract_observations.csv").exists())
            self.assertTrue((output / "bigquant_main_contract_rollovers.csv").exists())
            self.assertTrue((output / "bigquant_main_contract_manifest.json").exists())

if __name__ == "__main__":
    unittest.main()
