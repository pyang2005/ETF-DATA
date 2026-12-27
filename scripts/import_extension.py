#!/usr/bin/env python3
"""维护 ETF 扩展信息（v2 规范化表）：按 ticker 导入/查看/删除。

    python3 scripts/import_extension.py SPY extensions/SPY.json
    python3 scripts/import_extension.py SPY - < extensions/SPY.json
    python3 scripts/import_extension.py --show SPY
    python3 scripts/import_extension.py --delete SPY
    python3 scripts/import_extension.py --list
    python3 scripts/import_extension.py --export-all backup.json
    python3 scripts/import_extension.py --import-all backup.json

ticker 大小写不敏感，保存时统一成 etfs 表里的写法。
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


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect():
    if not os.path.exists(DB):
        sys.exit("找不到数据库: " + DB)
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def canonical(con, ticker):
    row = con.execute("SELECT ticker FROM etfs WHERE ticker = ? COLLATE NOCASE", (ticker.strip(),)).fetchone()
    if row is None:
        sys.exit("etfs 表里没有 ticker「%s」，未写入。" % ticker)
    return row["ticker"]


def read_json(path):
    text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    try:
        obj = json.loads(text)
    except ValueError as exc:
        sys.exit("JSON 格式错误: %s" % exc)
    if not isinstance(obj, dict):
        sys.exit('扩展 JSON 顶层必须是对象，例如 {"dimensions": {...}}')
    return obj


def main():
    p = argparse.ArgumentParser(description="维护 ETF 扩展信息（v2 规范化表）")
    p.add_argument("ticker", nargs="?")
    p.add_argument("file", nargs="?", help="扩展 JSON 文件，- 表示标准输入")
    p.add_argument("--show", metavar="TICKER")
    p.add_argument("--delete", metavar="TICKER")
    p.add_argument("--list", action="store_true")
    p.add_argument("--export-all", metavar="FILE")
    p.add_argument("--import-all", metavar="FILE")
    a = p.parse_args()
    con = connect()

    if a.list:
        rows = store.list_rows(con)
        print("已维护扩展信息 %d 条" % len(rows))
        for r in rows:
            print("%s\t%s" % (r["ticker"], r["updated_at"]))
        return
    if a.show:
        t = store.find_ticker(con, a.show) or a.show
        data, updated = store.load_extension(con, t)
        if data is None:
            print("%s 尚未维护扩展信息" % t)
        else:
            print(json.dumps({"ticker": t, "updated_at": updated, "data": data}, ensure_ascii=False, indent=2))
        return
    if a.delete:
        t = store.find_ticker(con, a.delete)
        if t is None:
            print("%s 没有扩展信息" % a.delete)
        else:
            store.delete_extension(con, t)
            print("已删除 %s 的扩展信息" % t)
        return
    if a.export_all:
        out = []
        for r in store.list_rows(con):
            data, updated = store.load_extension(con, r["ticker"])
            out.append({"ticker": r["ticker"], "updated_at": updated, "data": data})
        with open(a.export_all, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print("已导出 %d 条到 %s" % (len(out), a.export_all))
        return
    if a.import_all:
        with open(a.import_all, encoding="utf-8") as f:
            items = json.load(f)
        n = 0
        for it in items:
            t = canonical(con, it["ticker"])
            if not isinstance(it["data"], dict):
                sys.exit("%s 的 data 不是对象，已停止" % t)
            store.save_payload(con, t, it["data"], ts=it.get("updated_at") or now())
            n += 1
        print("已导入 %d 条" % n)
        return
    if not a.ticker or not a.file:
        p.print_help()
        sys.exit(2)
    t = canonical(con, a.ticker)
    obj = read_json(a.file)
    ts = now()
    store.save_payload(con, t, obj, ts=ts)
    print("已保存 %s 的扩展信息（%s）" % (t, ts))


if __name__ == "__main__":
    main()
