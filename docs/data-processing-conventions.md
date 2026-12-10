# 数据处理规范（AQ-Platform）

适用范围：bundle 构建、日线/因子落盘、跨源校验、缓存与容量管理、退市/ST/停牌处理。
核心原则：**真实价单一口径、复权因子单一路径、跨源先比价再回测、缓存不能破坏契约**。

## 1. 数据源分工

| 数据 | 主力源 | 补充源 | 说明 |
| --- | --- | --- | --- |
| A 股日线 | Baostock | AKShare（对比） | Baostock 历史长、含退市/ST/停牌字段 |
| 资金流/板块 | AKShare | — | 仅作研究补充，不作为 K 线主口径 |
| 合成数据 | SyntheticSource | — | 仅用于管线自测/演示，禁止当作真实回测结论 |

- `--source baostock` 为默认主力；配置 `TUSHARE_TOKEN` 后 Tushare 自动作为非复权日线对比源，否则用 AKShare。**低积分 Tushare（如 120 分）只能取非复权日线，没有 `adj_factor` 权限，不能作为回测主力**（因子置 1.0 会让复权价完全错误）；`cross_check` 会跳过无因子源的 hfq 比价，并禁止它被选为主力。
- AKShare 东财接口被限流时自动降级新浪；必须保留限速与重试，禁止循环暴力请求。

## 2. 价格与复权口径

- bundle 中 `daily_raw` 只存**真实价**（不复权）。
- 复权因子单独存储 `ex_cum_factor`，派生公式固定为：
  `hfq_price = raw_price * ex_cum_factor`
- **禁止混源**：
  - 不得用 A 源的原始价配 B 源的复权因子；
  - 不得在一段回测中途切换数据源。
- Baostock 侧因子由 `后复权收盘(adjustflag=1) / 真实收盘(adjustflag=3)` 计算。
- AKShare 侧因子同样由真实价与后复权价派生，不直接使用平台返回的复权价序列。

## 3. 跨源校验与超差回退

回测前必须执行 `python -m aquant.data.cross_check`（或构建 bundle 时自动执行）：

1. 取两源重叠日期，对比 `raw close` 与 `hfq close`。
2. 默认容差 `--cross-check-tolerance 0.005`（0.5%）。
3. 超差时按覆盖度评分选择源：
   - 标的覆盖 50%
   - 交易日覆盖 30%
   - 字段完整度 20%
4. 评分高者胜出；平分时保留当前主力源（默认 Baostock）。无复权因子权限的源不参与主力竞选。
5. 切换后整段回测只使用选中源，报告写入 `bundle/cross_check.json`。

> 实测中两源原始价常一致但复权价差异可达 10%~30%，原因多为分红/拆股处理不同。未经比价直接混用会导致回测收益不可信。

## 4. Bundle 与合约元数据

`instruments.pk` 必须包含 RQAlpha 6.5.0 所需字段，尤其：

- `order_book_id`、`symbol`、`type`、`listed_date`、`de_listed_date`、`round_lot`
- `exchange`、`board_type`、`market_tplus`、`status`、`special_type`
- ETF 额外 `fund_type`

经验教训：Baostock 构建若缺 `board_type`，下单时会触发
`AttributeError: 'Instrument' object has no attribute 'board_type'`，导致回测失败。
`board_type` 映射：`688*` → `KSH`，`300/301*` → `GEM`，`4/8/92*` → `BJS`，其余 → `MainBoard`。

涨跌停限价按板块、上市首日、ST 状态计算；bundle 自检需输出 `limit_up/limit_down` 抽样值核对。

## 5. ST / 停牌 / 退市

- Baostock `tradestatus=0` → 停牌日；`isST=1` → ST 日，直接落盘，不靠推断。
- 退市信息取 `query_stock_basic` 的 `outDate` 与 `status`，写入 `de_listed_date`，不得默认全部 “未退市”。
- 免费源处理参差，必须自行校验：
  - 退市日之后不得有 bar；
  - ST 区间强制 ±5% 涨跌停；
  - 停牌日无成交且撮合不成交。
- AKShare 若无法稳定提供 ST/退市字段，应在元数据中标注局限，不得伪造数据。

## 6. 缓存与容量控制

### 6.1 限速与缓存

- AKShare 每次请求前随机 sleep `0.5~1.0s`，失败重试不超过 3 次。
- 资金流/板块接口使用更保守的限速和独立缓存。
- 禁止对免费源做无节制的循环全市场请求。

### 6.2 DuckDB 缓存

- 默认缓存目录：`~/.aquant/cache/duckdb`。
- 按 `source_key`（源 + codes + 区间）隔离数据库文件，避免不同口径混缓存。
- 表：`daily_raw`、`adjust_factor`、`json_cache`、`access`。
- 命中缓存不再回源；未命中才抓取并写入。
- 容量控制：
  - `--cache-retention-days N`：仅保留最近 N 天；
  - `--cache-max-mb M`：超限按 `access.last_access` 淘汰最久未用标的，并执行 `CHECKPOINT`；
  - 构建新口径 bundle 前，如缓存 key 未变但元数据已改，必须清理对应 `.duckdb` 文件。

## 7. 数据质量门禁（强制）

### 7.0 覆盖门禁：拉不到数据就拒绝回测

`run_backtest` 在启动 RQAlpha 之前统一执行：

1. 从策略源码与基准提取请求 OID；
2. `ensure_coverage(..., strict=True)` 尝试补齐区间/标的；补全失败、开关关闭、
   合成数据、超限、锁超时、复权因子缺失、真实基准无法重新获取 → 抛
   `DataUnavailableError`，API 映射 422，**不进入撮合**；
3. `verify_request_coverage()` 逐 OID 检查请求区间内确有 bar，防止源返回空帧被
   `build_bundle` 静默收下；
4. 运行结束后核对实际回测末日，RQAlpha 的区间裁剪不再被误报为"请求区间成功"。

`None` 只表示"已覆盖无需动作"。合成 bundle 默认拒绝，测试需
`AQUANT_ALLOW_SYNTHETIC_BACKTEST=1`。冻结快照禁止自动扩展。

**数据不会报错，你得自己查。** 门禁在两处强制执行：bundle 构建完成后（`build_bundle` 写
`quality_report.json`，有 error 直接失败退出）、每次回测开始前（`run_backtest` 调
`validate_bundle`，有 error 抛 `DataQualityError`，API 映射为 422）。
自动扩展（`ensure_coverage`）在原子换目录前也跑同一套检查。

检查项（`src/aquant/data/quality.py`）：

- 结构：非空、DatetimeIndex 升序、无重复日期、必需列齐全。
- 缺失率：**必需列缺失 > 5% 即拒绝**（默认阈值 `QualityConfig.max_missing_ratio`）。
- **零成交量**：当日不在 `suspended_days` 集合即为 error —— 这是"数据源返回空值被当作
  当天没人成交"那类事故的直接拦截；停牌日的零量是预期行为。
- 价格：`close > 0`、`volume >= 0`、`high/low` 包住 `open/close`。
- 极端日收益（默认 |r| > 22%）：默认 warning（真实拆股/分红会跳空），可配置升级为 error。
- 日历连续性：期望交易日缺行且非停牌 → warning（可配置升级为 error）。
- 跨源报告 `cross_check.json` 存在且记录差异与选源原因。

手动检查与报告：

```bash
python -m aquant.data.quality ~/.aquant/bundle --json   # 0=通过 / 1=有错误
GET /api/data/quality                                    # 网页「数据管理」可直读报告
```

`AQUANT_SKIP_DATA_QUALITY=1` 只供隔离排查，结果不得用于任何决策。

## 7.1 原始层/加工层与冻结快照

- **原始层**：`~/.aquant/cache/raw/<源>/<类别>/<sha256>`，源响应**原样**写入、只读、
  内容寻址、永不覆盖或淘汰（`src/aquant/data/raw_store.py:archive_source`）。
  `build_bundle` 与自动扩展默认在缓存包装**之前**归档；出问题可用 `replay()` 回放对账。
- **加工层**：DuckDB/Parquet 缓存与 bundle，可随时从原始层重建、可淘汰。
- **冻结快照**：回测前把加工层复制成只读快照（`~/.aquant/snapshots/<as_of>_<摘要8>`），
  逐文件记录 `size + sha256`，manifest 记下 `as_of`、来源与汇总 `digest`。
  回测只读快照；`AQUANT_BUNDLE_SNAPSHOT=<名字>` 时优先于 `AQUANT_BUNDLE_PATH`，
  哈希校验失败直接拒绝。快照不会被自动扩展覆盖。

```bash
python -m aquant.data.snapshot create ~/.aquant/bundle --json
python -m aquant.data.snapshot list --json
python -m aquant.data.snapshot verify <name>
```

## 7.2 财务数据的 PIT 对齐

财务字段按**公告日**而非报告期末日可用（`src/aquant/data/fundamentals.py`）：

- `FinancialStore.as_of(oid, date)` 只取 `ann_date <= date` 的最新记录；
- `FinancialFieldFactor` 以 `FactorInput.date` 为唯一时间锚，注册为因子类型
  `financial_field`（`roe_pit` 等）；
- 宏观序列优先 FRED 的 `vintage_date` / `observation_as_of`，不用修订后的最终值回测历史决策。

## 7.3 数据源选择顺序

先确定"什么市场、什么频率、什么类型"，再决定装什么源。不要六个全接：

- A 股日线：Tushare/Baostock 主力，另一个备用，AKShare 只补冷门；
- 海外：Yahoo Finance 主力，AKShare 补充；宏观：FRED（带修订历史）；
- 东方财富终端/Excel 导出适合不写代码的人工查看，没有编程接口，不进流水线。

源注册与工厂在 `src/aquant/data/sources.py`；`python -m aquant.data.cross_check` 可独立比价。

### 7.3.1 数据源优先级与东财防封

参考 a-stock-data ``SKILL.md`` ``数据源优先级 & 东财防封`` 一章，本平台遵循以下原则：

| 优先级 | 数据源 | 协议 | 封 IP 风险 | 用途 |
|---|---|---|---|---|
| **1（首选）** | **腾讯财经** | HTTP | **不封 IP**（K 线单入口约 600 次后限流，已三入口轮换） | 实时价 / PE / PB / 市值 / 换手率 / 涨跌停 / 指数 / ETF / 日周月与分钟 K 线 |
| **2** | **交易所 / 官方机构** | HTTP | 极低（避免高频） | 通达信盘后包、沪深北交易所、五家期货交易所、上金所、中债、中国货币网、中证 / 国证、人民银行、国家统计局 |
| **3** | 新浪 / 巨潮 / 同花顺 / 百度 / 财联社 / 华尔街见闻 / 央视网 / 申万 | HTTP | 低 | 财报三表、复权因子、研报列表、一致预期、热点与北向、带均线 K 线、快讯、新闻联播、行业变迁 |
| **4** | **mootdx（通达信）** | TCP 7709 | 不封 IP | 财务快照、F10「最新提示」正常；<strong>K 线 / 盘口 / 逐笔 2026-09 起返回空（#52）</strong>，逐笔改用腾讯 §1.4 |
| **5（仅独有数据）** | **东财 eastmoney** | HTTP | **中 — 有风控会封 IP** | 龙虎榜 / 解禁 / 两融 / 大宗 / 股东户数 / 分红 / 资金流 / 研报 PDF / 个股新闻 / 全球资讯 / ST 名单 / LPR / 事件驱动 / 可转债（已统一走 ``em_get()`` 限流） |
| 需 Key | **iwencai** | OpenAPI | 低 | NL 语义搜索研报（唯一需要 Key 的来源） |

> **原则**：能用腾讯 / 交易所官方，就别用东财。行情 / K 线 / 实时价 / 市值 / 财务三表能从腾讯、交易所官方或新浪拿到的，一律走它们。mootdx 行情命令 2026-09 起失效（#52），只用于财务与 F10。东财只用于它独有、别处拿不到的数据，且全部走 ``em_get()`` 内置限流。

#### ``em_get()`` 使用铁律

凡是调用东财接口，必须经由 ``aquant.data.priority.em_get()`` 统一查询入口，它自动做到：

1. **串行，不并发**——绝不对东财开多线程/协程并发请求
2. **每次间隔 ≥ 1.0 秒 + 随机抖动**（QPS ≤ 2），批量筛选时调大到 1.5~2 秒
3. **复用 HTTP 会话**（Keep-Alive），不要每次新建连接
4. **带正常 UA + Referer**（本模块已配好 UA 与 Referer）
5. **批量场景每只股票之间 sleep**——AI 跑批量循环（如筛选 100 只股逐个拉龙虎榜/资金流）是被封的头号元凶

#### TDX (通达信) 数据集成说明

- 本项目自 V3.0 起移除 akshare 依赖，所有数据源改为直连 HTTP API，**除 mootdx（通达信）外**。
- 通达信 TCP 服务器已在 2026-09 起出现公开行情命令返回空（#52），但 **财务快照 / F10「最新提示」正常**。因此：
  - **行情/ K 线**：优先腾讯 ``tencent_kline()`` / 通达信官网盘后包 ``tdx_daily_package()``
  - **财务/ F10**：可使用 ``TdxSource``（财务模式），或 mootdxPlus `finance()` / `F10()` 接口
  - **逐笔 / 盘口**：已改走腾讯 ``tencent_ticks()`` / ``quote_depth()``（mootdxPlus 增强接口）
- ``TdxSource`` 注册为可选备胎数据源（需 pip install ``'aquant[tdx]'``，依赖 ``mootdx`` 与 ``mootdxplus``），当 Baostock/AKShare 均不可用时可作兜底；不作为主力用于回测日线。

> **已完成**：在 `src/aquant/data/priority.py` 中提供 ``DataSourcePriority`` 表与 ``em_get()`` 工具；在 ``src/aquant/data/tdx_source.py`` 中实现 ``TdxSource`` 与 ``TdxEnhancedClient``（映射 mootdxPlus P1/P2 能力）并注册到 `sources.py`。

### 7.3.2 源间跨校验

与已有 ``cross_check`` 机制类似，当使用多源（如 Baostock + TDX 财务）时，应在 bundle 构建前执行：

```bash
python -m aquant.data.cross_check \
  --source1 baostock --source2 tdx \
  --codes 000001,600519 --start 2021-01-01 --end 2026-11-15
```

输出 ``cross_check.json`` 记录原始价/复权价的差异、选源原因，供后续回测报告展示。

> **已完成**：在 ``src/aquant/validation/`` 中增补跨源比价逻辑，见 ``src/aquant/validation/cross_check.py``（待后续补充）。

## 8. 存储与安全

- 数据 bundle 与缓存放在用户目录，不提交 Git。
- LLM API 密钥保存在 `~/.aquant/llm_settings.json`，权限 `0600`，接口只返回脱敏值。
- 第三方镜像下载的源码需核对来源；公开仓库快照可用于运行，但生产环境应固定 commit。
- 不要将真实账户、密钥、个人隐私信息写入策略代码或回测报告。

## 9. 推荐的完整流程

```bash
# 1) 构建真实 bundle（含跨源校验和 DuckDB 缓存）
python -m aquant.data.build_bundle \
  --source baostock --codes 000001,600519 \
  --start 2021-01-01 --end 2026-11-15 \
  --out ~/.aquant/bundle-baostock \
  --cache duckdb --cache-max-mb 512 --cache-retention-days 3650

# 2) 策略代码校验
python -m aquant.cli validate strategies/demo_ma_cross.py

# 3) 质检（构建时已跑过,这里可复查）
python -m aquant.data.quality ~/.aquant/bundle-baostock --json

# 4) 冻结快照,回测用只读数据
python -m aquant.data.snapshot create ~/.aquant/bundle-baostock --json
export AQUANT_BUNDLE_SNAPSHOT=<上一步输出的名字>

# 5) 回测 + 分层验证 + 竞技场（也可通过 MCP 工具执行）
```

相关实现：`src/aquant/data/bundle.py`、`limits.py`、`cross_check.py`、`duckdb_cache.py`、`src/aquant/validation/`。
