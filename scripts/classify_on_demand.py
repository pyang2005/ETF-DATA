#!/usr/bin/env python3
"""查询时按需调用本项目 classifier/etf_classifier.py，并把结果写入 v2 规范化表。

只在该 ticker 没有扩展信息，或已有扩展但缺少 extension_v1 且能从已存 dimensions 生成时处理。
普通查询时，已有 extension_v1 的记录不重跑、不覆盖。
页面上的「更新数据」调用 refresh_extension：强制重新运行本项目分类脚本（--no-cache），成功才覆盖已存扩展并更新 updated_at。
基础库里没有的 ticker，若也没有已保存的扩展结果，同样调用本项目内的分类脚本并保存。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import extension_store as store

DB = os.path.join(ROOT, "data", "etfs.sqlite")
CLASSIFIER_DIR = os.path.join(ROOT, "classifier")
CLASSIFIER = os.path.join(CLASSIFIER_DIR, "etf_classifier.py")
RUNS_DIR = os.path.join(ROOT, "data", "classifier_runs")
TIMEOUT_S = 300

# Yahoo 后缀 -> 分类器的 Bloomberg 市场代码
SUFFIX_TO_MARKET = {
    "": "US",
    "TO": "CN",
    "NE": "CN",
    "V": "CN",
    "KS": "KS",
    "KQ": "KS",
    "TW": "TT",
    "TWO": "TT",
    "T": "JP",
    "HK": "HK",
    "L": "LN",
    "AS": "NA",
    "DE": "GY",
    "BE": "BE",
    "DU": "DU",
    "F": "F",
    "MI": "MI",
    "MU": "MU",
    "PA": "PA",
    "MX": "MX",
    "HM": "HM",
    "NS": "NS",
    "CO": "CO",
    "VI": "VI",
    "SG": "SG",
    "SN": "SN",
    "BO": "BO",
    "TA": "TA",
    "JO": "JO",
    "AQ": "AQ",
    "SA": "SA",
    "JK": "JK",
    "SI": "SI",
    "NZ": "NZ",
    "ME": "ME",
    "KL": "KL",
    "BK": "BK",
    "IS": "IS",
    "WA": "WA",
    "ST": "ST",
    "BD": "BD",
    "LS": "LS",
    "OL": "OL",
    "SR": "SR",
    "IL": "IL",
    "MC": "MC",
    "HA": "HA",
    "VS": "VS",
    "AT": "AT",
    "BR": "BR",
    "QA": "QA",
    "HE": "HE",
    "IC": "IC",
    "IR": "IR",
    "PR": "PR",
    "SW": "SW",
    "AX": "AU",
    "SS": "CH",
    "SZ": "CH",
}

TYPE_MAP = {
    "Single Stock": "Stock",
    "Index": "Index",
    "Bond": "Bond",
    "Commodity": "Commodity",
    "Non-Index Basket": "Non-index Basket",
    "Non-index Basket": "Non-index Basket",
    "Stock": "Stock",
}
ASSET_MAP = {
    "Equities": "Equities",
    "Commodities": "Commodity",
    "Commodity": "Commodity",
    "Fixed Income": "Fixed-income",
    "Fixed-income": "Fixed-income",
    "Cash": "Cash",
}

_guard = threading.Lock()
_locks = {}
_failures = {}
SUGGESTION_TTL_S = 6 * 3600
_suggestions = {}


def lock_for(ticker):
    with _guard:
        lock = _locks.get(ticker)
        if lock is None:
            lock = threading.Lock()
            _locks[ticker] = lock
        return lock


def connect():
    return store.connect(DB)


def map_type(value):
    return TYPE_MAP.get(value, value)


NEW_MANAGEMENT_METHODS = ("Passive", "Active-Systematic", "Active-Discretionary")
# 追踪目标本身就是备兑/买入认购指数时，被动跟踪该指数仍可能是 Passive
COVERED_INDEX_RE = re.compile(r"covered\s*call|buy\s*write|buywrite|备兑", re.I)


def normalize_management_method(value):
    """把 'Active - Systematic' 这类带空格的写法归一成 'Active-Systematic'。"""
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s*-\s*", "-", value.strip())
    for allowed in NEW_MANAGEMENT_METHODS:
        if text.lower() == allowed.lower():
            return allowed
    return None


def strategy_name(strategy):
    if isinstance(strategy, dict):
        return strategy.get("strategy")
    return strategy


def build_v1(dim, strategy=None):
    raw_type = dim.get("underlying_type")
    if raw_type == "Mixed":
        types = [map_type(x) for x in (dim.get("mixed_tags") or [])]
    elif raw_type == "FOF":
        types = [
            map_type(x.get("type"))
            for x in (dim.get("underlying_components") or [])
            if isinstance(x, dict)
        ]
    elif raw_type in TYPE_MAP:
        types = [TYPE_MAP[raw_type]]
    else:
        types = [raw_type] if raw_type else []
    types = store.uniq(types)

    subtype = dim.get("underlying_subtype")
    if "Non-index Basket" in types and subtype not in (None, ""):
        selected = subtype
    else:
        selected = None

    if isinstance(dim.get("asset_classes"), list) and dim.get("asset_classes"):
        src_assets = dim.get("asset_classes")
    else:
        ac = dim.get("asset_class")
        if ac in (None, "", "Mixed"):
            src_assets = []
        else:
            src_assets = [ac]
    assets = store.uniq([ASSET_MAP.get(a, a) for a in src_assets])

    mt = dim.get("management_type")
    dm = dim.get("decision_method")
    # 新分类结果已经直接给出三选一，直接采用，不因 management_type=Passive 改回 Passive。
    mm = normalize_management_method(dim.get("management_method"))
    if mm is None:
        # 旧口径结果：management_type=Passive 且 decision_method=Systematic 时，
        # 旧 management_method 多为 Systematic，被动指数基金（VOO/SPY）和规则化备兑基金（GLCC）混在一起。
        # 只有策略是 Covered Call、且 tracking_target 不是备兑/BuyWrite 指数本身时，才视为规则化主动管理。
        legacy_covered_call = (
            mt == "Passive"
            and dm == "Systematic"
            and strategy_name(strategy) == "Covered Call"
            and not COVERED_INDEX_RE.search(str(dim.get("tracking_target") or ""))
        )
        if legacy_covered_call:
            mm = "Active-Systematic"
        elif mt == "Passive":
            mm = "Passive"
        elif mt == "Active" and dm == "Systematic":
            mm = "Active-Systematic"
        elif mt == "Active" and dm == "Discretionary":
            mm = "Active-Discretionary"
        else:
            mm = None

    return {
        "underlying_type": types,
        "selected_factor_or_sector": selected,
        "underlying_detail": dim.get("underlying_detail"),
        "holding_categories": {
            "current_holding": dim.get("holding_categories"),
            "permit_holding": None,
        },
        "tracking_target": dim.get("tracking_target"),
        "asset_class": assets,
        "management_method": mm,
        "is_FOF": raw_type == "FOF",
    }


def load_extension(con, ticker):
    return store.load_extension(con, ticker)


def has_v1(data):
    return isinstance(data, dict) and isinstance(data.get("extension_v1"), dict)


def base_symbol(ticker, suffix):
    suffix = suffix or ""
    if suffix and ticker.upper().endswith("." + suffix.upper()):
        return ticker[: -(len(suffix) + 1)]
    if "." in ticker and suffix:
        return ticker.rsplit(".", 1)[0]
    return ticker


def classifier_query(etf):
    suffix = etf.get("suffix") or ""
    market = SUFFIX_TO_MARKET.get(suffix)
    if market is None:
        return None, None, "交易所后缀 .%s 没有对应的分类器市场代码，未调用分类器" % suffix
    base = base_symbol(etf["ticker"], suffix)
    return "%s %s" % (base, market), market, None


def result_stem(base, market):
    b = base.replace("/", "_").upper()
    mh = re.sub(r"[^A-Z0-9]+", "_", market.upper()).strip("_")
    return "%s_%s" % (b, mh) if mh else b


def snapshot(paths):
    saved = []
    for p in paths:
        if os.path.exists(p):
            with open(p, "rb") as f:
                saved.append((p, f.read(), True))
        else:
            saved.append((p, None, False))
    return saved


def restore(saved):
    for p, data, existed in saved:
        if existed:
            with open(p, "wb") as f:
                f.write(data)
        elif os.path.exists(p):
            os.remove(p)


def copy_if_exists(src, dest):
    if os.path.exists(src):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(src, dest)
        return True
    return False


def run_classifier(query, stem, no_cache=False):
    if not os.path.isfile(CLASSIFIER):
        return None, None, "找不到分类脚本 etf_classifier.py"
    result_path = os.path.join(CLASSIFIER_DIR, "results", stem + ".json")
    evidence_path = os.path.join(CLASSIFIER_DIR, "evidence", stem + ".json")
    saved = snapshot([result_path, evidence_path])
    started = time.time()
    try:
        cmd = [sys.executable, CLASSIFIER]
        if no_cache:
            cmd.append("--no-cache")
        cmd.append(query)
        proc = subprocess.run(
            cmd,
            cwd=CLASSIFIER_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=TIMEOUT_S,
            text=True,
        )
    except subprocess.TimeoutExpired:
        restore(saved)
        return None, None, "分类超时（超过 %d 秒）" % TIMEOUT_S
    elapsed = round(time.time() - started, 1)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(RUNS_DIR, "%s_%s" % (stamp, stem))
    os.makedirs(run_dir, exist_ok=True)
    copy_if_exists(result_path, os.path.join(run_dir, "result.json"))
    copy_if_exists(evidence_path, os.path.join(run_dir, "evidence.json"))
    stdout = proc.stdout or ""
    restore(saved)

    record = None
    try:
        parsed = json.loads(stdout)
        if isinstance(parsed, list) and parsed:
            parsed = parsed[0]
        if isinstance(parsed, dict):
            record = parsed
    except ValueError:
        record = None
    if record is None:
        copied = os.path.join(run_dir, "result.json")
        if os.path.exists(copied):
            try:
                record = json.load(open(copied, encoding="utf-8"))
            except ValueError:
                record = None
    evidence = None
    ev_copy = os.path.join(run_dir, "evidence.json")
    if os.path.exists(ev_copy):
        try:
            evidence = json.load(open(ev_copy, encoding="utf-8"))
        except ValueError:
            evidence = None
    if proc.returncode != 0 and record is None:
        err = (proc.stderr or "").strip().splitlines()
        tail = err[-1] if err else "退出码 %s" % proc.returncode
        if "DEEPSEEK_API_KEY" in tail or "Bearer" in tail or "sk-" in tail:
            tail = "分类脚本执行失败"
        return None, None, "分类失败：%s" % tail
    if record is None:
        return None, None, "分类没有返回可用的 JSON"
    record["_elapsed_s"] = elapsed
    record["_run_dir"] = run_dir
    return record, evidence, None


def same_listing(etf, record, market, base):
    if record.get("is_etf") is False:
        kind = record.get("instrument_type") or "非 ETF"
        return "分类结果判定不是 ETF（%s）" % kind
    if record.get("is_etf") is not True:
        return "分类结果没有确认是 ETF"
    got = str(record.get("ticker") or "").strip().upper()
    if got and got != base.upper() and got != etf["ticker"].upper():
        return "分类结果代码 %s 与查询代码不一致" % got
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    hint = str(meta.get("market_hint") or "").upper()
    if hint and hint != market:
        return "分类结果市场 %s 与查询市场 %s 不一致" % (hint, market)
    db_isin = (etf.get("isin") or "").strip().upper()
    got_isin = str(record.get("isin") or "").strip().upper()
    if db_isin and got_isin and db_isin != got_isin:
        return "分类结果 ISIN %s 与基础库 %s 不一致" % (got_isin, db_isin)
    if not isinstance(record.get("dimensions"), dict):
        return "分类结果没有 dimensions"
    return None


def build_payload(record, evidence, source_file):
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    ev_items = None
    if isinstance(evidence, dict):
        ev_items = evidence.get("evidence")
    elif isinstance(record.get("evidence"), list):
        ev_items = record.get("evidence")
    payload = {
        "dimensions": record.get("dimensions"),
        "strategy": record.get("strategy"),
        "product_url": record.get("product_url"),
        "holdings": record.get("holdings"),
        "is_etf": record.get("is_etf"),
        "confidence": record.get("confidence"),
        "missing_reason": record.get("missing_reason"),
        "review_status": record.get("review_status"),
        "review_flags": record.get("review_flags"),
        "evidence_check": record.get("evidence_check"),
        "evidence": store.slim_evidence(ev_items),
        "classifier": {
            "ticker": record.get("ticker"),
            "resolved_ticker": record.get("resolved_ticker"),
            "market_hint": meta.get("market_hint"),
            "exchange": record.get("exchange"),
            "name": record.get("name"),
            "isin": record.get("isin"),
            "issuer": record.get("issuer"),
            "source_file": source_file,
            "evidence_file": meta.get("evidence_file"),
            "schema_version": meta.get("schema_version"),
            "classified_at": meta.get("classified_at"),
            "model": meta.get("model"),
        },
    }
    payload["extension_v1"] = build_v1(record.get("dimensions") or {}, record.get("strategy"))
    return payload


DELISTED_REASON = "该 ETF 已退市，不会执行数据搜索"


def is_delisted(etf):
    """etfs.delisted == 1 表示该 ETF 已退市。"""
    try:
        return int((etf or {}).get("delisted") or 0) == 1
    except (TypeError, ValueError):
        return False


def _classify_for(key, etf, no_cache=False):
    """运行分类脚本并校验结果；返回 (query, base, record, evidence, err)。"""
    if etf is not None:
        query, market, err = classifier_query(etf)
        if err:
            return None, None, None, None, err
        base = base_symbol(etf["ticker"], etf.get("suffix") or "")
    else:
        query, market, base, err = unknown_query(key)
        if err:
            return None, None, None, None, err
    record, evidence, err = run_classifier(query, result_stem(base, market), no_cache=no_cache)
    if err:
        return query, base, None, None, err
    if etf is not None:
        mismatch = same_listing(etf, record, market, base)
        if mismatch:
            return query, base, record, evidence, mismatch
    return query, base, record, evidence, None


def ensure_extension(etf, retry=False):
    """返回 dict: status = ready / filled / failed / skipped。"""
    ticker = etf["ticker"]
    lock = lock_for(ticker)
    with lock:
        con = connect()
        try:
            data, updated = load_extension(con, ticker)
            if has_v1(data):
                return {"status": "ready", "extension": data, "updated_at": updated}
            if isinstance(data, dict) and isinstance(data.get("dimensions"), dict):
                data = dict(data)
                data["extension_v1"] = build_v1(data["dimensions"], data.get("strategy"))
                ts = store.now()
                store.save_payload(con, ticker, data, ts=ts)
                return {"status": "filled", "extension": data, "updated_at": ts}
            if data is not None:
                return {
                    "status": "failed",
                    "reason": "已有扩展记录但没有可用的分类维度，未覆盖",
                }

            if is_delisted(etf):
                return {"status": "delisted", "reason": DELISTED_REASON}

            if not retry and ticker in _failures:
                return {"status": "failed", "reason": _failures[ticker]}

            query, base, record, evidence, err = _classify_for(ticker, etf)
            if err:
                _failures[ticker] = err
                out = {"status": "failed", "reason": err}
                if record is not None and record.get("_elapsed_s") is not None:
                    out["elapsed_s"] = record.get("_elapsed_s")
                return out

            # 写入前再确认没有别人先写入
            data, updated = load_extension(con, ticker)
            if data is not None:
                if has_v1(data):
                    return {"status": "ready", "extension": data, "updated_at": updated}
                return {"status": "failed", "reason": "扩展表已有内容，未覆盖"}

            run_dir = record.get("_run_dir") or ""
            source_file = os.path.relpath(os.path.join(run_dir, "result.json"), ROOT) if run_dir else "etf_classifier.py"
            payload = build_payload(record, evidence, source_file)
            ts = store.now()
            store.save_payload(con, ticker, payload, ts=ts)
            _failures.pop(ticker, None)
            return {
                "status": "filled",
                "extension": payload,
                "updated_at": ts,
                "elapsed_s": record.get("_elapsed_s"),
                "query": query,
            }
        finally:
            con.close()


def failure_reason(ticker):
    return _failures.get(ticker)


TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9./-]{0,31}$")


def normalize_ticker(ticker):
    return (ticker or "").strip().upper()


def plausible_ticker(ticker):
    t = normalize_ticker(ticker)
    return bool(t) and bool(TICKER_RE.match(t)) and t.count(".") <= 1


def clean_other_listings(key, record):
    """过滤分类器给出的其他市场候选：后缀必须在 SUFFIX_TO_MARKET，去重并排除输入自身。"""
    out = []
    seen = {normalize_ticker(key)}
    for item in (record.get("other_listings") or []):
        if not isinstance(item, dict):
            continue
        tk = normalize_ticker(str(item.get("ticker") or ""))
        if "." not in tk or tk in seen:
            continue
        base, suffix = tk.rsplit(".", 1)
        if not base or suffix not in SUFFIX_TO_MARKET:
            continue
        seen.add(tk)
        out.append({
            "ticker": tk,
            "exchange": str(item.get("exchange") or "").strip(),
            "name": str(item.get("name") or "").strip(),
            "isin": item.get("isin") or None,
        })
    return out


def remember_suggestion(key, payload):
    now_ts = time.time()
    with _guard:
        _suggestions[normalize_ticker(key)] = {"ts": now_ts, "payload": payload}
        for k in [k for k, v in _suggestions.items() if now_ts - v["ts"] > SUGGESTION_TTL_S]:
            _suggestions.pop(k, None)


def cached_suggestion(ticker):
    key = normalize_ticker(ticker)
    with _guard:
        entry = _suggestions.get(key)
        if entry is None:
            return None
        if time.time() - entry["ts"] > SUGGESTION_TTL_S:
            _suggestions.pop(key, None)
            return None
        return entry["payload"]


def drop_bare_not_etf(con, base):
    """带后缀的分类成功后，删除该基础代码此前保存的无后缀 not_etf 误判行。"""
    con.execute(
        "DELETE FROM security_lookup WHERE ticker = ? COLLATE NOCASE AND lookup_outcome = 'not_etf'",
        (base,),
    )
    con.commit()
    with _guard:
        _suggestions.pop(base, None)


def unknown_query(ticker):
    """基础库没有的代码：无后缀按美国市场，有后缀按已支持的市场代码。"""
    t = normalize_ticker(ticker)
    if not plausible_ticker(t):
        return None, None, None, "输入不像一个 ETF 代码，未调用分类器"
    if "." in t:
        base, suffix = t.rsplit(".", 1)
        if not base or not suffix:
            return None, None, None, "输入不像一个 ETF 代码，未调用分类器"
        market = SUFFIX_TO_MARKET.get(suffix)
        if market is None:
            return None, None, None, "交易所后缀 .%s 没有对应的分类器市场代码，未调用分类器" % suffix
        return "%s %s" % (base, market), market, base, None
    return "%s US" % t, "US", t, None


def saved_unknown(data):
    """已保存的未知代码结果：有第一版扩展，或已保存分类结论。"""
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("extension_v1"), dict):
        return True
    return data.get("lookup_outcome") in ("not_etf", "unconfirmed", "classified")


def build_unknown_payload(record, evidence, source_file, outcome):
    if outcome == "classified" and isinstance(record.get("dimensions"), dict):
        payload = build_payload(record, evidence, source_file)
    else:
        meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
        ev_items = None
        if isinstance(evidence, dict):
            ev_items = evidence.get("evidence")
        elif isinstance(record.get("evidence"), list):
            ev_items = record.get("evidence")
        payload = {
            "dimensions": record.get("dimensions"),
            "strategy": record.get("strategy"),
            "product_url": record.get("product_url"),
            "holdings": record.get("holdings"),
            "is_etf": record.get("is_etf"),
            "instrument_type": record.get("instrument_type"),
            "reason": record.get("reason"),
            "confidence": record.get("confidence"),
            "missing_reason": record.get("missing_reason"),
            "review_status": record.get("review_status"),
            "review_flags": record.get("review_flags"),
            "evidence_check": record.get("evidence_check"),
            "evidence": store.slim_evidence(ev_items),
            "classifier": {
                "ticker": record.get("ticker"),
                "resolved_ticker": record.get("resolved_ticker"),
                "market_hint": meta.get("market_hint"),
                "exchange": record.get("exchange"),
                "name": record.get("name"),
                "isin": record.get("isin"),
                "issuer": record.get("issuer"),
                "source_file": source_file,
                "evidence_file": meta.get("evidence_file"),
                "schema_version": meta.get("schema_version"),
                "classified_at": meta.get("classified_at"),
                "model": meta.get("model"),
            },
        }
    payload["lookup_outcome"] = outcome
    payload["in_base_library"] = False
    payload["identity_source"] = "classifier/etf_classifier.py"
    return payload


def classify_outcome(record):
    if record.get("is_etf") is False:
        return "not_etf"
    if record.get("is_etf") is True and isinstance(record.get("dimensions"), dict):
        return "classified"
    return "unconfirmed"


def ensure_unknown(ticker, retry=False):
    """基础库没有该 ticker 时调用。已保存的结果不重跑、不覆盖。不写入 etfs 基础表。"""
    key = normalize_ticker(ticker)
    lock = lock_for(key)
    with lock:
        con = connect()
        try:
            data, updated = load_extension(con, key)
            if data is None and key != ticker:
                data, updated = load_extension(con, (ticker or "").strip())
            if saved_unknown(data) or (isinstance(data, dict) and data.get("is_etf") is False):
                return {"status": "ready", "extension": data, "updated_at": updated, "ticker": key}
            if data is not None:
                return {
                    "status": "failed",
                    "reason": "已有扩展记录但没有可用的分类维度，未覆盖",
                    "ticker": key,
                }
            if not retry and key in _failures:
                return {"status": "failed", "reason": _failures[key], "ticker": key}
            if not retry:
                cached = cached_suggestion(key)
                if cached:
                    return cached

            query, base, record, evidence, err = _classify_for(key, None)
            if err:
                _failures[key] = err
                return {"status": "failed", "reason": err, "ticker": key}

            data, updated = load_extension(con, key)
            if data is not None:
                return {"status": "ready", "extension": data, "updated_at": updated, "ticker": key}

            outcome = classify_outcome(record)
            if "." not in key and outcome in ("not_etf", "unconfirmed"):
                raw_other = record.get("other_listings") if isinstance(record.get("other_listings"), list) else []
                suggestions = clean_other_listings(key, record)
                if suggestions:
                    payload = {
                        "status": "suggested",
                        "ticker": key,
                        "query": query,
                        "reason": record.get("reason"),
                        "instrument_type": record.get("instrument_type"),
                        "other_listings": suggestions,
                    }
                    remember_suggestion(key, payload)
                    _failures.pop(key, None)
                    return dict(payload, elapsed_s=record.get("_elapsed_s"))
                if raw_other:
                    err = "分类器给出了其他市场代码但后缀不受支持，未保存"
                    _failures[key] = err
                    return {"status": "failed", "reason": err, "ticker": key}
            run_dir = record.get("_run_dir") or ""
            source_file = os.path.relpath(os.path.join(run_dir, "result.json"), ROOT) if run_dir else "classifier/etf_classifier.py"
            payload = build_unknown_payload(record, evidence, source_file, outcome)
            ts = store.now()
            store.save_payload(con, key, payload, ts=ts)
            if "." in key and outcome == "classified":
                drop_bare_not_etf(con, key.rsplit(".", 1)[0])
            _failures.pop(key, None)
            return {
                "status": "filled",
                "extension": payload,
                "updated_at": ts,
                "elapsed_s": record.get("_elapsed_s"),
                "query": query,
                "ticker": key,
                "outcome": outcome,
            }
        finally:
            con.close()



def stored_extension_key(con, ticker):
    """返回 v2 表里实际保存的 ticker（忽略大小写），没有则 None。"""
    return store.find_ticker(con, normalize_ticker(ticker))


def refresh_extension(ticker):
    """「更新数据」：重新从网络分类并覆盖已保存的扩展信息。

    成功：覆盖 data（含按当前映射生成的 extension_v1），更新 updated_at，返回 status=updated。
    失败：不改动原记录和原时间，返回 status=failed 和原因。
    同一 ticker 正在分类或更新时，不再启动第二次，返回 status=busy。
    """
    key = normalize_ticker(ticker)
    con = connect()
    try:
        base_row = con.execute(
            "SELECT * FROM etfs WHERE ticker = ? COLLATE NOCASE", (key,)
        ).fetchone()
        etf = dict(base_row) if base_row is not None else None
        if etf is not None:
            key = etf["ticker"]
        else:
            stored = stored_extension_key(con, key)
            if stored is not None:
                key = stored
    finally:
        con.close()

    if etf is not None and is_delisted(etf):
        return {"status": "delisted", "reason": DELISTED_REASON, "ticker": key}

    lock = lock_for(key)
    if not lock.acquire(blocking=False):
        return {"status": "busy", "reason": "该代码正在获取或更新扩展信息，请稍后再试", "ticker": key}
    try:
        con = connect()
        try:
            data, updated = load_extension(con, key)
            if data is None:
                return {"status": "failed", "reason": "没有已保存的扩展信息，未执行更新", "ticker": key}
            if data.get("is_etf") is False or data.get("lookup_outcome") == "not_etf":
                return {"status": "failed", "reason": "不是 ETF，不执行数据搜索", "ticker": key}

            query, base, record, evidence, err = _classify_for(key, etf, no_cache=True)
            if err:
                return {"status": "failed", "reason": err, "ticker": key}

            run_dir = record.get("_run_dir") or ""
            source_file = os.path.relpath(os.path.join(run_dir, "result.json"), ROOT) if run_dir else "classifier/etf_classifier.py"
            if etf is not None:
                payload = build_payload(record, evidence, source_file)
                if isinstance(data, dict) and data.get("in_base_library") is False:
                    payload["in_base_library"] = False
            else:
                outcome = classify_outcome(record)
                got = str(record.get("ticker") or "").strip().upper()
                if got and got != base.upper() and got != key.upper():
                    return {"status": "failed", "reason": "分类结果代码 %s 与查询代码不一致" % got, "ticker": key}
                payload = build_unknown_payload(record, evidence, source_file, outcome)

            ts = store.now()
            if store.find_ticker(con, key) is None:
                return {"status": "failed", "reason": "原扩展记录不存在，未写入", "ticker": key}
            store.save_payload(con, key, payload, ts=ts)
            if etf is None and "." in key and payload.get("lookup_outcome") == "classified":
                drop_bare_not_etf(con, key.rsplit(".", 1)[0])
            _failures.pop(key, None)
            return {
                "status": "updated",
                "extension": payload,
                "updated_at": ts,
                "previous_updated_at": updated,
                "elapsed_s": record.get("_elapsed_s"),
                "query": query,
                "ticker": key,
            }
        finally:
            con.close()
    finally:
        lock.release()
