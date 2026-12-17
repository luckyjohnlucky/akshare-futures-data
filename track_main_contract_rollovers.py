#!/usr/bin/env python3
"""Observe Sina's main-contract list and verify detected changes with exchange quotes.

Sina identifies the published main contract. Official exchange daily quotes are
used only to verify that a newly selected contract exists and has traded; they
are never used to calculate or replace the main-contract selection.
"""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("site_main_contract_rollover")
TZ = ZoneInfo("Asia/Shanghai")
STATE_PATH = Path(__file__).resolve().parent / "output" / "main_contract_site_state.json"
SOURCE = "Sina Finance main-contract list via AKShare futures_main_contract_sina"
EXCHANGE_SOURCE = "Official exchange daily quotes via AKShare futures_daily"
MAX_SINA_REQUEST_WORKERS = 3

# Only the nine continuous products already maintained by this repository.
EXCHANGES = {
    "dce": {"V0": "V", "PP0": "PP", "L0": "L"},
    "czce": {"TA0": "TA", "MA0": "MA", "SA0": "SA", "FG0": "FG"},
    "shfe": {"RB0": "RB", "HC0": "HC"},
}
MARKETS = {"dce": "DCE", "czce": "CZCE", "shfe": "SHFE"}
EXPECTED = {symbol: prefix for products in EXCHANGES.values() for symbol, prefix in products.items()}
EXCHANGE_BY_SYMBOL = {
    symbol: exchange for exchange, products in EXCHANGES.items() for symbol in products
}


def contract_prefix(value: Any) -> str | None:
    if value is None:
        return None
    code = str(value).strip().upper()
    if code.startswith("NF_"):
        code = code[3:]
    match = re.fullmatch(r"([A-Z]+)\d{3,4}", code)
    return match.group(1) if match else None


def extract_main_contracts(exchange_frames: dict[str, Any]) -> dict[str, str]:
    """Extract exactly one published main contract for each target product."""
    result: dict[str, str] = {}
    for exchange, products in EXCHANGES.items():
        frame = exchange_frames.get(exchange)
        if frame is None:
            raise ValueError(f"{exchange} 主力合约数据为空")
        if isinstance(frame, str):
            raw_codes = [item.strip() for item in frame.split(",") if item.strip()]
        elif getattr(frame, "empty", True):
            raise ValueError(f"{exchange} 主力合约数据为空")
        elif "合约" in getattr(frame, "columns", []):
            raw_codes = frame["合约"].tolist()
        else:
            raise ValueError(f"{exchange} 主力合约数据缺少“合约”字段")

        prefix_to_symbol = {prefix: symbol for symbol, prefix in products.items()}
        for raw_code in raw_codes:
            code = str(raw_code).strip().upper()
            symbol = prefix_to_symbol.get(contract_prefix(code))
            if symbol is None:
                continue
            if symbol in result:
                raise ValueError(f"{exchange} 返回重复主力合约：{symbol}")
            result[symbol] = code

        missing = sorted(set(products) - result.keys())
        if missing:
            raise ValueError(f"{exchange} 主力合约映射不完整，缺少：{missing}")

    if set(result) != set(EXPECTED):
        raise ValueError("主力合约快照未完整覆盖九个目标品种")
    return {symbol: result[symbol] for symbol in sorted(result)}


def _fetch_sina_exchange_frame(ak_module: Any, exchange: str) -> Any:
    """Fetch one exchange's Sina list and log its independent wall-clock time."""
    started = time.perf_counter()
    try:
        frame = ak_module.futures_main_contract_sina(symbol=exchange)
    except Exception:
        LOGGER.exception(
            "新浪主力请求失败：exchange=%s duration=%.2fs",
            exchange,
            time.perf_counter() - started,
        )
        raise
    LOGGER.info(
        "新浪主力请求完成：exchange=%s duration=%.2fs",
        exchange,
        time.perf_counter() - started,
    )
    return frame


def fetch_current_main_contracts(ak_module: Any | None = None) -> dict[str, str]:
    """Fetch all three Sina exchange lists concurrently; require all to succeed."""
    if ak_module is None:
        import akshare as ak
        ak_module = ak

    started = time.perf_counter()
    frames: dict[str, Any] = {}
    failures: list[tuple[str, Exception]] = []
    with ThreadPoolExecutor(
        max_workers=MAX_SINA_REQUEST_WORKERS,
        thread_name_prefix="sina-main",
    ) as executor:
        futures = {
            executor.submit(_fetch_sina_exchange_frame, ak_module, exchange): exchange
            for exchange in EXCHANGES
        }
        for future in as_completed(futures):
            exchange = futures[future]
            try:
                frames[exchange] = future.result()
            except Exception as exc:
                failures.append((exchange, exc))

    LOGGER.info(
        "新浪主力并发请求结束：交易所=%d 成功=%d 失败=%d total_duration=%.2fs",
        len(EXCHANGES),
        len(frames),
        len(failures),
        time.perf_counter() - started,
    )
    if failures:
        failed_exchanges = [exchange for exchange, _ in failures]
        raise RuntimeError(
            f"新浪主力列表请求失败，交易所={failed_exchanges}；拒绝使用不完整快照"
        ) from failures[0][1]

    # Extraction runs only after every exchange request has completed successfully.
    return extract_main_contracts(frames)


def _validate_contracts(contracts: dict[str, str]) -> None:
    if not isinstance(contracts, dict) or set(contracts) != set(EXPECTED):
        raise ValueError("主力合约快照必须完整包含九个品种")
    for symbol, prefix in EXPECTED.items():
        if contract_prefix(contracts[symbol]) != prefix:
            raise ValueError(f"{symbol} 主力合约代码无效：{contracts[symbol]!r}")


def _load_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"主力合约状态文件无法解析，拒绝覆盖：{exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("主力合约状态文件版本无效，拒绝覆盖")
    _validate_contracts(state.get("contracts"))
    if not isinstance(state.get("rollovers"), list):
        raise ValueError("主力合约换月事件列表无效，拒绝覆盖")
    return state


def find_contract_changes(
    contracts: dict[str, str], state_path: Path | str = STATE_PATH
) -> list[tuple[str, str, str]]:
    """Return candidate changes against the last confirmed state."""
    _validate_contracts(contracts)
    state = _load_state(Path(state_path))
    if state is None:
        return []
    previous = state["contracts"]
    return [
        (symbol, previous[symbol], contracts[symbol])
        for symbol in sorted(EXPECTED)
        if previous[symbol] != contracts[symbol]
    ]


def _exchange_symbol_matches(exchange: str, exchange_symbol: Any, sina_code: str) -> bool:
    """Match official exchange symbols to Sina's full contract code.

    CZCE publishes a three-digit year/month suffix (for example TA703),
    while Sina publishes the four-digit year/month form (TA2703).
    """
    reported = str(exchange_symbol).strip().upper()
    candidate = sina_code.strip().upper()
    if reported == candidate:
        return True
    if exchange == "czce":
        reported_match = re.fullmatch(r"([A-Z]+)(\d{3})", reported)
        candidate_match = re.fullmatch(r"([A-Z]+)(\d{4})", candidate)
        return bool(
            reported_match
            and candidate_match
            and reported_match.group(1) == candidate_match.group(1)
            and reported_match.group(2) == candidate_match.group(2)[-3:]
        )
    return False


def _number(value: Any) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"交易所行情数值无效：{value!r}") from exc


def fetch_exchange_verification(
    changes: list[tuple[str, str, str]],
    ak_module: Any | None = None,
    today: date | None = None,
) -> dict[str, dict[str, Any]]:
    """Verify only changed candidates against official exchange daily quotes.

    A candidate is accepted only when it appears in the latest available
    official daily report within the recent lookback window and has both
    positive volume and positive open interest.
    """
    if not changes:
        return {}
    if ak_module is None:
        import akshare as ak
        ak_module = ak
    today = today or datetime.now(TZ).date()
    start_date = (today - timedelta(days=7)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")
    by_exchange: dict[str, list[tuple[str, str, str]]] = {}
    for change in changes:
        by_exchange.setdefault(EXCHANGE_BY_SYMBOL[change[0]], []).append(change)

    verified: dict[str, dict[str, Any]] = {}
    for exchange, exchange_changes in by_exchange.items():
        frame = ak_module.futures_daily(
            start_date=start_date,
            end_date=end_date,
            market=MARKETS[exchange],
        )
        if frame is None or getattr(frame, "empty", True):
            raise ValueError(f"{MARKETS[exchange]} 交易所官方日行情暂不可用，暂不确认换月")
        required = {"symbol", "date", "volume", "open_interest"}
        if not required.issubset(set(getattr(frame, "columns", []))):
            raise ValueError(f"{MARKETS[exchange]} 官方日行情字段不完整，暂不确认换月")

        records = frame.to_dict(orient="records")
        normalized_records = [
            (str(row["date"]).replace("-", "")[:8], row)
            for row in records
            if row.get("date") is not None
        ]
        if not normalized_records:
            raise ValueError(f"{MARKETS[exchange]} 官方日行情没有有效交易日期")
        latest_date = max(item[0] for item in normalized_records)
        latest_rows = [row for row_date, row in normalized_records if row_date == latest_date]

        for symbol, _old_code, new_code in exchange_changes:
            rows = [
                row for row in latest_rows
                if _exchange_symbol_matches(
                    exchange, row.get("symbol", ""), new_code
                )
            ]
            if len(rows) != 1:
                raise ValueError(
                    f"{symbol} 候选合约 {new_code} 未在 {MARKETS[exchange]} "
                    f"最新官方日行情 {latest_date} 中唯一匹配，暂不确认换月"
                )
            row = rows[0]
            volume = _number(row["volume"])
            open_interest = _number(row["open_interest"])
            if volume <= 0 or open_interest <= 0:
                raise ValueError(
                    f"{symbol} 候选合约 {new_code} 官方成交量或持仓量为零，暂不确认换月"
                )
            verified[symbol] = {
                "source": EXCHANGE_SOURCE,
                "market": MARKETS[exchange],
                "trade_date": latest_date,
                "exchange_contract": str(row["symbol"]).strip().upper(),
                "volume": volume,
                "open_interest": open_interest,
                "check": "contract_present_with_positive_volume_and_open_interest",
            }
    return verified


def update_rollover_state(
    contracts: dict[str, str],
    state_path: Path | str = STATE_PATH,
    observed_at: str | None = None,
    exchange_verification: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Save baseline; append events only after official exchange verification."""
    _validate_contracts(contracts)
    timestamp = observed_at or datetime.now(TZ).isoformat(timespec="seconds")
    try:
        parsed = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"观察时间无效：{timestamp!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("观察时间必须包含时区")

    path = Path(state_path)
    state = _load_state(path)
    if state is None:
        next_state = {
            "schema_version": 1,
            "source": SOURCE,
            "baseline_observed_at": timestamp,
            "last_change_observed_at": timestamp,
            "contracts": dict(sorted(contracts.items())),
            "rollovers": [],
        }
        changed_count = 0
    else:
        previous = state["contracts"]
        changes = [
            (symbol, previous[symbol], contracts[symbol])
            for symbol in sorted(EXPECTED)
            if previous[symbol] != contracts[symbol]
        ]
        if not changes:
            return 0
        verification = exchange_verification or {}
        unverified = [symbol for symbol, _old, _new in changes if symbol not in verification]
        if unverified:
            raise ValueError(f"换月候选缺少交易所官方核验：{unverified}；拒绝更新状态")
        next_state = dict(state)
        next_state["contracts"] = dict(sorted(contracts.items()))
        next_state["last_change_observed_at"] = timestamp
        next_state["rollovers"] = list(state["rollovers"])
        for symbol, old_code, new_code in changes:
            next_state["rollovers"].append({
                "observed_at": timestamp,
                "symbol": symbol,
                "previous_main_contract": old_code,
                "new_main_contract": new_code,
                "marker": "ROLLOVER",
                "detection_method": "first_observed_website_change",
                "source": SOURCE,
                "exchange_verification": verification[symbol],
            })
        changed_count = len(changes)

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    try:
        temp_path.write_text(
            json.dumps(next_state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temp_path.replace(path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return changed_count


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        contracts = fetch_current_main_contracts()
        changes = find_contract_changes(contracts)
        verification = fetch_exchange_verification(changes) if changes else {}
        changed = update_rollover_state(
            contracts,
            exchange_verification=verification,
        )
        LOGGER.info(
            "网站主力合约核对完成：品种=%d，候选换月=%d，官方核验通过=%d，状态文件=%s",
            len(contracts), len(changes), changed, STATE_PATH,
        )
        return 0
    except Exception:
        LOGGER.exception("网站主力合约核对失败或官方核验未通过；现有状态保持不变")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
