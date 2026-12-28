# ETF_DATA

全球 ETF 基础信息 + 六维分类扩展信息 + 产品持仓的本地 SQLite 数据库与查询网页。

- 数据库：`data/etfs.sqlite`（SQLite 3，约 45MB）
- 网页服务：`web/server.py`（仅用 Python 3 标准库，无需安装依赖）
- 命令行查询：`query.py`
- 按需分类：`classifier/etf_classifier.py`（可选，需 DeepSeek API Key）

---

## 快速开始

```bash
cd ~/Downloads/ETF_DATA

# 启动网页（默认 0.0.0.0:8765）
python3 web/server.py

# 浏览器打开
# http://127.0.0.1:8765/
```

只允许本机访问：

```bash
python3 web/server.py --host 127.0.0.1
```

指定端口：

```bash
python3 web/server.py --port 8770
```

默认端口被占用时，会自动依次尝试后面的端口（最多 20 个），启动时会打印实际地址。

---

## 目录结构

```text
ETF_DATA/
  README.md
  query.py                      # 命令行查询基础库
  web/server.py                 # 网页查询服务
  scripts/
    extension_store.py          # v2 表读写与页面展示结构适配
    classify_on_demand.py       # 按需调用分类器并保存结果
    import_extension.py         # 扩展信息 JSON 导入/导出/查看/删除
    import_classifier_results.py# 批量导入已有分类结果
    schema_v2.sql               # v2 表 DDL 与维度字典
    verify_v2.py                # 数据库自检
    recheck_v2.py               # 重算复核状态与持仓类型
  classifier/
    etf_classifier.py           # 深度检索分类器
    requirements.txt
    .env                        # DEEPSEEK_API_KEY 等（不入库、不外传）
    .env.example
  data/
    etfs.sqlite                 # 唯一数据库
    classifier_runs/            # 按需分类的运行副本（自动生成）
  docs/
    数据库表设计.md              # 完整 v2 表结构说明
```

---

## 数据库概览

基础表（保持 FinanceDatabase 原始结构）：

| 表 | 内容 |
|---|---|
| `etfs` | 32,534 个 ETF 上市代码的基础信息（含退市） |
| `exchanges` | 交易所代码字典 |
| `suffixes` | Yahoo 交易所后缀字典 |
| `meta` | 数据来源、构建时间等元信息 |

v2 扩展表（2026-12-27 重构后启用）：

| 表 | 内容 |
|---|---|
| `dim_definitions` / `dim_codes` | 维度定义与枚举字典 |
| `etf_classification` | 单值维度：`tracking_target`、`management_method`、`is_fof` 等 |
| `etf_classification_flags` | 复核标记 |
| `etf_dim_values` | 多选维度标签 + 证据：`HOLDING_CATEGORY` / `UNDERLYING_TYPE` / `ASSET_CLASS` |
| `etf_dim_attributes` | 维度附加信息，如 `NON_INDEX_BASKET` 的 `SELECTED_FACTOR` / `SELECTED_SECTOR` |
| `etf_holding_snapshot` / `etf_holding_detail` | 持仓快照与明细 |
| `etf_product` | 产品网页 URL |
| `etf_underlying` / `etf_underlying_link` | Underlying 实体与关联（预留，待后续采集） |
| `security_lookup` | 基础库外 / 非 ETF 查询结果 |

视图：`v_etf_six_dim`、`v_etf_underlying`、`v_etf_holdings`。

> 完整表结构、字段和统计查询见 `docs/数据库表设计.md`。旧 `etf_extensions` JSON 表已删除，数据库不再保存 JSON blob。

---

## 维度口径

| 维度 | 取值 | 基数 |
|---|---|---|
| `HOLDING_CATEGORY` | `ETF`、`OPTION`、`FUTURE`、`STOCK`、`SWAP`、`BOND`、`CASH`、`COMMODITY` | 多选 |
| `UNDERLYING_TYPE` | `STOCK`、`INDEX`、`BOND`、`NON_INDEX_BASKET`、`COMMODITY` 等 | 多选 |
| `ASSET_CLASS` | `FIXED_INCOME`、`EQUITY`、`DERIVATIVES`、`COMMODITY`、`CASH` | 多选，可组合 |
| `TRACKING_TARGET` | 跟踪目标文本，非 100% 追踪为 `None` | 单值 |
| `MANAGEMENT_METHOD` | `PASSIVE`、`ACTIVE_SYSTEMATIC`、`ACTIVE_DISCRETIONARY` | 单值 |
| `IS_FOF` | 布尔值 | 单值 |

补充规则：

- `DIGITAL_ASSET` 归入 `COMMODITY`；
- `UNDERLYING_TYPE = NON_INDEX_BASKET` 时，附加信息存 `etf_dim_attributes`（`SELECTED_FACTOR` / `SELECTED_SECTOR`）；
- 未来维度（Strategy、Dividend Frequency、Renew Period、Leverage Factor 等）只需往维度字典/属性表加值，无需改表结构。

### 常用统计 SQL

```sql
-- 六维组合统计
SELECT asset_classes, underlying_types, holding_categories,
       management_method, is_fof, COUNT(*) AS n
FROM v_etf_six_dim
GROUP BY 1,2,3,4,5
ORDER BY n DESC;

-- 同时持有 STOCK 和 OPTION 的 ETF
SELECT ticker
FROM etf_dim_values
WHERE dimension_code = 'HOLDING_CATEGORY'
  AND code IN ('STOCK','OPTION')
GROUP BY ticker
HAVING COUNT(DISTINCT code) = 2;

-- Non-index Basket 按 Factor / Sector
SELECT attr_key, value_text, COUNT(DISTINCT ticker)
FROM etf_dim_attributes
WHERE dimension_code = 'UNDERLYING_TYPE'
  AND scope_code = 'NON_INDEX_BASKET'
GROUP BY 1,2
ORDER BY 3 DESC;
```

---

## 命令行查询

只依赖 Python 3 标准库：

```bash
python3 query.py SPY
python3 query.py --ticker QQQ
python3 query.py --isin US78462F1030
python3 query.py --name "S&P 500"
python3 query.py --issuer Vanguard
python3 query.py --exchange PCX
python3 query.py --name gold --include-delisted
python3 query.py SPY --json
python3 query.py VOO --summary
```

默认不含已退市记录；`--include-delisted` 包含退市，`--primary` 只看主上市，`--limit` 默认 30。

直接使用 SQLite：

```bash
sqlite3 data/etfs.sqlite "SELECT ticker, name, isin, issuer, exchange FROM etfs WHERE ticker = 'SPY';"
sqlite3 data/etfs.sqlite "SELECT ticker, name FROM etfs WHERE isin = 'US9229083632';"
```

---

## 网页功能

- **基础信息卡片**：ticker、名称、ISIN、发行人、交易所、国家/地区、币种、类别等；显示分类状态、官网链接与简介。
- **扩展信息卡片**：
  - 六维分类表（`underlying_type`、`is_fof`、`tracking_target`、`asset_class`、`current holding`、`management_method`、`underlying_detail` 等）
  - **标签与证据（N）**：按 `ASSET_CLASS`、`HOLDING_CATEGORY`（逐项）、`UNDERLYING_TYPE` 列出 Code、置信度、证据类型、证据原文与日期
  - **产品与持仓**：持仓日期、持仓数量、来源 URL、持仓说明、按类型汇总条、前 50 只持仓明细（名称 / 类型 / Ticker / 持仓比例）
- **查询规则**：
  - ticker 精确匹配，大小写不敏感；带后缀代码直接输入（如 `0LMF.L`）
  - 无精确匹配时列出包含该字符串的候选代码
  - 基础库不存在但已保存分类结果的 ticker 也能展示
  - 无后缀查询被判定为非 ETF、但分类器识别到其他市场上市代码时**不写入本地库**，页面提示可能代码（如 `0068M0` → `0068M0.KS`，来自分类器 `other_listings`，内存缓存 6 小时）；点击后带后缀重新查询，成功才落库
- **接口**：
  - `GET /?ticker=XXX` 或 `/etf/XXX`：网页
  - `GET /api/etf?ticker=XXX`：基础信息 + 扩展信息 JSON
  - `GET /api/suggest?q=XXX`：代码联想
  - `GET /api/classify?ticker=XXX`：触发/读取按需分类
  - `GET /health`：返回 `ok`

---

## 扩展信息维护

### 导入单个 JSON

```bash
python3 scripts/import_extension.py SPY path/to/SPY.json
python3 scripts/import_extension.py SPY - < path/to/SPY.json
```

### 查看 / 列表 / 删除

```bash
python3 scripts/import_extension.py --show AGG
python3 scripts/import_extension.py --list
python3 scripts/import_extension.py --delete SPY
```

### 导出 / 恢复全部

```bash
python3 scripts/import_extension.py --export-all extensions_backup.json
python3 scripts/import_extension.py --import-all extensions_backup.json
```

`--export-all` / `--show` 会把 v2 表还原为兼容旧版的展示 JSON；导入时写入规范化表。

### 自检

```bash
python3 scripts/verify_v2.py --source data/etfs.sqlite --target data/etfs.sqlite
```

检查表清单、维度枚举合法性、持仓/证据关联、视图与组合查询等。

重算派生字段（改过 flag / 证据后先跑它）：

```bash
python3 scripts/recheck_v2.py            # 重算 classification_status 与 holding_type
python3 scripts/recheck_v2.py --dry-run
```

---

## 按需分类（可选）

分类器在 `classifier/etf_classifier.py`，首次使用需要配置 API Key 与依赖：

```bash
cd classifier
cp .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / ETF_MODEL
pip install -r requirements.txt
cd ..
```

网页首次查询没有扩展信息的 ticker 时：

1. 页面先显示「正在获取」，前端请求 `/api/classify?ticker=XXX`；
2. 后端调用 `classifier/etf_classifier.py`；
3. 结果写入 `etf_classification`、`etf_dim_values`、`etf_dim_attributes`、`etf_holding_snapshot` / `etf_holding_detail`、`etf_product` 等表；
4. 同一 ticker 有进程内互斥锁，刷新页面不会重复启动分类进程；
5. 已保存分类结果的 ticker 不会自动重复分类；页面「更新数据」可强制重跑。
6. 基础库没有的 ticker：无后缀查询被判定为非 ETF、但分类器给出 `other_listings`（其他市场代码，如 `0068M0` → `0068M0.KS`）时**不写库**，仅在进程内缓存 6 小时并提示点击带后缀重查；带后缀查询成功后才写入扩展表，并删除同 base 的裸代码 `not_etf` 旧行。

运行副本保存在 `data/classifier_runs/`。`classifier/results/`、`classifier/evidence/`、`classifier/cache/` 由分类器按需创建。

说明：旧项目 `~/Downloads/ETF-Classification` 不再被本项目依赖。

---

## 数据来源

- 基础库来自 FinanceDatabase（MIT License，Jeroen Bouma）：
  - 官方完整文件：`compression/etfs.bz2` / `etfs.parquet`
  - explorer 数据与更新日期：`jeroenbouma.com/assets/data/financedatabase/`
- 基础库共 32,534 条，其中未退市 30,750 条、已退市 1,784 条。
- 交易所全称、MIC、国家来自 ISO 10383 MIC 与 Yahoo 交易所后缀对照补充。
- 扩展分类与持仓来自分类器抓取到的发行商/交易所/SEC 官方文件，证据原文保存在 `etf_dim_values` 中。

> 本项目不包含 `data/raw/`、CSV 导出文件与基础库重建脚本；`data/etfs.sqlite` 是唯一权威数据源。
