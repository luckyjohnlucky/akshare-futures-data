"""Exchange-backed, trade-date-specific contract eligibility."""
from __future__ import annotations
from datetime import date, datetime
from typing import Any

def as_date(value: Any) -> date:
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        raise ValueError("missing lifecycle date")
    if len(text) == 8 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d").date()
    return date.fromisoformat(text[:10])

def czce_code_to_sina(code: str, prefix: str, first: date, last: date) -> str:
    code = str(code).strip().upper()
    tail = code[len(prefix):]
    if not code.startswith(prefix):
        raise ValueError("unexpected CZCE contract code: " + code)
    if len(tail) == 4 and tail.isdigit():
        return code
    if len(tail) != 3 or not tail.isdigit():
        raise ValueError("unrecognized CZCE contract code: " + code)
    year_digit, month = int(tail[0]), int(tail[1:])
    if not 1 <= month <= 12:
        raise ValueError("invalid CZCE delivery month: " + code)
    if last.month == month and last.year % 10 == year_digit:
        delivery_year = last.year
    elif first.month == month and first.year % 10 == year_digit:
        delivery_year = first.year
    else:
        raise ValueError("cannot resolve CZCE delivery year from lifecycle dates: " + code)
    return prefix + str(delivery_year % 100).zfill(2) + str(month).zfill(2)

def load_product_lifecycle(ak_module: Any, symbol: str, prefix: str, exchange: str,
                           trade_dates: list[str]) -> dict[str, Any]:
    dates = sorted(set(trade_dates))
    records: dict[str, dict[str, str]] = {}
    active_by_date: dict[str, set[str]] = {}
    metadata_errors: dict[str, str] = {}

    def add_record(code: str, first: date, last: date, source: str) -> None:
        if first > last:
            raise ValueError("invalid lifecycle interval for " + code)
        item = {"first_trade_date": first.isoformat(),
                "last_trade_date": last.isoformat(), "metadata_source": source}
        old = records.get(code)
        if old and (old["first_trade_date"] != item["first_trade_date"]
                    or old["last_trade_date"] != item["last_trade_date"]):
            raise ValueError("conflicting lifecycle metadata for " + code)
        records[code] = item

    if exchange == "DCE":
        try:
            frame = ak_module.futures_contract_info_dce()
            required = {"合约", "开始交易日", "最后交易日"}
            if not required.issubset(frame.columns):
                raise ValueError("DCE lifecycle metadata missing required columns")
            rows = frame[frame["合约"].astype(str).str.upper().str.startswith(prefix)]
            if rows.empty:
                raise ValueError("DCE metadata has no " + prefix + " contracts")
            for _, row in rows.iterrows():
                code = str(row["合约"]).strip().upper()
                add_record(code, as_date(row["开始交易日"]), as_date(row["最后交易日"]),
                           "DCE contractInfo via AKShare futures_contract_info_dce")
            for day_text in dates:
                day = date.fromisoformat(day_text)
                active_by_date[day_text] = {
                    code for code, item in records.items()
                    if date.fromisoformat(item["first_trade_date"]) <= day
                    <= date.fromisoformat(item["last_trade_date"])}
        except Exception as exc:
            for day_text in dates:
                metadata_errors[day_text] = "DCE metadata unavailable: " + type(exc).__name__ + ": " + str(exc)

    elif exchange == "SHFE":
        for day_text in dates:
            try:
                frame = ak_module.futures_contract_info_shfe(date=day_text.replace("-", ""))
                required = {"合约代码", "上市日", "到期日"}
                if not required.issubset(frame.columns):
                    raise ValueError("SHFE metadata missing required columns")
                rows = frame[frame["合约代码"].astype(str).str.upper().str.startswith(prefix)]
                if rows.empty:
                    raise ValueError("SHFE metadata has no " + prefix + " contracts")
                day = date.fromisoformat(day_text)
                active = set()
                for _, row in rows.iterrows():
                    code = str(row["合约代码"]).strip().upper()
                    first, last = as_date(row["上市日"]), as_date(row["到期日"])
                    add_record(code, first, last,
                               "SHFE ContractBaseInfo via AKShare futures_contract_info_shfe")
                    if first <= day <= last:
                        active.add(code)
                if not active:
                    raise ValueError("SHFE metadata has no eligible " + prefix + " contracts")
                active_by_date[day_text] = active
            except Exception as exc:
                metadata_errors[day_text] = "SHFE metadata unavailable: " + type(exc).__name__ + ": " + str(exc)

    elif exchange == "CZCE":
        for day_text in dates:
            try:
                frame = ak_module.futures_contract_info_czce(date=day_text.replace("-", ""))
                required = {"合约代码", "产品代码", "第一交易日", "最后交易日"}
                if not required.issubset(frame.columns):
                    raise ValueError("CZCE metadata missing required columns")
                rows = frame[frame["产品代码"].astype(str).str.upper() == prefix]
                if rows.empty:
                    raise ValueError("CZCE metadata has no " + prefix + " contracts")
                day = date.fromisoformat(day_text)
                active = set()
                for _, row in rows.iterrows():
                    first, last = as_date(row["第一交易日"]), as_date(row["最后交易日"])
                    code = czce_code_to_sina(str(row["合约代码"]), prefix, first, last)
                    add_record(code, first, last,
                               "CZCE FutureDataReferenceData.xml via AKShare futures_contract_info_czce")
                    if first <= day <= last:
                        active.add(code)
                if not active:
                    raise ValueError("CZCE metadata has no eligible " + prefix + " contracts")
                active_by_date[day_text] = active
            except Exception as exc:
                metadata_errors[day_text] = "CZCE metadata unavailable: " + type(exc).__name__ + ": " + str(exc)
    else:
        raise ValueError("Unsupported exchange: " + exchange)

    for day_text in dates:
        if day_text not in metadata_errors and not active_by_date.get(day_text):
            metadata_errors[day_text] = exchange + " metadata has no eligible contracts on " + day_text

    candidates = sorted(set().union(*active_by_date.values()) if active_by_date else set())
    exclusions = []
    for day_text in dates:
        if day_text in metadata_errors:
            continue
        day = date.fromisoformat(day_text)
        for code, item in sorted(records.items()):
            first = date.fromisoformat(item["first_trade_date"])
            last = date.fromisoformat(item["last_trade_date"])
            if day < first:
                reason = "before_first_trade_date"
            elif day > last:
                reason = "after_last_trade_date"
            elif code not in active_by_date.get(day_text, set()):
                reason = "inside_lifecycle_but_missing_from_daily_exchange_metadata"
            else:
                continue
            exclusions.append({"trade_date": day_text, "symbol": symbol,
                "candidate_contract": code, "first_trade_date": item["first_trade_date"],
                "last_trade_date": item["last_trade_date"],
                "metadata_source": item["metadata_source"], "exclusion_reason": reason})
            if reason == "inside_lifecycle_but_missing_from_daily_exchange_metadata":
                metadata_errors[day_text] = code + " is within its lifecycle but absent from " + exchange + " metadata"

    source_map = {
        "DCE": "DCE contractInfo via AKShare futures_contract_info_dce",
        "SHFE": "SHFE ContractBaseInfo by trade date via AKShare futures_contract_info_shfe",
        "CZCE": "CZCE FutureDataReferenceData.xml by trade date via AKShare futures_contract_info_czce"}
    return {"candidate_codes": candidates,
        "eligible_candidates_by_date": {day: sorted(codes) for day, codes in active_by_date.items()},
        "metadata_errors_by_date": metadata_errors, "metadata_by_code": records,
        "exclusions": exclusions, "metadata_source": source_map[exchange]}
