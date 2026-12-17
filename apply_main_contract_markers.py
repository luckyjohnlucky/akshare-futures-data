#!/usr/bin/env python3
"""Apply confirmed Sina main-contract observations to continuous-series CSV bars.

This annotates contract ownership only and never changes OHLCV. Pre-baseline
history remains unknown except where a date-only historical event is supported
by paired published reports; no intraday time is inferred for such an event.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
STATE_PATH = OUT / "main_contract_site_state.json"
TZ = ZoneInfo("Asia/Shanghai")
SYMBOLS = ("V0", "PP0", "L0", "TA0", "MA0", "SA0", "FG0", "RB0", "HC0")
DAILY_FIELDS = (
    "main_contract", "previous_main_contract", "rollover",
    "rollover_observed_at", "rollover_verified",
)
MINUTE_FIELDS = ("main_contract", "rollover")
LOGGER = logging.getLogger("main_contract_markers")


def _parse_aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"观察时间缺少时区：{value!r}")
    return parsed.astimezone(TZ)


def _read_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"主力状态文件无法读取：{exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("主力状态文件 schema_version 无效")
    contracts = state.get("contracts")
    events = state.get("rollovers")
    historical_events = state.get("historical_rollovers", [])
    if not isinstance(contracts, dict) or set(contracts) != set(SYMBOLS):
        raise ValueError("主力状态文件未完整包含九个品种")
    if not isinstance(events, list):
        raise ValueError("主力换月事件列表无效")
    if not isinstance(historical_events, list):
        raise ValueError("历史主力换月事件列表无效")
    baseline_at = _parse_aware(state["baseline_observed_at"])
    for symbol, contract in contracts.items():
        if not isinstance(contract, str) or not contract.startswith(symbol[:-1]):
            raise ValueError(f"{symbol} 当前主力合约代码无效：{contract!r}")
    for event in events:
        if (
            not isinstance(event, dict)
            or event.get("symbol") not in SYMBOLS
            or event.get("marker") != "ROLLOVER"
            or event.get("detection_method") != "first_observed_website_change"
            or not event.get("previous_main_contract")
            or not event.get("new_main_contract")
            or not isinstance(event.get("exchange_verification"), dict)
        ):
            raise ValueError("发现未确认或格式无效的换月事件")
        _parse_aware(event["observed_at"])

    historical_keys = set()
    for event in historical_events:
        if (
            not isinstance(event, dict)
            or event.get("symbol") not in SYMBOLS
            or event.get("marker") != "ROLLOVER"
            or event.get("detection_method") != "historical_published_reports"
            or not event.get("previous_main_contract")
            or not event.get("new_main_contract")
            or not isinstance(event.get("evidence"), list)
            or len(event["evidence"]) < 2
        ):
            raise ValueError("发现历史换月事件格式无效或缺少成对来源证据")
        symbol = event["symbol"]
        prefix = symbol[:-1]
        if (
            not event["previous_main_contract"].startswith(prefix)
            or not event["new_main_contract"].startswith(prefix)
        ):
            raise ValueError(f"{symbol} 历史换月合约代码无效")
        effective_day = date.fromisoformat(event["effective_date"])
        if effective_day >= baseline_at.date():
            raise ValueError(f"{symbol} 历史换月日期必须早于首次基准观察日期")
        key = (symbol, effective_day.isoformat())
        if key in historical_keys:
            raise ValueError(f"{symbol} 同一天存在重复历史换月事件：{effective_day}")
        historical_keys.add(key)
        for evidence in event["evidence"]:
            if (
                not isinstance(evidence, dict)
                or not evidence.get("source")
                or not evidence.get("main_contract")
                or not evidence.get("trade_date")
                or not evidence.get("url", "").startswith("https://")
            ):
                raise ValueError(f"{symbol} 历史换月来源证据字段不完整")
            date.fromisoformat(evidence["trade_date"])
            _parse_aware(evidence["published_at"])
    return state

def _timeline(state: dict, symbol: str):
    events = sorted(
        (e for e in state["rollovers"] if e["symbol"] == symbol),
        key=lambda e: _parse_aware(e["observed_at"]),
    )
    historical_events = sorted(
        (e for e in state.get("historical_rollovers", []) if e["symbol"] == symbol),
        key=lambda e: date.fromisoformat(e["effective_date"]),
    )
    current = state["contracts"][symbol]
    # Reconstruct the original baseline contract by reversing live observations.
    for event in reversed(events):
        if event["new_main_contract"] != current:
            raise ValueError(f"{symbol} 换月事件链与当前状态不一致")
        current = event["previous_main_contract"]

    # Historical date-level backfills must end at the contract present at baseline.
    historical_current = None
    for event in historical_events:
        if (
            historical_current is not None
            and event["previous_main_contract"] != historical_current
        ):
            raise ValueError(f"{symbol} 历史换月事件链不连续")
        historical_current = event["new_main_contract"]
    if historical_current is not None and historical_current != current:
        raise ValueError(f"{symbol} 历史换月事件链与首次基准合约不一致")
    return (
        _parse_aware(state["baseline_observed_at"]),
        current,
        events,
        historical_events,
    )

def _read_csv(path: Path):
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"CSV 缺少表头：{path}")
        rows = list(reader)
        return list(reader.fieldnames), rows


def _write_csv_atomic(path: Path, fields: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _daily_markers(path: Path, symbol: str, state: dict) -> bool:
    fields, rows = _read_csv(path)
    for field in DAILY_FIELDS:
        if field not in fields:
            fields.append(field)
    # Existing futures daily files use trading_date; keep date as a supported
    # alias for fixtures and compatible external datasets.
    date_column = "date" if "date" in fields else "trading_date" if "trading_date" in fields else None
    if date_column is None:
        raise ValueError(f"{path} 缺少 date/trading_date 日期列")
    baseline_at, baseline_contract, events, historical_events = _timeline(state, symbol)
    baseline_day = baseline_at.date()
    event_by_day = {}
    for event in historical_events:
        event_day = event["effective_date"]
        if event_day in event_by_day:
            raise ValueError(f"{symbol} 同一自然日出现多个换月事件：{event_day}")
        event_by_day[event_day] = event
    for event in events:
        event_day = _parse_aware(event["observed_at"]).date().isoformat()
        if event_day in event_by_day:
            raise ValueError(f"{symbol} 同一自然日出现多个换月事件：{event_day}")
        event_by_day[event_day] = event

    changed = False
    for row in rows:
        raw_day = row.get(date_column, "")
        if not raw_day:
            raise ValueError(f"{path} 存在缺少 {date_column} 的记录")
        bar_day = date.fromisoformat(raw_day[:10])
        expected = {field: "" for field in DAILY_FIELDS}

        # A date-only historical event leaves its own daily bar unassigned.
        # Bars after that effective date can be assigned without inventing a
        # minute-level observation time.
        historical_contract = ""
        for event in historical_events:
            if bar_day > date.fromisoformat(event["effective_date"]):
                historical_contract = event["new_main_contract"]
        if historical_contract:
            expected.update(main_contract=historical_contract, rollover="0")

        # Retain the original live-observation semantics after the baseline.
        if bar_day > baseline_day:
            contract = baseline_contract
            for event in events:
                event_day = _parse_aware(event["observed_at"]).date()
                if bar_day > event_day:
                    contract = event["new_main_contract"]
            expected.update(main_contract=contract, rollover="0")

        event = event_by_day.get(bar_day.isoformat())
        if event:
            expected.update(
                main_contract="",
                previous_main_contract=event["previous_main_contract"],
                rollover="1",
                rollover_observed_at=event.get("observed_at", ""),
                rollover_verified="true",
            )
        for field, value in expected.items():
            if row.get(field, "") != value:
                row[field] = value
                changed = True
    if changed:
        _write_csv_atomic(path, fields, rows)
    return changed


def _minute_markers(path: Path, symbol: str, state: dict) -> bool:
    fields, rows = _read_csv(path)
    for field in MINUTE_FIELDS:
        if field not in fields:
            fields.append(field)
    baseline_at, baseline_contract, events, historical_events = _timeline(state, symbol)
    parsed_rows = []
    for index, row in enumerate(rows):
        raw_time = row.get("datetime", "")
        if not raw_time:
            raise ValueError(f"{path} 存在缺少 datetime 的记录")
        parsed = datetime.fromisoformat(raw_time)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=TZ)
        parsed_rows.append((parsed.astimezone(TZ), index))
    order = sorted(parsed_rows)

    expected = {i: {"main_contract": "", "rollover": ""} for _, i in parsed_rows}

    # For a date-only historical event, leave every minute on the effective
    # date unknown. Label only later dates; do not fabricate an intraday switch.
    for timestamp, index in order:
        historical_contract = ""
        for event in historical_events:
            if timestamp.date() > date.fromisoformat(event["effective_date"]):
                historical_contract = event["new_main_contract"]
        if historical_contract:
            expected[index] = {
                "main_contract": historical_contract,
                "rollover": "0",
            }

    known = [(timestamp, index) for timestamp, index in order if timestamp >= baseline_at]
    event_instants = [
        (_parse_aware(event["observed_at"]), event) for event in events
    ]
    for timestamp, index in known:
        contract = baseline_contract
        for event_at, event in event_instants:
            if timestamp >= event_at:
                contract = event["new_main_contract"]
        expected[index] = {"main_contract": contract, "rollover": "0"}

    # Only live observations have a precise instant and a minute-level rollover flag.
    for event_at, _event in event_instants:
        candidate = next(
            (index for timestamp, index in known if timestamp >= event_at),
            None,
        )
        if candidate is not None:
            expected[candidate]["rollover"] = "1"

    changed = False
    for index, row in enumerate(rows):
        for field, value in expected[index].items():
            if row.get(field, "") != value:
                row[field] = value
                changed = True
    if changed:
        _write_csv_atomic(path, fields, rows)
    return changed

def apply_markers(state_path: Path = STATE_PATH, output_dir: Path = OUT) -> dict[str, int]:
    state = _read_state(state_path)
    # Validate every product's full event chain before touching any CSV file.
    for symbol in SYMBOLS:
        _timeline(state, symbol)
    counts = {"daily_files_updated": 0, "minute_files_updated": 0}
    for symbol in SYMBOLS:
        daily = output_dir / f"{symbol}_daily_bars.csv"
        minute = output_dir / f"{symbol}_minute_bars.csv"
        if daily.exists() and _daily_markers(daily, symbol, state):
            counts["daily_files_updated"] += 1
        if minute.exists() and _minute_markers(minute, symbol, state):
            counts["minute_files_updated"] += 1
    return counts


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    counts = apply_markers()
    LOGGER.info(
        "主连标记完成：日线文件更新=%d，分钟线文件更新=%d",
        counts["daily_files_updated"], counts["minute_files_updated"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
