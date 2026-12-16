#!/usr/bin/env python3
"""Reconstruct daily real-contract mappings for the nine Sina continuous series.

The script matches each existing continuous daily bar against the daily bars of
exchange-confirmed, date-eligible delivery-month contracts from Sina/AKShare sources. It does
not infer a contract from open-interest rank. A date is confirmed only when one
and only one real contract matches all six available fields exactly.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from contract_lifecycle import load_product_lifecycle

import pandas as pd

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
OBSERVATIONS_PATH = OUTPUT_DIR / "main_contract_observations.csv"
ROLLOVERS_PATH = OUTPUT_DIR / "main_contract_rollovers.csv"
MANIFEST_PATH = OUTPUT_DIR / "main_contract_mapping_manifest.json"
MATCH_EVIDENCE_PATH = OUTPUT_DIR / "main_contract_match_evidence.csv"

# Prefix and exchange determine the real exchange contract-code format.
PRODUCTS = {
    "V0": ("V", "DCE"),
    "PP0": ("PP", "DCE"),
    "L0": ("L", "DCE"),
    "TA0": ("TA", "CZCE"),
    "MA0": ("MA", "CZCE"),
    "SA0": ("SA", "CZCE"),
    "FG0": ("FG", "CZCE"),
    "RB0": ("RB", "SHFE"),
    "HC0": ("HC", "SHFE"),
}

MATCH_FIELDS = ("open", "high", "low", "close", "volume", "open_interest")
CONTRACT_FIELDS = ("open", "high", "low", "close", "volume", "hold")
OBSERVATION_FIELDS = (
    "trade_date", "symbol", "main_contract", "mapping_status",
    "matched_contract_count", "matched_contracts", "matched_fields",
    "candidate_count", "successful_candidate_count", "failed_candidate_count",
    "source", "notes",
)
ROLLOVER_FIELDS = (
    "symbol", "previous_contract", "new_contract", "rollover_trade_date",
    "rollover_status", "lower_bound_trade_date", "upper_bound_trade_date",
    "unknown_observation_days", "detection_method", "source",
)
MATCH_EVIDENCE_FIELDS = (
    "trade_date", "symbol", "candidate_contract", "candidate_request_status",
    "continuous_quality_status", "continuous_open", "continuous_high",
    "continuous_low", "continuous_close", "continuous_volume",
    "continuous_open_interest", "contract_bar_status", "contract_open",
    "contract_high", "contract_low", "contract_close", "contract_volume",
    "contract_open_interest", "exact_six_field_match",
    "candidate_first_trade_date", "candidate_last_trade_date",
    "candidate_metadata_source", "candidate_eligibility_status",
)
SOURCE = "AKShare futures_zh_daily_sina; exact match to existing Sina continuous daily bars"
LOGGER = logging.getLogger("main_contract_mapping")


def normalize_date(value: Any) -> str:
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"无效交易日期：{value!r}")
    return parsed.strftime("%Y-%m-%d")


def decimal_value(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        if pd.isna(value):
            return None
        result = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not result.is_finite():
        return None
    return result


def candidate_contract_codes(prefix: str, exchange: str, start_year: int, end_year: int) -> list[str]:
    """Enumerate all monthly delivery codes, including expired contracts."""
    if start_year > end_year:
        raise ValueError("start_year must not exceed end_year")
    codes: set[str] = set()
    for year in range(start_year, end_year + 1):
        for month in range(1, 13):
            if exchange in {"CZCE", "DCE", "SHFE"}:
                # Sina's real-contract daily API uses a four-digit year-month
                # symbol for all three exchanges, including CZCE.
                code = f"{prefix}{year % 100:02d}{month:02d}"
            else:
                raise ValueError(f"Unsupported exchange: {exchange}")
            codes.add(code)
    return sorted(codes)


def load_continuous_bars(path: Path, symbol: str) -> list[dict[str, Any]]:
    required = {
        "symbol", "trading_date", "open", "high", "low", "close",
        "volume", "open_interest", "quality_status",
    }
    if not path.is_file():
        raise FileNotFoundError(f"缺少主连日线文件：{path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path.name} 缺少字段：{sorted(missing)}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"{path.name} 没有日线记录")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if row["symbol"].strip().upper() != symbol:
            raise ValueError(f"{path.name} 出现错误 symbol：{row['symbol']!r}")
        trade_date = normalize_date(row["trading_date"])
        if trade_date in seen:
            raise ValueError(f"{path.name} 存在重复交易日：{trade_date}")
        seen.add(trade_date)
        normalized.append({**row, "trade_date": trade_date})
    normalized.sort(key=lambda item: item["trade_date"])
    return normalized


def _is_invalid_contract_error(exc: Exception) -> bool:
    # Only AKShare's explicit invalid-symbol response is treated as an
    # expected absent contract.
    return type(exc).__name__ == "InvalidParameterError"


def _is_empty_sina_daily_response_error(exc: Exception) -> bool:
    """Recognize only AKShare's known empty-payload column-selection KeyError.

    AKShare 1.20.78 selects all eight renamed daily fields unconditionally.
    When Sina returns an empty JSON payload, pandas raises this specific
    KeyError. Other KeyErrors remain retryable failures.
    """
    if not isinstance(exc, KeyError):
        return False
    message = str(exc)
    expected_fields = ("date", "open", "high", "low", "close", "volume", "hold", "settle")
    return (
        "None of [Index([" in message
        and all(f"'{field}'" in message or f'"{field}"' in message for field in expected_fields)
        and "are in the [columns]" in message
    )


def fetch_one_contract(
    code: str,
    ak_module: Any,
    retries: int = 3,
    retry_delay: float = 0.5,
) -> tuple[str, str, pd.DataFrame | None, str | None]:
    """Return (code, status, frame, error); never hide transient source failures."""
    for attempt in range(1, retries + 1):
        try:
            frame = ak_module.futures_zh_daily_sina(symbol=code)
            if frame is None or frame.empty:
                return code, "no_data", None, "AKShare daily endpoint returned no rows (empty DataFrame or None)"
            missing = set(("date", *CONTRACT_FIELDS)) - set(frame.columns)
            if missing:
                return code, "failed", None, f"missing columns: {sorted(missing)}"
            dates = frame["date"].map(normalize_date)
            if dates.duplicated().any():
                return code, "failed", None, "duplicate dates in contract history"
            copy = frame.copy()
            copy["trade_date"] = dates
            return code, "success", copy, None
        except Exception as exc:
            if _is_invalid_contract_error(exc):
                return code, "not_found", None, None
            if _is_empty_sina_daily_response_error(exc):
                return code, "no_data", None, (
                    "AKShare daily endpoint returned an empty Sina payload; "
                    f"original error: {type(exc).__name__}: {exc}"
                )
            if attempt < retries:
                time.sleep(retry_delay * attempt)
            else:
                return code, "failed", None, f"{type(exc).__name__}: {exc}"
    return code, "failed", None, "retry loop exhausted"


def _bar_values(row: dict[str, Any], fields: tuple[str, ...]) -> tuple[Decimal, ...] | None:
    values = tuple(decimal_value(row.get(field)) for field in fields)
    if any(value is None for value in values):
        return None
    return values  # type: ignore[return-value]


def _contract_bar_values(row: Any) -> tuple[Decimal, ...] | None:
    values = tuple(decimal_value(row.get(field)) for field in CONTRACT_FIELDS)
    if any(value is None for value in values):
        return None
    return values  # type: ignore[return-value]


def build_daily_observations(
    symbol: str,
    continuous_rows: list[dict[str, Any]],
    contract_histories: dict[str, pd.DataFrame],
    candidate_count: int,
    failed_contracts: list[str] | None = None,
    eligible_candidates_by_date: dict[str, list[str]] | None = None,
    unavailable_candidates_by_date: dict[str, list[str]] | None = None,
    metadata_errors_by_date: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    failed = sorted(failed_contracts or [])
    unavailable_by_date = unavailable_candidates_by_date or {}
    metadata_errors = metadata_errors_by_date or {}
    eligible_by_date = eligible_candidates_by_date or {}
    continuous_dates = {item["trade_date"] for item in continuous_rows}
    by_date: dict[str, list[str]] = {}
    for code, frame in contract_histories.items():
        for _, row in frame.iterrows():
            day = row["trade_date"]
            if day not in continuous_dates:
                continue
            if eligible_candidates_by_date is not None and code not in set(eligible_by_date.get(day, [])):
                continue
            values = _contract_bar_values(row)
            if values is None:
                continue
            by_date.setdefault(day, []).append(code)

    output = []
    for row in continuous_rows:
        day = row["trade_date"]
        day_candidates = set(eligible_by_date.get(day, [])) if eligible_candidates_by_date is not None else None
        day_unavailable = set(unavailable_by_date.get(day, [])) if unavailable_candidates_by_date is not None else set(failed)
        day_candidate_count = len(day_candidates) if day_candidates is not None else candidate_count
        day_failed_count = len(day_unavailable)
        day_successful_count = max(0, day_candidate_count - day_failed_count)
        base = {
            "trade_date": day,
            "symbol": symbol,
            "main_contract": "",
            "mapping_status": "",
            "matched_contract_count": 0,
            "matched_contracts": "",
            "matched_fields": "|".join(MATCH_FIELDS),
            "candidate_count": day_candidate_count,
            "successful_candidate_count": day_successful_count,
            "failed_candidate_count": day_failed_count,
            "source": SOURCE,
            "notes": "",
        }
        if row.get("quality_status", "").strip().lower() != "valid":
            base["mapping_status"] = "invalid_continuous_bar"
            base["notes"] = "主连日线质量状态不是 valid"
            output.append(base)
            continue
        expected = _bar_values(row, MATCH_FIELDS)
        if expected is None:
            base["mapping_status"] = "insufficient_continuous_data"
            base["notes"] = "主连日线六个匹配字段存在缺失或非数值"
            output.append(base)
            continue

        matched = sorted(set(by_date.get(day, [])))
        if metadata_errors.get(day) or (eligible_candidates_by_date is not None and not day_candidates):
            base["mapping_status"] = "incomplete_source"
            base["notes"] = metadata_errors.get(day) or "当日没有可核实的合格候选合约"
            output.append(base)
            continue
        # Verify each date against the continuous bar, not merely the presence
        # of a contract row on that date.
        exact_matches: list[str] = []
        for code in matched:
            frame = contract_histories[code]
            day_rows = frame[frame["trade_date"] == day]
            if len(day_rows) != 1:
                continue
            values = _contract_bar_values(day_rows.iloc[0])
            if values == expected:
                exact_matches.append(code)

        base["matched_contract_count"] = len(exact_matches)
        base["matched_contracts"] = "|".join(exact_matches)
        if day_unavailable:
            base["mapping_status"] = "incomplete_source"
            base["notes"] = "当日合格候选合约中至少一个行情请求不可用；不能证明匹配结果唯一"
        elif len(exact_matches) == 1:
            base["mapping_status"] = "confirmed"
            base["main_contract"] = exact_matches[0]
            base["notes"] = "六个日线字段与唯一真实合约完全匹配"
        elif len(exact_matches) > 1:
            base["mapping_status"] = "ambiguous"
            base["notes"] = "多个真实合约具有相同的六字段日线值"
        else:
            base["mapping_status"] = "unmatched"
            base["notes"] = "候选合约中没有找到六字段完全匹配项"
        output.append(base)
    return output


def _evidence_value(value: Any) -> str:
    parsed = decimal_value(value)
    return str(parsed) if parsed is not None else ""


def build_daily_match_evidence(
    symbol: str,
    continuous_rows: list[dict[str, Any]],
    candidates: list[str],
    contract_histories: dict[str, pd.DataFrame],
    not_found_contracts: list[str] | None = None,
    failed_contracts: list[str] | None = None,
    no_data_contracts: list[str] | None = None,
    eligible_candidates_by_date: dict[str, list[str]] | None = None,
    metadata_by_code: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Persist every candidate comparison needed to independently audit a mapping."""
    not_found = set(not_found_contracts or [])
    failed = set(failed_contracts or [])
    no_data = set(no_data_contracts or [])
    evidence: list[dict[str, Any]] = []
    for continuous in continuous_rows:
        day = continuous["trade_date"]
        expected = _bar_values(continuous, MATCH_FIELDS)
        eligible_today = set(eligible_candidates_by_date.get(day, [])) if eligible_candidates_by_date is not None else set(candidates)
        for code in sorted(eligible_today):
            frame = contract_histories.get(code)
            request_status = (
                "failed" if code in failed else
                "no_data" if code in no_data else
                "not_found" if code in not_found else
                "success" if frame is not None else "unknown"
            )
            day_rows = (
                frame[frame["trade_date"] == day]
                if frame is not None else pd.DataFrame()
            )
            contract_row = day_rows.iloc[0] if len(day_rows) == 1 else None
            contract_values = (
                _contract_bar_values(contract_row) if contract_row is not None else None
            )
            if request_status != "success":
                bar_status = "not_available"
            elif len(day_rows) == 0:
                bar_status = "no_bar"
            elif len(day_rows) > 1:
                bar_status = "duplicate_bar"
            elif contract_values is None:
                bar_status = "invalid_bar"
            else:
                bar_status = "valid"
            is_match = (
                continuous.get("quality_status", "").strip().lower() == "valid"
                and expected is not None
                and contract_values is not None
                and expected == contract_values
            )
            row = {
                "trade_date": day,
                "symbol": symbol,
                "candidate_contract": code,
                "candidate_request_status": request_status,
                "continuous_quality_status": continuous.get("quality_status", ""),
                "continuous_open": _evidence_value(continuous.get("open")),
                "continuous_high": _evidence_value(continuous.get("high")),
                "continuous_low": _evidence_value(continuous.get("low")),
                "continuous_close": _evidence_value(continuous.get("close")),
                "continuous_volume": _evidence_value(continuous.get("volume")),
                "continuous_open_interest": _evidence_value(continuous.get("open_interest")),
                "contract_bar_status": bar_status,
                "contract_open": str(contract_values[0]) if contract_values else "",
                "contract_high": str(contract_values[1]) if contract_values else "",
                "contract_low": str(contract_values[2]) if contract_values else "",
                "contract_close": str(contract_values[3]) if contract_values else "",
                "contract_volume": str(contract_values[4]) if contract_values else "",
                "contract_open_interest": str(contract_values[5]) if contract_values else "",
                "exact_six_field_match": str(is_match).lower(),
                "candidate_first_trade_date": (metadata_by_code or {}).get(code, {}).get("first_trade_date", ""),
                "candidate_last_trade_date": (metadata_by_code or {}).get(code, {}).get("last_trade_date", ""),
                "candidate_metadata_source": (metadata_by_code or {}).get(code, {}).get("metadata_source", ""),
                "candidate_eligibility_status": "eligible",
            }
            evidence.append(row)
    return evidence


def _read_existing_match_evidence(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(MATCH_EVIDENCE_FIELDS) - set(reader.fieldnames or [])
        legacy_optional = {
            "candidate_first_trade_date", "candidate_last_trade_date",
            "candidate_metadata_source", "candidate_eligibility_status",
        }
        if missing - legacy_optional:
            raise ValueError(f"已有匹配证据表缺少字段：{sorted(missing - legacy_optional)}")
        rows = list(reader)
        for row in rows:
            for field in legacy_optional:
                row.setdefault(field, "")
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        key = (normalize_date(row["trade_date"]), row["symbol"], row["candidate_contract"])
        if key in seen:
            raise ValueError(f"已有匹配证据表存在重复记录：{key}")
        if key[1] not in PRODUCTS:
            raise ValueError(f"已有匹配证据表包含未知品种：{key[1]}")
        row["trade_date"] = key[0]
        seen.add(key)
    return rows


def derive_rollover_events(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in observations:
        grouped.setdefault(row["symbol"], []).append(row)

    events: list[dict[str, Any]] = []
    for symbol, rows in grouped.items():
        rows.sort(key=lambda item: item["trade_date"])
        previous_confirmed: dict[str, Any] | None = None
        previous_index = -1
        for index, row in enumerate(rows):
            if row["mapping_status"] != "confirmed" or not row["main_contract"]:
                continue
            if previous_confirmed is not None and row["main_contract"] != previous_confirmed["main_contract"]:
                unknown_days = index - previous_index - 1
                is_exact = unknown_days == 0
                events.append({
                    "symbol": symbol,
                    "previous_contract": previous_confirmed["main_contract"],
                    "new_contract": row["main_contract"],
                    "rollover_trade_date": row["trade_date"] if is_exact else "",
                    "rollover_status": "confirmed" if is_exact else "bounded",
                    "lower_bound_trade_date": previous_confirmed["trade_date"],
                    "upper_bound_trade_date": row["trade_date"],
                    "unknown_observation_days": unknown_days,
                    "detection_method": "exact_daily_bar_match",
                    "source": SOURCE,
                })
            previous_confirmed = row
            previous_index = index
    events.sort(key=lambda item: (item["symbol"], item["upper_bound_trade_date"]))
    return events


def _write_csv_atomic(path: Path, fields: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _read_existing_observations(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(OBSERVATION_FIELDS) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"已有观察表缺少字段：{sorted(missing)}")
        rows = list(reader)
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (normalize_date(row["trade_date"]), row["symbol"])
        if key in seen:
            raise ValueError(f"已有观察表存在重复记录：{key}")
        if key[1] not in PRODUCTS:
            raise ValueError(f"已有观察表包含未知品种：{key[1]}")
        row["trade_date"] = key[0]
        seen.add(key)
    return rows


def _write_outputs_transactionally(
    output_dir: Path,
    observations: list[dict[str, Any]],
    events: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
) -> None:
    """Stage all three CSVs, then replace them; restore originals if any replace fails."""
    import shutil

    output_dir.mkdir(parents=True, exist_ok=True)
    targets = {
        OBSERVATIONS_PATH.name: (OBSERVATION_FIELDS, observations),
        ROLLOVERS_PATH.name: (ROLLOVER_FIELDS, events),
        MATCH_EVIDENCE_PATH.name: (MATCH_EVIDENCE_FIELDS, evidence),
    }
    staged: dict[str, Path] = {}
    backups: dict[str, Path] = {}
    replaced: list[str] = []
    try:
        for name, (fields, rows) in targets.items():
            target = output_dir / name
            temp = output_dir / f".{name}.staged"
            with temp.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            staged[name] = temp
            if target.exists():
                backup = output_dir / f".{name}.backup"
                shutil.copy2(target, backup)
                backups[name] = backup
        for name in targets:
            staged[name].replace(output_dir / name)
            replaced.append(name)
    except Exception:
        for name in reversed(replaced):
            target = output_dir / name
            if name in backups:
                backups[name].replace(target)
            elif target.exists():
                target.unlink()
        raise
    finally:
        for temp in staged.values():
            if temp.exists():
                temp.unlink()
        for backup in backups.values():
            if backup.exists():
                backup.unlink()


def build_all(
    output_dir: Path = OUTPUT_DIR,
    workers: int = 4,
    retries: int = 3,
    ak_module: Any | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    replace_existing: bool = False,
) -> dict[str, Any]:
    if workers < 1 or retries < 1:
        raise ValueError("workers and retries must be positive")
    start = date.fromisoformat(start_date) if start_date else None
    end = date.fromisoformat(end_date) if end_date else None
    if start and end and start > end:
        raise ValueError("start_date must not exceed end_date")
    if ak_module is None:
        import akshare as ak_module
    if hasattr(ak_module, "set_timeout"):
        ak_module.set_timeout((10, 30))

    existing = _read_existing_observations(output_dir / OBSERVATIONS_PATH.name)
    existing_evidence = _read_existing_match_evidence(output_dir / MATCH_EVIDENCE_PATH.name)
    generated_observations: list[dict[str, Any]] = []
    generated_evidence: list[dict[str, Any]] = []
    manifest: dict[str, Any] = {
        "schema_version": 3,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": "exchange lifecycle eligibility by trade date, then exact match of six daily fields",
        "source": SOURCE,
        "requested_start_date": start.isoformat() if start else None,
        "requested_end_date": end.isoformat() if end else None,
        "replace_existing": replace_existing,
        "products": {},
    }
    all_failures: list[str] = []
    all_unavailable: list[str] = []
    failure_details: list[dict[str, str]] = []

    for symbol, (prefix, exchange) in PRODUCTS.items():
        continuous_path = output_dir / f"{symbol}_daily_bars.csv"
        all_continuous_rows = load_continuous_bars(continuous_path, symbol)
        continuous_rows = [
            row for row in all_continuous_rows
            if (start is None or date.fromisoformat(row["trade_date"]) >= start)
            and (end is None or date.fromisoformat(row["trade_date"]) <= end)
        ]
        if not continuous_rows:
            manifest["products"][symbol] = {
                "exchange": exchange, "continuous_rows": 0, "candidate_contracts": 0,
                "confirmed_days": 0, "mapping_coverage_complete": False,
                "skipped": "no continuous rows in requested date range",
            }
            continue

        trade_dates = [row["trade_date"] for row in continuous_rows]
        lifecycle = load_product_lifecycle(ak_module, symbol, prefix, exchange, trade_dates)
        candidates = lifecycle["candidate_codes"]
        histories: dict[str, pd.DataFrame] = {}
        not_found: list[str] = []
        no_data: list[str] = []
        no_data_details: list[dict[str, str]] = []
        failures: list[str] = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(fetch_one_contract, code, ak_module, retries): code
                for code in candidates
            }
            for future in as_completed(futures):
                code, status, frame, error = future.result()
                if status == "success" and frame is not None:
                    histories[code] = frame
                elif status == "not_found":
                    not_found.append(code)
                    failure_details.append({
                        "symbol": symbol, "contract": code,
                        "error": "Exchange metadata confirms this contract is listed, but Sina returned InvalidParameterError",
                    })
                elif status == "no_data":
                    no_data.append(code)
                    no_data_details.append({
                        "symbol": symbol, "contract": code,
                        "error": error or "empty daily response without exception",
                    })
                    LOGGER.warning("%s %s daily data unavailable: %s", symbol, code, error)
                else:
                    failures.append(code)
                    failure_details.append({
                        "symbol": symbol, "contract": code,
                        "error": error or "unknown fetch error",
                    })
                    LOGGER.error("%s %s fetch failed: %s", symbol, code, error)

        unavailable = sorted(set(failures + no_data + not_found))
        unavailable_by_date = {
            day: sorted(set(lifecycle["eligible_candidates_by_date"].get(day, [])) & set(unavailable))
            for day in trade_dates
        }
        all_failures.extend(f"{symbol}:{code}" for code in failures)
        all_unavailable.extend(f"{symbol}:{code}" for code in unavailable)
        product_observations = build_daily_observations(
            symbol, continuous_rows, histories, len(candidates), [],
            lifecycle["eligible_candidates_by_date"], unavailable_by_date,
            lifecycle["metadata_errors_by_date"],
        )
        generated_observations.extend(product_observations)
        generated_evidence.extend(build_daily_match_evidence(
            symbol, continuous_rows, candidates, histories, not_found, failures, no_data,
            lifecycle["eligible_candidates_by_date"], lifecycle["metadata_by_code"],
        ))
        confirmed_days = sum(row["mapping_status"] == "confirmed" for row in product_observations)
        manifest["products"][symbol] = {
            "exchange": exchange,
            "continuous_rows_available": len(all_continuous_rows),
            "continuous_rows_in_range": len(continuous_rows),
            "candidate_contracts": len(candidates),
            "candidate_contract_codes": candidates,
            "candidate_requests_completed": len(candidates) - len(unavailable),
            "contract_histories_found": len(histories),
            "not_found_contracts": len(not_found),
            "not_found_contract_codes": sorted(not_found),
            "no_data_contracts": len(no_data),
            "no_data_contract_codes": sorted(no_data),
            "no_data_details": sorted(no_data_details, key=lambda item: item["contract"]),
            "failed_contracts": sorted(failures),
            "candidate_eligibility": {
                "metadata_source": lifecycle["metadata_source"],
                "eligible_candidate_days": sum(len(v) for v in lifecycle["eligible_candidates_by_date"].values()),
                "excluded_candidate_days": len(lifecycle["exclusions"]),
                "metadata_errors_by_date": lifecycle["metadata_errors_by_date"],
                "exclusions": lifecycle["exclusions"],
                "contract_lifecycle": lifecycle["metadata_by_code"],
            },
            "confirmed_days": confirmed_days,
            "confirmed_coverage_ratio": round(confirmed_days / len(continuous_rows), 6),
            "mapping_coverage_complete": confirmed_days == len(continuous_rows),
            "ambiguous_days": sum(row["mapping_status"] == "ambiguous" for row in product_observations),
            "unmatched_days": sum(row["mapping_status"] == "unmatched" for row in product_observations),
            "invalid_continuous_days": sum(row["mapping_status"] == "invalid_continuous_bar" for row in product_observations),
            "insufficient_continuous_days": sum(row["mapping_status"] == "insufficient_continuous_data" for row in product_observations),
            "incomplete_source_days": sum(row["mapping_status"] == "incomplete_source" for row in product_observations),
        }

    products_without_confirmed_mappings = [
        symbol for symbol, item in manifest["products"].items()
        if item.get("confirmed_days", 0) == 0
    ]
    metadata_error_count = sum(
        len(item.get("candidate_eligibility", {}).get("metadata_errors_by_date", {}))
        for item in manifest["products"].values()
    )
    manifest["failed_candidate_requests"] = len(all_failures)
    manifest["unavailable_candidate_requests"] = len(all_unavailable)
    manifest["no_data_candidate_requests"] = sum(
        item.get("no_data_contracts", 0) for item in manifest["products"].values()
    )
    manifest["no_data_details"] = [
        detail
        for item in manifest["products"].values()
        for detail in item.get("no_data_details", [])
    ]
    manifest["products_without_confirmed_mappings"] = products_without_confirmed_mappings
    manifest["metadata_error_days"] = metadata_error_count
    manifest["source_requests_complete"] = not all_unavailable and metadata_error_count == 0
    manifest["every_product_has_confirmed_mapping"] = not products_without_confirmed_mappings
    manifest["failure_examples"] = all_unavailable[:100]
    manifest["failure_details"] = failure_details[:100]
    manifest["outputs_written"] = False

    # Every requested candidate is exchange-confirmed as tradable on at least
    # one target date. A missing/invalid Sina response is therefore a source
    # failure, never proof that the candidate can be ignored.
    if all_unavailable or metadata_error_count or products_without_confirmed_mappings:
        _write_json_atomic(output_dir / MANIFEST_PATH.name, manifest)
        raise RuntimeError(
            f"历史映射未通过完整性检查：不可用候选 {len(all_unavailable)} 个，"
            f"交易所合约元数据异常日期 {metadata_error_count} 个，"
            f"没有任何确认映射的品种 {products_without_confirmed_mappings}；"
            "已保存诊断 manifest，未覆盖已有观察表、换月事件表和匹配证据"
        )

    existing_by_key = {(row["trade_date"], row["symbol"]): row for row in existing}
    generated_keys = {(row["trade_date"], row["symbol"]) for row in generated_observations}
    preserved = 0
    inserted = 0
    replaced = 0
    for row in generated_observations:
        key = (row["trade_date"], row["symbol"])
        if key in existing_by_key:
            if not replace_existing:
                old = existing_by_key[key]
                if any(
                    str(old.get(field, "")) != str(row.get(field, ""))
                    for field in (
                        "mapping_status", "main_contract",
                        "matched_contract_count", "matched_contracts",
                    )
                ):
                    raise RuntimeError(
                        f"已有映射与本次匹配证据不一致，拒绝写入：{key} "
                        f"existing={old.get('mapping_status')}/{old.get('main_contract', '')} "
                        f"generated={row.get('mapping_status')}/{row.get('main_contract', '')}"
                    )
                preserved += 1
            else:
                existing_by_key[key] = row
                replaced += 1
        else:
            existing_by_key[key] = row
            inserted += 1

    merged = sorted(
        existing_by_key.values(),
        key=lambda row: (row["symbol"], row["trade_date"]),
    )
    events = derive_rollover_events(merged)
    # Preserve all prior evidence rows. New lifecycle-aware rows replace only
    # matching candidate keys; legacy evidence for other candidate keys remains.
    evidence_by_key = {
        (row["trade_date"], row["symbol"], row["candidate_contract"]): row
        for row in existing_evidence
    }
    for row in generated_evidence:
        key = (row["trade_date"], row["symbol"], row["candidate_contract"])
        evidence_by_key[key] = row
    merged_evidence = sorted(
        evidence_by_key.values(),
        key=lambda row: (row["symbol"], row["trade_date"], row["candidate_contract"]),
    )
    evidence_counts: dict[tuple[str, str], dict[str, int]] = {}
    for evidence_row in merged_evidence:
        key = (evidence_row["trade_date"], evidence_row["symbol"])
        counts = evidence_counts.setdefault(key, {"eligible": 0, "legacy": 0})
        if evidence_row.get("candidate_eligibility_status") == "eligible":
            counts["eligible"] += 1
        elif not evidence_row.get("candidate_eligibility_status"):
            counts["legacy"] += 1
    expected_evidence_days = {
        (row["trade_date"], row["symbol"]): int(row["candidate_count"])
        for row in merged
    }
    covered_evidence_days = {
        key for key, expected_count in expected_evidence_days.items()
        if (
            evidence_counts.get(key, {}).get("eligible", 0)
            if evidence_counts.get(key, {}).get("eligible", 0) > 0
            else evidence_counts.get(key, {}).get("legacy", 0)
        ) == expected_count
    }
    uncovered_evidence_days = set(expected_evidence_days) - covered_evidence_days
    manifest["match_evidence"] = {
        "file": MATCH_EVIDENCE_PATH.name,
        "rows": len(merged_evidence),
        "covered_observation_days": len(covered_evidence_days),
        "uncovered_observation_days": len(uncovered_evidence_days),
        "coverage_ratio": round(
            len(covered_evidence_days) / len(expected_evidence_days), 6
        ) if expected_evidence_days else 1.0,
        "candidate_comparisons_per_day": "one row per candidate contract",
        "historical_uncovered_days_preserved": len(uncovered_evidence_days),
    }
    manifest["existing_observation_rows"] = len(existing)
    manifest["generated_observation_rows"] = len(generated_observations)
    manifest["inserted_observation_rows"] = inserted
    manifest["preserved_existing_observation_rows"] = preserved
    manifest["replaced_observation_rows"] = replaced
    manifest["merged_observation_rows"] = len(merged)
    manifest["rollover_events"] = len(events)
    manifest["mapping_coverage_complete"] = all(
        item.get("mapping_coverage_complete", False)
        for item in manifest["products"].values()
    )
    manifest["complete"] = manifest["source_requests_complete"] and manifest["mapping_coverage_complete"]
    manifest["outputs_written"] = True

    _write_outputs_transactionally(output_dir, merged, events, merged_evidence)
    _write_json_atomic(output_dir / MANIFEST_PATH.name, manifest)
    return manifest

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4, help="并发请求数（默认 4）")
    parser.add_argument("--retries", type=int, default=3, help="每个候选合约最大尝试次数（默认 3）")
    parser.add_argument("--start-date", help="包含的起始交易日，格式 YYYY-MM-DD")
    parser.add_argument("--end-date", help="包含的结束交易日，格式 YYYY-MM-DD")
    parser.add_argument(
        "--replace-existing", action="store_true",
        help="显式重算并替换指定日期范围内已有观察记录；默认保留已有记录",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    result = build_all(
        workers=args.workers, retries=args.retries,
        start_date=args.start_date, end_date=args.end_date,
        replace_existing=args.replace_existing,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
