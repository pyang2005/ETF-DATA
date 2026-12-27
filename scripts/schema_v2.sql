-- ETF_DATA v2 schema: dimensions, classification, tags, attributes, underlying, holdings.
-- Base tables kept unchanged: etfs, exchanges, suffixes, meta.

PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS dim_definitions (
    dimension_code TEXT PRIMARY KEY,
    dimension_name TEXT NOT NULL,
    dimension_name_zh TEXT,
    cardinality TEXT NOT NULL,       -- single / multi / bool / text
    value_type TEXT NOT NULL,        -- code / text / number / date / bool / json
    is_core INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dim_codes (
    dimension_code TEXT NOT NULL,
    code TEXT NOT NULL,
    label TEXT,
    label_zh TEXT,
    parent_code TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (dimension_code, code)
);

CREATE TABLE IF NOT EXISTS etf_classification (
    ticker TEXT PRIMARY KEY,
    tracking_target TEXT,
    management_method TEXT NOT NULL DEFAULT 'UNKNOWN',
    is_fof INTEGER NOT NULL DEFAULT 0 CHECK (is_fof IN (0, 1)),
    is_fof_basis TEXT,
    held_fund_weight REAL,
    underlying_detail TEXT,
    permit_holding TEXT,
    confidence TEXT,
    classification_status TEXT,
    missing_reason TEXT,
    rule_version TEXT,
    classified_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_etf_classification_status
    ON etf_classification (classification_status, classified_at);
CREATE INDEX IF NOT EXISTS ix_etf_classification_management
    ON etf_classification (management_method);

CREATE TABLE IF NOT EXISTS etf_classification_flags (
    ticker TEXT NOT NULL,
    flag TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ticker, sort_order)
);

CREATE TABLE IF NOT EXISTS etf_dim_values (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    dimension_code TEXT NOT NULL,
    code TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 0,
    confidence TEXT,
    evidence_type TEXT,
    evidence_verify TEXT,
    evidence_quote TEXT,
    evidence_url TEXT,
    as_of_date TEXT,
    created_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_etf_dim_values
    ON etf_dim_values (ticker, dimension_code, code);
CREATE INDEX IF NOT EXISTS ix_etf_dim_values_dim_code_ticker
    ON etf_dim_values (dimension_code, code, ticker);
CREATE INDEX IF NOT EXISTS ix_etf_dim_values_ticker
    ON etf_dim_values (ticker, dimension_code);

CREATE TABLE IF NOT EXISTS etf_dim_attributes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    dimension_code TEXT NOT NULL,
    scope_code TEXT,
    attr_key TEXT NOT NULL,
    value_text TEXT,
    value_num REAL,
    value_date TEXT,
    value_json TEXT,
    confidence TEXT,
    evidence_type TEXT,
    evidence_verify TEXT,
    evidence_quote TEXT,
    evidence_url TEXT,
    as_of_date TEXT,
    created_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_etf_dim_attributes
    ON etf_dim_attributes (
        ticker, dimension_code, COALESCE(scope_code, ''), attr_key
    );
CREATE INDEX IF NOT EXISTS ix_etf_dim_attributes_lookup
    ON etf_dim_attributes (dimension_code, scope_code, attr_key, value_text);

CREATE TABLE IF NOT EXISTS etf_underlying (
    underlying_id INTEGER PRIMARY KEY AUTOINCREMENT,
    underlying_name TEXT NOT NULL,
    underlying_type TEXT,
    identifier TEXT,
    country TEXT,
    currency TEXT,
    description TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_etf_underlying
    ON etf_underlying (underlying_type, identifier)
    WHERE identifier IS NOT NULL;

CREATE TABLE IF NOT EXISTS etf_underlying_link (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    underlying_id INTEGER NOT NULL,
    relationship_type TEXT NOT NULL DEFAULT 'PRIMARY',
    allocation_weight REAL,
    source_url TEXT,
    as_of_date TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_etf_underlying_link
    ON etf_underlying_link (ticker, underlying_id, relationship_type);
CREATE INDEX IF NOT EXISTS ix_etf_underlying_link_ticker
    ON etf_underlying_link (ticker);

CREATE TABLE IF NOT EXISTS etf_holding_snapshot (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    as_of_date TEXT,
    source_url TEXT,
    total_holdings INTEGER,
    weight_sum REAL,
    coverage_status TEXT,
    content_hash TEXT,
    parse_rule_version TEXT,
    note TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS etf_holding_detail (
    holding_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL,
    rank INTEGER,
    holding_name TEXT NOT NULL,
    holding_type TEXT,
    asset_class TEXT,
    ticker TEXT,
    isin TEXT,
    quantity REAL,
    market_value REAL,
    weight REAL,
    currency TEXT,
    option_type TEXT,
    strike_price REAL,
    expiration_date TEXT,
    maturity_date TEXT,
    as_of_date TEXT
);

CREATE INDEX IF NOT EXISTS ix_holding_snapshot_ticker_date
    ON etf_holding_snapshot (ticker, as_of_date);
CREATE INDEX IF NOT EXISTS ix_holding_detail_snapshot
    ON etf_holding_detail (snapshot_id);
CREATE INDEX IF NOT EXISTS ix_holding_detail_type_ticker
    ON etf_holding_detail (holding_type, ticker);

CREATE TABLE IF NOT EXISTS etf_product (
    ticker TEXT PRIMARY KEY,
    product_url TEXT,
    source_url TEXT,
    last_verified_at TEXT
);

CREATE TABLE IF NOT EXISTS security_lookup (
    ticker TEXT PRIMARY KEY,
    is_etf INTEGER,
    instrument_type TEXT,
    name TEXT,
    exchange TEXT,
    isin TEXT,
    in_base_library INTEGER NOT NULL DEFAULT 0,
    lookup_outcome TEXT,
    reason TEXT,
    updated_at TEXT
);

-- ---- Seed dictionaries ----------------------------------------------------
INSERT OR IGNORE INTO dim_definitions
    (dimension_code, dimension_name, dimension_name_zh, cardinality, value_type, is_core, sort_order)
VALUES
    ('HOLDING_CATEGORY', 'Holding Categories', '持仓类别', 'multi', 'code', 1, 1),
    ('UNDERLYING_TYPE', 'Underlying Type', '底层类型', 'multi', 'code', 1, 2),
    ('ASSET_CLASS', 'Asset Class', '资产类别', 'multi', 'code', 1, 3),
    ('TRACKING_TARGET', 'Tracking Target', '跟踪目标', 'single', 'text', 1, 4),
    ('MANAGEMENT_METHOD', 'Management Method', '管理方式', 'single', 'code', 1, 5),
    ('IS_FOF', 'is_FOF', '基金中的基金', 'bool', 'bool', 1, 6);

INSERT OR IGNORE INTO dim_codes (dimension_code, code, label, label_zh, parent_code, sort_order) VALUES
    ('ASSET_CLASS', 'FIXED_INCOME', 'Fixed Income', '固定收益', NULL, 1),
    ('ASSET_CLASS', 'EQUITY', 'Equity', '股票', NULL, 2),
    ('ASSET_CLASS', 'DERIVATIVES', 'Derivatives', '衍生品', NULL, 3),
    ('ASSET_CLASS', 'COMMODITY', 'Commodity', '商品', NULL, 4),
    ('ASSET_CLASS', 'CASH', 'Cash', '现金', NULL, 5),
    ('MANAGEMENT_METHOD', 'PASSIVE', 'Passive', '被动', NULL, 1),
    ('MANAGEMENT_METHOD', 'ACTIVE_SYSTEMATIC', 'Active - Systematic', '主动系统化', 'ACTIVE', 2),
    ('MANAGEMENT_METHOD', 'ACTIVE_DISCRETIONARY', 'Active - Discretionary', '主动主观', 'ACTIVE', 3),
    ('MANAGEMENT_METHOD', 'UNKNOWN', 'Unknown', '未知', NULL, 9),
    ('HOLDING_CATEGORY', 'ETF', 'ETF', 'ETF', NULL, 1),
    ('HOLDING_CATEGORY', 'OPTION', 'Option', '期权', NULL, 2),
    ('HOLDING_CATEGORY', 'FUTURE', 'Future', '期货', NULL, 3),
    ('HOLDING_CATEGORY', 'STOCK', 'Stock', '股票', NULL, 4),
    ('HOLDING_CATEGORY', 'SWAP', 'Swap', '掉期', NULL, 5),
    ('HOLDING_CATEGORY', 'BOND', 'Bond', '债券', NULL, 6),
    ('HOLDING_CATEGORY', 'CASH', 'Cash', '现金', NULL, 7),
    ('HOLDING_CATEGORY', 'COMMODITY', 'Commodity', '商品', NULL, 8),
    ('UNDERLYING_TYPE', 'STOCK', 'Stock', '个股', NULL, 1),
    ('UNDERLYING_TYPE', 'INDEX', 'Index', '指数', NULL, 2),
    ('UNDERLYING_TYPE', 'BOND', 'Bond', '债券', NULL, 3),
    ('UNDERLYING_TYPE', 'NON_INDEX_BASKET', 'Non-index Basket', '非指数组合', NULL, 4),
    ('UNDERLYING_TYPE', 'COMMODITY', 'Commodity', '商品', NULL, 5);

-- ---- Views ----------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_etf_six_dim AS
SELECT
  c.ticker,
  GROUP_CONCAT(DISTINCT CASE WHEN d.dimension_code = 'ASSET_CLASS' THEN d.code END) AS asset_classes,
  GROUP_CONCAT(DISTINCT CASE WHEN d.dimension_code = 'UNDERLYING_TYPE' THEN d.code END) AS underlying_types,
  GROUP_CONCAT(DISTINCT CASE WHEN d.dimension_code = 'HOLDING_CATEGORY' THEN d.code END) AS holding_categories,
  c.tracking_target,
  c.management_method,
  c.is_fof
FROM etf_classification c
LEFT JOIN etf_dim_values d ON d.ticker = c.ticker
GROUP BY c.ticker;

CREATE VIEW IF NOT EXISTS v_etf_underlying AS
SELECT
  l.ticker,
  u.underlying_name,
  u.underlying_type,
  u.identifier,
  l.relationship_type
FROM etf_underlying_link l
JOIN etf_underlying u ON u.underlying_id = l.underlying_id;

CREATE VIEW IF NOT EXISTS v_etf_holdings AS
SELECT
  s.snapshot_id, s.ticker, s.as_of_date, s.source_url,
  s.total_holdings, s.weight_sum, s.coverage_status, s.note,
  d.holding_id, d.rank, d.holding_name, d.holding_type, d.asset_class,
  d.ticker AS holding_ticker, d.isin, d.weight, d.currency,
  d.option_type, d.strike_price, d.expiration_date, d.maturity_date
FROM etf_holding_snapshot s
JOIN etf_holding_detail d ON d.snapshot_id = s.snapshot_id;
