#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全球 ETF 分类器
===============
输入一个 ETF 代码（如 QYLG / TSLY CN），调用 DeepSeek 的 Search / Fetch 接口检索
官方资料，由 deepseek-flash 按图中口径完成 7 个维度的分类，输出 JSON。

用法:
    python3 etf_classifier.py                 # 交互模式：反复输入 ETF 代码
    python3 etf_classifier.py QYLG            # 单次分类
    python3 etf_classifier.py "TSLY CN" QYLG  # 批量
    python3 etf_classifier.py --no-cache QYLG

环境变量:
    DEEPSEEK_API_KEY   必填（会自动尝试读取项目 .env 与 ~/.hermes/.env）
    DEEPSEEK_BASE_URL  默认 https://api.deepseek.com
    ETF_MODEL          默认 deepseek-flash
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import re
import sys
import time
from html import unescape
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "cache"
RESULTS_DIR = ROOT / "results"
EVIDENCE_DIR = ROOT / "evidence"

SCHEMA_VERSION = "2026-12-28.17"

# Bloomberg 交易所代码 → 实际交易所（避免把 CN 当中国、NL 当荷兰等）
BLOOMBERG_MARKETS = {
    "US": "United States (NYSE / Nasdaq / Cboe BZX / NYSE Arca)",
    "CN": "Canada (Toronto Stock Exchange TSX / TSXV / Cboe Canada)",
    "KS": "South Korea (Korea Exchange KRX)",
    "TT": "Taiwan (TWSE / TPEx)",
    "JP": "Japan (Tokyo Stock Exchange TSE)",
    "HK": "Hong Kong (HKEX)",
    "LN": "United Kingdom (London Stock Exchange LSE)",
    "NA": "Netherlands (Euronext Amsterdam)",
    "NL": "Nigeria (Nigerian Exchange NGX, Lagos)",
    "SW": "Switzerland (SIX Swiss Exchange)",
    "AU": "Australia (Australian Securities Exchange ASX)",
    "CH": "China (Shanghai / Shenzhen Stock Exchange)",
    "BE": "Berlin Stock Exchange (Germany)",
    "DU": "Dusseldorf Stock Exchange (Germany)",
    "F": "Frankfurt Stock Exchange (Germany)",
    "MI": "Italy (Borsa Italiana, Milan)",
    "MU": "Munich Stock Exchange (Germany)",
    "PA": "France (Euronext Paris)",
    "MX": "Mexico (Mexican Stock Exchange)",
    "HM": "Hamburg Stock Exchange (Germany)",
    "NS": "India (National Stock Exchange of India)",
    "CO": "Denmark (Nasdaq Copenhagen)",
    "VI": "Austria (Vienna Stock Exchange)",
    "SG": "Stuttgart Stock Exchange (Germany)",
    "SN": "Chile (Santiago Stock Exchange)",
    "BO": "India (BSE, Bombay Stock Exchange)",
    "TA": "Israel (Tel Aviv Stock Exchange)",
    "JO": "South Africa (Johannesburg Stock Exchange)",
    "AQ": "United Kingdom (Aquis Exchange)",
    "SA": "Brazil (B3)",
    "JK": "Indonesia (Indonesia Stock Exchange)",
    "SI": "Singapore (Singapore Exchange)",
    "NZ": "New Zealand (New Zealand Exchange)",
    "ME": "Russia (Moscow Exchange)",
    "KL": "Malaysia (Bursa Malaysia)",
    "BK": "Thailand (Stock Exchange of Thailand)",
    "IS": "Turkey (Borsa Istanbul)",
    "WA": "Poland (Warsaw Stock Exchange)",
    "ST": "Sweden (Nasdaq Stockholm)",
    "BD": "Hungary (Budapest Stock Exchange)",
    "LS": "Portugal (Euronext Lisbon)",
    "OL": "Norway (Oslo Stock Exchange)",
    "SR": "Saudi Arabia (Saudi Exchange, Tadawul)",
    "IL": "United Kingdom (London Stock Exchange International Order Book)",
    "MC": "Spain (Madrid Stock Exchange)",
    "HA": "Hanover Stock Exchange (Germany)",
    "VS": "Lithuania (Nasdaq Vilnius)",
    "AT": "Greece (Athens Stock Exchange)",
    "BR": "Belgium (Euronext Brussels)",
    "QA": "Qatar (Qatar Stock Exchange)",
    "HE": "Finland (Nasdaq Helsinki)",
    "IC": "Iceland (Nasdaq Iceland)",
    "IR": "Ireland (Euronext Dublin)",
    "PR": "Czech Republic (Prague Stock Exchange)",
    "GY": "Germany (Xetra / Deutsche Börse)",
}   # 每次改 schema/prompt 递增，交互启动时会打印
DEFAULT_MODEL = "deepseek-flash"


def get_model() -> str:
    """运行时读取 ETF_MODEL，确保项目 .env 在 load_env() 之后生效。"""
    return os.environ.get("ETF_MODEL", DEFAULT_MODEL)
MAX_SEARCHES = 6          # 每只 ETF 搜索预算
MAX_FETCHES = 6           # 每只 ETF 抓取预算
MAX_STEPS = 16            # 工具循环最大轮数
HOLDINGS_LIMIT = 50       # 持仓明细默认/最大条数（完整持仓默认显示前50只）
SEARCH_COUNT = 6
FETCH_MAX_CHARS = 12000
SUMMARY_MAX_CHARS = 900

# ---------------------------------------------------------------- 分类枚举（与图中口径一致）
UNDERLYING_TYPES = ["Single Stock", "Non-Index Basket", "Index", "FOF", "Commodity", "Bond", "Mixed"]
NON_INDEX_SUBTYPES = ["Factor Based", "Sector Based", "Thematic Based", "Fundamental Selection",
                      "Broad Basket", "Other", "Unknown"]
INDEX_SUBTYPES = ["Tracking Index", "Synthetic via Stocks"]
COMMODITY_SUBTYPES = ["Precious Metals", "Crude Oil", "Crypto", "Broad Commodity"]
HOLDING_CATEGORIES = ["Stocks", "ETF", "Option", "Future", "Bond", "Commodity", "Swap"]
ASSET_CLASS_ITEMS = ["Equities", "Fixed Income", "Commodities", "Cash"]
ASSET_CLASSES = ASSET_CLASS_ITEMS + ["Mixed"]
MANAGEMENT_METHODS = ["Passive", "Active-Systematic", "Active-Discretionary"]
MANAGEMENT_TYPES = ["Passive", "Active", "Unknown"]
DECISION_METHODS = ["Systematic", "Discretionary", "Unknown", "N/A"]
STRATEGIES = ["Covered Call", "Buffer", "Defined Outcome", "Leveraged", "Inverse", "Income",
              "Thematic", "Factor", "Active", "Other", "None", "Unknown"]
DIRECTIONS = ["Long", "Inverse", "N/A"]
REPLICATION_METHODS = ["Physical", "Synthetic", "Mixed", "Unknown"]
RESET_FREQUENCIES = ["Daily", "Monthly", "Quarterly", "None", "Unknown"]
NON_ETF_TYPES = ["common stock", "preferred stock", "bond", "convertible bond", "warrant",
                 "future", "fund(非ETF)", "other", "unknown"]
OTHER_LISTING_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,19}\.[A-Z]{1,4}$")

# Bloomberg 市场后缀 → 交易所关键字（用于校验模型给出的 exchange 与输入市场一致）
MARKET_EXCHANGE_PATTERNS = {
    "US": r"(nyse|nasdaq|cboe|arca|bzx|united states)",
    "CN": r"(tsx|toronto|cboe canada|tsxv|canada)",
    "KS": r"(krx|korea|kospi|kosdaq)",
    "TT": r"(taiwan|twse|tpex)",
    "JP": r"(tokyo|tse|jpx|japan)",
    "HK": r"(hkex|hong kong|sehk)",
    "LN": r"(london|lse|united kingdom)",
    "NA": r"(amsterdam|euronext)",
    "NL": r"(nigeria|ngx|lagos)",
    "SW": r"(six|swiss|switzerland)",
    "AU": r"(asx|australia)",
    "CH": r"(shanghai|shenzhen|china|sse|szse)",
    "BE": r"(berlin|germany|deutsche\s*b[oö]rse|xetra)",
    "DU": r"(d[uü]sseldorf|germany|deutsche\s*b[oö]rse|xetra)",
    "F": r"(frankfurt|germany|deutsche\s*b[oö]rse|xetra)",
    "MI": r"(borsa italiana|milan|milano|italy|italia)",
    "MU": r"(munich|m[uü]nchen|germany|deutsche\s*b[oö]rse|xetra)",
    "PA": r"(paris|euronext|france)",
    "MX": r"(mexic|bmv|bolsa mexicana)",
    "HM": r"(hamburg|germany|deutsche\s*b[oö]rse|xetra)",
    "NS": r"(nse|national stock exchange|india)",
    "CO": r"(copenhagen|denmark|nasdaq)",
    "VI": r"(vienna|wien|austria|wiener)",
    "SG": r"(stuttgart|germany|deutsche\s*b[oö]rse|xetra)",
    "SN": r"(santiago|chile)",
    "BO": r"(bse|bombay|mumbai|india)",
    "TA": r"(tel aviv|israel|tase)",
    "JO": r"(johannesburg|south africa|jse)",
    "AQ": r"(aquis|london|united kingdom)",
    "SA": r"(b3|brazil|brasil|bovespa)",
    "JK": r"(indonesia|jakarta|idx)",
    "SI": r"(singapore|sgx)",
    "NZ": r"(new zealand|nzx)",
    "ME": r"(moscow|moex|russia)",
    "KL": r"(malaysia|bursa)",
    "BK": r"(thailand|thai|set)",
    "IS": r"(istanbul|turkey|t[uü]rkiye|bist)",
    "WA": r"(warsaw|poland|gpw)",
    "ST": r"(stockholm|sweden|nasdaq)",
    "BD": r"(budapest|hungary)",
    "LS": r"(lisbon|portugal|euronext)",
    "OL": r"(oslo|norway|euronext)",
    "SR": r"(saudi|tadawul)",
    "IL": r"(london|lse|international order book|iob|united kingdom)",
    "MC": r"(madrid|spain|bme)",
    "HA": r"(hanover|hannover|germany|deutsche\s*b[oö]rse|xetra)",
    "VS": r"(vilnius|lithuania|nasdaq)",
    "AT": r"(athens|greece)",
    "BR": r"(brussels|belgium|euronext)",
    "QA": r"(qatar)",
    "HE": r"(helsinki|finland|nasdaq)",
    "IC": r"(iceland|reykjavik|nasdaq)",
    "IR": r"(dublin|ireland|euronext)",
    "PR": r"(prague|czech)",
    "GY": r"(xetra|deutsche\s*b[oö]rse|germany|frankfurt)",
}
# 市场后缀 → ISIN 国家前缀
MARKET_ISIN_PREFIX = {"US": "US", "CN": "CA", "KS": "KR", "TT": "TW", "JP": "JP",
                      "HK": "HK", "LN": "GB", "NA": "NL", "NL": "NG", "SW": "CH",
                      "AU": "AU", "CH": "CN"}
# 每个市场给出规范交易所全名（给模型逐字选项；校验前把只写市场代码的 exchange 自动补全）
MARKET_EXCHANGE_CANON = {
    "US": "NYSE Arca / Nasdaq / Cboe BZX (United States)",
    "CN": "Toronto Stock Exchange (TSX) / Cboe Canada",
    "KS": "Korea Exchange (KRX)",
    "TT": "Taiwan Stock Exchange (TWSE) / TPEx",
    "JP": "Tokyo Stock Exchange (TSE)",
    "HK": "Hong Kong Stock Exchange (HKEX)",
    "LN": "London Stock Exchange (LSE)",
    "NA": "Euronext Amsterdam",
    "NL": "Nigerian Exchange (NGX)",
    "SW": "SIX Swiss Exchange",
    "AU": "Australian Securities Exchange (ASX)",
    "CH": "Shanghai / Shenzhen Stock Exchange",
    "BE": "Berlin Stock Exchange",
    "DU": "Dusseldorf Stock Exchange",
    "F": "Frankfurt Stock Exchange",
    "MI": "Borsa Italiana",
    "MU": "Munich Stock Exchange",
    "PA": "Euronext Paris",
    "MX": "Mexican Stock Exchange",
    "HM": "Hamburg Stock Exchange",
    "NS": "National Stock Exchange of India",
    "CO": "Nasdaq Copenhagen",
    "VI": "Vienna Stock Exchange",
    "SG": "Stuttgart Stock Exchange",
    "SN": "Santiago Stock Exchange",
    "BO": "BSE (Bombay Stock Exchange)",
    "TA": "Tel Aviv Stock Exchange",
    "JO": "Johannesburg Stock Exchange",
    "AQ": "Aquis Exchange",
    "SA": "B3 (Brasil Bolsa Balcao)",
    "JK": "Indonesia Stock Exchange",
    "SI": "Singapore Exchange",
    "NZ": "New Zealand Exchange",
    "ME": "Moscow Exchange",
    "KL": "Bursa Malaysia",
    "BK": "Stock Exchange of Thailand",
    "IS": "Borsa Istanbul",
    "WA": "Warsaw Stock Exchange",
    "ST": "Nasdaq Stockholm",
    "BD": "Budapest Stock Exchange",
    "LS": "Euronext Lisbon",
    "OL": "Oslo Stock Exchange",
    "SR": "Saudi Exchange (Tadawul)",
    "IL": "London Stock Exchange International Order Book",
    "MC": "Madrid Stock Exchange",
    "HA": "Hanover Stock Exchange",
    "VS": "Nasdaq Vilnius",
    "AT": "Athens Stock Exchange",
    "BR": "Euronext Brussels",
    "QA": "Qatar Stock Exchange",
    "HE": "Nasdaq Helsinki",
    "IC": "Nasdaq Iceland",
    "IR": "Euronext Dublin",
    "PR": "Prague Stock Exchange",
    "GY": "Xetra (Deutsche Börse)",
}

DIMENSION_KEYS = [
    "underlying_type",
    "underlying_subtype",
    "tracking_target",
    "underlying_detail",
    "holding_categories",
    "asset_class",
    "management_method",
]

# ---------------------------------------------------------------- 提示词
SYSTEM_PROMPT = """你是「全球 ETF 分类研究员」。你可以调用工具 web_search（联网搜索）和 fetch_url（抓取网页正文）。

【任务】对用户给出的 ETF，检索公开资料，输出 7 个维度的分类结果，以及管理方式、策略属性、产品网页 URL（product_url）与最新持仓明细（holdings，最多前 50 条）等辅助字段。

【硬性规则】
1. 只依据工具返回的内容作答，禁止凭训练记忆编造。必须先实际调用 web_search（≥1 次）与 fetch_url（≥1 次）才能作答。
2. 每个分类字段都要在 evidence 中有对应 url 与**原文引文**：从抓取到的正文/搜索结果中逐字摘录 10~200 字符（不得改写、不要加省略号、不要合并多处）。
3. 先确认标的身份与类型：必须是交易所上市交易的 ETF/ETP（投资信托/基金）。命中普通股、债券、商品期货等非 ETF 标的时，禁止输出分类，改为只输出：
   {"is_etf": false, "instrument_type": "common stock|preferred stock|bond|convertible bond|warrant|future|fund(非ETF)|other|unknown", "ticker": "...", "name": "...", "exchange": "...", "isin": "...", "reason": "为何判定不是 ETF", "other_listings": [{"ticker": "0068M0.KS", "exchange": "Korea Exchange (KRX)", "name": "KODEX ...", "isin": "KR70068M0007"}], "evidence": [{"field": "instrument_type", "url": "...", "quote": "..."}, {"field": "other_listings", "url": "...", "quote": "..."}]}
   确认是 ETF 时，在最终 JSON 顶层加 "is_etf": true。若交易所没有该代码的 ETF 记录，也要查清该代码在该市场实际是什么工具（普通股/债务证券含可换股债券/权证/期货等，交易所证券列表、债务证券页、权证页都要看），instrument_type 要具体，不要只写 unknown。
   **other_listings（非 ETF 输出时必填，没有其他市场线索就给 []）**：如果该代码在当前查询市场查不到，但你在其他市场找到了同一只基金/同一证券，把其他市场的上市代码列出来：ticker 用「基础代码.交易所后缀」写法（Yahoo Finance 后缀：韩国 KRX=.KS、KOSDAQ=.KQ、台湾 TWSE=.TW / TPEx=.TWO、日本 TSE=.T、香港 HKEX=.HK、加拿大 TSX=.TO / TSXV=.V / Cboe Canada=.NE、英国 LSE=.L、澳洲 ASX=.AX、上海=.SS、深圳=.SZ、Xetra=.DE、法兰克福=.F、巴黎=.PA、阿姆斯特丹=.AS、米兰=.MI、瑞士 SIX=.SW）；每项给 ticker、exchange、name、isin（未知填 null），必须来自本轮检索/抓取到的官方来源，并在 evidence 中至少加一条 field="other_listings" 的原文引文。**不得凭记忆或猜测填写**；没有任何其他市场线索时填 []。注意：即使找到了其他市场代码，is_etf 仍按输入市场的结论填 false，ticker 仍填输入的代码，不得改判或替换 ticker。
4. 代码与市场必须严格一致：ticker 必须与输入完全一致（不得改写或换标的）；exchange 必须属于用户给出的交易所代码对应的市场（例如 CN=加拿大 TSX/TSXV/Cboe Canada，NL=尼日利亚 NGX，NA=荷兰 Euronext Amsterdam，SW=瑞士 SIX，KS=韩国 KRX，TT=台湾 TWSE/TPEx，JP=东京 TSE，HK=港交所，LN=伦敦 LSE，AU=澳洲 ASX，US=美国）。在该市场查不到就在 missing_reason 说明，**不得改判到其他国家的同名标的**（其他市场上市代码只能写进 other_listings，不能改 ticker/is_etf）。
5. 来源优先级：① 招募说明书 prospectus / 基金合同 ② 发行商官网产品页与 fact sheet ③ 交易所/监管文件 ④ ETF.com、justETF、Morningstar、Yahoo 仅作线索，必须回到 ①-③ 确认。搜索摘要不能直接当结论。ISIN 必须来自交易所/监管/发行商官方文件（且国别前缀与市场一致），无法确认就填 null。**中期/年度报告的持仓（INVESTMENT PORTFOLIO / Schedule of Investments / Portfolio of Investments）通常在 PDF 中后部（常见第 10 页以后），PDF 抓取正文会被截断：若工具返回提示正文已截断，必须核对报告后部的 Listed futures contracts / Listed options / Listed investment funds / Swaps 等行项目（可搜索报告全文或换抓含持仓表的页面/文件），不能只依据 Top 10 Holdings 或报告前部文字就判定没有 Future/Option/ETF；抓取结果里的持仓段落摘录也要读完再下结论。**
6. 先构造 2-4 个查询，最多 5 次搜索 + 4 次抓取；仍无法确认则填 UNKNOWN 并在 missing_reason 说明。
7. 枚举值必须逐字一致（大小写一致），不得自造。
8. tracking_target 只记录该 ETF **100% 追踪**的目标；不是 100% 追踪任何目标时填 "None"，即使 underlying_type 是 Index 也一样。underlying_type=Index 时，参考/标的指数或资产描述必须写在 underlying_detail，而不是因为是 Index 就写进 tracking_target。非 Index / 非 Mixed 类的 tracking_target 填 "None"。Bond / Commodity / Mixed 的各组成部分在 underlying_detail 中用 "+" 连接。
9. Mixed 类必须给出 mixed_tags（至少 2 个**互不相同**的 underlying_type，不能重复、不能含 "Mixed"）；反之 mixed_tags 非空时 underlying_type 必须是 Mixed。若资产同时包含不同 asset class（如债券+股票+商品），asset_class 填 Mixed，并在 asset_classes 中列出实际混合的大类（Equities/Fixed Income/Commodities/Cash 中至少 2 个，互不重复），以最新持仓表/年度报告为准；非 Mixed 时 asset_classes 填 [asset_class]。
10. 输出前自检：asset_class 与 underlying_type 不矛盾；holding_categories 与最新持仓表一致；每个枚举值都有 evidence；所有引文 ≤200 字符。
11. **product_url（必填）**：发行商官网该 ETF 的产品主页 URL（不是 PDF、新闻、第三方数据库如 ETF.com/Morningstar/Yahoo/justETF）；必须是你本轮 web_search 结果或 fetch_url 抓取过的 URL；找不到官方产品页时填 null 并在 missing_reason 说明。
12. **holdings（最新持仓明细）**：从官方最新持仓来源取权重最高的前 50 条（按权重降序）。来源优先级：官方 holdings CSV/JSON 下载文件（如 latest-holdings.csv / holdings.json / full holdings export）> 官方完整持仓网页/表格 > 中期/年度报告 SOI/N-PORT > 基金页面 Top Holdings 表。每项字段：{"rank": 序号从 1 开始, "name": 官方持仓名称, "ticker": 代码/CUSIP/ISIN 或 null（来源没给代码就 null，不要自己猜）, "asset_class": 来源给出的资产类别（如 Equity / Fixed Income / Money Market / Cash / Derivative / Commodity / Other；来源没有该列就填 null，不要自己推断；若来源是 N-PORT，可按 assetCat 填写：EC→Equity、DBT→Fixed Income、STIV→Cash、DO/DE→Derivative、RA→Other）, "weight": 占净值百分比数值（如 4.25，不带 % 号；必须抄来源表中给出的权重/占比列，**不要自己用市值÷净值计算**；空头/衍生品负债可为负数，杠杆基金总敞口可 >100；来源没给权重就 null）}。**不得编造任何一行**，只抄你实际抓取/搜索到的持仓行；来源只公布 Top 10/20 就按实际条数返回（不要凑满 50），并在 holdings.note 注明 "Top 10 only" 等覆盖范围。holdings 对象还需：source_url（实际抓取/搜索结果中的持仓表或下载文件 URL）、as_of（持仓日期 YYYY-MM-DD 或 null，与 strategy.holdings_as_of 保持一致）、total（来源公布的持仓总只数，不清楚填 null）、note（可选，覆盖范围说明，如 "Top 50 of 13,503"）。产品主页通常只显示 Top 10；优先寻找并抓取官方 holdings CSV/JSON/Excel/PDF 下载链接（可先搜索 "<issuer / fund name> holdings csv" 或查看页面 "Download holdings" 链接）。抓取 CSV 时只输出前 50 行，不要输出全部行。**holdings 的所有行必须来自你本轮实际 fetch_url 抓取到的正文——不能仅凭搜索结果摘要（snippet）拼出行，也不能使用 longbridge、edgar-online、moneyDJ 等第三方镜像/快照；holdings.source_url 必须是你实际抓过的 URL。美国上市基金优先找 SEC EDGAR **最新 reportDate** 的 N-PORT-P：必须抓该 filing 归档目录下的 primary_doc.xml（XML）才有逐行 pctVal 权重（HTML exhibit 如 PIE...htm 只有分类小计，不能当每行权重）；搜索时用 "NPORT-P primary_doc.xml <fund name> 2026" 或在 SEC EDGAR 找该基金 series 的最新 filing，对照 reportDate 取最新一季，不要停在过时半年报；若找不到最新，按实际 as_of 如实记录并写 note。其次官方 daily holdings CSV/PDF。**
13. evidence 中必须**分别**包含 field="product_url"（出自官方产品页，如页面标题）与 field="holdings"（出自持仓表/下载文件，如表头或第一行持仓，逐字 10~200 字符）的引文条目；其中 field="holdings" 的 url 必须与 holdings.source_url 相同（同一条持仓文件/页面）。
14. 最后一条回复只输出一个合法 JSON 对象，不要 markdown 代码块，不要解释文字。

【7 个维度】
1) underlying_type（7 类，必填）：
   - Single Stock：仅以个股为 Underlying，不含用个股合成 Index 的部分；underlying_detail 必须写**正确的官方股票代码**（例：TSLA、AMZN、000660），且该代码必须出现在检索/抓取到的来源中。
   - Non-Index Basket：多只个股构成但不属于指数、且具共通特征；underlying_subtype 取自：Factor Based（因子/参数）/ Sector Based（行业）/ Thematic Based（主题）/ Fundamental Selection（主动基本面选股）/ Broad Basket（宽泛组合）/ Other / Unknown。
   - Index：以指数为标的；参考/标的指数名记录在 underlying_detail（有目标指数则 underlying_subtype=Tracking Index，用个股合成指数则 underlying_subtype=Synthetic via Stocks，例：Cboe Nasdaq-100 Half BuyWrite V2 Index）。只有该 ETF 100% 追踪该指数时，才把指数名同时写入 tracking_target；否则 tracking_target 填 "None"。Index 的 subtype 只能是 Tracking Index 或 Synthetic via Stocks。
   - FOF：持有**两只及以上** ETF/基金。只持有 1 只 ETF 的基金**不是 FOF**：按其穿透后的标的归类（例：2865 JP 持有 QYLD 一只 → underlying_type=Index，underlying_detail=Cboe NASDAQ-100 BuyWrite V2 Index（日元换算）；tracking_target 只在该基金 100% 追踪该指数时才填这个指数名，否则填 "None"。holding_categories 保留 ETF，underlying_components 记录 QYLD 的穿透关系）。
   - Commodity：追踪商品（虚拟货币也算商品）；subtype 只能取 Precious Metals / Crude Oil / Crypto / Broad Commodity。
   - Bond：直接记录对应债券名称，混合部分按各自规则记录后用 "+" 连接（例：Ether+U.S. Treasury securities）。
   - Mixed：Multi-Asset/Mixed，用上述类型叠加标记；如一部分 ETF 一部分个股（指数增强）→ mixed_tags=["Index","Single Stock"]。
2) underlying_subtype：见上；与 underlying_type 不匹配的组合非法；不适用时填 ""。
3) tracking_target：该 ETF **100% 追踪**的目标（例：VOO 100% 追踪 S&P 500 → "S&P 500 Index"）。若该 ETF 不是 100% 追踪某个目标（例如备兑开仓/covered call、缓冲、收益增强等策略使收益偏离参考指数，或主动管理），填 "None"，即使 underlying_type=Index、即使它参考某个指数也一样；此时参考/标的指数写在 underlying_detail。非 Index / 非 Mixed 类填 "None"。
4) underlying_detail：**必须穿透到底层最终标的**；underlying_type=Index 时必须写出参考/标的指数或资产描述，不能填 "None"。每部分按各自规则记录后用 "+" 连接（例：S&P 500 Index+3-month US Treasury Bills）。持有 ETF/ETN/ETP（FOF/Mixed）时逐只穿透：指数→指数名（SPY→S&P 500 Index）；债券→类别/名称（IUSB→U.S. dollar-denominated bonds，GOVT→U.S. Treasury securities）；商品→品种（Gold Trust→gold）；主动/因子型 ETF 无指数→按 Non-Index Basket 记共同特征（DYNF→U.S. Equity Factor Rotation Basket）。禁止只写 "portfolio of ETFs" 或只列代码。期权等叠加层写到 holding_categories，不在 detail 里占位。同时在 underlying_components 列出每只被穿透的 ETF/基金（via=ETF 代码或名称，type=其所属类型，detail=穿透后的标的）；FOF 必须有 ≥2 个不同 via；直接标的（Index / Single Stock 等）填 []。
5) holding_categories（多选，实现方式）：只记录**实际使用**的持仓工具；招募书里的 "most commonly invests in ..."、"may invest in ..." 只是许可/概括，不能作为证据；必须以最新 Schedule of Investments / 年度报告 / N-PORT 或明确的 replication method 为准。**货币市场基金 / 货币市场 ETF（Money Market Fund / Money Market ETF，例如 CSOP HKD Money Market ETF、各类流动性基金）属于现金管理工具，归入 Cash，不计入 holding_categories（不记 ETF/Stocks/Bond），也不写入 underlying_components。** **网页脚注/风险披露模板文字（如 "The assets held in the Cash Collateral and Margin accounts are equal to the aggregated unrealized gain/loss of the futures contracts held by the Fund"、"may invest in futures"、"most commonly invests"）只是泛述或模板，不构成实际持有 Future/Option/Swap 的证据——必须有具体持仓行（如 N-PORT 的 futrDeriv/derivativeInfo，或 SOI 的 "HSCEI FUTURES 30 July 2026 4,422 ..." 这种带合约名/数量/权重的行）才能写进 holding_categories。** 中期/年度报告的持仓表在 PDF 后部（INVESTMENT PORTFOLIO / Schedule of Investments）：除股票外，要逐项检查 Listed futures contracts / Listed options / Listed investment funds / Swaps 等行，有实际持仓就要写进 holding_categories；不能只看 Top 10 股票。可选值：Stocks / ETF / Option / Future / Bond / Commodity / Swap。
6) asset_class：Equities / Fixed Income / Commodities / Cash（现金/货币市场为主或主要抵押品）/ Mixed。
7) management_method：三选一，必须逐字使用以下之一：Passive / Active-Systematic / Active-Discretionary。
   - Passive：被动管理，跟踪指数或按既定规则复制标的，不做主动选择（例：VOO 跟踪 S&P 500）。
   - Active-Systematic：主动管理，但决策由系统化/规则化的方法做出。按规则执行的动态备兑开仓（dynamic covered call option writing program）、规则化的期权叠加等属于主动管理，应填 Active-Systematic，而不是因为"规则化"就填 Passive。
   - Active-Discretionary：主动管理，由基金经理自行裁量决策。
   不要输出旧取值 Systematic / Active / Discretionary / UNKNOWN。

【辅助字段】
- management_type：Passive（跟踪指数或规则化、不主动选股）/ Active（经理主动决策）/ Unknown。
- decision_method：Systematic / Discretionary / Unknown / N/A。
  这两个是辅助字段，不能反过来决定 management_method。management_method 以第 7) 条三选一为准：即使 management_type 写成 Passive、decision_method 写成 Systematic，只要该 ETF 实际是规则化的主动管理（如动态备兑开仓），management_method 仍应填 Active-Systematic。
- strategy 对象（产品策略属性，全部必填）：
  {"strategy": "Covered Call|Buffer|Defined Outcome|Leveraged|Inverse|Income|Thematic|Factor|Active|Other|None|Unknown",
   "leverage": "1x|2x|3x|-1x|-3x 等（无杠杆填 1x）",
   "direction": "Long|Inverse|N/A",
   "replication_method": "Physical|Synthetic|Mixed|Unknown",
   "currency_hedged": true|false|null,
   "reset_frequency": "Daily|Monthly|Quarterly|None|Unknown",
   "holdings_as_of": "YYYY-MM-DD 或 null（取自最新持仓表/报告日期）",
   "exposure_region": "US|Japan|Korea|Taiwan|HongKong|Canada|China|Europe|Global|其他（简短英文）"}

【输出 schema（最终回复只输出该 JSON）】
{
  "ticker": "string",
  "exchange": "string",
  "name": "string",
  "isin": "string|null",
  "issuer": "string|null",
  "product_url": "https://... 或 null",
  "holdings": {
    "as_of": "YYYY-MM-DD|null",
    "source_url": "https://...（持仓表/下载文件 URL）",
    "total": 13503,
    "items": [{"rank": 1, "name": "string", "ticker": "string|null", "asset_class": "Equity|Fixed Income|Money Market|Cash|Derivative|Commodity|Other|null", "weight": 4.25}],
    "note": "Top 50 of 13,503"
  },
  "dimensions": {
    "underlying_type": "Single Stock|Non-Index Basket|Index|FOF|Commodity|Bond|Mixed",
    "underlying_subtype": "Factor Based|Sector Based|Thematic Based|Fundamental Selection|Broad Basket|Other|Unknown|Tracking Index|Synthetic via Stocks|Precious Metals|Crude Oil|Crypto|Broad Commodity|",
    "tracking_target": "string",
    "underlying_detail": "string",
    "underlying_components": [{"via": "SPY", "type": "Index|Non-Index Basket|Bond|Single Stock|Commodity", "detail": "S&P 500 Index"}],
    "holding_categories": ["Stocks|ETF|Option|Future|Bond|Commodity|Swap"],
    "asset_class": "Equities|Fixed Income|Commodities|Cash|Mixed",
    "asset_classes": ["Equities|Fixed Income|Commodities|Cash"],
    "management_method": "Passive|Active-Systematic|Active-Discretionary",
    "management_type": "Passive|Active|Unknown",
    "decision_method": "Systematic|Discretionary|Unknown|N/A",
    "mixed_tags": []
  },
  "strategy": {
    "strategy": "Covered Call|Buffer|Defined Outcome|Leveraged|Inverse|Income|Thematic|Factor|Active|Other|None|Unknown",
    "leverage": "1x",
    "direction": "Long|Inverse|N/A",
    "replication_method": "Physical|Synthetic|Mixed|Unknown",
    "currency_hedged": true,
    "reset_frequency": "Daily|Monthly|Quarterly|None|Unknown",
    "holdings_as_of": "YYYY-MM-DD|null",
    "exposure_region": "US"
  },
  "evidence": [{"field": "string", "url": "string", "quote": "string"}],
  "confidence": 0.0,
  "missing_reason": null
}"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索网页，用于定位 ETF 招募说明书、发行商产品页、事实表、交易所文件。支持 site: 与引号。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索词，支持 site: 与 \"精确短语\""},
                    "count": {"type": "integer", "default": SEARCH_COUNT, "minimum": 1, "maximum": 10},
                    "site": {"type": "string", "description": "可选：限定站点，如 globalxetfs.com"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "抓取指定 URL 的网页正文（Markdown），用于打开官方招募说明书 / fact sheet 确认分类细节。",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
]

# ---------------------------------------------------------------- 环境与缓存
def load_env() -> None:
    for p in (ROOT / ".env", Path.home() / ".hermes" / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def api_base() -> str:
    return os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")


def api_headers() -> dict:
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        sys.exit("缺少 DEEPSEEK_API_KEY（请写入项目 .env 或 ~/.hermes/.env）")
    return {"Authorization": "Bearer " + key, "Content-Type": "application/json"}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def cache_key(prefix: str, payload: dict) -> Path:
    h = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    return CACHE_DIR / prefix / f"{h}.json"


def cache_read(path: Path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def atomic_write_text(path: Path, text: str) -> None:
    """先写临时文件再 os.replace，避免中断留下半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def evidence_path(key: str) -> Path:
    return EVIDENCE_DIR / f"{key}.json"


def save_evidence(key: str, evidence: list, meta: dict | None = None) -> None:
    """完整证据另存到 evidence/<KEY>.json（结果 JSON 不再内嵌 evidence）。"""
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    obj = {"key": key, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "evidence": evidence}
    if meta:
        obj["meta"] = meta
    atomic_write_text(evidence_path(key), json.dumps(obj, ensure_ascii=False, indent=2))


def cache_write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


HOLDING_SECTION_PATTERNS = [
    r"Listed\s+futures\s+contracts", r"Listed\s+options", r"Listed\s+investment\s+funds",
    r"futures\s+contracts", r"written\s+call", r"swaps?\b",
    r"Schedule\s+of\s+Investments", r"Portfolio\s+of\s+Investments", r"Consolidated\s+Schedule",
    r"INVESTMENT\s+PORTFOLIO", r"持有投資|投資組合|投資明細|期货合约|期貨合約|投资组合",
]

MONEY_MARKET_RE = re.compile(r"money\s*market|货币市场|貨幣市場|貨幣基金|货币基金", re.I)
THIRD_PARTY_PRODUCT_URL_RE = re.compile(
    r"(?:^|//|\.)(?:yahoo|morningstar|etf\.com|justetf|tradingview|bloomberg|reuters|marketwatch|"
    r"stockanalysis|zacks|wsj|barchart|investing\.com|google\.|bing\.|fool\.com|seekingalpha)", re.I)
GENERIC_FUTURE_NOTE_RE = re.compile(
    r"cash\s+collateral\s+and\s+margin|futures?\s+contracts?\s+held\s+by\s+the\s+fund|"
    r"may\s+invest\s+in\s+futures?|most\s+commonly\s+invests", re.I)
CONCRETE_FUTURE_RE = re.compile(
    r"(?is)\bfutures?\b[^\n]{0,90}?(?:20\d{2}|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{0,4}\b|"
    r"\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|"
    r"\d+\s*(?:contracts?|张|手)|notional)", re.I)


def _looks_like_csv(content: str) -> bool:
    head = (content or "")[:5000]
    return head.count("<") < 30 and head.count(",") >= 30 and head.count("\n") >= 8


def _model_excerpt(content: str) -> tuple[str, bool]:
    """给模型看的正文：超 FETCH_MAX_CHARS 时保留开头并按优先级摘录持仓/行项目段落；CSV 持仓文件保留前 20000 字符（表头+约前50行）。"""
    if _looks_like_csv(content):
        limit = max(FETCH_MAX_CHARS, 20000)
        return content[:limit], len(content) > limit
    if len(content) <= FETCH_MAX_CHARS:
        return content, False
    head = content[:5000]
    budget = FETCH_MAX_CHARS - len(head) - 500
    spans: list[tuple[int, int]] = []
    chunks: list[str] = []
    used = 0
    for pat in HOLDING_SECTION_PATTERNS:
        cnt = 0
        for m in re.finditer(pat, content, re.I):
            a, b = max(0, m.start() - 300), min(len(content), m.start() + 1100)
            if any(a < y and b > x for x, y in spans):
                continue
            piece = content[a:b]
            if used + len(piece) > budget:
                piece = piece[: max(0, budget - used)]
            if piece:
                spans.append((a, a + len(piece)))
                chunks.append(piece)
                used += len(piece)
                cnt += 1
            if used >= budget or cnt >= 3:
                break
        if used >= budget:
            break
    extra = "\n".join(chunks)
    note = (f"\n\n[...正文共 {len(content)} 字符，已截断（仅前 {FETCH_MAX_CHARS} 字符给模型）；"
            f"以下按优先级摘录含持仓/行项目关键词的段落；如仍缺持仓信息，请再检索或抓取报告后部的持仓页...]\n")
    return (head + note + extra)[:FETCH_MAX_CHARS], True


def _fetch_model_view(d: dict) -> dict:
    """缓存里存完整正文；返回给模型的是受限视图（截断+持仓段落摘录）。"""
    out = {k: v for k, v in d.items() if k != "content"}
    content = d.get("content") or ""
    view, truncated = _model_excerpt(content)
    out["content"] = view
    if truncated:
        out["truncated"] = True
        out["content_len"] = d.get("content_len") or len(content)
        if _looks_like_csv(content):
            out["note"] = ("CSV 持仓文件仅显示前 20000 字符（通常含表头与权重最高的前约 50 行）；"
                           "只需输出前 50 条持仓，不要输出全部行。")
        else:
            out["note"] = ("正文超出 12000 字符已截断；中期/年度报告的持仓表通常在 PDF 后部，"
                           "已优先附上关键词段落；若仍不足请搜索或抓取报告持仓页。")
    return out


def local_fetch(url: str) -> dict:
    """本地回退抓取：DeepSeek /v1/tools/fetch 对部分站点 404 时用它拿正文（HTML/PDF）。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,ja;q=0.8,zh-CN;q=0.7",
    }
    try:
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code != 200:
            return {"error": f"local HTTP {r.status_code}"}
        ctype = (r.headers.get("content-type") or "").lower()
        if "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf"):
            try:
                from pypdf import PdfReader
            except ImportError:
                return {"error": "local pdf: pypdf 未安装"}
            reader = PdfReader(io.BytesIO(r.content))
            text = "\n".join((pg.extract_text() or "") for pg in reader.pages[:40])
            title = ""
        else:
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding or "utf-8"
            raw = r.text
            m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
            title = unescape(re.sub(r"\s+", " ", m.group(1)).strip()) if m else ""
            txt = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
            txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>|</h[1-6]>", "\n", txt)
            txt = re.sub(r"<[^>]+>", " ", txt)
            txt = unescape(txt)
            txt = re.sub(r"[ \t\u00a0]+", " ", txt)
            txt = re.sub(r"\n\s*\n+", "\n", txt).strip()
            text = txt
        if not text.strip():
            return {"error": "local fetch empty content"}
        return {"url": url, "title": title, "content": text, "content_len": len(text),
                "truncated": len(text) > FETCH_MAX_CHARS, "fetched_by": "local"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"local fetch {type(e).__name__}: {e}"}


# ---------------------------------------------------------------- 工具实现（DeepSeek Search / Fetch API）
def _norm_seen_url(u) -> str:
    """检索/抓取结果中出现的 URL 归一化（必须与 _url_key 完全一致，才能用于校验 product_url / holdings.source_url）。"""
    x = str(u or "").strip()
    if not x:
        return ""
    x = x.split("#", 1)[0]
    if x.startswith("http://"):
        x = "https://" + x[7:]
    if "://" in x:
        scheme, rest = x.split("://", 1)
        host, _, path = rest.partition("/")
        x = f"{scheme}://{host.lower()}/{path}"
    return x.rstrip("/")


def _seen_key(u) -> str:
    """仅用于「URL 是否在本轮检索/抓取结果中出现」的宽匹配：忽略 www.、query、fragment、末尾斜杠。"""
    x = _norm_seen_url(u).split("?", 1)[0]
    if "://" in x:
        _, rest = x.split("://", 1)
        host, _, path = rest.partition("/")
        if host.startswith("www."):
            host = host[4:]
        x = f"{host}/{path}".rstrip("/")
    return x


class ToolRunner:
    def __init__(self, use_cache: bool = True):
        self.use_cache = use_cache
        self.searches = 0
        self.fetches = 0
        self.cache_searches = 0
        self.cache_fetches = 0
        self.corpus: list[str] = []
        self.fetch_sources: dict[str, str] = {}
        self.seen_urls: set[str] = set()
        self.fetched_urls: set[str] = set()

    def total_searches(self) -> int:
        return self.searches + self.cache_searches

    def total_fetches(self) -> int:
        return self.fetches + self.cache_fetches

    def web_search(self, query: str, count: int = SEARCH_COUNT, site: str = "") -> dict:
        if self.searches >= MAX_SEARCHES:
            return {"error": f"搜索预算已用尽（{MAX_SEARCHES} 次），请基于现有证据立即输出 JSON。"}
        if site:
            query = f"{query} site:{site}"
        count = max(1, min(int(count or SEARCH_COUNT), 10))
        payload = {"query": query, "count": count}
        cpath = cache_key("search", payload)
        cached = cache_read(cpath) if self.use_cache else None
        if cached is not None:
            log(f"  [search:cache] {query}")
            self.cache_searches += 1
            for r in cached.get("results", []):
                self.corpus.append(f"{r.get('title','')} {r.get('snippet','')} {r.get('summary','')}")
                if r.get("url"):
                    self.seen_urls.add(_norm_seen_url(r["url"]))
            return cached
        self.searches += 1
        log(f"  [search] {query}")
        r = requests.post(api_base() + "/v1/tools/search", headers=api_headers(), json=payload, timeout=45)
        if r.status_code != 200:
            return {"error": f"search HTTP {r.status_code}: {r.text[:200]}"}
        results = []
        for x in r.json().get("results", []):
            results.append({
                "title": x.get("title", ""),
                "url": x.get("url", ""),
                "date": x.get("date"),
                "authority": x.get("authority"),
                "snippet": (x.get("snippet") or "")[:300],
                "summary": (x.get("summary") or "")[:SUMMARY_MAX_CHARS],
            })
        for r in results:
            self.corpus.append(f"{r.get('title','')} {r.get('snippet','')} {r.get('summary','')}")
            if r.get("url"):
                self.seen_urls.add(_norm_seen_url(r["url"]))
        out = {"query": query, "results": results}
        if not results:
            out["note"] = "无结果，请换关键词或去掉 site 限制。"
        cache_write(cpath, out)
        return out

    def fetch_url(self, url: str) -> dict:
        if self.fetches >= MAX_FETCHES:
            return {"error": f"抓取预算已用尽（{MAX_FETCHES} 次），请基于现有证据立即输出 JSON。"}
        payload = {"url": url}
        if url:
            self.seen_urls.add(_norm_seen_url(url))
        cpath = cache_key("fetch", payload)
        cached = cache_read(cpath) if self.use_cache else None
        if cached is not None:
            log(f"  [fetch:cache] {url}")
            if url:
                self.fetched_urls.add(_norm_seen_url(url))
            self.cache_fetches += 1
            self.corpus.append(f"{cached.get('title','')}\n{cached.get('content','')}")
            self.fetch_sources[url] = cached.get("title", "")
            return _fetch_model_view(cached)
        self.fetches += 1
        log(f"  [fetch] {url}")
        api_err = ""
        try:
            r = requests.post(api_base() + "/v1/tools/fetch", headers=api_headers(), json=payload, timeout=60)
            if r.status_code == 200:
                data = r.json()
                full = data.get("content") or ""
                out = {"url": url, "title": data.get("title", ""), "content": full,
                       "content_len": len(full), "truncated": len(full) > FETCH_MAX_CHARS}
                self.corpus.append(f"{out['title']}\n{out['content']}")
                self.fetch_sources[url] = out.get("title", "")
                self.fetched_urls.add(_norm_seen_url(url))
                cache_write(cpath, out)
                return _fetch_model_view(out)
            api_err = f"fetch HTTP {r.status_code}: {r.text[:160]}"
        except requests.RequestException as e:  # noqa: BLE001
            api_err = f"fetch {type(e).__name__}: {e}"
        log(f"  [fetch:api-fail] {api_err} → 尝试本地抓取")
        fb = local_fetch(url)
        if "error" not in fb:
            log(f"  [fetch:fallback] {url}（{len(fb['content'])} 字符）")
            self.corpus.append(f"{fb.get('title','')}\n{fb['content']}")
            self.fetch_sources[url] = fb.get("title", "")
            self.fetched_urls.add(_norm_seen_url(url))
            cache_write(cpath, fb)
            return _fetch_model_view(fb)
        return {"error": f"{api_err}；本地回退失败: {fb['error']}"}


# ---------------------------------------------------------------- LLM 调用
def chat(messages: list, tools: list | None, json_mode: bool = False) -> dict:
    payload = {
        "model": get_model(),
        "messages": messages,
        "temperature": 0,
        "max_tokens": 8192,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    r = requests.post(api_base() + "/chat/completions", headers=api_headers(), json=payload, timeout=180)
    if r.status_code != 200:
        raise RuntimeError(f"DeepSeek chat HTTP {r.status_code}: {r.text[:400]}")
    return r.json()["choices"][0]["message"]


def extract_json(text: str):
    if not text:
        return None
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)
    return None


# ---------------------------------------------------------------- 校验

def _isin_valid(isin: str) -> bool:
    """ISIN 校验位（Luhn，字母转 10-35）。"""
    digits = ""
    for ch in isin.upper():
        if ch.isdigit():
            digits += ch
        elif "A" <= ch <= "Z":
            digits += str(ord(ch) - 55)
        else:
            return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _norm_text(x: str) -> str:
    x = (x or "").lower()
    trans = {ord("\u2018"): "'", ord("\u2019"): "'", ord("\u201c"): '"', ord("\u201d"): '"',
             ord("\u2013"): "-", ord("\u2014"): "-", ord("\u00a0"): " ", ord("\u3000"): " "}
    x = x.translate(trans)
    x = re.sub(r"[*_`#>|]+", " ", x)
    x = re.sub(r"\s+", " ", x)
    return x.strip()


def validate(record: dict, ctx: dict | None = None) -> list[str]:
    errs: list[str] = []
    ctx = ctx or {}
    if not isinstance(record, dict):
        return ["输出不是 JSON 对象"]
    dims = record.get("dimensions")
    if not isinstance(dims, dict):
        return ["缺少 dimensions 对象"]
    for k in DIMENSION_KEYS:
        if k not in dims:
            errs.append(f"dimensions 缺少字段 {k}")

    # ---- 身份：ticker 必须与输入一致；exchange 必须属于输入市场 ----
    if ctx.get("ticker"):
        if str(record.get("ticker") or "").upper() != ctx["ticker"]:
            errs.append(f"ticker 与输入不一致：输入 {ctx['ticker']}，输出 {record.get('ticker')!r}")
    elif not record.get("ticker"):
        errs.append("缺少 ticker")
    mh = (ctx.get("market_hint") or "").upper()
    exch = str(record.get("exchange") or "")
    if mh in MARKET_EXCHANGE_PATTERNS:
        if not re.search(MARKET_EXCHANGE_PATTERNS[mh], exch, re.I):
            errs.append(f"exchange={exch!r} 与输入市场 {mh} 不符（应为 {BLOOMBERG_MARKETS.get(mh, mh)}）")

    # ---- ISIN：格式 + 校验位 + 国别前缀 ----
    isin = record.get("isin")
    if isin:
        isin_s = str(isin).strip().upper()
        if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", isin_s):
            errs.append(f"isin 格式非法: {isin!r}")
        elif not _isin_valid(isin_s):
            errs.append(f"isin 校验位错误: {isin_s}")
        elif mh in MARKET_ISIN_PREFIX and not isin_s.startswith(MARKET_ISIN_PREFIX[mh]):
            errs.append(f"isin {isin_s} 国别前缀与市场 {mh} 不符（应以 {MARKET_ISIN_PREFIX[mh]} 开头）")

    # ---- 枚举 + 交叉约束 ----
    ut = dims.get("underlying_type")
    if ut not in UNDERLYING_TYPES:
        errs.append(f"underlying_type 非法: {ut!r}，必须是 {UNDERLYING_TYPES}")
    sub = dims.get("underlying_subtype", "")
    if ut in UNDERLYING_TYPES:
        allowed = {"Index": INDEX_SUBTYPES, "Non-Index Basket": NON_INDEX_SUBTYPES,
                   "Commodity": COMMODITY_SUBTYPES}.get(ut, [""])
        if sub not in allowed:
            errs.append(f"underlying_subtype={sub!r} 与 underlying_type={ut!r} 不匹配，允许值: {allowed}")

    ac = dims.get("asset_class")
    if ac not in ASSET_CLASSES:
        errs.append(f"asset_class 非法: {ac!r}，必须是 {ASSET_CLASSES}")
    acs = dims.get("asset_classes")
    if ac == "Mixed":
        if (not isinstance(acs, list) or len(set(acs)) < 2
                or any(x not in ASSET_CLASS_ITEMS for x in acs)):
            errs.append(f"asset_class=Mixed 时 asset_classes 必须列出至少 2 个互不相同的大类（{ASSET_CLASS_ITEMS} 的子集），当前: {acs!r}")
    elif ac in ASSET_CLASSES:
        if acs is None:
            dims["asset_classes"] = [ac]
        elif not isinstance(acs, list) or acs != [ac]:
            errs.append(f"asset_class={ac!r} 时 asset_classes 必须为 [{ac!r}]，当前: {acs!r}")

    mm = dims.get("management_method")
    mt = dims.get("management_type")
    dm = dims.get("decision_method")
    if mm not in MANAGEMENT_METHODS:
        errs.append(f"management_method 非法: {mm!r}，必须是 {MANAGEMENT_METHODS}")
    if mt not in MANAGEMENT_TYPES:
        errs.append(f"management_type 必须填写，取值 {MANAGEMENT_TYPES}，当前: {mt!r}")
    if dm not in DECISION_METHODS:
        errs.append(f"decision_method 必须填写，取值 {DECISION_METHODS}，当前: {dm!r}")
    # management_type / decision_method 只是辅助字段，不再约束 management_method 的三选一结果。

    hc = dims.get("holding_categories")
    if not isinstance(hc, list) or not hc or any(x not in HOLDING_CATEGORIES for x in hc) or len(set(hc)) != len(hc):
        errs.append(f"holding_categories 非法: {hc!r}，必须是非空且不重复的数组，元素取自 {HOLDING_CATEGORIES}")

    tt = dims.get("tracking_target")
    if not isinstance(tt, str) or not tt.strip():
        errs.append('tracking_target 必须是非空字符串，非 Index 类填 "None"')
    elif ut not in ("Index", "Mixed") and tt.strip().lower() != "none":
        errs.append('只有 Index / Mixed 类可以填写 tracking_target，其余必须填 "None"')

    detail = dims.get("underlying_detail")
    if not isinstance(detail, str) or not detail.strip():
        errs.append("underlying_detail 必须是非空字符串")
    elif ut == "Index" and detail.strip().lower() == "none":
        errs.append("underlying_type=Index 时 underlying_detail 必须记录参考/标的指数或资产描述，不能是 None")
    elif re.search(r"diversified portfolio of etf|etfs?/etns?/etps?|portfolio of etf", detail, re.I):
        errs.append("underlying_detail 不能停留在 'portfolio of ETFs/ETNs' 层面，必须穿透到最终标的（指数名/债券类别/商品/个股代码），用 + 连接")
    elif ut == "Single Stock":
        sym = detail.strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,11}", sym):
            errs.append(f"underlying_type=Single Stock 时 underlying_detail 必须是股票代码，当前: {detail!r}")
        else:
            corpus = (ctx.get("corpus") or "").upper()
            if corpus and not re.search(rf"(?<![A-Z0-9]){re.escape(sym)}(?![A-Z0-9])", corpus):
                errs.append(f"underlying_detail={sym!r} 未在检索/抓取到的来源中出现，请核对股票代码（例如 AMZN 而非 AZMN）")

    comps = dims.get("underlying_components")
    if comps is None:
        comps = []
    if not isinstance(comps, list):
        errs.append(f"underlying_components 必须是数组，当前: {type(comps).__name__}")
    else:
        for i, c in enumerate(comps):
            if not isinstance(c, dict) or not c.get("detail") or not c.get("via"):
                errs.append(f"underlying_components[{i}] 需要 via/detail 字段")
            elif c.get("type") not in ("Index", "Non-Index Basket", "Bond", "Single Stock", "Commodity", "ETF"):
                errs.append(f"underlying_components[{i}].type 非法: {c.get('type')!r}")
        if ut == "FOF":
            distinct = {str(c.get("via", "")).strip().lower() for c in comps if isinstance(c, dict) and c.get("via")}
            if len(distinct) < 2:
                errs.append("underlying_type=FOF 要求 underlying_components 中至少 2 只不同的 ETF/基金；只持 1 只 ETF 请按穿透后标的归类（如 Index）")
        elif ut != "Mixed" and comps:
            errs.append("underlying_components 仅用于 FOF 或持有 ETF 的 Mixed；Index/Single Stock 等直接标的请填 []")

    mtags = dims.get("mixed_tags")
    if ut == "Mixed":
        if (not isinstance(mtags, list) or len(set(mtags)) < 2 or "Mixed" in mtags
                or any(x not in UNDERLYING_TYPES for x in mtags)):
            errs.append(f"underlying_type=Mixed 时 mixed_tags 必须是至少 2 个互不相同、且不含 'Mixed' 的合法类型，当前: {mtags!r}")
    else:
        if isinstance(mtags, list) and mtags:
            errs.append(f"mixed_tags 只在 underlying_type=Mixed 时使用；当前 underlying_type={ut!r} 却给了 mixed_tags={mtags!r}")

    # ---- strategy 策略属性 ----
    strat = record.get("strategy")
    if not isinstance(strat, dict):
        errs.append("缺少 strategy 对象（strategy/leverage/direction/replication_method/currency_hedged/reset_frequency/holdings_as_of/exposure_region）")
    else:
        if strat.get("strategy") not in STRATEGIES:
            errs.append(f"strategy.strategy 非法: {strat.get('strategy')!r}，取值 {STRATEGIES}")
        if strat.get("direction") not in DIRECTIONS:
            errs.append(f"strategy.direction 非法: {strat.get('direction')!r}，取值 {DIRECTIONS}")
        lev = str(strat.get("leverage") or "")
        if not re.fullmatch(r"-?\d+(\.\d+)?x", lev):
            errs.append(f"strategy.leverage 格式非法: {lev!r}（如 1x、2x、-1x）")
        elif strat.get("direction") == "Inverse" and not lev.startswith("-"):
            errs.append("strategy.direction=Inverse 时 leverage 必须为负数（如 -1x、-3x）")
        elif strat.get("direction") == "Long" and lev.startswith("-"):
            errs.append("strategy.direction=Long 时 leverage 不能为负数")
        if strat.get("replication_method") not in REPLICATION_METHODS:
            errs.append(f"strategy.replication_method 非法: {strat.get('replication_method')!r}")
        if not (isinstance(strat.get("currency_hedged"), bool) or strat.get("currency_hedged") is None):
            errs.append("strategy.currency_hedged 必须是 true/false/null")
        if strat.get("reset_frequency") not in RESET_FREQUENCIES:
            errs.append(f"strategy.reset_frequency 非法: {strat.get('reset_frequency')!r}")
        ha = strat.get("holdings_as_of")
        if ha not in (None, "") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(ha)):
            errs.append(f"strategy.holdings_as_of 必须是 YYYY-MM-DD 或 null，当前: {ha!r}")
        if not isinstance(strat.get("exposure_region"), str) or not strat.get("exposure_region").strip():
            errs.append("strategy.exposure_region 必须是非空字符串")

    # ---- product_url（官方产品主页） ----
    pu = record.get("product_url")
    if not isinstance(pu, str) or not re.match(r"^https?://\S+$", pu.strip()):
        errs.append("缺少 product_url（发行商官网该 ETF 的产品主页 URL，必填）")
    else:
        seen = ctx.get("seen_urls") or []
        if seen and _seen_key(pu) not in {_seen_key(str(x)) for x in seen}:
            errs.append(f"product_url={pu} 未在本轮检索/抓取结果中出现过，请填实际搜到或抓取到的官方产品页 URL")

    # ---- holdings（最新持仓，默认前 50 条） ----
    h = record.get("holdings")
    if not isinstance(h, dict):
        errs.append("缺少 holdings 对象（含 source_url/as_of/total/items）")
    else:
        su = h.get("source_url")
        if not isinstance(su, str) or not re.match(r"^https?://\S+$", su.strip()):
            errs.append("holdings.source_url 必须是 http(s) URL（官方持仓表/下载文件）")
        else:
            seen = ctx.get("seen_urls") or []
            if seen and _seen_key(su) not in {_seen_key(str(x)) for x in seen}:
                errs.append(f"holdings.source_url={su} 未在本轮检索/抓取结果中出现过")
            fetched = ctx.get("fetched_urls")
            if fetched and _seen_key(su) not in {_seen_key(str(x)) for x in fetched}:
                errs.append(f"holdings.source_url={su} 不是本轮实际 fetch_url 过的 URL（不能只用搜索结果摘要或第三方镜像）")
        items = h.get("items")
        if not isinstance(items, list) or not items:
            errs.append("holdings.items 必须是非空数组（至少 1 条官方持仓；来源不足 50 条按实际返回）")
        else:
            if len(items) > HOLDINGS_LIMIT:
                errs.append(f"holdings.items 最多 {HOLDINGS_LIMIT} 条（当前 {len(items)}），请只保留权重最高的前 {HOLDINGS_LIMIT} 条")
            prev_w = None
            first_bad = None
            for i, it in enumerate(items):
                if not isinstance(it, dict):
                    errs.append(f"holdings.items[{i}] 不是对象")
                    continue
                nm = str(it.get("name") or "").strip()
                if not nm:
                    errs.append(f"holdings.items[{i}].name 不能为空")
                elif len(nm) > 200:
                    errs.append(f"holdings.items[{i}].name 过长（>200 字符）")
                w = it.get("weight")
                if w is not None:
                    if (not isinstance(w, (int, float)) or isinstance(w, bool)
                            or not (-10000 <= float(w) <= 10000)):
                        errs.append(f"holdings.items[{i}].weight 必须是数值（占净值百分比，可为负/可>100）或 null，当前 {w!r}")
                    else:
                        if prev_w is not None and w > prev_w + 0.05 and first_bad is None:
                            first_bad = i
                        prev_w = w if prev_w is None else max(prev_w, w)
                tk = it.get("ticker")
                if tk is not None and not isinstance(tk, str):
                    errs.append(f"holdings.items[{i}].ticker 必须是字符串或 null")
                ac = it.get("asset_class")
                if ac is not None:
                    if not isinstance(ac, str):
                        errs.append(f"holdings.items[{i}].asset_class 必须是字符串或 null")
                    elif len(ac) > 80:
                        errs.append(f"holdings.items[{i}].asset_class 过长（>80 字符）")
            if first_bad is not None:
                errs.append(f"holdings.items 必须按 weight 降序（第 {first_bad + 1} 项权重高于前一项）")
        asof = h.get("as_of")
        if asof not in (None, "") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(asof)):
            errs.append(f"holdings.as_of 必须是 YYYY-MM-DD 或 null，当前 {asof!r}")
        tot = h.get("total")
        if tot is not None and (not isinstance(tot, int) or isinstance(tot, bool) or tot < len(items or [])):
            errs.append(f"holdings.total 必须是 ≥ items 条数的整数或 null（不清楚填 null），当前 {tot!r}")

    # ---- evidence ----
    ev = record.get("evidence")
    if not isinstance(ev, list) or not ev:
        errs.append("evidence 必须是非空数组（每个分类字段附 url + 原文引文）")
    else:
        for i, e in enumerate(ev):
            if not isinstance(e, dict):
                errs.append(f"evidence[{i}] 不是对象")
                continue
            if not e.get("url") or not str(e.get("url")).startswith("http"):
                errs.append(f"evidence[{i}] url 非法")
            q = str(e.get("quote") or "")
            if len(q.strip()) < 10:
                errs.append(f"evidence[{i}] quote 太短（需 10~200 字符）")
            elif len(q) > 200:
                errs.append(f"evidence[{i}] quote 超过 200 字符（当前 {len(q)}），请截取更短的原文片段")
            if not e.get("field"):
                errs.append(f"evidence[{i}] 缺少 field")
        flds = {normalize_field(e.get("field") or "") for e in ev if isinstance(e, dict)}
        if "product_url" not in flds:
            errs.append("evidence 缺少 field='product_url' 的引文（出自官方产品页，如产品页标题）")
        if "holdings" not in flds:
            errs.append("evidence 缺少 field='holdings' 的引文（出自官方持仓表/下载文件，如表头或第一行持仓）")
        _evs = [e for e in ev if isinstance(e, dict)]
        _h = record.get("holdings")
        if isinstance(_h, dict) and isinstance(_h.get("source_url"), str):
            _same = [e for e in _evs
                     if normalize_field(e.get("field") or "") == "holdings"
                     and _seen_key(e.get("url") or "") == _seen_key(_h.get("source_url"))]
            if not _same:
                errs.append("evidence 缺少与 holdings.source_url 同 URL 的 field='holdings' 引文（需从该持仓表逐字摘录）")

    # ---- 必须实际检索 ----
    if "n_search" in ctx and ctx["n_search"] < 1:
        errs.append("未执行 web_search：必须先实际检索再作答")
    if "n_fetch" in ctx and ctx["n_fetch"] < 1:
        errs.append("未执行 fetch_url：必须抓取至少一个官方页面确认后再作答")

    conf = record.get("confidence")
    if not isinstance(conf, (int, float)) or not (0 <= conf <= 1):
        errs.append("confidence 必须是 0~1 的数字")
    return errs


def validate_not_etf(obj: dict, ctx: dict | None = None) -> list[str]:
    errs: list[str] = []
    ctx = ctx or {}
    if not isinstance(obj, dict):
        return ["输出不是 JSON 对象"]
    if ctx.get("ticker") and str(obj.get("ticker") or "").upper() != ctx["ticker"]:
        errs.append(f"ticker 与输入不一致：输入 {ctx['ticker']}，输出 {obj.get('ticker')!r}")
    it = str(obj.get("instrument_type") or "").strip().lower()
    if it not in NON_ETF_TYPES:
        errs.append(f"instrument_type 非法: {it!r}，取值 {NON_ETF_TYPES}")
    if not str(obj.get("exchange") or "").strip():
        errs.append("缺少 exchange")
    reason = str(obj.get("reason") or "").strip()
    if len(reason) < 10:
        errs.append("reason 太短（需说明判定依据）")
    if it == "unknown" and len(reason) < 20:
        errs.append("instrument_type=unknown 时必须在 reason 中给出充分依据")
    ev = obj.get("evidence")
    if not isinstance(ev, list) or not ev:
        errs.append("非 ETF 结论也必须给 evidence（至少 1 条 url + quote）")
    else:
        for i, e in enumerate(ev):
            if not isinstance(e, dict) or not e.get("url") or not e.get("quote"):
                errs.append(f"evidence[{i}] 缺少 url 或 quote")
            elif len(str(e.get("quote"))) > 200:
                errs.append(f"evidence[{i}] quote 超过 200 字符")
    ol = obj.get("other_listings")
    if ol is None:
        ol = []
    if not isinstance(ol, list):
        errs.append("other_listings 必须是数组（没有其他市场线索时填 []）")
    else:
        if len(ol) > 10:
            errs.append("other_listings 最多 10 条")
        seen = set()
        main_ticker = str(obj.get("ticker") or "").strip().upper()
        for i, item in enumerate(ol):
            if not isinstance(item, dict):
                errs.append(f"other_listings[{i}] 不是对象")
                continue
            tk = str(item.get("ticker") or "").strip().upper()
            if not OTHER_LISTING_TICKER_RE.match(tk):
                errs.append(f"other_listings[{i}].ticker 必须形如 0068M0.KS（基础代码.交易所后缀），当前 {item.get('ticker')!r}")
            if tk and tk == main_ticker:
                errs.append(f"other_listings[{i}] 与输入 ticker 相同")
            if tk in seen:
                errs.append(f"other_listings[{i}] 重复: {tk}")
            seen.add(tk)
            if not str(item.get("exchange") or "").strip():
                errs.append(f"other_listings[{i}] 缺少 exchange")
            if not str(item.get("name") or "").strip():
                errs.append(f"other_listings[{i}] 缺少 name")
            ii = item.get("isin")
            if ii and not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", str(ii).strip().upper()):
                errs.append(f"other_listings[{i}].isin 格式非法: {ii!r}")
        if ol:
            flds = {normalize_field(e.get("field") or "") for e in (ev if isinstance(ev, list) else []) if isinstance(e, dict)}
            if "other_listings" not in flds:
                errs.append("other_listings 非空时，evidence 必须包含 field='other_listings' 的原文引文")
    if "n_search" in ctx and ctx["n_search"] < 1:
        errs.append("未执行 web_search：必须先实际检索再作答")
    return errs


# ---------------------------------------------------------------- 证据核验 + 复核状态
def _url_key(url: str) -> str:
    """URL 归一化：去 fragment、去末尾斜杠、http→https、host 小写。"""
    u = (url or "").strip()
    u = u.split("#", 1)[0]
    u = u.replace("http://", "https://", 1) if u.startswith("http://") else u
    if "://" in u:
        scheme, rest = u.split("://", 1)
        host, _, path = rest.partition("/")
        u = f"{scheme}://{host.lower()}/{path}"
    return u.rstrip("/")


def _load_fetch_index() -> dict:
    idx: dict[str, dict] = {}
    for f in (CACHE_DIR / "fetch").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        k = _url_key(d.get("url", ""))
        if k and k not in idx:
            content = d.get("content", "")
            idx[k] = {"title": d.get("title", ""), "content": content,
                      "content_len": d.get("content_len") or len(content),
                      "truncated": bool(d.get("truncated", len(content) > FETCH_MAX_CHARS)),
                      "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime))}
    return idx


def _load_search_index() -> dict:
    """归一化 URL → 搜索结果里的 title+snippet+summary 文本。"""
    idx: dict[str, str] = {}
    for f in (CACHE_DIR / "search").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for r in d.get("results", []):
            k = _url_key(r.get("url", ""))
            if not k:
                continue
            txt = f"{r.get('title','')} {r.get('snippet','')} {r.get('summary','')}"
            idx[k] = (idx.get(k, "") + " " + txt).strip()
    return idx


def verify_evidence(evidence: list, fetch_index: dict, search_index: dict) -> dict:
    counts = {"total": 0, "exact": 0, "partial": 0, "not_found": 0,
              "search_exact": 0, "search_partial": 0, "search_only": 0, "no_cache": 0}
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        counts["total"] += 1
        url = _url_key(str(e.get("url") or ""))
        quote = str(e.get("quote") or "")
        info = {"quote_len": len(quote)}
        status = "no_cache"
        q = _norm_text(quote)
        entry = fetch_index.get(url)
        if entry:
            content = _norm_text(entry["content"])
            if q and q in content:
                status = "exact"
            else:
                toks = [t for t in re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", q)]
                hit = sum(1 for t in toks if t in content)
                ratio = (hit / len(toks)) if toks else 0.0
                info["overlap"] = round(ratio, 3)
                status = "partial" if (ratio >= 0.85 and len(toks) >= 3) else "not_found"
            info["source_title"] = entry.get("title", "")[:150]
            info["fetched_at"] = entry.get("fetched_at")
            info["source_len"] = entry.get("content_len") or len(entry.get("content") or "")
            info["source_truncated"] = bool(entry.get("truncated"))
        elif url in search_index:
            stxt = _norm_text(search_index[url])
            if q and q in stxt:
                status = "search_exact"
            else:
                toks = [t for t in re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", q)]
                hit = sum(1 for t in toks if t in stxt)
                ratio = (hit / len(toks)) if toks else 0.0
                info["overlap"] = round(ratio, 3)
                status = "search_partial" if (ratio >= 0.85 and len(toks) >= 3) else "search_only"
        e["verify"] = status
        e["verify_info"] = info
        counts[status] += 1
    return counts


OFFICIAL_HINTS = ("sec.gov", "hkex", "jpx.co.jp", "twse", "krx", "tsx.com", "euronext",
                  "six-group", "asx.com.au", "londonstockexchange", "ishares", "ssga", "vanguard",
                  "invesco", "globalx", "direxion", "advisorshares", "csop", "harvestportfolios",
                  "betashares", "ubs.com", "x-trackers", "jpmorgan", "am.jpmorgan", "miraeasset",
                  "samsung", "hanwha", "kbam", "shinhan", "kiwoom", "innovatoretfs", "firsttrust",
                  "calamos", "pgim", "graniteshares", "true-shares", "amplify", "ark-funds",
                  "hkea", "sinopac", "ezmoney", "fubon", "cathay", "yuanta", "nomura", "rakuten",
                  "mufg", "daiwa", "amova", "nextfunds", "kodex", "tiger", "ace", "plus", "arirang")
SECONDARY_HINTS = ("etf.com", "justetf", "morningstar", "yahoo", "investing.com", "stockanalysis",
                   "etfiq", "seekingalpha", "marketwatch", "bloomberg", "marketbeat", "zacks",
                   "fool.com", "wsj.com", "reuters")


def source_level(url: str) -> str:
    u = (url or "").lower()
    if any(h in u for h in OFFICIAL_HINTS):
        return "official"
    if any(h in u for h in SECONDARY_HINTS):
        return "secondary"
    return "other"


def normalize_field(f: str) -> str:
    """规范 evidence.field：去 dimensions./strategy. 前缀，小写，常见别名归一。"""
    x = str(f or "").strip().lower()
    for pref in ("dimensions.", "dimension.", "strategy.", "fund.", "record."):
        if x.startswith(pref):
            x = x[len(pref):]
    aliases = {"asset_classes": "asset_class", "detail": "underlying_detail",
               "tracking": "tracking_target", "holding": "holding_categories",
               "holding_categories_list": "holding_categories",
               "type": "underlying_type", "subtype": "underlying_subtype",
               "management": "management_method", "decision": "decision_method"}
    return aliases.get(x, x)


def assess_record(record: dict) -> tuple[str, list[str]]:
    if record.get("is_etf") is False:
        return "non_etf", []
    flags: list[str] = []
    dims = record.get("dimensions") or {}
    ev_list = [e for e in (record.get("evidence") or []) if isinstance(e, dict)]
    ev_fields = {normalize_field(e.get("field") or "") for e in ev_list}
    missing_fields: list[str] = []
    for f in ("underlying_type", "underlying_subtype", "tracking_target", "underlying_detail",
              "holding_categories", "asset_class", "management_method", "management_type",
              "decision_method"):
        v = dims.get(f)
        if v in (None, "", "None", [], "UNKNOWN"):
            continue
        aliases = {"asset_class": ("asset_class", "asset_classes"),
                   "underlying_subtype": ("underlying_subtype", "underlying_type"),
                   "underlying_detail": ("underlying_detail", "underlying_type"),
                   "management_method": ("management_method", "management_type"),
                   "management_type": ("management_type", "management_method"),
                   "decision_method": ("decision_method", "management_method")}.get(f, (f,))
        if not any(a in ev_fields for a in aliases):
            missing_fields.append(f)
    if missing_fields:
        flags.append("evidence.field 未覆盖: " + ",".join(missing_fields))
    if ev_list and any(source_level(e.get("url", "")) != "official"
                       for e in ev_list if normalize_field(e.get("field", "")) in DIMENSION_KEYS):
        flags.append("核心维度含非官方来源")
    truncated_holding = any(
        normalize_field(e.get("field") or "") in ("holding_categories", "underlying_components")
        and bool((e.get("verify_info") or {}).get("source_truncated"))
        and ".csv" not in str(e.get("url") or "").lower()
        and "filetype=csv" not in str(e.get("url") or "").lower()
        for e in ev_list)
    mm_in_hold = False
    if "ETF" in (dims.get("holding_categories") or []):
        for e in ev_list:
            if (normalize_field(e.get("field") or "") in ("holding_categories", "underlying_components", "underlying_detail")
                    and MONEY_MARKET_RE.search(str(e.get("quote") or ""))):
                mm_in_hold = True
                break
    generic_future = False
    if "Future" in (dims.get("holding_categories") or []):
        fut_q = [str(e.get("quote") or "") for e in ev_list
                 if normalize_field(e.get("field") or "") in ("holding_categories", "underlying_components", "underlying_detail")
                 and re.search(r"futures?", str(e.get("quote") or ""), re.I)]
        if fut_q and any(GENERIC_FUTURE_NOTE_RE.search(q) for q in fut_q) and not any(CONCRETE_FUTURE_RE.search(q) for q in fut_q):
            generic_future = True
    holdings_obj = record.get("holdings") if isinstance(record.get("holdings"), dict) else {}
    holdings_items = holdings_obj.get("items") if isinstance(holdings_obj.get("items"), list) else []
    missing_new_ev = False
    if not record.get("product_url"):
        flags.append("product_url 缺失")
        missing_new_ev = True
    elif THIRD_PARTY_PRODUCT_URL_RE.search(str(record.get("product_url"))):
        flags.append("product_url 疑似第三方站点（应为发行商官网产品页）")
        missing_new_ev = True
    if not holdings_items:
        flags.append("holdings 缺失或为空")
        missing_new_ev = True
    for need in ("product_url", "holdings"):
        if record.get(need) and need not in ev_fields:
            flags.append(f"{need} 缺 evidence")
            missing_new_ev = True
    h_src = holdings_obj.get("source_url") if isinstance(holdings_obj.get("source_url"), str) else ""
    if h_src and source_level(h_src) != "official":
        flags.append("holdings.source_url 非官方来源")
        missing_new_ev = True
    if holdings_items and all((it.get("weight") is None) for it in holdings_items if isinstance(it, dict)):
        flags.append("holdings 权重全部为空（无法计算持仓比例）")
        missing_new_ev = True
    if truncated_holding:
        flags.append("持仓证据来自截断长报告（>12000字符，已摘录持仓段，请复核报告后部）")
    if mm_in_hold:
        flags.append("疑似货币市场基金计入持仓（应归现金）")
    if generic_future:
        flags.append("疑似以脚注/泛述推断 Future（无具体合约；应以持仓表/N-PORT 为准）")
    ec = record.get("evidence_check") or {}
    total = ec.get("total", 0)
    exact = ec.get("exact", 0)
    partial = ec.get("partial", 0)
    unmatched = ec.get("not_found", 0) + ec.get("no_cache", 0)
    search_exact = ec.get("search_exact", 0)
    search_partial = ec.get("search_partial", 0)
    search_only = ec.get("search_only", 0)
    conf = record.get("confidence") if isinstance(record.get("confidence"), (int, float)) else 0
    if total == 0:
        flags.append("无证据")
    if exact == 0:
        flags.append("无抓取正文逐字匹配引文")
    if unmatched:
        flags.append(f"{unmatched} 条引文未在缓存正文中匹配")
    if search_exact + search_partial + search_only:
        flags.append(f"{search_exact + search_partial + search_only} 条仅命中搜索缓存（未抓取正文）")
    if record.get("missing_reason"):
        flags.append("missing_reason 非空")
    if conf < 0.75:
        flags.append(f"置信度低 ({conf})")
    if not record.get("isin"):
        flags.append("ISIN 缺失")
    if conf < 0.6 or (total > 0 and exact == 0 and partial == 0
                      and search_exact == 0 and search_partial == 0):
        status = "red"
    elif (exact == 0 or unmatched or partial or search_exact or search_partial or search_only
          or record.get("missing_reason") or conf < 0.75 or not record.get("isin")
          or missing_fields or truncated_holding or mm_in_hold or generic_future
          or missing_new_ev):
        status = "yellow"
    else:
        status = "green"
    return status, flags


# ---------------------------------------------------------------- 主流程
def result_path(ticker: str, market_hint: str = "") -> Path:
    """结果文件名：带市场后缀时写 results/4401_HK.json，避免不同市场同代码互相覆盖。"""
    base = ticker.replace("/", "_").upper()
    mh = re.sub(r"[^A-Z0-9]+", "_", market_hint.upper()).strip("_")
    return RESULTS_DIR / (f"{base}_{mh}.json" if mh else f"{base}.json")


def normalize_exchange(obj: dict, market_hint: str) -> None:
    """模型只写市场代码（如 KS/US/CN）时自动补成规范交易所全名，避免无谓回灌。"""
    ex = str(obj.get("exchange") or "").strip()
    mh = (market_hint or "").upper()
    if mh in MARKET_EXCHANGE_CANON and ex.upper() == mh:
        obj["exchange"] = MARKET_EXCHANGE_CANON[mh]


def normalize_holdings(obj: dict) -> None:
    """规范化 product_url / holdings：按权重降序、截断到 HOLDINGS_LIMIT、补 rank、同步 as_of。"""
    pu = obj.get("product_url")
    if isinstance(pu, str):
        obj["product_url"] = pu.strip() or None
    h = obj.get("holdings")
    if not isinstance(h, dict):
        return
    items = h.get("items")
    if isinstance(items, list):
        def _wkey(it):
            if isinstance(it, dict):
                w = it.get("weight")
                if isinstance(w, (int, float)) and not isinstance(w, bool):
                    return (0, -float(w))
            return (1, 0.0)
        items = [it for it in items if isinstance(it, dict)]
        items.sort(key=_wkey)
        items = items[:HOLDINGS_LIMIT]
        for i, it in enumerate(items, 1):
            it["rank"] = i
            if isinstance(it.get("name"), str):
                it["name"] = it["name"].strip()
            if isinstance(it.get("ticker"), str):
                tk = it["ticker"].strip()
                it["ticker"] = None if tk.lower() in ("", "null", "none", "n/a", "-") else tk
            if isinstance(it.get("asset_class"), str):
                acv = it["asset_class"].strip()
                it["asset_class"] = None if acv.lower() in ("", "null", "none", "n/a", "-") else acv
        h["items"] = items
    if isinstance(h.get("as_of"), str):
        h["as_of"] = h["as_of"].strip() or None
    if not h.get("as_of") and isinstance(obj.get("strategy"), dict):
        h["as_of"] = obj["strategy"].get("holdings_as_of")
    if isinstance(h.get("note"), str):
        h["note"] = h["note"].strip() or None
    obj["holdings"] = h


def append_assistant(messages: list, msg: dict, content: str | None = None, tool_calls: list | None = None) -> None:
    """回传 assistant 消息时保留 reasoning_content（DeepSeek thinking 模式要求原样回传）。"""
    m = {"role": "assistant",
         "content": content if content is not None else (msg.get("content") or "")}
    rc = msg.get("reasoning_content")
    if rc:
        m["reasoning_content"] = rc
    if tool_calls:
        m["tool_calls"] = tool_calls
    messages.append(m)


def classify(raw_input: str, use_cache: bool = True, run_id: str | None = None) -> dict:
    """对单个 ETF 代码执行分类，返回最终记录。"""
    t0 = time.time()
    parts = raw_input.replace(",", " ").split()
    ticker = parts[0].upper()
    market_hint = " ".join(parts[1:]).upper() if len(parts) > 1 else ""

    log(f"\n=== 开始分类 {ticker}{' [' + market_hint + ']' if market_hint else ''} ===")
    runner = ToolRunner(use_cache=use_cache)

    # 市场专属核查提示（避免模型在非 ETF 标的上只回答 unknown）
    market_note = ""
    if market_hint in ("HK", "HKG", "HKEX"):
        market_note = (
            f"\n港股核查提示：若 HKEX 没有 {ticker} 的 ETF 记录，请务必抓取 HKEX 债务证券报价页 "
            f"https://www.hkex.com.hk/market-data/securities-prices/debt-securities/debt-securities-quote?sc_lang=en&sym={ticker} "
            f"核实它是否为债务证券（含可换股债券），并检查权证/普通股，给出具体 instrument_type。"
        )

    market_desc = BLOOMBERG_MARKETS.get(market_hint, "（未识别的市场代码，请按 ticker 自行核对交易所）") if market_hint else "（未提供，请自行核对）"
    user_prompt = (
        f"请分类以下 ETF（代码为 Bloomberg 格式 TICKER + 交易所代码）：\n"
        f"ticker: {ticker}\n"
        f"exchange / market hint: {market_hint or '未提供'} → {market_desc}\n"
        f"注意：交易所代码必须按上面映射理解（例如 CN=加拿大、NL=尼日利亚、NA=荷兰、KS=韩国、TT=台湾）。"
        f"exchange 字段请填写交易所全名（不要只写市场代码），本市场应为：{MARKET_EXCHANGE_CANON.get(market_hint, '按实际交易所填写全名')}。"
        f"如果在该交易所确实查不到该代码，请在 missing_reason 说明，不要擅自改判到其他国家的同名标的。\n"
        f"{market_note}\n"
        f"先确认是不是 ETF：用 web_search 定位官方来源，再抓取确认，最后只输出一个 JSON 对象。"
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    final = None
    not_etf = None
    ev_repairs = 0
    pre_repair = None
    for _ in range(MAX_STEPS):
        msg = chat(messages, TOOLS)
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            append_assistant(messages, msg, tool_calls=tool_calls)
            for tc in tool_calls:
                fn = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                if fn == "web_search":
                    result = runner.web_search(args.get("query", ""), args.get("count", SEARCH_COUNT), args.get("site", ""))
                elif fn == "fetch_url":
                    result = runner.fetch_url(args.get("url", ""))
                else:
                    result = {"error": f"未知工具 {fn}"}
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": json.dumps(result, ensure_ascii=False),
                })
            continue

        # 没有工具调用 → 期望最终 JSON
        content = msg.get("content") or ""
        append_assistant(messages, msg, content)
        obj = extract_json(content)
        if obj is None:
            messages.append({"role": "user", "content": "上一次回复不是合法 JSON。请只输出一个合法 JSON 对象，不要任何解释或 markdown。"})
            try:
                msg2 = chat(messages, None, json_mode=True)
                content2 = msg2.get("content") or ""
                append_assistant(messages, msg2, content2)
                obj = extract_json(content2)
            except Exception as e:  # noqa: BLE001
                log(f"  [json-mode] 失败: {e}")
            if obj is None:
                continue
        ctx = {
            "ticker": ticker,
            "market_hint": market_hint,
            "n_search": runner.total_searches(),
            "n_fetch": runner.total_fetches(),
            "corpus": "\n".join(runner.corpus),
            "seen_urls": runner.seen_urls,
            "fetched_urls": runner.fetched_urls,
        }
        normalize_exchange(obj, market_hint)
        normalize_holdings(obj)
        if obj.get("is_etf") is False:
            nerrs = validate_not_etf(obj, ctx)
            if nerrs:
                log("  [validate:not_etf] 未通过: " + "; ".join(nerrs))
                messages.append({
                    "role": "user",
                    "content": "上一次 is_etf=false 输出未通过校验：" + "; ".join(nerrs) + "。请修正后只输出完整 JSON，不要解释。",
                })
                continue
            not_etf = obj
            break
        errs = validate(obj, ctx)
        if errs:
            log("  [validate] 未通过: " + "; ".join(errs))
            messages.append({
                "role": "user",
                "content": "上一次输出未通过校验：" + "; ".join(errs) + "。请修正后只输出完整 JSON，不要解释。",
            })
            continue
        # 证据核验：不达标则把未命中引文回灌，让模型改引抓取正文里的逐字句（最多 1 轮）
        ev_c = verify_evidence(obj.get("evidence") or [], _load_fetch_index(), _load_search_index())
        bad = (ev_c["not_found"] + ev_c["no_cache"] + ev_c["partial"]
               + ev_c["search_partial"] + ev_c["search_only"])
        if (ev_c["exact"] == 0 or bad > 0) and ev_repairs < 1:
            ev_repairs += 1
            pre_repair = copy.deepcopy({k: obj.get(k) for k in ("dimensions", "strategy", "confidence")})
            log(f"  [evidence] 回灌修正: exact={ev_c['exact']} bad={bad} search_only={ev_c['search_only']} total={ev_c['total']}")
            bad_lines = []
            for i, e in enumerate(obj.get("evidence") or [], 1):
                if isinstance(e, dict) and e.get("verify") in ("not_found", "no_cache", "partial", "search_only", "search_partial"):
                    bad_lines.append(
                        f"{i}) [{e.get('verify')}] field={e.get('field')} url={e.get('url')} quote={str(e.get('quote'))[:80]}")
            src_lines = [f"- {u}  ({t[:80]})" for u, t in runner.fetch_sources.items()]
            repair_msg = (
                "证据核验未通过：以下引文没有在对应 URL 的抓取正文中逐字命中。\n"
                + "\n".join(bad_lines[:12])
                + "\n\n可用的已抓取正文 URL：\n" + ("\n".join(src_lines) if src_lines else "（本轮没有抓到正文）")
                + "\n\n请只修改 evidence 数组：从上面已抓取正文的 URL 中改引 10~200 字符的逐字原句"
                  "（不要省略号、不要改写、不要合并多处、不要用搜索摘要代替正文）；必须保留 field=\"product_url\" 与 field=\"holdings\" 的引文条目；"
                  "若某条引文无法从正文逐字核实，请删除该条或改引可用正文。"
                  "分类字段、策略字段和其余结论保持不变，最后只输出完整 JSON。"
            )
            messages.append({"role": "user", "content": repair_msg})
            continue
        if pre_repair is not None:
            cur = json.dumps({k: obj.get(k) for k in ("dimensions", "strategy", "confidence")}, sort_keys=True, ensure_ascii=False)
            old = json.dumps(pre_repair, sort_keys=True, ensure_ascii=False)
            if cur != old:
                log("  [evidence] 回灌后模型改动了分类字段，已恢复原分类（仅保留新 evidence）")
                for k in ("dimensions", "strategy", "confidence"):
                    obj[k] = pre_repair[k]
        final = obj
        break

    if not_etf is not None:
        ev = not_etf.get("evidence") or []
        ev_check = verify_evidence(ev, _load_fetch_index(), _load_search_index())
        record = {
            "ticker": ticker,
            "resolved_ticker": (str(not_etf.get("ticker")).upper() if not_etf.get("ticker") and str(not_etf.get("ticker")).upper() != ticker else None),
            "is_etf": False,
            "instrument_type": not_etf.get("instrument_type") or "unknown",
            "name": not_etf.get("name") or "",
            "exchange": not_etf.get("exchange") or "",
            "isin": not_etf.get("isin"),
            "reason": not_etf.get("reason") or "该代码对应标的不是 ETF",
            "other_listings": [
                {
                    "ticker": str(item.get("ticker") or "").strip().upper(),
                    "exchange": str(item.get("exchange") or "").strip(),
                    "name": str(item.get("name") or "").strip(),
                    "isin": (str(item.get("isin")).strip().upper() if item.get("isin") else None),
                }
                for item in (not_etf.get("other_listings") or [])
                if isinstance(item, dict) and OTHER_LISTING_TICKER_RE.match(str(item.get("ticker") or "").strip().upper())
            ],
            "evidence": ev,
            "evidence_check": ev_check,
            "review_status": "non_etf",
            "review_flags": [],
            "meta": {
                "model": get_model(),
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "market_hint": market_hint,
                "searches": runner.total_searches(),
                "fetches": runner.total_fetches(),
                "api_searches": runner.searches,
                "api_fetches": runner.fetches,
                "elapsed_s": round(time.time() - t0, 1),
                "classified_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        }
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = result_path(ticker, market_hint)
        key = out_path.stem
        save_evidence(key, ev, {"ticker": ticker, "market_hint": market_hint,
                                "schema_version": SCHEMA_VERSION})
        record["meta"]["evidence_file"] = f"evidence/{key}.json"
        out_record = {k: v for k, v in record.items() if k != "evidence"}
        atomic_write_text(out_path, json.dumps(out_record, ensure_ascii=False, indent=2))
        log(f"  [not-etf] {record['ticker']} 不是 ETF（{record['instrument_type']}），已跳过分类；保存 {out_path}（证据另存 evidence/{key}.json）")
        return out_record

    if final is None:
        raise RuntimeError("模型未能产出通过校验的 JSON（预算/轮数耗尽）")

    # 规范化输出
    dims = final["dimensions"]
    dims.setdefault("underlying_subtype", "")
    dims.setdefault("mixed_tags", [])
    dims.setdefault("underlying_components", [])
    if not dims.get("asset_classes") and dims.get("asset_class") in ASSET_CLASSES:
        dims["asset_classes"] = [dims["asset_class"]]
    evidence = final.get("evidence", [])
    ev_check = verify_evidence(evidence, _load_fetch_index(), _load_search_index())
    record = {
        "ticker": ticker,
        "resolved_ticker": (str(final.get("ticker")).upper() if final.get("ticker") and str(final.get("ticker")).upper() != ticker else None),
        "is_etf": True,
        "exchange": final.get("exchange") or "",
        "name": final.get("name") or "",
        "isin": final.get("isin"),
        "issuer": final.get("issuer"),
        "product_url": final.get("product_url"),
        "holdings": final.get("holdings"),
        "dimensions": {k: dims[k] for k in DIMENSION_KEYS + ["management_type", "decision_method", "underlying_components", "asset_classes", "mixed_tags"]},
        "strategy": final.get("strategy"),
        "evidence": evidence,
        "evidence_check": ev_check,
        "confidence": final.get("confidence"),
        "missing_reason": final.get("missing_reason"),
        "meta": {
            "model": get_model(),
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "market_hint": market_hint,
            "searches": runner.total_searches(),
            "fetches": runner.total_fetches(),
            "api_searches": runner.searches,
            "api_fetches": runner.fetches,
            "elapsed_s": round(time.time() - t0, 1),
            "classified_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    }
    record["review_status"], record["review_flags"] = assess_record(record)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = result_path(ticker, market_hint)
    key = out_path.stem
    save_evidence(key, evidence, {"ticker": ticker, "market_hint": market_hint,
                                  "schema_version": SCHEMA_VERSION})
    record["meta"]["evidence_file"] = f"evidence/{key}.json"
    out_record = {k: v for k, v in record.items() if k != "evidence"}
    atomic_write_text(out_path, json.dumps(out_record, ensure_ascii=False, indent=2))
    log(f"  [done] 已保存 {out_path}（搜索 {runner.total_searches()} 次 / 抓取 {runner.total_fetches()} 次 / {record['meta']['elapsed_s']}s / 复核 {record['review_status']} / 证据 exact {ev_check['exact']}/{ev_check['total']}；证据另存 evidence/{key}.json）")
    return out_record


def interactive(use_cache: bool = True) -> None:
    log(f"ETF 分类器（交互模式，schema {SCHEMA_VERSION}）。输入 ETF 代码（如 QYLG 或 \"TSLY CN\"），直接回车或 q 退出。改动代码后请重开本进程。")
    while True:
        try:
            print("\nETF 代码> ", end="", file=sys.stderr, flush=True)
            raw = input().strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not raw or raw.lower() in ("q", "quit", "exit"):
            break
        try:
            record = classify(raw, use_cache=use_cache)
            print(json.dumps(record, ensure_ascii=False, indent=2))
        except Exception as e:  # noqa: BLE001
            log(f"[error] {e}")


def main() -> None:
    load_env()
    ap = argparse.ArgumentParser(description="输入 ETF 代码，输出 7 个维度的分类 JSON")
    ap.add_argument("tickers", nargs="*", help="ETF 代码，如 QYLG 或 \"TSLY CN\"；留空进入交互模式")
    ap.add_argument("--no-cache", action="store_true", help="不使用搜索/抓取缓存")
    args = ap.parse_args()

    use_cache = not args.no_cache
    if not args.tickers:
        interactive(use_cache=use_cache)
        return
    results = []
    for t in args.tickers:
        record = classify(t, use_cache=use_cache)
        results.append(record)
    print(json.dumps(results[0] if len(results) == 1 else results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
