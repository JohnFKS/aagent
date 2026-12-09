"""Tushare / yfinance / FRED 三源的零网络桩测试。"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest

from aquant.data.provider import DAILY_COLUMNS
from aquant.data.fred_source import FredSource
from aquant.data.tushare_source import TushareSource
from aquant.data.yfinance_source import YFinanceSource

DATES = pd.date_range("2024-01-02", periods=3, freq="B")
D8 = [d.strftime("%Y%m%d") for d in DATES]
# chart 的 epoch 是 UTC 秒:用"交易所当地午夜"生成,回解后仍是当地交易日
TS = [int(pd.Timestamp(d, tz="America/New_York").timestamp()) for d in DATES]


# ---- Tushare --------------------------------------------------------------
def fake_tushare_request(api_name, params, fields):
    if api_name == "daily":
        return [
            {
                "trade_date": d,
                "open": 10.0 + i, "high": 11.0 + i,
                "low": 9.0 + i, "close": 10.5 + i,
                "vol": 1000.0 + i,  # 手
                "amount": 10500.0 + i,  # 千元
            }
            for i, d in enumerate(D8)
        ]
    if api_name == "adj_factor":
        return [{"trade_date": d, "adj_factor": 1.0 + i * 0.1} for i, d in enumerate(D8)]
    if api_name == "dividend":
        return [{
            "ann_date": "20240201", "record_date": "20240301",
            "ex_date": "20240305", "pay_date": "20240310",
            "cash_div_tax": 0.5,  # Tushare 口径:每股税前
        }]
    if api_name == "split":
        return [{"split_date": "20240402", "split_factor": 2.0}]
    if api_name == "suspend_d":
        return [{"trade_date": D8[1], "suspend_type": "D"}]
    if api_name == "stk_st":
        return [{"trade_date": D8[2], "type": "ST"}]
    if api_name == "stock_basic":
        return [{
            "ts_code": "000001.SZ", "symbol": "000001", "name": "平安银行",
            "list_date": "19910403", "delist_date": None, "list_status": "L",
            "industry": "银行",
        }]
    if api_name == "fund_basic":
        return []
    return []


def test_tushare_daily_units_factor_events_and_instruments():
    calls = []

    def request(api_name, params, fields):
        calls.append((api_name, params, fields))
        return fake_tushare_request(api_name, params, fields)

    src = TushareSource(["000001"], "2024-01-01", "2024-06-01", token="tok", client=request)
    oid = "000001.XSHE"
    daily = src.daily_raw(oid)
    assert list(daily.columns) == list(DAILY_COLUMNS)
    assert isinstance(daily.index, pd.DatetimeIndex) and daily.index.is_monotonic_increasing
    assert daily["close"].tolist() == [10.5, 11.5, 12.5]
    # 手→股 ×100,千元→元 ×1000
    assert daily["volume"].tolist() == [100000.0, 100100.0, 100200.0]
    assert daily["total_turnover"].tolist() == [10500000.0, 10501000.0, 10502000.0]

    factor = src.adjust_factor(oid)
    assert list(factor.index) == list(daily.index)
    assert factor.tolist() == [1.0, 1.1, 1.2]  # Tushare adj_factor 已是累计 hfq 因子
    assert (daily["close"] * factor).iloc[-1] == pytest.approx(12.5 * 1.2)

    div = src.dividends(oid)
    assert div["ex_dividend_date"].iloc[0] == 20240305
    assert div["dividend_cash_before_tax"].iloc[0] == pytest.approx(50.0)  # 每股 0.5 × 100 股
    assert div["round_lot"].iloc[0] == 100
    sp = src.splits(oid)
    assert sp["ex_date"].iloc[0] == 20240402000000
    assert sp["split_factor"].iloc[0] == 2.0
    assert src.suspended_days(oid) == [int(DATES[1].strftime("%Y%m%d"))]
    assert src.st_days(oid) == [int(DATES[2].strftime("%Y%m%d"))]

    inst = src.instruments()[0]
    assert inst["order_book_id"] == oid and inst["symbol"] == "平安银行"
    assert inst["type"] == "CS" and inst["round_lot"] == 100
    assert inst["listed_date"] == "1991-04-03"
    assert inst["industry_name"] == "银行"
    assert any(name == "daily" and params["ts_code"] == "000001.SZ" for name, params, _ in calls)
    assert src.warnings == []


def test_tushare_unavailable_endpoints_degrade_to_empty_with_warnings():
    def request(api_name, params, fields):
        if api_name == "daily":
            return fake_tushare_request(api_name, params, fields)
        raise RuntimeError(f"{api_name} 无权限")

    src = TushareSource(["600519"], "2024-01-01", "2024-06-01", token="tok", client=request)
    oid = "600519.XSHG"
    assert not src.daily_raw(oid).empty
    # 因子不可用必须失败,不能静默置 1.0(否则复权价全错)
    from aquant.data.tushare_source import TushareFactorUnavailableError
    with pytest.raises(TushareFactorUnavailableError):
        src.adjust_factor(oid)
    assert src.dividends(oid).empty and src.splits(oid).empty
    assert src.suspended_days(oid) == [] and src.st_days(oid) == []
    assert src.instruments()[0]["listed_date"] == "2024-01-01"
    assert any("dividend" in w for w in src.warnings)
    assert any("split" in w for w in src.warnings)


def test_tushare_http_payload_and_missing_token(monkeypatch):
    class Response:
        def json(self):
            return {"code": 0, "msg": None,
                    "data": {"fields": ["trade_date", "open", "high", "low", "close", "vol", "amount"],
                             "items": [[d, 10, 11, 9, 10.5, 100, 1000] for d in D8]}}

    class Client:
        def __init__(self):
            self.payloads = []

        def post(self, url, json):
            self.payloads.append((url, json))
            return Response()

    client = Client()
    src = TushareSource(["000001"], "2024-01-01", "2024-06-01", token="secret", client=client)
    daily = src.daily_raw("000001.XSHE")
    assert not daily.empty and daily["volume"].iloc[0] == 10000.0
    url, payload = client.payloads[0]
    assert url == TushareSource.API_URL
    assert payload["api_name"] == "daily" and payload["token"] == "secret"
    assert payload["fields"] == "trade_date,open,high,low,close,vol,amount"
    assert payload["params"]["start_date"] == "20240101"

    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    with pytest.raises(ValueError, match="TUSHARE_TOKEN"):
        TushareSource(["000001"], "2024-01-01", "2024-06-01")
    monkeypatch.setenv("TUSHARE_TOKEN", "from-env")
    assert TushareSource(["000001"], "2024-01-01", "2024-06-01").token == "from-env"


# ---- yfinance -------------------------------------------------------------
def chart_payload(symbol="AAPL", timestamps=None, *, closes=None, adj=None):
    timestamps = TS if timestamps is None else timestamps
    closes = [10.0, 10.5, 11.0] if closes is None else closes
    adj = [9.0, 9.5, 10.0] if adj is None else adj
    return {"chart": {
        "result": [{
            "meta": {"symbol": symbol, "exchangeTimezoneName": "America/New_York"},
            "timestamp": timestamps,
            "indicators": {
                "quote": [{
                    "open": [9.8 + i for i in range(len(timestamps))],
                    "high": [11.2 + i for i in range(len(timestamps))],
                    "low": [9.5 + i for i in range(len(timestamps))],
                    "close": closes,
                    "volume": [1_000_000.0 + i for i in range(len(timestamps))],
                }],
                "adjclose": [{"adjclose": adj}],
            },
            "events": {
                "dividends": {str(TS[1]): {"amount": 0.25, "date": TS[1]}},
                "splits": {str(TS[2]): {"numerator": 2, "denominator": 1, "date": TS[2]}},
            },
        }],
        "error": None,
    }}


def test_yfinance_ohlcv_factor_and_events():
    urls = []

    def fetch(url):
        urls.append(url)
        return chart_payload()

    src = YFinanceSource(["AAPL"], "2024-01-01", "2024-06-01", client=fetch)
    daily = src.daily_raw("AAPL")
    assert list(daily.columns) == list(DAILY_COLUMNS)
    assert daily["close"].tolist() == [10.0, 10.5, 11.0]
    assert daily["volume"].iloc[0] == 1_000_000.0
    assert daily["total_turnover"].iloc[0] == pytest.approx(10.0 * 1_000_000.0)
    assert list(daily.index) == list(DATES)

    factor = src.adjust_factor("AAPL")
    assert factor.iloc[0] == pytest.approx(0.9)
    assert factor.iloc[-1] == pytest.approx(10.0 / 11.0)
    assert src.dividends("AAPL")["dividend_cash_before_tax"].iloc[0] == pytest.approx(25.0)
    split = src.splits("AAPL")
    assert split["ex_date"].iloc[0] == int(DATES[2].strftime("%Y%m%d")) * 1_000_000
    assert split["split_factor"].iloc[0] == 2.0

    query = parse_qs(urlparse(urls[0]).query)
    assert query["period1"] and query["period2"]
    assert query["interval"] == ["1d"] and query["events"] == ["div,splits"]
    assert urls[0].startswith(YFinanceSource.CHART_URL + "AAPL?")
    assert src.instruments()[0]["listed_date"] == "2024-01-02"
    assert src.st_days("AAPL") == [] and src.suspended_days("AAPL") == []


def test_yfinance_hk_uses_hong_kong_local_session_date_and_explicit_oids():
    # 2024-01-02 23:00 UTC:纽约当地仍是 1/2,香港当地已是 1/3。
    instant = int(pd.Timestamp("2024-01-02 23:00:00", tz="UTC").timestamp())
    payload = chart_payload("0700.HK", timestamps=[instant], closes=[100.0], adj=[95.0])
    payload["chart"]["result"][0]["events"] = {}
    src = YFinanceSource(["0700.HK"], "2024-01-01", "2024-06-01", fetch_json=lambda url: payload)
    assert list(src.daily_raw("0700.HK").index) == [pd.Timestamp("2024-01-03")]
    assert src.oids == ["0700.HK"]  # 未显式给 oids 时不伪造 A 股代码

    mapped = YFinanceSource(
        ["0700.HK"], "2024-01-01", "2024-06-01",
        client=lambda url: payload, oids={"0700.HK": "000001.XSHE"},
    )
    assert mapped.oids == ["000001.XSHE"]
    assert list(mapped.daily_raw("000001.XSHE").index) == [pd.Timestamp("2024-01-03")]


def test_yfactor_jump_outside_events_is_warned():
    payload = chart_payload(closes=[10.0, 10.5, 11.0], adj=[5.0, 9.0, 9.5])
    payload["chart"]["result"][0]["events"] = {}
    src = YFinanceSource(["AAPL"], "2024-01-01", "2024-06-01", client=lambda url: payload)
    src.adjust_factor("AAPL")
    assert any("跳变" in w for w in src.warnings)


# ---- FRED ------------------------------------------------------------------
_CSV = "observation_date,GDP\n2024-01-01,100\n2024-02-01,.\n2024-03-01,102.5\n"


def fake_fred_get(url):
    if "fredgraph.csv" in url:
        return _CSV
    if "series/observations" in url:
        return {"observations": [
            {"date": "2024-01-01", "value": "99"},
            {"date": "2024-02-01", "value": "."},
            {"date": "2024-03-01", "value": "102"},
        ]}
    if "series/vintages" in url:
        return {"vintages": [{"date": "2024-06-01"}]}
    raise AssertionError(f"未预期的 URL: {url}")


def test_fred_series_csv_and_missing_values():
    urls = []
    src = FredSource(api_key="ignored", get=lambda url: urls.append(url) or fake_fred_get(url))
    df = src.series("GDP", start="2024-01-01", end="2024-03-31")
    assert list(df.columns) == ["value"]
    assert df.index.name == "date" and len(df) == 3
    assert df["value"].iloc[0] == 100.0 and pd.isna(df["value"].iloc[1])
    query = parse_qs(urlparse(urls[0]).query)
    assert query["id"] == ["GDP"] and query["cosd"] == ["2024-01-01"]
    assert query["coed"] == ["2024-03-31"]


def test_fred_observations_as_of_passes_vintage_date():
    urls = []
    src = FredSource(api_key="key123", get=lambda url: urls.append(url) or fake_fred_get(url))
    df = src.observations_as_of("GDP", "2024-06-01", start="2024-01-01", end="2024-03-31")
    query = parse_qs(urlparse(urls[0]).query)
    assert urlparse(urls[0]).path.endswith("/series/observations")
    assert query["series_id"] == ["GDP"] and query["api_key"] == ["key123"]
    assert query["file_type"] == ["json"] and query["vintage_date"] == ["2024-06-01"]
    assert query["observation_start"] == ["2024-01-01"] and query["observation_end"] == ["2024-03-31"]
    assert df["value"].tolist()[0] == 99.0 and pd.isna(df["value"].iloc[1])
    assert src.vintages("GDP") == [{"date": "2024-06-01"}]
    assert "/series/vintages?" in urls[-1]


def test_fred_api_key_required_only_for_api_endpoints(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    src = FredSource(client=fake_fred_get)
    assert not src.series("GDP").empty  # CSV 端点免密钥
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        src.observations_as_of("GDP", "2024-06-01")
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        src.vintages("GDP")
    monkeypatch.setenv("FRED_API_KEY", "env-key")
    assert FredSource().api_key == "env-key"
