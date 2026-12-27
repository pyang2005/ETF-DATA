#!/usr/bin/env python3
"""Verify ETF_DATA v2 database against legacy etf_extensions JSON."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import extension_store as store


def expected_counts(source):
    con = sqlite3.connect(source)
    con.row_factory = sqlite3.Row
    dims = Counter()
    details = 0
    snaps = 0
    products = 0
    lookups = 0
    attrs = 0
    classes = 0
    for r in con.execute("SELECT ticker, data FROM etf_extensions"):
        d = json.loads(r["data"])
        v1 = d.get("extension_v1") if isinstance(d.get("extension_v1"), dict) else None
        if not v1:
            lookups += 1
            continue
        classes += 1
        for raw in store._listify(v1.get("asset_class")):
            v = store.map_asset(raw)
            if v: dims["ASSET_CLASS"] += 1
        for raw in store._listify(v1.get("holding_categories")):
            v = store.map_holding(raw)
            if v: dims["HOLDING_CATEGORY"] += 1
        for raw in store._listify(v1.get("underlying_type")):
            v = store.map_utype(raw)
            if v: dims["UNDERLYING_TYPE"] += 1
        if store._listify(v1.get("holding_categories")) and any(
                str(x).strip().lower().startswith("non-index") for x in store._listify(v1.get("underlying_type"))):
            if v1.get("selected_factor_or_sector") or (d.get("dimensions") or {}).get("underlying_subtype"):
                attrs += 1
        h = d.get("holdings") if isinstance(d.get("holdings"), dict) else {}
        items = h.get("items") if isinstance(h.get("items"), list) else []
        if items:
            snaps += 1
            details += len(items)
        if d.get("product_url"):
            products += 1
    return {"classification": classes, "dim_values": sum(dims.values()),
            "dim_by_code": dict(dims), "holding_snapshot": snaps, "holding_detail": details,
            "product": products, "security_lookup": lookups, "attributes": attrs}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", default=os.path.join(ROOT, "data", "etfs.sqlite"))
    p.add_argument("--target", default=None, help="检查目标库，默认与 --source 相同")
    a = p.parse_args()
    target = a.target or a.source
    src_con = sqlite3.connect(a.source)
    has_legacy = src_con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='etf_extensions'"
    ).fetchone() is not None
    src_con.close()
    exp = expected_counts(a.source) if has_legacy else None
    con = sqlite3.connect(target)
    con.row_factory = sqlite3.Row
    errors = []

    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='etf_extensions'").fetchone():
        errors.append("target 仍存在 etf_extensions 表")
    got = {
        "classification": con.execute("SELECT COUNT(*) FROM etf_classification").fetchone()[0],
        "dim_values": con.execute("SELECT COUNT(*) FROM etf_dim_values").fetchone()[0],
        "holding_snapshot": con.execute("SELECT COUNT(*) FROM etf_holding_snapshot").fetchone()[0],
        "holding_detail": con.execute("SELECT COUNT(*) FROM etf_holding_detail").fetchone()[0],
        "product": con.execute("SELECT COUNT(*) FROM etf_product").fetchone()[0],
        "security_lookup": con.execute("SELECT COUNT(*) FROM security_lookup").fetchone()[0],
        "attributes": con.execute("SELECT COUNT(*) FROM etf_dim_attributes").fetchone()[0],
    }
    by_dim = dict(con.execute("SELECT dimension_code, COUNT(*) FROM etf_dim_values GROUP BY dimension_code"))
    if exp is not None:
        for k, v in got.items():
            if v != exp.get(k):
                errors.append(f"{k}: expected {exp.get(k)} got {v}")
        if by_dim != exp["dim_by_code"]:
            errors.append(f"dim_by_code: expected {exp['dim_by_code']} got {by_dim}")
    else:
        print("source 无 etf_extensions（已是 v2 库）：跳过旧 JSON 对比，仅做当前库自检")

    # sample legacy-shaped load
    for t in ("AGG", "KORU", "ARKG", "DIA", "OCTP"):
        d, _ = store.load_extension(con, t)
        if not d or not isinstance(d.get("extension_v1"), dict):
            errors.append(f"{t}: load_extension missing v1")
            continue
        if t in ("AGG", "OCTP") and not (d.get("holdings") or {}).get("items"):
            errors.append(f"{t}: holdings missing in load_extension")

    # six-dim view works
    try:
        rows = list(con.execute("SELECT * FROM v_etf_six_dim LIMIT 3"))
        print("v_etf_six_dim sample:", [dict(r) for r in rows][:1])
    except Exception as exc:
        errors.append(f"v_etf_six_dim: {exc}")

    # combinations
    combo = list(con.execute(
        """SELECT ticker FROM etf_dim_values
           WHERE dimension_code='HOLDING_CATEGORY' AND code IN ('STOCK','OPTION')
           GROUP BY ticker HAVING COUNT(DISTINCT code)=2 ORDER BY ticker LIMIT 10"""))
    print("STOCK+OPTION combo sample:", [r[0] for r in combo])
    if not combo:
        errors.append("no STOCK+OPTION combo found")
    attrs = list(con.execute(
        "SELECT ticker, attr_key, value_text FROM etf_dim_attributes WHERE scope_code='NON_INDEX_BASKET' ORDER BY ticker"))
    print("NON_INDEX_BASKET attrs:", [tuple(r) for r in attrs][:10])
    if not attrs:
        errors.append("no NON_INDEX_BASKET attributes")

    # status / flag consistency + derived holding_type validity
    bad_green = [r[0] for r in con.execute(
        "SELECT c.ticker FROM etf_classification c WHERE c.classification_status='green' "
        "AND EXISTS (SELECT 1 FROM etf_classification_flags f WHERE f.ticker=c.ticker) ORDER BY c.ticker"
    ).fetchall()]
    if bad_green:
        errors.append("green 仍带 review flag: " + ",".join(bad_green[:10]))
    null_status = [r[0] for r in con.execute(
        "SELECT ticker FROM etf_classification WHERE classification_status IS NULL ORDER BY ticker"
    ).fetchall()]
    if null_status:
        errors.append("classification_status 为空: " + ",".join(null_status[:10]))
    valid_ht = {r[0] for r in con.execute(
        "SELECT code FROM dim_codes WHERE dimension_code='HOLDING_CATEGORY'").fetchall()}
    bad_ht = [r[0] for r in con.execute(
        "SELECT DISTINCT holding_type FROM etf_holding_detail WHERE holding_type IS NOT NULL"
    ).fetchall() if r[0] not in valid_ht]
    if bad_ht:
        errors.append("holding_detail.holding_type 非法: " + repr(sorted(bad_ht)))

    print("expected:", exp)
    print("got:", got, "by_dim:", by_dim)
    print("stats:", {
        "tables": [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")],
    })
    if errors:
        print("FAIL")
        for e in errors:
            print(" -", e)
        sys.exit(1)
    print("PASS")


if __name__ == "__main__":
    main()
