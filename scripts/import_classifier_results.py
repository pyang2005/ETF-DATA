#!/usr/bin/env python3
"""把 ETF-Classification/results 里已经采集到的分类结果写入 v2 规范化表。

只读源目录，不调用外部模型。按 ticker + 市场对齐 etfs 表；对不上的不写入。
已保存的扩展信息默认不覆盖，除非加 --overwrite。

    python3 scripts/import_classifier_results.py --dry-run
    python3 scripts/import_classifier_results.py
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import extension_store as store

DB = os.path.join(ROOT, "data", "etfs.sqlite")
SRC = os.path.join(os.path.dirname(ROOT), "ETF-Classification")
REPORT = os.path.join(ROOT, "data", "classifier_import_report.json")

# 分类器文件名里的 Bloomberg 市场代码 → ETF_DATA 使用的 Yahoo 交易所后缀
MARKET_SUFFIXES = {
    "US": [""],
    "CN": ["TO", "NE", "V"],
    "KS": ["KS", "KQ"],
    "TT": ["TW", "TWO"],
    "TW": ["TW", "TWO"],
    "JP": ["T"],
    "HK": ["HK"],
    "LN": ["L"],
    "NA": ["AS"],
    "NL": ["LG"],
    "SW": ["SW"],
    "AU": ["AX"],
}

def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def market_of(filename, data):
    base = filename[:-5] if filename.endswith(".json") else filename
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    hint = (meta.get("market_hint") or "").strip()
    if "_" in base:
        return base.rsplit("_", 1)[1]
    if "." in base:
        return base.rsplit(".", 1)[1]
    return hint


def lookup(con, ticker):
    return con.execute(
        "SELECT ticker, suffix, exchange, name, isin FROM etfs WHERE ticker = ? COLLATE NOCASE",
        (ticker,),
    ).fetchone()


def candidates_for(ticker, market):
    ticker = ticker.strip()
    if "." in ticker:
        return [ticker]
    suffixes = MARKET_SUFFIXES.get(market)
    if suffixes is None:
        return []
    out = []
    for s in suffixes:
        out.append(ticker if s == "" else ticker + "." + s)
    return out


def resolve(con, filename, data):
    ticker = str(data.get("ticker") or "").strip()
    market = market_of(filename, data)
    if data.get("is_etf") is False:
        return None, "非 ETF，不写入扩展表", market

    # LJAN LN：分类结果自己写明没有伦敦同码 ETF，实际是美国 Cboe BZX 的 LJAN。
    # 同目录已有更新的 LJAN_US.json，这条作为重复，不单独入库。
    if filename == "LJAN_LN.json":
        return None, "与 LJAN_US 是同一只美国上市 LJAN（结果注明未发现伦敦同码 ETF），由较新的 LJAN_US.json 入库", market

    cands = candidates_for(ticker, market)
    hits = []
    for cand in cands:
        row = lookup(con, cand)
        if row is not None:
            hits.append(row)

    # 没有市场后缀的早期结果：用交易所判断市场。
    if not cands and not market:
        exchange = str(data.get("exchange") or "")
        bare = lookup(con, ticker)
        like = con.execute(
            "SELECT ticker, suffix, exchange, name, isin FROM etfs WHERE ticker LIKE ? COLLATE NOCASE",
            (ticker + ".%",),
        ).fetchall()
        ex_u = exchange.upper()
        if "TSX" in ex_u or "TORONTO" in ex_u or "CANADA" in ex_u:
            hits = [r for r in like if (r["suffix"] or "") in ("TO", "NE", "V")]
        elif bare is not None and (bare["suffix"] or "") == "":
            hits = [bare]
        elif len(like) == 1:
            hits = list(like)

    if len(hits) == 1:
        return hits[0]["ticker"], "matched", market
    if len(hits) > 1:
        to = [h for h in hits if (h["suffix"] or "") == "TO"]
        if len(to) == 1 and all((h["suffix"] or "") in ("TO", "NE", "V") for h in hits):
            return to[0]["ticker"], "matched", market
        return None, "多个候选，未写入: " + ", ".join(h["ticker"] for h in hits), market

    return None, "etfs 表没有对应上市代码", market


def slim_evidence(items):
    out = []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        out.append({
            "field": it.get("field"),
            "url": it.get("url"),
            "quote": it.get("quote"),
            "verify": it.get("verify"),
        })
    return out


def build_payload(filename, data, evidence_obj):
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return {
        "dimensions": data.get("dimensions"),
        "strategy": data.get("strategy"),
        "is_etf": data.get("is_etf"),
        "confidence": data.get("confidence"),
        "missing_reason": data.get("missing_reason"),
        "review_status": data.get("review_status"),
        "review_flags": data.get("review_flags"),
        "evidence_check": data.get("evidence_check"),
        "evidence": slim_evidence((evidence_obj or {}).get("evidence") if isinstance(evidence_obj, dict) else None),
        "classifier": {
            "ticker": data.get("ticker"),
            "resolved_ticker": data.get("resolved_ticker"),
            "market_hint": meta.get("market_hint"),
            "exchange": data.get("exchange"),
            "name": data.get("name"),
            "isin": data.get("isin"),
            "issuer": data.get("issuer"),
            "source_file": "results/" + filename,
            "evidence_file": meta.get("evidence_file"),
            "schema_version": meta.get("schema_version"),
            "classified_at": meta.get("classified_at"),
            "model": meta.get("model"),
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--src", default=SRC)
    args = ap.parse_args()

    results_dir = os.path.join(args.src, "results")
    evidence_dir = os.path.join(args.src, "evidence")
    if not os.path.isdir(results_dir):
        sys.exit("找不到分类结果目录: " + results_dir)
    if not os.path.exists(DB):
        sys.exit("找不到数据库: " + DB)

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    existing = len(store.list_rows(con))

    files = sorted(f for f in os.listdir(results_dir) if f.endswith(".json"))
    matched = []
    skipped = []
    conflicts = []
    planned = {}

    for fn in files:
        data = json.load(open(os.path.join(results_dir, fn), encoding="utf-8"))
        db_ticker, reason, market = resolve(con, fn, data)
        item = {
            "source_file": fn,
            "classifier_ticker": data.get("ticker"),
            "market": market,
            "is_etf": data.get("is_etf"),
            "name": data.get("name"),
            "exchange": data.get("exchange"),
        }
        if db_ticker is None:
            item["reason"] = reason
            skipped.append(item)
            continue
        if db_ticker in planned:
            item["reason"] = "同一数据库 ticker 已由 %s 占用" % planned[db_ticker]["source_file"]
            item["db_ticker"] = db_ticker
            skipped.append(item)
            continue
        ev_path = os.path.join(evidence_dir, fn)
        evidence_obj = json.load(open(ev_path, encoding="utf-8")) if os.path.exists(ev_path) else None
        payload = build_payload(fn, data, evidence_obj)
        planned[db_ticker] = {"source_file": fn, "payload": payload, "market": market}
        item["db_ticker"] = db_ticker
        item["reason"] = reason
        matched.append(item)

    written = []
    if not args.dry_run:
        ts = now()
        for db_ticker, info in planned.items():
            old = store.find_ticker(con, db_ticker)
            if old is not None and not args.overwrite:
                conflicts.append({"db_ticker": db_ticker, "source_file": info["source_file"], "reason": "扩展表已有内容，未覆盖"})
                continue
            store.save_payload(con, db_ticker, info["payload"], ts=ts)
            written.append(db_ticker)

    report = {
        "generated_at": now(),
        "dry_run": args.dry_run,
        "source": results_dir,
        "result_files": len(files),
        "extensions_before": existing,
        "matched": len(matched),
        "written": len(written),
        "skipped": len(skipped),
        "conflicts": conflicts,
        "matched_items": matched,
        "skipped_items": skipped,
        "extensions_after": len(store.list_rows(con)),
    }
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({
        "dry_run": args.dry_run,
        "result_files": len(files),
        "extensions_before": existing,
        "matched": len(matched),
        "written": len(written),
        "skipped": len(skipped),
        "conflicts": len(conflicts),
        "extensions_after": report["extensions_after"],
        "report": REPORT,
    }, ensure_ascii=False, indent=2))
    print("--- matched ---")
    for m in matched:
        print("%s -> %s" % (m["source_file"], m["db_ticker"]))
    print("--- skipped ---")
    for s in skipped:
        print("%s | %s" % (s["source_file"], s["reason"]))


if __name__ == "__main__":
    main()
