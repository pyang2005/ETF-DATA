#!/usr/bin/env python3
"""ETF 查询网页（无需登录）。只用 Python 标准库。

    python3 web/server.py            # 默认 0.0.0.0:8765，同一局域网的手机可以访问
    python3 web/server.py --port 8770

页面：
    /                      查询表单
    /?ticker=ACYN          查询结果（服务端渲染）
    /etf/ACYN              同上
    /api/etf?ticker=ACYN   JSON
"""
import argparse
import html
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "etfs.sqlite")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import classify_on_demand
import extension_store as store

FIELDS = [
    ("ticker", "Ticker"),
    ("name", "名称"),
    ("isin", "ISIN"),
    ("issuer", "发行人"),
    ("exchange", "交易所"),
    ("country", "国家/地区"),
    ("country_code", "国家/地区代码"),
    ("currency", "交易货币"),
    ("category_group", "类别大类"),
    ("category", "类别"),
    ("delisted", "是否退市"),
    ("primary_listing", "是否主上市"),
]

YES_NO = {"delisted", "primary_listing", "in_explorer"}


def connect():
    return store.connect(DB)


def lookup(ticker):
    """返回 dict：status = found / candidates / not_found / empty。"""
    q = (ticker or "").strip()
    if not q:
        return {"status": "empty", "query": q}
    con = connect()
    try:
        row = con.execute(
            "SELECT * FROM etfs WHERE ticker = ? COLLATE NOCASE", (q,)
        ).fetchone()
        if row is not None:
            others = []
            if "." not in q:
                others = [
                    r["ticker"]
                    for r in con.execute(
                        "SELECT ticker FROM etfs WHERE ticker LIKE ? ESCAPE '\\' COLLATE NOCASE ORDER BY ticker",
                        (store.like_escape(row["ticker"]) + ".%",),
                    )
                ]
            ext_data, ext_updated = store.load_extension(con, row["ticker"])
            return {
                "status": "found",
                "query": q,
                "etf": dict(row),
                "other_listings": others,
                "extension": ext_data,
                "extension_updated_at": ext_updated,
            }
        key = classify_on_demand.normalize_ticker(q)
        data, updated = store.load_extension(con, key)
        if data is not None:
            return {
                "status": "saved_unknown",
                "query": q,
                "ticker": store.find_ticker(con, key) or key,
                "extension": data,
                "extension_updated_at": updated,
            }
        candidates, total = fuzzy_candidates(con, q)
        if candidates:
            return {
                "status": "candidates",
                "query": q,
                "candidates": candidates,
                "candidate_total": total,
                "fuzzy": True,
            }
        return {"status": "not_found", "query": q, "unknown_ticker": classify_on_demand.normalize_ticker(q)}
    finally:
        con.close()



FUZZY_LIMIT = 100


def fuzzy_candidates(con, q, limit=FUZZY_LIMIT):
    """代码包含输入内容的候选。前缀匹配排在前面。不触发分类。"""
    q = (q or "").strip()
    if not q:
        return [], 0
    escaped = store.like_escape(q)
    prefix = escaped + "%"
    contains = "%" + escaped + "%"
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT ticker, name, exchange, country_zh, delisted FROM etfs "
            "WHERE ticker LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "ORDER BY CASE WHEN ticker LIKE ? ESCAPE '\\' COLLATE NOCASE THEN 0 ELSE 1 END, ticker",
            (contains, prefix),
        )
    ]
    seen = {r["ticker"].upper() for r in rows}
    for meta in store.list_extension_meta(con):
        ticker = meta["ticker"] or ""
        if q.upper() not in ticker.upper() or ticker.upper() in seen:
            continue
        rows.append({
            "ticker": ticker,
            "name": meta.get("name") or "",
            "exchange": meta.get("exchange") or "",
            "country_zh": "",
            "delisted": 0,
        })
        seen.add(ticker.upper())
    rows.sort(key=lambda r: (0 if r["ticker"].upper().startswith(q.upper()) else 1, r["ticker"].upper()))
    return rows[:limit], len(rows)


def fmt(key, value):
    if value is None or value == "":
        return '<span class="muted">—</span>'
    if key in YES_NO:
        return "是" if int(value) == 1 else "否"
    if key == "suffix":
        return "." + html.escape(str(value))
    return html.escape(str(value))



def ext_text(value):
    if value is None or value == "":
        return '<span class="muted">—</span>'
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        if not value:
            return '<span class="muted">—</span>'
        return html.escape("、".join(str(v) for v in value))
    return html.escape(str(value))


def _status_pill(status):
    if not status:
        return ""
    st = str(status).lower()
    cls = {"green": "pill-green", "yellow": "pill-yellow", "red": "pill-red", "non_etf": "pill-gray"}.get(st, "pill-gray")
    return '<span class="pill %s">%s</span>' % (cls, html.escape(str(status).upper()))


def _link_or_dash(url, show=None):
    if not isinstance(url, str) or not url.startswith("http"):
        return '<span class="muted">—</span>'
    txt = show if show is not None else url
    return '<a href="%s" target="_blank" rel="noopener">%s</a>' % (html.escape(url, quote=True), html.escape(str(txt)))


def _fmt_weight(w):
    if w is None:
        return '<span class="muted">—</span>'
    if isinstance(w, (int, float)) and not isinstance(w, bool):
        return html.escape(("%.2f" % float(w)).rstrip("0").rstrip(".")) + "%"
    return html.escape(str(w))


def _ext_holdings_block(ext, v1):
    """扩展信息里的产品网页 URL + 持仓明细（默认前 50 只 + 资产类别 + 持仓比例）。"""
    pu = None
    holdings = None
    if isinstance(ext, dict):
        pu = ext.get("product_url")
        holdings = ext.get("holdings")
    if pu is None and isinstance(v1, dict):
        pu = v1.get("product_url")
    if holdings is None and isinstance(v1, dict):
        holdings = v1.get("holdings")
    if isinstance(holdings, dict) and isinstance(holdings.get("items"), list):
        items = [x for x in holdings["items"] if isinstance(x, dict)]
        as_of = holdings.get("as_of") or ""
        total = holdings.get("total")
        source_url = holdings.get("source_url") or ""
        note = holdings.get("note") or ""
    else:
        items, as_of, total, source_url, note = [], "", None, "", ""

    out = ['<h3 class="sub-title">产品与持仓</h3>', '<table class="kv">']
    if not items:
        out.append('<tr class="full"><th>持仓</th><td colspan="3"><span class="muted">—（尚无持仓数据；点击「更新数据」后生成）</span></td></tr>')
    else:
        shown = items[:50]
        total_n = total if isinstance(total, int) and not isinstance(total, bool) else None
        label = "前 %d 只" % len(shown)
        if total_n:
            label = "前 %d 只 / 共 %s 只" % (len(shown), total_n)
        elif len(items) > len(shown):
            label = "前 %d 只 / 来源 %d 只" % (len(shown), len(items))
        out.append('<tr><th>持仓</th><td>%s</td><th>持仓日期</th><td>%s</td></tr>'
                   % (html.escape(label), html.escape(str(as_of)) if as_of else '<span class="muted">—</span>'))
        out.append('<tr class="full"><th>来源 URL</th><td colspan="3">%s</td></tr>' % _link_or_dash(source_url))
        if note:
            out.append('<tr class="full"><th>持仓说明</th><td colspan="3"><span class="small">%s</span></td></tr>' % html.escape(str(note)))
    out.append("</table>")
    if not items:
        return "".join(out)

    # 按类型汇总（计数 + 权重合计，仅统计当前展示的前 50 只）
    groups = {}
    for it in shown:
        ac = it.get("asset_class") or it.get("holding_type")
        key = str(ac).strip() if isinstance(ac, str) and ac.strip() else "未分类"
        rec = groups.setdefault(key, {"n": 0, "w": 0.0, "has_w": False})
        rec["n"] += 1
        w = it.get("weight")
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            rec["w"] += float(w)
            rec["has_w"] = True
    chips = []
    for key, rec in sorted(groups.items(), key=lambda kv: (-kv[1]["n"], kv[0])):
        pct = ('<span class="pct">• %.2f%%</span>' % rec["w"]) if rec["has_w"] else ""
        chips.append('<span class="chip"><b>%s</b> × %d %s</span>'
                     % (html.escape(key.upper()), rec["n"], pct))
    out.append('<div class="type-bar"><span class="bar-label">按类型：</span>%s</div>' % " ".join(chips))

    out.append('<table class="holdings"><thead><tr><th class="num">#</th><th>名称</th>'
               '<th>类型</th><th>Ticker</th><th class="num">持仓比例</th></tr></thead><tbody>')

    def row_html(it, idx):
        ac = it.get("asset_class") or it.get("holding_type")
        ac_html = html.escape(str(ac).upper()) if isinstance(ac, str) and ac.strip() else '<span class="muted">—</span>'
        tk = it.get("ticker")
        tk_html = html.escape(str(tk)) if isinstance(tk, str) and tk.strip() else '<span class="muted">—</span>'
        return ('<tr><td class="num">%s</td><td>%s</td><td>%s</td><td>%s</td><td class="num">%s</td></tr>'
                % (html.escape(str(it.get("rank", idx))), html.escape(str(it.get("name") or "")),
                   ac_html, tk_html, _fmt_weight(it.get("weight"))))

    for i, it in enumerate(shown, 1):
        out.append(row_html(it, i))
    out.append("</tbody></table>")
    if len(items) > 50:
        out.append('<details class="more-holdings"><summary>查看其余 %d 只</summary><table class="holdings"><tbody>' % (len(items) - 50))
        for i, it in enumerate(items[50:], 51):
            out.append(row_html(it, i))
        out.append("</tbody></table></details>")
    out.append('<p class="small">默认显示前 50 只持仓及持仓比例（按权重降序）。</p>')
    return "".join(out)


def _ext_tags_block(v1, ext):
    """标签与证据：ASSET_CLASS / HOLDING_CATEGORY（逐项）/ UNDERLYING_TYPE。"""
    ext = ext if isinstance(ext, dict) else {}
    dims = ext.get("dimensions") if isinstance(ext.get("dimensions"), dict) else {}
    evs = [e for e in (ext.get("evidence") or []) if isinstance(e, dict)]
    strat = ext.get("strategy") if isinstance(ext.get("strategy"), dict) else {}
    hobj = ext.get("holdings") if isinstance(ext.get("holdings"), dict) else {}
    date = hobj.get("as_of") or strat.get("holdings_as_of") or ""
    if not date:
        cl = (ext.get("classifier") or {}).get("classified_at") if isinstance(ext.get("classifier"), dict) else ""
        date = str(cl)[:10] if cl else ""
    date = date or "—"

    def pick(fields, keyword=None):
        cands = [e for e in evs if store.norm_field(e.get("field")) in fields]
        if keyword:
            kw = str(keyword).lower()
            for e in cands:
                if kw and kw in str(e.get("quote") or "").lower():
                    return e
        return cands[0] if cands else None

    def clip(txt, n=90):
        t = " ".join(str(txt or "").split())
        return t if len(t) <= n else t[: n - 1].rstrip() + "…"

    rows = []
    # ASSET_CLASS
    ac_items = dims.get("asset_classes") if isinstance(dims.get("asset_classes"), list) and dims.get("asset_classes") else (
        [dims.get("asset_class")] if dims.get("asset_class") not in (None, "") else [])
    ac_map = {"Equities": "Equity", "Fixed Income": "Fixed Income", "Commodities": "Commodity",
              "Cash": "Cash", "Mixed": "Mixed"}
    ac_disp = " + ".join(ac_map.get(str(x), str(x)) for x in ac_items)
    ac_code = (str(dims.get("asset_class") or ac_disp) or "—").upper()
    ac_code = ac_code.replace("-", "_").replace(" ", "_")
    if ac_code == "EQUITIES":
        ac_code = "EQUITY"
    if ac_code == "COMMODITIES":
        ac_code = "COMMODITY"
    ev = pick({"asset_class", "asset_classes"})
    conf, et = store.tag_conf(ev, "asset")
    rows.append(("ASSET_CLASS", ac_code, conf, et, ac_disp or (clip(ev.get("quote")) if ev else "—")))
    # HOLDING_CATEGORY (per item)
    hc = dims.get("holding_categories") if isinstance(dims.get("holding_categories"), list) else []
    hc_sing = {"Stocks": "STOCK", "ETF": "ETF", "Option": "OPTION", "Future": "FUTURE",
               "Bond": "BOND", "Commodity": "COMMODITY", "Swap": "SWAP"}
    for cat in hc:
        code = hc_sing.get(str(cat), str(cat).upper())
        ev = pick({"holding_categories", "holding_category"}, keyword=str(cat))
        conf, et = store.tag_conf(ev, "holding")
        txt = clip(ev.get("quote")) if ev else "—"
        rows.append(("HOLDING_CATEGORY", code, conf, et, txt))
    # UNDERLYING_TYPE
    ut = str(dims.get("underlying_type") or "—")
    ev = pick({"underlying_type"})
    conf, et = store.tag_conf(ev, "underlying")
    tt = dims.get("tracking_target")
    if ut == "Index" and isinstance(tt, str) and tt.strip() and tt.strip().lower() != "none":
        txt = "benchmark index: " + tt.strip()
    elif ev:
        txt = clip(ev.get("quote"))
    else:
        txt = clip(dims.get("underlying_detail") or "—")
    rows.append(("UNDERLYING_TYPE", ut.upper(), conf, et, txt))

    out = ['<h3 class="sub-title">标签与证据（%d）</h3>' % len(rows)]
    out.append('<table class="evtags"><thead><tr><th>维度</th><th>Code</th><th>置信度</th>'
               '<th>证据类型</th><th>证据</th><th>规则 / 日期</th></tr></thead><tbody>')
    for dim, code, conf, et, evtxt in rows:
        out.append('<tr><td class="dim">%s</td><td>%s</td><td>%s</td><td>%s</td>'
                   '<td class="evtxt" title="%s">%s</td><td class="rule">— / %s</td></tr>'
                   % (html.escape(dim), html.escape(code), html.escape(conf), html.escape(et),
                      html.escape(evtxt, quote=True), html.escape(evtxt), html.escape(str(date))))
    out.append("</tbody></table>")
    return "".join(out)


def render_extension_v1(v1, ext=None):
    """扩展信息：六维分类保留现有表格式设计，产品与持仓按新版卡片样式展示。"""
    holdings = v1.get("holding_categories")
    if not isinstance(holdings, dict):
        holdings = {}
    types = v1.get("underlying_type") or []
    if isinstance(types, str):
        types = [types]
    rows = []

    def pair(left_label, left_value, right_label, right_value):
        rows.append(
            "<tr><th>%s</th><td>%s</td><th>%s</th><td>%s</td></tr>"
            % (left_label, left_value, right_label, right_value)
        )

    pair(
        "Underlying Type",
        ext_text(v1.get("underlying_type")),
        "Is FOF",
        ext_text(v1.get("is_FOF")),
    )
    if any(str(t) == "Non-index Basket" for t in types):
        rows.append(
            '<tr class="full"><th>Selected Factor or Sector</th><td colspan="3">%s</td></tr>'
            % ext_text(v1.get("selected_factor_or_sector"))
        )
    pair(
        "Tracking Target",
        ext_text(v1.get("tracking_target")),
        "Asset Class",
        ext_text(v1.get("asset_class")),
    )
    pair(
        "Current Holding",
        ext_text(holdings.get("current_holding")),
        "Permit Holding",
        ext_text(holdings.get("permit_holding")),
    )
    rows.append(
        "<tr><th>Management Method</th><td>%s</td><th></th><td></td></tr>"
        % ext_text(v1.get("management_method"))
    )
    rows.append(
        '<tr class="full"><th>Underlying Detail</th><td colspan="3">%s</td></tr>'
        % ext_text(v1.get("underlying_detail"))
    )
    return ('<h3 class="sub-title">六维分类</h3>'
            + '<table class="kv ext-classify">%s</table>' % "".join(rows)
            + _ext_tags_block(v1, ext)
            + _ext_holdings_block(ext, v1))


def render_json(value):
    """把扩展 JSON 渲染成嵌套列表。"""
    if isinstance(value, dict):
        if not value:
            return '<span class="muted">{}</span>'
        items = "".join(
            "<li><span class=\"k\">%s</span>：%s</li>" % (html.escape(str(k)), render_json(v))
            for k, v in value.items()
        )
        return "<ul>%s</ul>" % items
    if isinstance(value, list):
        if not value:
            return '<span class="muted">[]</span>'
        items = "".join("<li>%s</li>" % render_json(v) for v in value)
        return "<ul>%s</ul>" % items
    if value is None:
        return '<span class="muted">null</span>'
    if isinstance(value, bool):
        return "true" if value else "false"
    if value == "":
        return '<span class="muted">（空）</span>'
    return html.escape(str(value))


CSS = """
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",Arial,sans-serif;
 max-width:1120px;margin:22px auto;padding:0 18px;color:#1C2430;background:#F6F8FB;line-height:1.5;font-size:13px}
h1{font-size:20px;margin:0 0 3px;font-weight:700}
h1 a{color:#1C2430}
.sub{color:#6B7684;margin:0 0 12px;font-size:12.5px}
form.search{display:flex;gap:8px;margin:14px 0 18px}
input[type=text]{flex:1;font-size:14px;padding:9px 12px;border:1px solid #D9DEE5;border-radius:8px;background:#fff;color:#1C2430;outline:none}
input[type=text]:focus{border-color:#0027EE;box-shadow:0 0 0 3px rgba(0,39,238,.08)}
button{font-size:13px;padding:9px 18px;border:0;border-radius:8px;background:#0027EE;color:#fff;cursor:pointer}
button:hover{background:#0021c8}
button[disabled]{background:#D9DEE5;color:#6B7684;opacity:1;cursor:not-allowed}
.card{background:#fff;border:1px solid #D9DEE5;border-radius:10px;padding:14px 18px 10px;margin:0 0 15px}
.card-title{font-size:16px;font-weight:700;color:#1C2430;margin:0 0 8px;line-height:1.4}
.sub-title{font-size:14px;font-weight:600;color:#1C2430;margin:14px 0 4px}
table{width:100%;border-collapse:collapse}
table.kv th,table.kv td,table.holdings th,table.holdings td{padding:8px 6px;border-bottom:1px solid #D9DEE5;
 text-align:left;vertical-align:middle;font-size:12.5px;line-height:1.55}
table.kv tr:last-child th,table.kv tr:last-child td{border-bottom:0}
table.kv th{width:120px;color:#6B7684;font-weight:500;background:transparent;white-space:nowrap}
table.kv td{width:35%;color:#1C2430;overflow-wrap:anywhere}
table.kv tr.full td{width:auto}
table.holdings{margin-top:8px}
table.holdings th{color:#6B7684;font-weight:500;background:transparent;white-space:nowrap;width:auto}
table.holdings td{width:auto;color:#1C2430;overflow-wrap:anywhere}
table.holdings .num{text-align:right;white-space:nowrap}
.pill{display:inline-block;padding:2px 9px;border-radius:10px;font-size:11px;font-weight:600;line-height:1.6;letter-spacing:.2px}
.pill-green{background:#E7F6EC;color:#1B7A3D}
.pill-yellow{background:#FFF4E0;color:#9A6700}
.pill-red{background:#FDECEC;color:#B42318}
.pill-gray{background:#EEF2F8;color:#6B7684}
.type-bar{margin:8px 0 6px;padding:7px 10px;background:#EEF2F8;border-radius:6px;font-size:12px;color:#1C2430;line-height:1.9}
.type-bar .bar-label{color:#6B7684;font-weight:600;margin-right:4px}
.type-bar .chip{display:inline-block;margin-right:12px;white-space:nowrap}
.type-bar .chip b{font-weight:600}
.type-bar .chip .pct{color:#6B7684;margin-left:3px}
.ext-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 8px}
.ext-head h2{margin:0}
.ext-head form{margin:0}
.ext-head button{font-size:12.5px;padding:6px 12px}
.muted{color:#9AA3AE}
.notice{padding:10px 12px;background:#FFF8E8;border:1px solid #F0D9A8;border-radius:8px;color:#6b4d12;margin:8px 0}
.small{font-size:12px;color:#6B7684}
a{color:#0027EE;text-decoration:none}
a:hover{text-decoration:underline}
.search-box{position:relative;flex:1;min-width:0}
.search-box input{width:100%;box-sizing:border-box}
.suggest{position:absolute;left:0;right:0;top:100%;z-index:5;margin:2px 0 0;padding:0;list-style:none;background:#fff;border:1px solid #D9DEE5;border-radius:8px;max-height:320px;overflow:auto;box-shadow:0 6px 18px rgba(16,24,40,.08)}
.suggest li{border-bottom:1px solid #EEF2F8}
.suggest a{display:block;padding:8px 10px;color:#1C2430}
.suggest a:hover{background:#F6F8FB;text-decoration:none}
table.evtags{width:100%;border-collapse:collapse;margin-top:2px}
table.evtags th,table.evtags td{padding:8px 6px;border-bottom:1px solid #D9DEE5;text-align:left;
 vertical-align:top;font-size:12.5px;line-height:1.55;color:#1C2430}
table.evtags th{color:#6B7684;font-weight:500;background:transparent;white-space:nowrap}
table.evtags tr:last-child td{border-bottom:0}
table.evtags td.dim{white-space:nowrap;color:#1C2430;letter-spacing:.2px}
table.evtags td.rule{white-space:nowrap;color:#1C2430}
table.evtags td.evtxt{color:#1C2430;overflow-wrap:anywhere}
details.more-holdings{margin-top:6px}
details.more-holdings summary{cursor:pointer;color:#0027EE;font-size:12px;padding:4px 0}
@media (max-width:680px){
 body{margin:12px auto;padding:0 10px}
 h1{font-size:20px}
 form.search{flex-wrap:nowrap}
 form.search button{flex:0 0 auto}
 button{min-height:40px}
 .card{padding:12px 12px 8px}
 table.kv,table.kv tbody,table.kv tr,table.kv th,table.kv td,
 table.holdings,table.holdings tbody,table.holdings tr,table.holdings th,table.holdings td{display:block;width:auto}
 table.kv tr{border-bottom:1px solid #D9DEE5;padding:2px 0 6px}
 table.kv tr:last-child{border-bottom:0}
 table.kv th,table.kv td,table.holdings th,table.holdings td{border-bottom:0;padding:3px 0;width:auto;background:transparent}
 table.kv th{font-size:11.5px;color:#6B7684;white-space:normal}
 table.holdings thead{display:none}
 table.holdings tr{border-bottom:1px solid #EEF2F8;padding:6px 0}
 table.holdings td{padding:2px 0}
 table.holdings td.num{text-align:left}
 .ext-head{align-items:flex-start}
 .suggest a{padding:10px}
}
"""


def page(body, title="ETF 查询"):
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>%s</title><style>%s</style></head><body>%s</body></html>"
        % (html.escape(title), CSS, body)
    )



SUGGEST_JS = """
<script>
(function () {
  var input = document.getElementById("ticker");
  var box = document.getElementById("suggest");
  if (!input || !box) return;
  var timer = null;
  var seq = 0;
  function hide() { box.hidden = true; box.innerHTML = ""; }
  function show(items) {
    box.innerHTML = "";
    if (!items.length) { hide(); return; }
    items.forEach(function (item) {
      var li = document.createElement("li");
      var a = document.createElement("a");
      a.href = "/?ticker=" + encodeURIComponent(item.ticker);
      a.textContent = item.ticker + (item.name ? "  " + item.name : "") + (item.exchange ? "  " + item.exchange : "");
      li.appendChild(a);
      box.appendChild(li);
    });
    box.hidden = false;
  }
  input.addEventListener("input", function () {
    var q = input.value.trim();
    if (!q) { hide(); return; }
    clearTimeout(timer);
    timer = setTimeout(function () {
      var mine = ++seq;
      fetch("/api/suggest?q=" + encodeURIComponent(q))
        .then(function (r) { return r.json(); })
        .then(function (data) { if (mine === seq) show(data.items || []); })
        .catch(function () { if (mine === seq) hide(); });
    }, 180);
  });
  document.addEventListener("click", function (ev) {
    if (ev.target !== input && !box.contains(ev.target)) hide();
  });
})();
</script>
"""

def form(value=""):
    return (
        '<form method="get" action="/" class="search" autocomplete="off">'
        '<div class="search-box">'
        '<input type="text" name="ticker" id="ticker" placeholder="输入 Ticker，例如 ACYN、0LMF.L、0USE.PA" '
        'value="%s" autofocus autocomplete="off">'
        '<ul id="suggest" class="suggest" hidden></ul>'
        '</div>'
        "<button type=\"submit\">查询</button></form>"
        % html.escape(value)
        + SUGGEST_JS
    )


def header(value=""):
    return (
        '<h1><a href="/" style="color:inherit">ETF 查询</a></h1>'
        '<p class="sub">输入一个 Ticker，查看已保存的 ETF 基础信息。无需登录。</p>'
        + form(value)
    )


_update_errors = {}
_update_errors_lock = __import__("threading").Lock()


def remember_update_error(ticker, reason):
    with _update_errors_lock:
        if reason:
            _update_errors[ticker] = reason
        else:
            _update_errors.pop(ticker, None)


def update_error_for(ticker):
    with _update_errors_lock:
        return _update_errors.get(ticker)


def extension_heading(ticker, show_button, disabled=False):
    """扩展信息标题行；show_button 时在最右侧放「更新数据」；disabled 时按钮置灰不可点击。"""
    if not show_button:
        return '<h2 class="card-title">扩展信息</h2>'
    if disabled:
        return (
            '<div class="ext-head"><h2 class="card-title">扩展信息</h2>'
            '<button type="button" disabled title="不是 ETF，不执行数据搜索">更新数据</button></div>'
        )
    return (
        '<div class="ext-head"><h2 class="card-title">扩展信息</h2>'
        '<form method="post" action="/update" '
        'onsubmit="var b=this.querySelector(&quot;button&quot;);b.disabled=true;b.textContent=&quot;正在更新…&quot;;">'
        '<input type="hidden" name="ticker" value="%s">'
        '<button type="submit">更新数据</button></form></div>'
        % html.escape(ticker, quote=True)
    )


def update_error_notice(ticker):
    reason = update_error_for(ticker)
    if not reason:
        return ""
    return (
        '<div class="notice">更新数据失败：%s。原来的扩展信息和获取时间没有改动。</div>'
        % html.escape(reason)
    )


def fund_info_card(etf, res):
    ext = res.get("extension") if isinstance(res.get("extension"), dict) else {}
    out = ['<section class="card"><h2 class="card-title">基金信息</h2><table class="kv">']
    for i in range(0, len(FIELDS), 2):
        pair = FIELDS[i:i + 2]
        cells = []
        for key, label in pair:
            cells.append("<th>%s</th><td>%s</td>" % (label, fmt(key, etf.get(key))))
        if len(pair) == 1:
            cells.append('<th></th><td></td>')
        out.append("<tr>%s</tr>" % "".join(cells))
    rs = ext.get("review_status") if isinstance(ext, dict) else None
    if rs:
        upt = html.escape(str(res.get("extension_updated_at") or ""))
        out.append('<tr><th>分类状态</th><td>%s</td><th>扩展更新时间</th><td><span class="small">%s</span></td></tr>'
                   % (_status_pill(rs), upt or '<span class="muted">—</span>'))
    pu = ext.get("product_url") if isinstance(ext, dict) else None
    if isinstance(pu, str) and pu.startswith("http"):
        out.append('<tr class="full"><th>官网</th><td colspan="3">%s</td></tr>' % _link_or_dash(pu))
    out.append(
        '<tr class="full"><th>简介</th><td colspan="3">%s</td></tr>'
        % fmt("summary", etf.get("summary"))
    )
    out.append("</table>")
    if res.get("other_listings"):
        links = "、".join(
            '<a href="/?ticker=%s">%s</a>' % (quote(t), html.escape(t))
            for t in res["other_listings"]
        )
        out.append('<p class="small">同一代码在其他交易所的上市：%s</p>' % links)
    out.append("</section>")
    return "".join(out)


def render_result(res):
    status = res["status"]
    q = res["query"]
    out = [header(q)]
    if status == "empty":
        if q == "" and res.get("submitted"):
            out.append('<div class="notice">请输入一个 Ticker。</div>')
        return page("".join(out))
    if status == "saved_unknown":
        return render_saved_unknown(res)
    if status == "suggested":
        return render_suggested(res)
    if status == "not_found":
        if res.get("extension_pending") or res.get("extension_error"):
            return render_unknown_pending(res)
        out.append(
            '<div class="notice">没有找到 Ticker「%s」。请检查拼写；带交易所后缀的代码要连后缀一起输入，例如 0LMF.L。</div>'
            % html.escape(q)
        )
        return page("".join(out), "未找到 - ETF 查询")
    if status == "candidates":
        total = res.get("candidate_total", len(res["candidates"]))
        shown = len(res["candidates"])
        if total > shown:
            note = "共 %d 个代码包含「%s」，下面列出前 %d 个，点击查看：" % (total, html.escape(q), shown)
        else:
            note = "没有与「%s」完全相同的 Ticker。下面是代码中包含这段内容的结果，共 %d 个，点击查看：" % (html.escape(q), total)
        out.append("<p>%s</p><ul>" % note)
        for c in res["candidates"]:
            t = c["ticker"]
            out.append(
                '<li><a href="/?ticker=%s">%s</a>　%s　%s　%s%s</li>'
                % (
                    quote(t),
                    html.escape(t),
                    html.escape(c["name"] or ""),
                    html.escape(c["exchange"] or ""),
                    html.escape(c["country_zh"] or ""),
                    "（已退市）" if c["delisted"] else "",
                )
            )
        out.append("</ul>")
        return page("".join(out), html.escape(q) + " - ETF 查询")

    etf = res["etf"]
    out.append(fund_info_card(etf, res))

    v1 = None
    if isinstance(res["extension"], dict):
        v1 = res["extension"].get("extension_v1")
    delisted_notice = res.get("delisted_notice")
    show_update = isinstance(v1, dict) and not res.get("extension_pending") and not delisted_notice
    out.append('<section class="card">')
    out.append(extension_heading(etf["ticker"], show_update))
    out.append(update_error_notice(etf["ticker"]))
    if delisted_notice:
        out.append('<div class="notice">%s</div>' % html.escape(delisted_notice))
    if res.get("extension_pending"):
        out.append('<div class="notice">正在获取扩展信息，通常需要几十秒到一两分钟，请稍候。</div>')
        t = quote(etf["ticker"])
        out.append(
            """<script>
(function(){
  var url = "/api/classify?ticker=%s";
  fetch(url).then(function(){ location.reload(); }).catch(function(){ location.reload(); });
})();
</script>
<noscript><p><a href="/?ticker=%s&fetch=1">继续获取扩展信息</a></p></noscript>"""
            % (t, t)
        )
    elif res.get("extension_error"):
        out.append(
            '<div class="notice">扩展信息获取失败：%s</div>'
            % html.escape(res["extension_error"])
        )
        out.append(
            '<p class="small"><a href="/?ticker=%s&retry=1">重试获取扩展信息</a></p>'
            % quote(etf["ticker"])
        )
    elif not isinstance(v1, dict):
        if not delisted_notice:
            out.append('<p class="muted">尚未维护</p>')
    else:
        out.append(render_extension_v1(v1, res.get("extension") if isinstance(res.get("extension"), dict) else None))
        out.append(
            '<p class="small">扩展信息更新时间：%s</p>'
            % html.escape(res["extension_updated_at"] or "")
        )
    out.append("</section>")
    out.append(
        '<p class="small"><a href="/api/etf?ticker=%s">查看 JSON</a></p>' % quote(etf["ticker"])
    )
    return page("".join(out), html.escape(etf["ticker"]) + " - ETF 查询")




def identity_from_extension(ticker, ext):
    info = ext.get("classifier") if isinstance(ext, dict) and isinstance(ext.get("classifier"), dict) else {}
    return {
        "ticker": ticker,
        "name": info.get("name"),
        "isin": info.get("isin"),
        "issuer": info.get("issuer"),
        "exchange": info.get("exchange"),
    }


def classify_script(ticker):
    t = quote(ticker)
    return (
        """<script>
(function(){
  var url = "/api/classify?ticker=%s";
  fetch(url).then(function(){ location.reload(); }).catch(function(){ location.reload(); });
})();
</script>
<noscript><p><a href="/?ticker=%s&fetch=1">继续获取扩展信息</a></p></noscript>"""
        % (t, t)
    )


def render_unknown_pending(res):
    q = res["query"]
    out = [header(q)]
    out.append(
        '<div class="notice">基础库中没有 Ticker「%s」。正在用本项目的分类脚本获取信息，通常需要几十秒到一两分钟，请稍候。</div>'
        % html.escape(q)
    )
    if res.get("extension_error"):
        out = [header(q)]
        out.append(
            '<div class="notice">没有找到 Ticker「%s」。分类未完成：%s</div>'
            % (html.escape(q), html.escape(res["extension_error"]))
        )
        out.append(
            '<p class="small"><a href="/?ticker=%s&retry=1">重试获取</a></p>'
            % quote(q)
        )
        return page("".join(out), "未找到 - ETF 查询")
    out.append(classify_script(q))
    return page("".join(out), html.escape(q) + " - ETF 查询")


def render_suggested(res):
    q = res["query"]
    items = res.get("suggestions") or []
    out = [header(q)]
    out.append(
        '<div class="notice">基础库中没有 Ticker「%s」。按当前市场没有查到它，'
        '但分类结果识别到其他市场的可能代码（本次结果未保存）：</div>'
        % html.escape(q)
    )
    out.append("<ul>")
    for it in items:
        tk = it.get("ticker") or ""
        meta = "　".join(
            x for x in (
                html.escape(it.get("name") or ""),
                html.escape(it.get("exchange") or ""),
                html.escape(it.get("isin") or ""),
            ) if x
        )
        out.append('<li><a href="/?ticker=%s">%s</a>　%s</li>' % (quote(tk), html.escape(tk), meta))
    out.append("</ul>")
    out.append('<p class="small">点击上面的代码会带上交易所后缀重新查询；查询成功后才会保存到本地。</p>')
    if res.get("suggestion_reason"):
        out.append(
            '<details><summary class="small">分类器说明</summary><p class="small">%s</p></details>'
            % html.escape(str(res["suggestion_reason"]))
        )
    return page("".join(out), html.escape(q) + " - ETF 查询")


def render_saved_unknown(res):
    ticker = res.get("ticker") or res["query"]
    ext = res.get("extension") if isinstance(res.get("extension"), dict) else {}
    out = [header(res["query"])]
    outcome = ext.get("lookup_outcome")
    if ext.get("is_etf") is False or outcome == "not_etf":
        kind = ext.get("instrument_type") or "非 ETF"
        out.append(
            '<div class="notice">分类结果判定「%s」不是 ETF（%s）。这个结论已保存，再次查询不会重新分类。</div>'
            % (html.escape(ticker), html.escape(str(kind)))
        )
        if ext.get("reason"):
            out.append('<p>%s</p>' % html.escape(str(ext.get("reason"))))
    elif outcome == "unconfirmed":
        out.append(
            '<div class="notice">分类结果没有确认「%s」是 ETF。这个结果已保存，再次查询不会重新分类。</div>'
            % html.escape(ticker)
        )
    else:
        out.append(
            '<p class="small">基础库中没有这只代码。下面的名称、ISIN、发行人和交易所来自分类结果，没有写入基础表。</p>'
        )
    etf = identity_from_extension(ticker, ext)
    out.append(fund_info_card(etf, res))
    out.append('<section class="card">')
    non_etf = ext.get("is_etf") is False or outcome == "not_etf"
    out.append(extension_heading(ticker, True, disabled=non_etf))
    out.append(update_error_notice(ticker))
    v1 = ext.get("extension_v1") if isinstance(ext, dict) else None
    if isinstance(v1, dict) and ext.get("is_etf") is not False:
        out.append(render_extension_v1(v1, ext))
        out.append(
            '<p class="small">扩展信息更新时间：%s</p>'
            % html.escape(res.get("extension_updated_at") or "")
        )
    elif ext.get("is_etf") is False or outcome == "not_etf":
        out.append('<p class="muted">不是 ETF，没有扩展分类字段。</p>')
    else:
        out.append('<p class="muted">已保存分类结果，但没有可显示的第一版扩展字段。</p>')
    out.append("</section>")
    out.append(
        '<p class="small"><a href="/api/etf?ticker=%s">查看 JSON</a></p>' % quote(ticker)
    )
    return page("".join(out), html.escape(ticker) + " - ETF 查询")


def needs_extension(res):
    if res.get("status") == "not_found":
        return classify_on_demand.plausible_ticker(res.get("query"))
    if res.get("status") != "found":
        return False
    ext = res.get("extension")
    if isinstance(ext, dict) and isinstance(ext.get("extension_v1"), dict):
        return False
    return True


def _apply_suggestion(res, payload):
    res["status"] = "suggested"
    res["suggestions"] = payload.get("other_listings") or []
    res["suggestion_reason"] = payload.get("reason")
    res["ticker"] = payload.get("ticker") or res.get("query")
    res.pop("extension_pending", None)
    res.pop("extension_error", None)


def attach_extension(res, run=False, retry=False):
    """页面先展示基础信息；真正分类由 /api/classify 执行。run=True 时同步获取。"""
    if res.get("status") == "found" and classify_on_demand.is_delisted(res.get("etf")):
        res["delisted_notice"] = classify_on_demand.DELISTED_REASON
        res.pop("extension_pending", None)
        res.pop("extension_error", None)
        return res
    if not needs_extension(res):
        return res
    if res.get("status") == "not_found":
        ticker = classify_on_demand.normalize_ticker(res.get("query"))
        if not run:
            cached = classify_on_demand.cached_suggestion(ticker)
            if cached:
                _apply_suggestion(res, cached)
                return res
            reason = classify_on_demand.failure_reason(ticker)
            if reason and not retry:
                res["extension_error"] = reason
            else:
                res["extension_pending"] = True
            return res
        outcome = classify_on_demand.ensure_unknown(ticker, retry=retry)
        if outcome.get("status") == "suggested":
            _apply_suggestion(res, outcome)
        elif outcome.get("status") in ("ready", "filled"):
            res["status"] = "saved_unknown"
            res["ticker"] = outcome.get("ticker") or ticker
            res["extension"] = outcome.get("extension")
            res["extension_updated_at"] = outcome.get("updated_at")
            res.pop("extension_pending", None)
            res.pop("extension_error", None)
        else:
            res["extension_error"] = outcome.get("reason") or "未知原因"
        return res
    ticker = res["etf"]["ticker"]
    if not run:
        reason = classify_on_demand.failure_reason(ticker)
        if reason and not retry:
            res["extension_error"] = reason
        else:
            res["extension_pending"] = True
        return res
    outcome = classify_on_demand.ensure_extension(res["etf"], retry=retry)
    if outcome.get("status") in ("ready", "filled"):
        res["extension"] = outcome.get("extension")
        res["extension_updated_at"] = outcome.get("updated_at")
        res.pop("extension_pending", None)
        res.pop("extension_error", None)
    else:
        res["extension_error"] = outcome.get("reason") or "未知原因"
    return res

class Handler(BaseHTTPRequestHandler):

    def send_body(self, code, body, ctype):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != "/update":
            self.send_body(404, page(header() + '<div class="notice">页面不存在。</div>'), "text/html")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(max(0, min(length, 4096))).decode("utf-8", "replace")
        params = parse_qs(raw, keep_blank_values=True)
        ticker = (params.get("ticker", [""])[0] or "").strip()
        if not ticker:
            self.send_body(400, page(header() + '<div class="notice">缺少 Ticker。</div>'), "text/html")
            return
        try:
            outcome = classify_on_demand.refresh_extension(ticker)
        except Exception as exc:  # noqa: BLE001
            outcome = {"status": "failed", "reason": "更新出错：%s" % exc, "ticker": ticker}
        key = outcome.get("ticker") or ticker
        if outcome.get("status") in ("updated", "delisted"):
            remember_update_error(key, None)
        else:
            remember_update_error(key, outcome.get("reason") or "未知原因")
        self.send_response(303)
        self.send_header("Location", "/?ticker=" + quote(key))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _send_result_page(self, res, params):
        retry = params.get("retry", [""])[0] == "1"
        fetch = params.get("fetch", [""])[0] == "1"
        if self.command != "HEAD":
            attach_extension(res, run=fetch or retry, retry=retry)
        code = 404 if res["status"] == "not_found" else 200
        self.send_body(code, render_result(res), "text/html")

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        params = parse_qs(url.query, keep_blank_values=True)
        try:
            if path in ("/", "/index.html"):
                submitted = "ticker" in params
                ticker = params.get("ticker", [""])[0]
                res = lookup(ticker)
                res["submitted"] = submitted
                self._send_result_page(res, params)
            elif path.startswith("/etf/"):
                ticker = unquote(path[len("/etf/"):])
                res = lookup(ticker)
                res["submitted"] = True
                self._send_result_page(res, params)
            elif path == "/api/classify":
                res = lookup(params.get("ticker", [""])[0])
                retry = params.get("retry", [""])[0] == "1"
                if res["status"] in ("found", "not_found") and self.command != "HEAD":
                    attach_extension(res, run=True, retry=retry)
                ticker_out = None
                if res.get("status") == "found":
                    ticker_out = res["etf"]["ticker"]
                elif res.get("status") in ("saved_unknown", "suggested"):
                    ticker_out = res.get("ticker") or res.get("query")
                payload = {
                    "status": res.get("status"),
                    "ticker": ticker_out,
                    "delisted": bool(res.get("delisted_notice")),
                    "extension_error": res.get("extension_error"),
                    "has_extension_v1": isinstance(res.get("extension"), dict) and isinstance(res["extension"].get("extension_v1"), dict),
                    "lookup_outcome": res["extension"].get("lookup_outcome") if isinstance(res.get("extension"), dict) else None,
                    "suggestions": res.get("suggestions") or [],
                }
                code = 200 if res["status"] in ("found", "saved_unknown", "suggested", "candidates") else {"not_found": 404, "empty": 400}.get(res["status"], 400)
                self.send_body(code, json.dumps(payload, ensure_ascii=False, indent=2), "application/json")
            elif path == "/api/suggest":
                q = (params.get("q", [""])[0] or "").strip()
                con = connect()
                try:
                    items, total = fuzzy_candidates(con, q, limit=12)
                finally:
                    con.close()
                payload = {
                    "query": q,
                    "total": total,
                    "items": [
                        {
                            "ticker": item["ticker"],
                            "name": item.get("name") or "",
                            "exchange": item.get("exchange") or "",
                        }
                        for item in items
                    ],
                }
                self.send_body(200, json.dumps(payload, ensure_ascii=False), "application/json")
            elif path == "/api/etf":
                res = lookup(params.get("ticker", [""])[0])
                if res["status"] in ("found", "not_found") and self.command != "HEAD":
                    attach_extension(res, run=True, retry=params.get("retry", [""])[0] == "1")
                code = {"found": 200, "saved_unknown": 200, "suggested": 200, "candidates": 200, "not_found": 404, "empty": 400}[res["status"]]
                self.send_body(code, json.dumps(res, ensure_ascii=False, indent=2), "application/json")
            elif path == "/health":
                self.send_body(200, "ok", "text/plain")
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            else:
                self.send_body(404, page(header() + '<div class="notice">页面不存在。</div>'), "text/html")
        except Exception as exc:  # noqa: BLE001
            self.send_body(500, page(header() + '<div class="notice">服务器出错：%s</div>' % html.escape(str(exc))), "text/html")

    def log_message(self, fmt_, *args):
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt_ % args))



def lan_ip():
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.0.1", 80))
        ip = sock.getsockname()[0]
    except OSError:
        ip = ""
    finally:
        sock.close()
    if ip.startswith("127.") or ip.startswith("240."):
        return ""
    return ip


def main():
    p = argparse.ArgumentParser(description="ETF 查询网页（无需登录）")
    p.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0（同一局域网可访问；仅本机用 127.0.0.1）")
    p.add_argument("--port", type=int, default=8765, help="端口，默认 8765；被占用时自动尝试后面的端口")
    args = p.parse_args()
    if not os.path.exists(DB):
        sys.exit("找不到数据库: " + DB)
    httpd = None
    for port in range(args.port, args.port + 20):
        try:
            httpd = ThreadingHTTPServer((args.host, port), Handler)
            break
        except OSError:
            print("端口 %d 被占用，尝试 %d" % (port, port + 1), flush=True)
    if httpd is None:
        sys.exit("没有可用端口")
    bound_port = httpd.server_address[1]
    print("ETF 查询网页已启动: http://127.0.0.1:%d/" % bound_port, flush=True)
    if args.host in ("0.0.0.0", "::"):
        lan = lan_ip()
        if lan:
            print("手机请连同一 Wi-Fi，打开: http://%s:%d/" % (lan, bound_port), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
