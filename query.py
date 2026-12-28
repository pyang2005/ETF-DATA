#!/usr/bin/env python3
"""Query saved ETF basic information.

Examples:
  python3 query.py SPY
  python3 query.py --ticker QQQ
  python3 query.py --isin US78462F1030
  python3 query.py --name "S&P 500"
  python3 query.py --issuer Vanguard
  python3 query.py --exchange PCX --limit 20
  python3 query.py --name gold --include-delisted
  python3 query.py SPY --json
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "etfs.sqlite")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import extension_store as store

SHOW = [
    "ticker", "name", "isin", "issuer", "suffix", "exchange", "exchange_code",
    "mic", "mic_name", "country", "country_code", "currency",
    "category_group", "category", "primary_listing", "delisted", "in_explorer",
]


def connect():
    if not os.path.exists(DB):
        sys.exit(f"找不到数据库: {DB}")
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def like(value):
    return "%" + store.like_escape(value) + "%"


def search(con, args):
    where = []
    params = []
    if args.ticker:
        where.append("ticker = ? COLLATE NOCASE")
        params.append(args.ticker)
    if args.isin:
        where.append("isin = ? COLLATE NOCASE")
        params.append(args.isin)
    if args.name:
        where.append("name LIKE ? ESCAPE '\\' COLLATE NOCASE")
        params.append(like(args.name))
    if args.issuer:
        where.append("(issuer LIKE ? ESCAPE '\\' COLLATE NOCASE OR family LIKE ? ESCAPE '\\' COLLATE NOCASE)")
        params.extend([like(args.issuer), like(args.issuer)])
    if args.exchange:
        where.append(
            "(exchange = ? COLLATE NOCASE OR exchange_code = ? COLLATE NOCASE "
            "OR mic = ? COLLATE NOCASE OR exchange_name = ? COLLATE NOCASE "
            "OR exchange_name LIKE ? ESCAPE '\\' COLLATE NOCASE)"
        )
        params.extend([args.exchange, args.exchange, args.exchange, args.exchange, like(args.exchange)])
    if args.suffix is not None:
        where.append("suffix = ? COLLATE NOCASE")
        params.append(args.suffix.lstrip("."))
    if args.country:
        where.append(
            "(country = ? COLLATE NOCASE OR country_code = ? COLLATE NOCASE "
            "OR country_zh = ? OR country LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR country_zh LIKE ? ESCAPE '\\')"
        )
        params.extend([args.country, args.country, args.country, like(args.country), like(args.country)])
    if args.keyword and not (args.ticker or args.isin or args.name or args.issuer or args.exchange):
        kw = args.keyword
        where.append(
            "(ticker = ? COLLATE NOCASE OR isin = ? COLLATE NOCASE "
            "OR ticker LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR name LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR issuer LIKE ? ESCAPE '\\' COLLATE NOCASE)"
        )
        params.extend([kw, kw, like(kw), like(kw), like(kw)])
    if not args.include_delisted:
        where.append("delisted = 0")
    if args.primary:
        where.append("primary_listing = 1")
    if args.explorer_only:
        where.append("in_explorer = 1")
    sql = "SELECT * FROM etfs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY CASE WHEN ticker = ? COLLATE NOCASE THEN 0 ELSE 1 END, ticker LIMIT ?"
    params.append(args.keyword or args.ticker or "")
    params.append(args.limit)
    return con.execute(sql, params).fetchall()


def main():
    p = argparse.ArgumentParser(description="查询 ETF_DATA 中保存的 ETF 基本信息")
    p.add_argument("keyword", nargs="?", help="ticker、ISIN、名称或发行人关键词")
    p.add_argument("--ticker", help="按 ticker 精确查询")
    p.add_argument("--isin", help="按 ISIN 精确查询")
    p.add_argument("--name", help="按名称关键词查询")
    p.add_argument("--issuer", help="按发行人/基金家族关键词查询（对应 family）")
    p.add_argument("--exchange", help="按交易所代码、全称或 MIC 查询，例如 PCX、NYSE Arca 或 ARCX")
    p.add_argument("--suffix", help="按 Yahoo 交易所后缀查询，例如 L、PA。空字符串表示无后缀的美国上市")
    p.add_argument("--country", help="按国家或地区查询，例如 英国、GB、France")
    p.add_argument("--suffixes", action="store_true", help="列出后缀对照库")
    p.add_argument("--exchanges", action="store_true", help="列出交易所对照库")
    p.add_argument("--limit", type=int, default=30, help="最多返回条数，默认 30")
    p.add_argument("--include-delisted", action="store_true", help="包含已退市 ETF")
    p.add_argument("--primary", action="store_true", help="只看主上市")
    p.add_argument("--explorer-only", action="store_true", help="只看 explorer 当前展示的未退市记录")
    p.add_argument("--json", action="store_true", help="以 JSON 输出")
    p.add_argument("--summary", action="store_true", help="同时输出 summary")
    args = p.parse_args()
    if args.suffixes or args.exchanges:
        con = connect()
        table = "suffixes" if args.suffixes else "exchanges"
        rows = con.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        con.close()
        if args.json:
            print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
            return
        for r in rows:
            print(" | ".join(f"{k}={'-' if r[k] in (None, '') else r[k]}" for k in r.keys()))
        return
    if not any([args.keyword, args.ticker, args.isin, args.name, args.issuer, args.exchange, args.suffix is not None, args.country]):
        p.print_help()
        sys.exit(2)
    con = connect()
    rows = search(con, args)
    con.close()
    if args.json:
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
        return
    if not rows:
        print("没有匹配的 ETF")
        return
    cols = SHOW + (["summary"] if args.summary else [])
    print(f"匹配 {len(rows)} 条" + ("（已达 --limit 上限）" if len(rows) == args.limit else ""))
    for r in rows:
        parts = []
        for c in cols:
            v = r[c]
            if v is None or v == "":
                v = "-"
            if c == "summary":
                v = " ".join(str(v).split())
            parts.append(f"{c}={v}")
        print(" | ".join(parts))


if __name__ == "__main__":
    main()
