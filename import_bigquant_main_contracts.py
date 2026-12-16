#!/usr/bin/env python3
"""Import BigQuant cn_future_dominant CSV exports into isolated audit outputs."""
from __future__ import annotations
import argparse, csv, json, re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

PRODUCTS = {
    "rb": ("RB0", "SHF"), "hc": ("HC0", "SHF"),
    "sa": ("SA0", "CZC"), "fg": ("FG0", "CZC"),
    "ta": ("TA0", "CZC"), "ma": ("MA0", "CZC"),
    "l": ("L0", "DCE"), "pp": ("PP0", "DCE"),
    "v": ("V0", "DCE"), "pvc": ("V0", "DCE"),
}
INPUT_FIELDS = ("date", "instrument", "dominant", "product_code")
OBSERVATION_FIELDS = (
    "trade_date", "symbol", "product_code", "continuous_instrument",
    "main_contract", "source_main_contract", "exchange", "mapping_status", "source",
)
ROLLOVER_FIELDS = (
    "symbol", "previous_contract", "new_contract", "previous_observation_date",
    "first_observed_date", "rollover_trade_date", "rollover_date_status", "source",
)
SOURCE = "BigQuant cn_future_dominant CSV export"
CONTRACT_RE = re.compile(r"^([A-Za-z]+)(\d{3,4})\.([A-Za-z]+)$")

def normalize_date(value: Any) -> str:
    raw = str(value).strip()
    if not raw:
        raise ValueError("date is empty")
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid trade date: {value!r}") from exc

def read_source(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"BigQuant CSV not found: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(INPUT_FIELDS) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"BigQuant CSV missing columns: {sorted(missing)}")
        rows = list(reader)
    if not rows:
        raise ValueError("BigQuant CSV contains no data rows")
    return rows

def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    output, seen = [], set()
    for raw in rows:
        product = str(raw.get("product_code", "")).strip().lower()
        if product not in PRODUCTS:
            raise ValueError(f"unsupported product_code: {raw.get('product_code')!r}")
        symbol, expected_exchange = PRODUCTS[product]
        provider_prefix = "v" if product == "pvc" else product
        trade_date = normalize_date(raw.get("date", ""))
        continuous = str(raw.get("instrument", "")).strip()
        source_contract = str(raw.get("dominant", "")).strip()
        match = CONTRACT_RE.fullmatch(source_contract)
        if not match:
            raise ValueError(f"invalid dominant contract code: {source_contract!r}")
        prefix, delivery, exchange = match.groups()
        if prefix.lower() != provider_prefix or exchange.upper() != expected_exchange:
            raise ValueError(f"dominant contract does not match product/exchange: {product!r} -> {source_contract!r}")
        expected_continuous = f"{provider_prefix}8888.{expected_exchange}"
        if continuous.lower() != expected_continuous.lower()
            raise ValueError(f"unexpected continuous instrument for {product}: {continuous!r}; expected {expected_continuous!r}")
        key = (trade_date, symbol)
        if key in seen:
            raise ValueError(f"duplicate date/product mapping: {key}")
        seen.add(key)
        output.append({
            "trade_date": trade_date, "symbol": symbol, "product_code": product,
            "continuous_instrument": continuous, "main_contract": prefix.upper() + delivery,
            "source_main_contract": source_contract, "exchange": expected_exchange,
            "mapping_status": "source_provided", "source": SOURCE,
        })
    return sorted(output, key=lambda row: (row["symbol"], row["trade_date"]))

def derive_observed_changes(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["symbol"]].append(row)
    events = []
    for symbol, product_rows in grouped.items():
        product_rows.sort(key=lambda row: row["trade_date"])
        previous = None
        for row in product_rows:
            if previous and row["main_contract"] != previous["main_contract"]:
                events.append({
                    "symbol": symbol, "previous_contract": previous["main_contract"],
                    "new_contract": row["main_contract"],
                    "previous_observation_date": previous["trade_date"],
                    "first_observed_date": row["trade_date"], "rollover_trade_date": "",
                    "rollover_date_status": "boundary_only", "source": SOURCE,
                })
            previous = row
    return sorted(events, key=lambda row: (row["symbol"], row["first_observed_date"]))

def write_csv_atomic(path: Path, fields: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)

def build(input_path: Path, output_dir: Path) -> dict[str, Any]:
    rows = normalize_rows(read_source(input_path))
    events = derive_observed_changes(rows)
    write_csv_atomic(output_dir / "bigquant_main_contract_observations.csv", OBSERVATION_FIELDS, rows)
    write_csv_atomic(output_dir / "bigquant_main_contract_rollovers.csv", ROLLOVER_FIELDS, events)
    manifest = {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE, "input_file": input_path.name, "rows": len(rows),
        "products": sorted({row["symbol"] for row in rows}),
        "start_date": min(row["trade_date"] for row in rows),
        "end_date": max(row["trade_date"] for row in rows),
        "observed_contract_changes": len(events), "rollover_dates_exact": False,
        "note": "Source mappings preserved; change rows are observation bounds only. No missing dates or CZCE contract years inferred.",
    }
    target = output_dir / "bigquant_main_contract_manifest.json"
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(target)
    return manifest

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="CSV exported from BigQuant cn_future_dominant")
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    args = parser.parse_args()
    print(json.dumps(build(args.input, args.output_dir), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
