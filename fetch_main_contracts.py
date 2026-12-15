#!/usr/bin/env python3
"""Collect observed main-contract mappings without changing continuous-bar data.

AKShare's futures_main_contract_sina endpoint exposes the current main contracts,
not a historical contract-by-trading-date series. Therefore this module stores
timestamped observations and marks a rollover only when two successful
observations show different contracts. rollover_observed_at is detection time,
not a claim about the exact exchange switch time.
"""
from __future__ import annotations

import csv
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

_original_requests_get = requests.get


def _requests_get_with_timeout(*args, **kwargs):
    if "timeout" not in kwargs or kwargs["timeout"] is None:
        kwargs["timeout"] = (10, 30)
    response = _original_requests_get(*args, **kwargs)
    response.raise_for_status()
    return response


requests.get = _requests_get_with_timeout
requests.api.get = _requests_get_with_timeout

import akshare as ak

logger = logging.getLogger(__name__)
TZ = ZoneInfo("Asia/Shanghai")
OUTPUT_PATH = Path(__file__).resolve().parent / "output" / "main_contract_snapshot_observations.csv"

# Only the nine varieties already collected by this project.
EXCHANGE_SYMBOL_PREFIXES = {
    "dce": {"V0": "V", "PP0": "PP", "L0": "L"},
    "czce": {"TA0": "TA", "MA0": "MA", "SA0": "SA", "FG0": "FG"},
    "shfe": {"RB0": "RB", "HC0": "HC"},
}
CSV_FIELDS = [
    "observed_at",
    "symbol",
    "main_contract",
    "previous_main_contract",
    "is_rollover",
    "rollover_from",
    "rollover_to",
    "rollover_observed_at",
    "source",
]


def _contract_prefix(contract: Any) -> str | None:
    """Return a normalized product prefix from a real futures contract code."""
    if contract is None:
        return None
    value = str(contract).strip().upper()
    if value.startswith("NF_"):
        value = value[3:]
    match = re.fullmatch(r"([A-Z]+)\d{3,4}", value)
    return match.group(1) if match else None


def extract_main_contracts(exchange_frames: dict[str, Any]) -> dict[str, str]:
    """Map AKShare exchange result frames to this project's nine continuous symbols.

    The public AKShare endpoint returns real contract codes in a one-column
    DataFrame (合约). Product prefixes are used rather than relying on row order.
    Missing or duplicate target contracts fail closed.
    """
    result: dict[str, str] = {}
    for exchange, expected in EXCHANGE_SYMBOL_PREFIXES.items():
        frame = exchange_frames.get(exchange)
        if frame is None:
            raise ValueError(f"{exchange} 主力合约数据为空")
        # AKShare <=1.20.64 returned a comma-separated string; >=1.20.65
        # returns a DataFrame with one 合约 column. Support both versions
        # because requirements.txt intentionally allows the full 1.20.x range.
        if isinstance(frame, str):
            raw_contracts = [item.strip() for item in frame.split(",") if item.strip()]
        elif getattr(frame, "empty", True):
            raise ValueError(f"{exchange} 主力合约数据为空")
        elif "合约" in getattr(frame, "columns", []):
            raw_contracts = frame["合约"].tolist()
        else:
            raise ValueError(f"{exchange} 主力合约数据缺少“合约”字段")

        if not raw_contracts:
            raise ValueError(f"{exchange} 主力合约数据为空")
        prefix_to_symbol = {prefix: symbol for symbol, prefix in expected.items()}
        for raw_contract in raw_contracts:
            contract = str(raw_contract).strip().upper()
            prefix = _contract_prefix(contract)
            symbol = prefix_to_symbol.get(prefix)
            if symbol is None:
                continue
            if symbol in result:
                raise ValueError(f"{exchange} 返回重复主力合约品种：{symbol}")
            result[symbol] = contract

    expected_symbols = {
        symbol for mapping in EXCHANGE_SYMBOL_PREFIXES.values() for symbol in mapping
    }
    missing = sorted(expected_symbols - result.keys())
    if missing:
        raise ValueError(f"主力合约映射不完整，缺少：{missing}")
    return {symbol: result[symbol] for symbol in sorted(expected_symbols)}


def fetch_current_main_contracts(ak_module: Any = ak) -> dict[str, str]:
    """Fetch the current main contract list for DCE, CZCE and SHFE."""
    exchange_frames = {}
    for exchange in EXCHANGE_SYMBOL_PREFIXES:
        frame = ak_module.futures_main_contract_sina(symbol=exchange)
        exchange_frames[exchange] = frame
    return extract_main_contracts(exchange_frames)



def _expected_prefix_by_symbol() -> dict[str, str]:
    return {
        symbol: prefix
        for mapping in EXCHANGE_SYMBOL_PREFIXES.values()
        for symbol, prefix in mapping.items()
    }


def _parse_observation_time(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and require an explicit UTC offset."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"观察时间格式无效：{value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"观察时间必须包含时区：{value!r}")
    return parsed


def _validate_history(rows: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    """Reject malformed, partial, duplicated, or semantically inconsistent history."""
    expected = _expected_prefix_by_symbol()
    snapshots: dict[str, dict[str, str]] = {}
    seen: set[tuple[str, str]] = set()
    parsed_times: dict[str, datetime] = {}
    timestamp_by_instant: dict[datetime, str] = {}
    for row in rows:
        timestamp, symbol = row["observed_at"], row["symbol"]
        if symbol not in expected:
            raise ValueError(f"主力合约历史文件包含未知品种：{symbol}")
        parsed_time = _parse_observation_time(timestamp)
        parsed_times.setdefault(timestamp, parsed_time)
        prior_timestamp = timestamp_by_instant.setdefault(parsed_time, timestamp)
        if prior_timestamp != timestamp:
            raise ValueError(
                f"历史文件存在同一时刻的不同时间表示：{prior_timestamp} / {timestamp}"
            )
        key = (timestamp, symbol)
        if key in seen:
            raise ValueError(f"主力合约历史文件存在重复记录：{timestamp} {symbol}")
        seen.add(key)
        if _contract_prefix(row["main_contract"]) != expected[symbol]:
            raise ValueError(f"历史合约代码与品种不匹配：{symbol} {row['main_contract']}")
        if row["is_rollover"] not in {"true", "false"}:
            raise ValueError(f"历史换月标记无效：{timestamp} {symbol}")
        if not row["source"].strip():
            raise ValueError(f"历史数据源字段为空：{timestamp} {symbol}")
        snapshots.setdefault(timestamp, {})[symbol] = row

    expected_symbols = set(expected)
    for timestamp, snapshot in snapshots.items():
        if set(snapshot) != expected_symbols:
            missing = sorted(expected_symbols - set(snapshot))
            extra = sorted(set(snapshot) - expected_symbols)
            raise ValueError(
                f"历史快照不完整：{timestamp} 缺少={missing} 多出={extra}，拒绝写入"
            )
    # Check chronological consistency of rollover metadata across snapshots.
    ordered = sorted(snapshots, key=lambda item: parsed_times[item])
    previous_by_symbol: dict[str, str] = {}
    latest_by_symbol: dict[str, dict[str, str]] = {}
    for timestamp in ordered:
        snapshot = snapshots[timestamp]
        for symbol, row in snapshot.items():
            previous = previous_by_symbol.get(symbol, "")
            rolled = bool(previous and previous != row["main_contract"])
            if row["previous_main_contract"] != previous:
                raise ValueError(f"历史前序合约不一致：{timestamp} {symbol}")
            if row["is_rollover"] != ("true" if rolled else "false"):
                raise ValueError(f"历史换月标记与合约变化不一致：{timestamp} {symbol}")
            if rolled:
                if (row["rollover_from"] != previous
                    or row["rollover_to"] != row["main_contract"]
                    or row["rollover_observed_at"] != timestamp):
                    raise ValueError(f"历史换月字段不一致：{timestamp} {symbol}")
            elif any(row[field] for field in ("rollover_from", "rollover_to", "rollover_observed_at")):
                raise ValueError(f"非换月记录包含换月字段：{timestamp} {symbol}")
            previous_by_symbol[symbol] = row["main_contract"]
            latest_by_symbol[symbol] = row
    return latest_by_symbol


def append_rollover_snapshot(
    contracts: dict[str, str],
    output_path: Path | str = OUTPUT_PATH,
    observed_at: str | None = None,
) -> int:
    """Append one atomic nine-symbol observation; return the number of rows added."""
    path = Path(output_path)
    timestamp = observed_at or datetime.now(TZ).isoformat(timespec="microseconds")
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise ValueError("observed_at 必须为非空时间字符串")
    parsed_timestamp = _parse_observation_time(timestamp)

    expected_symbols = set(_expected_prefix_by_symbol())
    if set(contracts) != expected_symbols:
        raise ValueError("主力合约快照必须完整包含项目的九个品种")
    expected_prefix = _expected_prefix_by_symbol()
    for symbol, contract in contracts.items():
        if _contract_prefix(contract) != expected_prefix[symbol]:
            raise ValueError(f"{symbol} 主力合约代码与品种不匹配：{contract}")

    existing: list[dict[str, str]] = []
    if path.exists():
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames != CSV_FIELDS:
                raise ValueError("主力合约历史文件字段不匹配，拒绝覆盖")
            for row in reader:
                if None in row or any(row.get(field) is None for field in CSV_FIELDS):
                    raise ValueError("主力合约历史文件存在格式异常记录，拒绝覆盖")
                existing.append(row)

    latest_by_symbol = _validate_history(existing)
    if latest_by_symbol:
        latest_time = max(
            _parse_observation_time(row["observed_at"])
            for row in latest_by_symbol.values()
        )
        if parsed_timestamp < latest_time:
            raise ValueError("新观察时间早于历史最新观察时间，拒绝写入")
        if parsed_timestamp == latest_time:
            if all(
                latest_by_symbol[symbol]["observed_at"] == timestamp
                and latest_by_symbol[symbol]["main_contract"] == contracts[symbol]
                for symbol in expected_symbols
            ):
                return 0
            raise ValueError("相同观察时间已有不同快照，拒绝写入")

    existing_keys = {(row["observed_at"], row["symbol"]) for row in existing}

    new_rows = []
    for symbol in sorted(expected_symbols):
        if (timestamp, symbol) in existing_keys:
            continue
        main_contract = contracts[symbol]
        previous_row = latest_by_symbol.get(symbol)
        previous_contract = previous_row["main_contract"] if previous_row else ""
        rolled = bool(previous_contract and previous_contract != main_contract)
        new_rows.append({
            "observed_at": timestamp,
            "symbol": symbol,
            "main_contract": main_contract,
            "previous_main_contract": previous_contract,
            "is_rollover": "true" if rolled else "false",
            "rollover_from": previous_contract if rolled else "",
            "rollover_to": main_contract if rolled else "",
            "rollover_observed_at": timestamp if rolled else "",
            "source": "AKShare futures_main_contract_sina",
        })

    if not new_rows:
        return 0

    path.parent.mkdir(parents=True, exist_ok=True)
    all_rows = existing + new_rows
    all_rows.sort(key=lambda row: (row["observed_at"], row["symbol"]))
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="raise")
            writer.writeheader()
            writer.writerows(all_rows)
        temp_path.replace(path)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(new_rows)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        contracts = fetch_current_main_contracts()
        count = append_rollover_snapshot(contracts)
        logger.info(
            "主力合约映射快照完成：品种=%d 新增记录=%d 文件=%s",
            len(contracts), count, OUTPUT_PATH,
        )
        return 0
    except Exception:
        logger.exception("主力合约映射快照失败；现有历史文件保持不变")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
