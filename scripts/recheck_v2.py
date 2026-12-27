#!/usr/bin/env python3
"""Recompute derived fields in the v2 database.

1) classification_status — mirrors the classifier's assess_record gate over the
   stored data:
     * confidence < 0.6                              -> red
     * otherwise green only if: no review_flags, no missing_reason,
       confidence >= 0.75, an ISIN is present, every etf_dim_values row has
       evidence_verify == 'exact'
     * otherwise                                     -> yellow
   This downgrades tickers whose two-round vote conflicts were only stored as
   review_flags (they had been left 'green'), and fills NULL statuses.

2) etf_holding_detail.holding_type — re-run extension_store._holding_type_from_asset
   over the stored holding_name + asset_class, so SWAP / FUTURE / OPTION are
   recognised and no row keeps the invalid 'OTHER' code.

    python3 scripts/recheck_v2.py                 # apply both
    python3 scripts/recheck_v2.py --dry-run
    python3 scripts/recheck_v2.py --status-only
    python3 scripts/recheck_v2.py --holding-types-only
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import extension_store as store

DB = os.path.join(ROOT, "data", "etfs.sqlite")


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def compute_status(con, cls):
    ticker = cls["ticker"]
    flags = [r[0] for r in con.execute(
        "SELECT flag FROM etf_classification_flags WHERE ticker = ?", (ticker,))]
    missing_reason = (cls["missing_reason"] or "").strip()
    conf = _float(cls["confidence"])
    isin = ""
    row = con.execute("SELECT isin FROM etfs WHERE ticker = ?", (ticker,)).fetchone()
    if row and row["isin"]:
        isin = row["isin"]
    if not isin:
        sl = con.execute("SELECT isin FROM security_lookup WHERE ticker = ?", (ticker,)).fetchone()
        if sl and sl["isin"]:
            isin = sl["isin"]
    verifies = [r[0] for r in con.execute(
        "SELECT evidence_verify FROM etf_dim_values WHERE ticker = ?", (ticker,))]
    has_exact = any(v == "exact" for v in verifies)
    non_exact = any(v != "exact" for v in verifies)
    if conf < 0.6:
        return "red"
    if (not flags and not missing_reason and conf >= 0.75 and isin
            and has_exact and not non_exact):
        return "green"
    return "yellow"


def recheck_status(con, dry_run):
    before = Counter()
    after = Counter()
    changes = []
    rows = con.execute("SELECT * FROM etf_classification").fetchall()
    for cls in rows:
        before[cls["classification_status"]] += 1
        new = compute_status(con, cls)
        after[new] += 1
        if cls["classification_status"] != new:
            changes.append((cls["ticker"], cls["classification_status"], new))
            if not dry_run:
                con.execute("UPDATE etf_classification SET classification_status = ?, updated_at = ? WHERE ticker = ?",
                            (new, store.now(), cls["ticker"]))
    if not dry_run:
        con.commit()
    print("classification_status before:", dict(before))
    print("classification_status after :", dict(after))
    for t, old, new in changes:
        print("  status %-12s %s -> %s" % (t, old, new))
    return len(changes)


def recheck_holding_types(con, dry_run):
    before = Counter()
    after = Counter()
    changed = 0
    rows = con.execute(
        "SELECT holding_id, holding_name, asset_class, holding_type FROM etf_holding_detail"
    ).fetchall()
    for r in rows:
        before[r["holding_type"]] += 1
        new = store._holding_type_from_asset(r["asset_class"], r["holding_name"])
        after[new] += 1
        if new != r["holding_type"]:
            changed += 1
            if not dry_run:
                con.execute("UPDATE etf_holding_detail SET holding_type = ? WHERE holding_id = ?",
                            (new, r["holding_id"]))
    if not dry_run:
        con.commit()
    print("holding_type before:", dict(before))
    print("holding_type after :", dict(after))
    print("holding_type changed rows:", changed)
    return changed


def main():
    ap = argparse.ArgumentParser(description="Recompute derived fields in ETF_DATA v2")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status-only", action="store_true")
    ap.add_argument("--holding-types-only", action="store_true")
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()
    if not os.path.exists(a.db):
        sys.exit("找不到数据库: " + a.db)
    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    try:
        if not a.holding_types_only:
            recheck_status(con, a.dry_run)
        if not a.status_only:
            recheck_holding_types(con, a.dry_run)
    finally:
        con.close()
    print("dry-run: 未写入" if a.dry_run else "已写入")


if __name__ == "__main__":
    main()
