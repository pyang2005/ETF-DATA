#!/usr/bin/env python3
"""Normalized extension storage for ETF_DATA v2.

Reads/writes the v2 tables (dimensions, classification, tags, attributes,
holdings snapshots, product, security_lookup) and provides a legacy-shaped
dict adapter for the existing web UI.

No JSON blob is stored in SQLite; raw classifier results remain under
data/classifier_runs/.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ASSET_MAP = {
    "EQUITY": "EQUITY", "EQUITIES": "EQUITY", "EQUITY ": "EQUITY",
    "FIXED_INCOME": "FIXED_INCOME", "FIXED-INCOME": "FIXED_INCOME", "FIXED INCOME": "FIXED_INCOME",
    "COMMODITY": "COMMODITY", "COMMODITIES": "COMMODITY",
    "DIGITAL_ASSET": "COMMODITY", "DIGITAL ASSET": "COMMODITY", "DIGITAL-ASSET": "COMMODITY",
    "CASH": "CASH",
    "DERIVATIVES": "DERIVATIVES", "DERIVATIVE": "DERIVATIVES",
}
HOLDING_MAP = {
    "ETF": "ETF", "OPTION": "OPTION", "FUTURE": "FUTURE", "STOCK": "STOCK",
    "STOCKS": "STOCK", "SWAP": "SWAP", "BOND": "BOND", "BONDS": "BOND",
    "CASH": "CASH", "COMMODITY": "COMMODITY", "COMMODITIES": "COMMODITY",
    "FUND": "ETF", "OTHER": "OTHER",
}
UTYPE_MAP = {
    "STOCK": "STOCK", "STOCKS": "STOCK", "SINGLE STOCK": "STOCK", "SINGLE_STOCK": "STOCK",
    "INDEX": "INDEX", "BOND": "BOND", "BONDS": "BOND",
    "NON_INDEX_BASKET": "NON_INDEX_BASKET", "NON-INDEX BASKET": "NON_INDEX_BASKET",
    "NON-INDEX_BASKET": "NON_INDEX_BASKET", "NONINDEX_BASKET": "NON_INDEX_BASKET",
    "COMMODITY": "COMMODITY", "COMMODITIES": "COMMODITY",
    "FUND": "FUND", "STOCK_BASKET": "NON_INDEX_BASKET", "MIXED": "MIXED",
    "DIGITAL_ASSET": "COMMODITY", "DIGITAL ASSET": "COMMODITY",
    "OTHER": "OTHER", "FUTURE": "FUTURE", "SWAP": "SWAP", "FOF": "FUND",
}
MM_MAP = {
    "PASSIVE": "PASSIVE",
    "ACTIVE_SYSTEMATIC": "ACTIVE_SYSTEMATIC", "ACTIVE-SYSTEMATIC": "ACTIVE_SYSTEMATIC",
    "ACTIVE SYSTEMATIC": "ACTIVE_SYSTEMATIC", "SYSTEMATIC": "ACTIVE_SYSTEMATIC",
    "ACTIVE_DISCRETIONARY": "ACTIVE_DISCRETIONARY", "ACTIVE-DISCRETIONARY": "ACTIVE_DISCRETIONARY",
    "ACTIVE DISCRETIONARY": "ACTIVE_DISCRETIONARY", "DISCRETIONARY": "ACTIVE_DISCRETIONARY",
    "ACTIVE": "ACTIVE_SYSTEMATIC",
    "UNKNOWN": "UNKNOWN",
}

ASSET_DISPLAY = {
    "EQUITY": "Equities", "FIXED_INCOME": "Fixed-income", "DERIVATIVES": "Derivatives",
    "COMMODITY": "Commodity", "CASH": "Cash",
}
HOLDING_DISPLAY = {
    "ETF": "ETF", "OPTION": "Option", "FUTURE": "Future", "STOCK": "Stocks",
    "SWAP": "Swap", "BOND": "Bond", "CASH": "Cash", "COMMODITY": "Commodity",
    "OTHER": "Other",
}
UTYPE_DISPLAY = {
    "STOCK": "Stock", "INDEX": "Index", "BOND": "Bond",
    "NON_INDEX_BASKET": "Non-index Basket", "COMMODITY": "Commodity",
    "FUND": "FOF", "MIXED": "Mixed", "OTHER": "Other",
}
MM_DISPLAY = {
    "PASSIVE": "Passive", "ACTIVE_SYSTEMATIC": "Active-Systematic",
    "ACTIVE_DISCRETIONARY": "Active-Discretionary", "UNKNOWN": None,
}


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(path=None):
    con = sqlite3.connect(path or os.path.join(ROOT, "data", "etfs.sqlite"), timeout=30)
    con.row_factory = sqlite3.Row
    return con


def like_escape(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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


def norm_field(f):
    x = str(f or "").strip().lower()
    for pref in ("dimensions.", "dimension.", "strategy.", "fund.", "record."):
        if x.startswith(pref):
            x = x[len(pref):]
    return x


def official_url(url):
    u = str(url or "").lower()
    return not re.search(
        r"(yahoo|morningstar|etf\.com|justetf|tradingview|bloomberg|reuters|marketwatch|"
        r"stockanalysis|zacks|wsj|barchart|investing\.com|google\.|bing\.|fool\.com|"
        r"seekingalpha|schwab\.wallst)", u)


def map_asset(v):
    if not isinstance(v, str):
        return None
    return ASSET_MAP.get(v.strip().upper())


def map_holding(v):
    if not isinstance(v, str):
        return None
    return HOLDING_MAP.get(v.strip().upper())


def map_utype(v):
    if not isinstance(v, str):
        return None
    return UTYPE_MAP.get(v.strip().upper())


def map_mm(v):
    if not isinstance(v, str):
        return "UNKNOWN"
    return MM_MAP.get(v.strip().upper(), "UNKNOWN")


def _holding_type_from_asset(asset, name=""):
    """Best-effort map a holdings row asset class / name to HOLDING_CATEGORY.

    Derivative rows are resolved by name cues (swap / future / option) before the
    coarse asset class, so they are not all collapsed into an invalid 'OTHER'.
    Returns None when the type cannot be determined (no guessing).
    """
    a = str(asset or "").strip().lower()
    n = str(name or "").strip().lower()
    if "swap" in a or "swap" in n or "掉期" in n or "掉期" in a:
        return "SWAP"
    if ("option" in a or "option" in n or "期权" in n or "期權" in n
            or re.search(r"\b(call|put)s?\b", n) or re.search(r"\b[pc]\s*@", n)
            or re.search(r"\b\d+(?:\.\d+)?\s+[cp]\b", n)
            or re.search(r"\s[cp]\s+\d+(?:\.\d+)?\s*$", n)):
        return "OPTION"
    if ("future" in a or "future" in n or "期货" in n or "期貨" in n
            or "emini" in n or "e-mini" in n):
        return "FUTURE"
    if "fixed income" in a or "bond" in a:
        return "BOND"
    if ("money market" in a or a == "cash" or "currency" in a
            or "money market" in n or "cash" in n or "us dollar" in n):
        return "CASH"
    if "equity" in a:
        return "STOCK"
    if "commodity" in a:
        return "COMMODITY"
    if re.search(r"\betf\b", n):
        return "ETF"
    return None


def uniq(seq):
    out = []
    for x in seq:
        if x and x not in out:
            out.append(x)
    return out


def _listify(v):
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        cur = v.get("current_holding")
        return cur if isinstance(cur, list) else []
    if v in (None, ""):
        return []
    return [v]


def _extract_v1(payload):
    v1 = payload.get("extension_v1")
    if isinstance(v1, dict):
        return v1
    dims = payload.get("dimensions") if isinstance(payload.get("dimensions"), dict) else {}
    strategy = payload.get("strategy") if isinstance(payload.get("strategy"), dict) else {}
    raw_type = dims.get("underlying_type")
    if raw_type == "Mixed":
        types = _listify(dims.get("mixed_tags"))
    else:
        types = _listify(raw_type)
    assets = _listify(dims.get("asset_classes")) or _listify(dims.get("asset_class"))
    if dims.get("asset_class") == "Mixed":
        assets = _listify(dims.get("asset_classes"))
    holding = _listify(dims.get("holding_categories"))
    subtype = dims.get("underlying_subtype")
    return {
        "underlying_type": types,
        "selected_factor_or_sector": subtype if any(str(t).lower().startswith("non-index") for t in types) else None,
        "underlying_detail": dims.get("underlying_detail"),
        "holding_categories": {"current_holding": holding, "permit_holding": None},
        "tracking_target": dims.get("tracking_target"),
        "asset_class": assets,
        "management_method": dims.get("management_method"),
        "is_FOF": bool(dims.get("is_FOF")) or str(raw_type) == "FOF",
        "strategy": strategy,
    }


def _pick_evidence(evidence, fields, keyword=None):
    cands = []
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        if norm_field(e.get("field")) in fields:
            cands.append(e)
    if keyword:
        kw = str(keyword).lower()
        for e in cands:
            if kw and kw in str(e.get("quote") or "").lower():
                return e
    return cands[0] if cands else None


def tag_conf(ev, kind):
    if not ev:
        return "LOW", "—"
    et = "HOLDINGS" if kind == "holding" else "PROSPECTUS"
    verify = str(ev.get("verify") or "")
    official = official_url(str(ev.get("url") or ""))
    if verify == "exact" and official and et == "HOLDINGS":
        conf = "HIGH"
    elif verify in ("exact", "search_exact") and official:
        conf = "MEDIUM"
    else:
        conf = "LOW"
    return conf, et


def _as_of(payload):
    h = payload.get("holdings") if isinstance(payload.get("holdings"), dict) else {}
    s = payload.get("strategy") if isinstance(payload.get("strategy"), dict) else {}
    cl = payload.get("classifier") if isinstance(payload.get("classifier"), dict) else {}
    d = h.get("as_of") or s.get("holdings_as_of") or str(cl.get("classified_at") or "")[:10]
    return d or None


def save_payload(con, ticker, payload, ts=None):
    """Write a classifier/UI payload into v2 normalized tables (idempotent per ticker)."""
    ts = ts or now()
    ticker = str(ticker)
    payload = payload if isinstance(payload, dict) else {}
    # Non-ETF / unknown lookup result
    has_dims = isinstance(payload.get("extension_v1"), dict) or isinstance(payload.get("dimensions"), dict)
    if payload.get("is_etf") is False or not has_dims:
        clf = payload.get("classifier") if isinstance(payload.get("classifier"), dict) else {}
        con.execute(
            "INSERT OR REPLACE INTO security_lookup "
            "(ticker, is_etf, instrument_type, name, exchange, isin, in_base_library, lookup_outcome, reason, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ticker, 1 if payload.get("is_etf") is True else (0 if payload.get("is_etf") is False else None),
             payload.get("instrument_type") or clf.get("instrument_type"),
             payload.get("name") or clf.get("name"), payload.get("exchange") or clf.get("exchange"),
             payload.get("isin") or clf.get("isin"),
             1 if payload.get("in_base_library") is True else 0,
             payload.get("lookup_outcome"), payload.get("reason"), ts),
        )
        con.commit()
        return

    v1 = _extract_v1(payload)
    dims = payload.get("dimensions") if isinstance(payload.get("dimensions"), dict) else {}
    clf = payload.get("classifier") if isinstance(payload.get("classifier"), dict) else {}
    strategy = payload.get("strategy") if isinstance(payload.get("strategy"), dict) else {}
    evidence = [e for e in (payload.get("evidence") or []) if isinstance(e, dict)]

    # --- classification
    tracking = v1.get("tracking_target")
    if tracking is None:
        tracking = dims.get("tracking_target")
    mm = map_mm(v1.get("management_method") or dims.get("management_method"))
    is_fof = 1 if (v1.get("is_FOF") is True or dims.get("is_FOF") is True) else 0
    held = None
    if isinstance(payload.get("held_fund_weight"), (int, float)):
        held = float(payload["held_fund_weight"])
    basis = payload.get("is_fof_basis")
    con.execute(
        """INSERT OR REPLACE INTO etf_classification
        (ticker, tracking_target, management_method, is_fof, is_fof_basis, held_fund_weight,
         underlying_detail, permit_holding, confidence, classification_status, missing_reason,
         rule_version, classified_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ticker, tracking, mm, is_fof, basis, held,
         v1.get("underlying_detail") or dims.get("underlying_detail"),
         (v1.get("holding_categories") or {}).get("permit_holding") if isinstance(v1.get("holding_categories"), dict) else None,
         None if payload.get("confidence") is None else str(payload.get("confidence")),
         payload.get("review_status"), payload.get("missing_reason"),
         clf.get("schema_version"), clf.get("classified_at"), ts),
    )

    con.execute("DELETE FROM etf_classification_flags WHERE ticker = ?", (ticker,))
    for i, flag in enumerate(payload.get("review_flags") or []):
        if flag is not None:
            con.execute(
                "INSERT OR REPLACE INTO etf_classification_flags (ticker, flag, sort_order) VALUES (?,?,?)",
                (ticker, str(flag), i),
            )

    # --- dimension values
    con.execute("DELETE FROM etf_dim_values WHERE ticker = ?", (ticker,))
    date = _as_of(payload)
    def add_dim(dim_code, raw_values, fields, kind, keyword=None):
        vals = []
        for raw in raw_values:
            mapped = (map_asset(raw) if dim_code == "ASSET_CLASS" else
                      map_holding(raw) if dim_code == "HOLDING_CATEGORY" else
                      map_utype(raw) if dim_code == "UNDERLYING_TYPE" else raw)
            if mapped:
                vals.append(str(mapped))
        vals = uniq(vals)
        for idx, code in enumerate(vals):
            ev = _pick_evidence(evidence, fields, keyword=keyword or code)
            conf, et = tag_conf(ev, kind)
            con.execute(
                """INSERT OR REPLACE INTO etf_dim_values
                (ticker, dimension_code, code, is_primary, confidence, evidence_type, evidence_verify,
                 evidence_quote, evidence_url, as_of_date, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (ticker, dim_code, code, 1 if idx == 0 else 0, conf, et,
                 (ev or {}).get("verify"), (ev or {}).get("quote"), (ev or {}).get("url"), date, ts),
            )
        return vals
    add_dim("ASSET_CLASS", _listify(v1.get("asset_class") or dims.get("asset_classes") or dims.get("asset_class")),
            {"asset_class", "asset_classes"}, "asset")
    add_dim("HOLDING_CATEGORY", _listify(v1.get("holding_categories")), {"holding_categories", "holding_category"}, "holding")
    utype_vals = add_dim("UNDERLYING_TYPE", _listify(v1.get("underlying_type") or dims.get("underlying_type")),
                         {"underlying_type"}, "underlying")

    # --- attributes: NON_INDEX_BASKET selected factor/sector
    con.execute("DELETE FROM etf_dim_attributes WHERE ticker = ?", (ticker,))
    sel = v1.get("selected_factor_or_sector") or dims.get("underlying_subtype")
    if "NON_INDEX_BASKET" in utype_vals and sel:
        s = str(sel).strip()
        key = "SELECTED_SECTOR" if "sector" in s.lower() else "SELECTED_FACTOR"
        ev = _pick_evidence(evidence, {"underlying_type", "underlying_subtype", "selected_factor_or_sector"}, keyword=s)
        con.execute(
            """INSERT OR REPLACE INTO etf_dim_attributes
            (ticker, dimension_code, scope_code, attr_key, value_text, confidence, evidence_type,
             evidence_verify, evidence_quote, evidence_url, as_of_date, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ticker, "UNDERLYING_TYPE", "NON_INDEX_BASKET", key, s, None,
             "PROSPECTUS", (ev or {}).get("verify"), (ev or {}).get("quote"), (ev or {}).get("url"), date, ts),
        )

    # --- product
    product_url = payload.get("product_url")
    if product_url:
        con.execute(
            "INSERT OR REPLACE INTO etf_product (ticker, product_url, source_url, last_verified_at) VALUES (?,?,?,?)",
            (ticker, product_url, product_url, ts),
        )
    # 空 product_url 时保留已有行，避免重跑结果缺少 URL 把已验证的官网地址删掉

    # --- holdings snapshot + details
    holdings = payload.get("holdings")
    if isinstance(holdings, dict) and isinstance(holdings.get("items"), list):
        items = [it for it in holdings["items"] if isinstance(it, dict)]
        as_of = holdings.get("as_of") or date
        source_url = holdings.get("source_url")
        total = holdings.get("total")
        note = holdings.get("note")
        weights = [it.get("weight") for it in items if isinstance(it.get("weight"), (int, float))]
        weight_sum = round(sum(weights), 4) if weights else None
        coverage = "FULL" if (isinstance(total, int) and len(items) >= total) else "PARTIAL"
        content = json.dumps({"as_of": as_of, "source_url": source_url, "items": items}, ensure_ascii=False, sort_keys=True)
        chash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        existing = con.execute(
            "SELECT snapshot_id FROM etf_holding_snapshot WHERE ticker=? AND COALESCE(as_of_date,'')=COALESCE(?,'') ORDER BY snapshot_id DESC LIMIT 1",
            (ticker, as_of),
        ).fetchone()
        if existing:
            sid = existing["snapshot_id"]
            con.execute(
                """UPDATE etf_holding_snapshot SET source_url=?, total_holdings=?, weight_sum=?, coverage_status=?,
                content_hash=?, parse_rule_version=?, note=?, created_at=? WHERE snapshot_id=?""",
                (source_url, total, weight_sum, coverage, chash, clf.get("schema_version"), note, ts, sid),
            )
            con.execute("DELETE FROM etf_holding_detail WHERE snapshot_id=?", (sid,))
        else:
            cur = con.execute(
                """INSERT INTO etf_holding_snapshot
                (ticker, as_of_date, source_url, total_holdings, weight_sum, coverage_status, content_hash,
                 parse_rule_version, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (ticker, as_of, source_url, total, weight_sum, coverage, chash, clf.get("schema_version"), note, ts),
            )
            sid = cur.lastrowid
        for it in items:
            ht = _holding_type_from_asset(it.get("asset_class"), it.get("name"))
            con.execute(
                """INSERT INTO etf_holding_detail
                (snapshot_id, rank, holding_name, holding_type, asset_class, ticker, weight, as_of_date)
                VALUES (?,?,?,?,?,?,?,?)""",
                (sid, it.get("rank"), it.get("name") or "", ht, it.get("asset_class"), it.get("ticker"),
                 it.get("weight") if isinstance(it.get("weight"), (int, float)) else None, as_of),
            )
    # Out-of-base ticker classified as ETF: keep name/exchange/isin in security_lookup
    # so load_extension() still returns identity (etf_classification has no identity columns).
    if con.execute("SELECT 1 FROM etfs WHERE ticker = ?", (ticker,)).fetchone() is None:
        ident_name = payload.get("name") or clf.get("name")
        ident_exch = payload.get("exchange") or clf.get("exchange")
        ident_isin = payload.get("isin") or clf.get("isin")
        if ident_name or ident_exch or ident_isin:
            con.execute(
                "INSERT OR REPLACE INTO security_lookup "
                "(ticker, is_etf, instrument_type, name, exchange, isin, in_base_library, lookup_outcome, reason, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ticker, 1, None, ident_name, ident_exch, ident_isin, 0, "classified", None, ts),
            )
    con.commit()


def find_ticker(con, ticker):
    """Return stored ticker (case-insensitive) in v2 tables, or None."""
    key = str(ticker or "").strip()
    for table in ("etf_classification", "security_lookup"):
        row = con.execute(
            f"SELECT ticker FROM {table} WHERE ticker = ? COLLATE NOCASE", (key,)
        ).fetchone()
        if row is not None:
            return row["ticker"]
    return None


def delete_extension(con, ticker):
    rows = 0
    for table in ("etf_classification", "etf_classification_flags", "etf_dim_values",
                  "etf_dim_attributes", "etf_product", "security_lookup"):
        rows += con.execute(f"DELETE FROM {table} WHERE ticker = ?", (ticker,)).rowcount
    sids = [r[0] for r in con.execute("SELECT snapshot_id FROM etf_holding_snapshot WHERE ticker = ?", (ticker,))]
    for sid in sids:
        con.execute("DELETE FROM etf_holding_detail WHERE snapshot_id = ?", (sid,))
    con.execute("DELETE FROM etf_holding_snapshot WHERE ticker = ?", (ticker,))
    con.commit()
    return rows


def list_rows(con):
    rows = []
    seen = set()
    for table in ("etf_classification", "security_lookup"):
        for r in con.execute(f"SELECT ticker, updated_at FROM {table} ORDER BY ticker"):
            if r["ticker"] in seen:
                continue
            seen.add(r["ticker"])
            rows.append({"ticker": r["ticker"], "updated_at": r["updated_at"]})
    rows.sort(key=lambda x: x["ticker"])
    return rows


def _storage_meta(con, ticker):
    """Name/exchange/isin/issuer for legacy classifier dict."""
    r = con.execute("SELECT ticker, name, exchange, isin, issuer FROM etfs WHERE ticker = ? COLLATE NOCASE", (ticker,)).fetchone()
    if r:
        return dict(r)
    r = con.execute("SELECT g.ticker, g.name, g.exchange, g.isin, NULL AS issuer FROM security_lookup g WHERE g.ticker = ? COLLATE NOCASE", (ticker,)).fetchone()
    return dict(r) if r else {"ticker": ticker}


def load_extension(con, ticker):
    """Reconstruct a legacy-shaped extension dict from v2 tables. Returns (data, updated_at) or (None, None)."""
    key = find_ticker(con, ticker)
    if key is None:
        return None, None
    cls = con.execute("SELECT * FROM etf_classification WHERE ticker = ?", (key,)).fetchone()
    if cls is None:
        sl = con.execute("SELECT * FROM security_lookup WHERE ticker = ?", (key,)).fetchone()
        if sl is None:
            return None, None
        meta = _storage_meta(con, key)
        return {
            "is_etf": None if sl["is_etf"] is None else bool(sl["is_etf"]),
            "instrument_type": sl["instrument_type"],
            "reason": sl["reason"],
            "lookup_outcome": sl["lookup_outcome"],
            "in_base_library": bool(sl["in_base_library"]),
            "ticker": key,
            "name": sl["name"] or meta.get("name"),
            "exchange": sl["exchange"] or meta.get("exchange"),
            "isin": sl["isin"] or meta.get("isin"),
            "classifier": {
                "ticker": key, "resolved_ticker": None, "market_hint": None,
                "exchange": sl["exchange"] or meta.get("exchange"),
                "name": sl["name"] or meta.get("name"), "isin": sl["isin"] or meta.get("isin"),
                "issuer": meta.get("issuer"), "source_file": None, "evidence_file": None,
                "schema_version": None, "classified_at": sl["updated_at"], "model": None,
            },
        }, sl["updated_at"]

    dim_rows = list(con.execute("SELECT * FROM etf_dim_values WHERE ticker = ? ORDER BY id", (key,)))
    dim_map = {}
    for r in dim_rows:
        dim_map.setdefault(r["dimension_code"], []).append(dict(r))
    attrs = list(con.execute("SELECT * FROM etf_dim_attributes WHERE ticker = ? ORDER BY id", (key,)))
    flags = [r["flag"] for r in con.execute("SELECT flag FROM etf_classification_flags WHERE ticker = ? ORDER BY sort_order", (key,))]
    prod = con.execute("SELECT product_url FROM etf_product WHERE ticker = ?", (key,)).fetchone()
    snap = con.execute(
        "SELECT * FROM etf_holding_snapshot WHERE ticker = ? ORDER BY COALESCE(as_of_date,'') DESC, snapshot_id DESC LIMIT 1",
        (key,),
    ).fetchone()
    meta = _storage_meta(con, key)

    def codes(dim):
        return [r["code"] for r in dim_map.get(dim, [])]
    assets = codes("ASSET_CLASS")
    holds = codes("HOLDING_CATEGORY")
    utypes = codes("UNDERLYING_TYPE")
    asset_disp = [ASSET_DISPLAY.get(x, x) for x in assets]
    hold_disp = [HOLDING_DISPLAY.get(x, x) for x in holds]
    utype_disp = [UTYPE_DISPLAY.get(x, x) for x in utypes]
    selected = None
    for a in attrs:
        if a["dimension_code"] == "UNDERLYING_TYPE" and a["scope_code"] == "NON_INDEX_BASKET":
            selected = a["value_text"]
            break
    mm_disp = MM_DISPLAY.get(cls["management_method"], cls["management_method"])

    # evidence list from dim_values (dedupe by field/url/quote)
    evidence = []
    seen_ev = set()
    for r in dim_rows:
        if not r["evidence_quote"] and not r["evidence_url"]:
            continue
        fld = {"HOLDING_CATEGORY": "holding_categories", "ASSET_CLASS": "asset_class",
               "UNDERLYING_TYPE": "underlying_type"}.get(r["dimension_code"], r["dimension_code"].lower())
        k = (fld, r["evidence_url"], r["evidence_quote"])
        if k in seen_ev:
            continue
        seen_ev.add(k)
        evidence.append({"field": fld, "url": r["evidence_url"], "quote": r["evidence_quote"],
                         "verify": r["evidence_verify"]})

    holdings = None
    if snap is not None:
        items = []
        for d in con.execute("SELECT * FROM etf_holding_detail WHERE snapshot_id = ? ORDER BY rank, holding_id", (snap["snapshot_id"],)):
            items.append({
                "rank": d["rank"], "name": d["holding_name"], "ticker": d["ticker"],
                "asset_class": d["asset_class"], "holding_type": d["holding_type"],
                "weight": d["weight"],
            })
        holdings = {"as_of": snap["as_of_date"], "source_url": snap["source_url"],
                    "total": snap["total_holdings"], "note": snap["note"], "items": items}

    v1 = {
        "underlying_type": utype_disp,
        "selected_factor_or_sector": selected,
        "underlying_detail": cls["underlying_detail"],
        "holding_categories": {"current_holding": hold_disp, "permit_holding": cls["permit_holding"]},
        "tracking_target": cls["tracking_target"],
        "asset_class": asset_disp,
        "management_method": mm_disp,
        "is_FOF": bool(cls["is_fof"]),
    }
    dims = {
        "asset_class": asset_disp[0] if len(asset_disp) == 1 else ("Mixed" if len(asset_disp) > 1 else None),
        "asset_classes": asset_disp,
        "underlying_type": utype_disp[0] if utype_disp else None,
        "underlying_detail": cls["underlying_detail"],
        "holding_categories": hold_disp,
        "tracking_target": cls["tracking_target"],
        "management_method": mm_disp,
        "is_FOF": bool(cls["is_fof"]),
    }
    strategy = {"holdings_as_of": snap["as_of_date"] if snap is not None else None}
    out = {
        "dimensions": dims,
        "strategy": strategy,
        "product_url": prod["product_url"] if prod is not None else None,
        "holdings": holdings,
        "is_etf": True,
        "confidence": cls["confidence"],
        "missing_reason": cls["missing_reason"],
        "review_status": cls["classification_status"],
        "review_flags": flags,
        "evidence": evidence,
        "extension_v1": v1,
        "classifier": {
            "ticker": key, "resolved_ticker": None, "market_hint": None,
            "exchange": meta.get("exchange"), "name": meta.get("name"),
            "isin": meta.get("isin"), "issuer": meta.get("issuer"),
            "source_file": None, "evidence_file": None,
            "schema_version": cls["rule_version"], "classified_at": cls["classified_at"],
            "model": None,
        },
    }
    return out, cls["updated_at"]


def list_extension_meta(con):
    """For fuzzy candidates: ticker, name, exchange across classification + lookup."""
    rows = []
    seen = set()
    for table in ("etf_classification", "security_lookup"):
        for r in con.execute(f"SELECT ticker FROM {table} ORDER BY ticker"):
            t = r["ticker"]
            if t in seen:
                continue
            seen.add(t)
            meta = _storage_meta(con, t)
            sl = con.execute("SELECT name, exchange, isin FROM security_lookup WHERE ticker=?", (t,)).fetchone()
            rows.append({"ticker": t, "name": (sl["name"] if sl and sl["name"] else meta.get("name")) or "",
                         "exchange": (sl["exchange"] if sl and sl["exchange"] else meta.get("exchange")) or ""})
    return rows


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Show a v2 extension (legacy-shaped JSON)")
    p.add_argument("ticker")
    p.add_argument("--db", default=None)
    a = p.parse_args()
    con = connect(a.db)
    data, updated = load_extension(con, a.ticker)
    print(json.dumps({"updated_at": updated, "data": data}, ensure_ascii=False, indent=2))
