#!/usr/bin/env python3
"""Observe Sina's published main-contract list and mark contract changes.

This intentionally records observed changes only. It does not reconstruct
historical roll dates or depend on this repository's market-data CSV files.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("site_main_contract_rollover")
TZ = ZoneInfo("Asia/Shanghai")
STATE_PATH = Path(__file__).resolve().parent / "output" / "main_contract_site_state.json"
SOURCE = "Sina Finance main-contract list via AKShare futures_main_contract_sina"

# Only the nine continuous products already maintained by this repository.
EXCHANGES = {
    "dce": {"V0": "V", "PP0": "PP", "L0": "L"},
    "czce": {"TA0": "TA", "MA0": "MA", "SA0": "SA", "FG0": "FG"},
    "shfe": {"RB0": "RB", "HC0": "HC"},
}
EXPECTED = {symbol: prefix for products in EXCHANGES.values() for symbol, prefix in products.items()}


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


def fetch_current_main_contracts(ak_module: Any | None = None) -> dict[str, str]:
    """Read the current main-contract lists from Sina for the three exchanges."""
    if ak_module is None:
        import akshare as ak
        ak_module = ak
    frames = {
        exchange: ak_module.futures_main_contract_sina(symbol=exchange)
        for exchange in EXCHANGES
    }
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


def update_rollover_state(
    contracts: dict[str, str],
    state_path: Path | str = STATE_PATH,
    observed_at: str | None = None,
) -> int:
    """Save the first baseline, then append events only when a code changes.

    An unchanged poll makes no file change, avoiding noisy Git commits.
    The event timestamp is the first observation of the new website value,
    not an asserted exact exchange rollover time.
    """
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
        changed = update_rollover_state(contracts)
        LOGGER.info(
            "网站主力合约核对完成：品种=%d，检测到换月=%d，状态文件=%s",
            len(contracts), changed, STATE_PATH,
        )
        return 0
    except Exception:
        LOGGER.exception("网站主力合约核对失败；现有状态保持不变")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
