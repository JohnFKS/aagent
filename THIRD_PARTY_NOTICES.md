# 第三方代码署名与许可

本项目从以下参考项目中移植了少量算法/结构设计。我们只复用算法与纪律，不引入其依赖、缓存文件或回测口径。

## a-stock-data

- 来源：<https://github.com/simonlin1212/a-stock-data>（V3.10.5，SKILL.md）
- 作者：Simon 林 / @linsizhen / simonlin0423@gmail.com
- 许可：Apache License 2.0（全文见 `docs/third_party/a-stock-data-APACHE-2.0.txt`）
- 复用内容：
  - `src/aquant/data/symbol.py`：代码归一化、市场前缀判定、聚宽 oid 转换与歧义拒绝逻辑，移植自 SKILL.md「市场前缀规则 / Ticker 格式归一化」，按本项目需要增加 `.BJ` 后缀与 A 股/北交所规则。
  - `src/aquant/data/quality.py` 的 `STALE_FROZEN_QUOTE`（成交量 0 且收盘价与上一交易日完全相同）判定思路，源自 `tencent_quote().is_stale`。
- 未复用：SKILL.md 整体架构、akshare/mootdx/iwencai 等依赖、指数成份快照与高频抓取端点。

## mootdxPlus

- 来源：<https://github.com/BiomancerGame/mootdxPlus>（mootdx 0.11.7 fork）
- 上游版权：Copyright (c) 2017 mootdx；许可：MIT（全文见 `docs/third_party/mootdxPlus-MIT.txt`）
- 复用内容：
  - `src/aquant/data/ttl_cache.py`：线程安全、单调时钟 TTL 缓存的结构，移植自 `mootdx/cache/timed.py::TTLCache`，去掉全局可变状态并加强 TTL/键校验。
  - `src/aquant/data/calendar.py`：`TradingCalendar` 的注入式 `days`/`loader`、日期归一化、前后交易日边界显式报错，移植自 `mootdx/calendar.py`。
- 未复用：复权/因子路径（外部 Sina 因子 + `ffill/fillna(1.0)`，与本项目 ADR-1 冲突）、pickle 缓存、mini-racer 节假日解析、tenacity 静默重试、扩展市场行情与 vipdoc 写入器。

本次移植的模块均在文件头保留了来源与许可声明。原始 ZIP 解压于 `projects/` 仅供研究，不参与运行时依赖。
