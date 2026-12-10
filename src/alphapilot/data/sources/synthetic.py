"""合成行情与合成多因子面板（迁移自 phase-01 fetcher.py 与 phase-7 factor_data.py）。

合成数据仅用于离线验证与流程跑通，始终显式标记 synthetic=True（R9/R10）。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime

import numpy as np
import pandas as pd

from alphapilot.data.panel import FactorPanel
from alphapilot.data.sources.base import to_date
from alphapilot.data.sources.fallback import mark_synthetic
from alphapilot.data.universe import SECTORS
from alphapilot.quant.rules.board import board_rule

_SYNTH_FULL_START = "2000-01-01"
_SYNTH_FULL_END = "2039-12-31"
_PANEL_PRICE_END = "20250228"
_PANEL_FIN_PERIODS = pd.date_range("2017-09-30", "2024-12-31", freq="QE")


def _symbol_seed(symbol: str) -> int:
    digest = hashlib.sha256(symbol.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def synthetic_ohlcv(
    symbol: str,
    start: date | datetime | pd.Timestamp | str,
    end: date | datetime | pd.Timestamp | str,
    *,
    start_price: float = 20.0,
    annual_return: float = 0.08,
    annual_vol: float = 0.30,
) -> pd.DataFrame:
    """生成窗口一致的合成不复权日线（固定 2000–2039 全区间生成再切片，增量更新结果完全一致）。"""
    s_ts = pd.Timestamp(to_date(start))
    e_ts = pd.Timestamp(to_date(end))
    full_dates = pd.bdate_range(_SYNTH_FULL_START, _SYNTH_FULL_END, name="date")
    n = len(full_dates)

    rng = np.random.default_rng(_symbol_seed(symbol))
    lim = board_rule(symbol).limit_pct
    dt = 1.0 / 252.0
    mu = (annual_return - 0.5 * annual_vol**2) * dt
    sigma = annual_vol * np.sqrt(dt)
    raw_ret = rng.normal(mu, sigma, size=n)
    ret = np.clip(raw_ret, -lim * 0.95, lim * 0.95)
    ret[0] = 0.0

    close = np.round(start_price * np.cumprod(1.0 + ret), 2)
    prev = np.concatenate([[close[0]], close[:-1]])
    open_ = np.round(
        np.clip(prev * (1.0 + rng.normal(0.0, sigma * 0.3, size=n)), prev * (1.0 - lim), prev * (1.0 + lim)),
        2,
    )
    spread = np.abs(rng.normal(0.0, sigma * 0.4, size=n))
    high = np.round(np.minimum(np.maximum(open_, close) * (1.0 + spread), prev * (1.0 + lim)), 2)
    low = np.round(np.maximum(np.minimum(open_, close) * (1.0 - spread), prev * (1.0 - lim)), 2)
    high = np.maximum(high, np.maximum(open_, close))
    low = np.minimum(low, np.minimum(open_, close))
    volume = np.round(rng.lognormal(mean=14.0, sigma=0.5, size=n) / 100.0) * 100.0
    amount = np.round(volume * (open_ + close) / 2.0, 2)

    df = pd.DataFrame(
        {
            "symbol": symbol,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "amount": amount,
        },
        index=full_dates.astype("datetime64[ns]"),
    )
    sliced = df.loc[s_ts:e_ts].copy()
    return mark_synthetic(sliced, True)


class SyntheticSource:
    """离线合成行情源（满足 DailyBarSource / AdjFactorSource 协议）。"""

    name: str = "synthetic"

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        return synthetic_ohlcv(symbol, start, end)

    def fetch_adj_factor(self, symbol: str) -> pd.DataFrame:
        df = pd.DataFrame(
            {"symbol": [symbol], "adj_factor": [1.0]},
            index=pd.DatetimeIndex([pd.Timestamp("2000-01-03")], name="date").astype("datetime64[ns]"),
        )
        return mark_synthetic(df, True)


def _board_of_qtc(code: str) -> str:
    if code.startswith("688"):
        return "科创板"
    if code.startswith("30"):
        return "创业板"
    return "主板"


def _size_z_last(log_mcap: np.ndarray) -> np.ndarray:
    return -(log_mcap - log_mcap.mean()) / log_mcap.std()


def synthetic_panel(n: int = 120, seed: int = 7) -> FactorPanel:  # noqa: PLR0912, PLR0915
    """合成多因子截面面板（与 qtc phase-7 factor_data.synthetic_panel 逐行对齐，保证 golden-synth 一致）。"""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2018-01-02", _PANEL_PRICE_END, name="date")
    t_len, sectors = len(dates), list(SECTORS)
    month_id = dates.to_period("M")
    months = month_id.unique()

    # ---- 股票静态属性 ----
    prefixes = ["600", "601", "603", "000", "002", "300", "688"]
    counts = [30, 15, 10, 20, 20, 15, 10]
    codes: list[str] = []
    for p, c in zip(prefixes, counts, strict=True):
        codes += [f"{p}{i:03d}" for i in rng.choice(np.arange(1, 999), size=c, replace=False)]
    codes = sorted(codes[:n])
    n = len(codes)
    sector = np.array(sectors)[rng.permutation(np.arange(n) % len(sectors))]
    log_mcap0 = rng.normal(np.log(4e10), 0.9, n)
    beta = rng.uniform(0.6, 1.4, n)
    size_rank = pd.Series(-log_mcap0).rank(pct=True).to_numpy()
    sigma = 0.011 + 0.012 * size_rank + rng.uniform(0, 0.006, n)
    float_ratio = rng.uniform(0.5, 1.0, n)
    late = rng.choice(n, 12, replace=False)
    lo = int(dates.searchsorted(pd.Timestamp("2019-03-01")))
    hi = int(dates.searchsorted(pd.Timestamp("2021-06-30")))
    list_date = pd.DatetimeIndex(
        [dates[int(rng.integers(lo, hi))] if i in late else pd.Timestamp("2015-01-05") for i in range(n)]
    )
    st_stocks = rng.choice(np.setdiff1d(np.arange(n), late), 3, replace=False)
    board = np.array([_board_of_qtc(c) for c in codes])

    # ---- 潜在特征（月度 AR(1)）----
    def ar1(phi: float, size: int) -> np.ndarray:
        x = np.zeros((len(months), size))
        x[0] = rng.normal(size=size)
        for t in range(1, len(months)):
            x[t] = phi * x[t - 1] + np.sqrt(1 - phi**2) * rng.normal(size=size)
        return x

    value_z, quality_z, sent_z = ar1(0.95, n), ar1(0.97, n), ar1(0.90, n)
    ep_lat = 0.055 + 0.035 * value_z
    roe_lat = np.clip(0.10 + 0.05 * quality_z, 0.02, None)

    # ---- 财报日程与业绩超预期 ----
    periods = _PANEL_FIN_PERIODS
    windows = {
        3: ((0, 4, 10), (0, 4, 30)),
        6: ((0, 7, 20), (0, 8, 31)),
        9: ((0, 10, 15), (0, 10, 31)),
        12: ((1, 3, 1), (1, 4, 30)),
    }
    surprise = rng.normal(size=(len(periods), n))
    ann = np.empty((len(periods), n), dtype="datetime64[ns]")
    for k, d in enumerate(periods):
        (y0, m0, d0), (y1, m1, d1) = windows[d.month]
        w_lo, w_hi = pd.Timestamp(d.year + y0, m0, d0), pd.Timestamp(d.year + y1, m1, d1)
        days = pd.bdate_range(w_lo, w_hi)
        ann[k] = days[rng.integers(0, len(days), n)].to_numpy()
    jump = np.zeros((t_len, n))
    for k in range(len(periods)):
        pos = dates.searchsorted(ann[k], side="right")
        ok = pos < t_len
        jump[pos[ok], np.where(ok)[0]] += 0.05 * surprise[k, ok]

    # ---- 因子收益 ----
    mkt = rng.normal(0.0003, 0.012, t_len)
    ind_ret = rng.normal(0, 0.005, (t_len, len(sectors)))
    size_mu = np.where(dates.year < 2021, 0.0002, 0.0004)
    crash = (dates >= pd.Timestamp("2024-01-02")) & (dates <= pd.Timestamp("2024-02-07"))
    size_mu = np.where(crash, -0.003, size_mu)
    size_mu = np.where((dates > pd.Timestamp("2024-02-07")) & (dates <= pd.Timestamp("2024-03-15")), 0.003, size_mu)
    f = {
        "value": rng.normal(0.00024, 0.002, t_len),
        "quality": rng.normal(0.00016, 0.0015, t_len),
        "size": size_mu + rng.normal(0, 0.003, t_len),
        "vol": rng.normal(-0.00035, 0.002, t_len),
        "sent": rng.normal(-0.00020, 0.002, t_len),
    }

    # ---- 逐日模拟 ----
    sec_idx = np.array([sectors.index(s) for s in sector])
    phi = 0.5 ** (1 / 8)
    u = np.zeros(n)
    log_p = np.log(20.0) + rng.normal(0, 0.5, n)
    log_mcap = log_mcap0.copy()
    ret = np.zeros((t_len, n))
    limit = np.where(board == "主板", 0.10, 0.20)
    st_window: dict[int, tuple[int, int]] = {}
    base_loc_raw = dates.get_loc(pd.Timestamp("2020-03-02"))
    assert isinstance(base_loc_raw, (int, np.integer))  # noqa: S101
    base_loc = int(base_loc_raw)
    for j, s in enumerate(st_stocks):
        a = base_loc + 120 * j
        st_window[int(s)] = (a, a + 250)

    def z(x: np.ndarray) -> np.ndarray:
        return (x - x.mean()) / x.std()

    vol_z = z(sigma)
    for mi, m in enumerate(months):
        rows = np.where(month_id == m)[0]
        size_z = -z(log_mcap)
        expo_mu = (
            f["value"][rows, None] * value_z[mi]
            + f["quality"][rows, None] * quality_z[mi]
            + f["size"][rows, None] * size_z
            + f["vol"][rows, None] * vol_z
            + f["sent"][rows, None] * sent_z[mi]
        )
        for k, t in enumerate(rows):
            eta = rng.normal(0, sigma)
            u_new = phi * u + 0.6 * sigma * rng.normal(size=n)
            r = beta * mkt[t] + ind_ret[t, sec_idx] + expo_mu[k] + eta + (u_new - u) + jump[t]
            lim = limit.copy()
            for s_idx, (a, b) in st_window.items():
                if a <= t < b:
                    lim[s_idx] = 0.05
                    r[s_idx] -= 0.002
            if t > 0:
                r = np.clip(r, -lim, lim)
            ret[t] = r
            u = u_new
            log_mcap += np.log1p(r)
    adj_close = np.exp(log_p) * np.cumprod(1 + ret, axis=0)

    # ---- 除息 ----
    adj_factor = np.ones((t_len, n))
    for yr in range(2018, 2025):
        yr_days = np.where((dates.year == yr) & ((dates.month == 6) | (dates.month == 7)))[0]
        ex_day = rng.choice(yr_days, n)
        m_loc_raw = months.get_loc(pd.Period(f"{yr}-06", "M"))
        assert isinstance(m_loc_raw, (int, np.integer))  # noqa: S101
        m_loc = int(m_loc_raw)
        dy = np.clip(0.015 + 0.01 * value_z[m_loc], 0.0, 0.05)
        for j in range(n):
            adj_factor[ex_day[j] :, j] /= 1 - dy[j]
    close = np.round(adj_close / adj_factor, 2)

    # ---- 开盘价与高低价 ----
    prev = np.vstack([close[0], close[:-1]])
    lim_arr = np.tile(limit, (t_len, 1))
    for s_idx, (a, b) in st_window.items():
        lim_arr[a:b, s_idx] = 0.05
    up, dn = np.round(prev * (1 + lim_arr), 2), np.round(prev * (1 - lim_arr), 2)
    open_ = np.clip(np.round(prev * (1 + 0.3 * ret + rng.normal(0, 0.3, (t_len, n)) * sigma), 2), dn, up)
    yizi = (ret >= lim_arr - 1e-9) & (rng.random((t_len, n)) < 0.4)
    open_ = np.where(yizi, close, open_)
    spread = np.abs(rng.normal(0, 0.4, (t_len, n))) * sigma
    high = np.minimum(np.maximum(open_, close) * (1 + spread), np.maximum(up, close))
    low = np.maximum(np.minimum(open_, close) * (1 - spread), np.minimum(dn, close))
    high, low = np.round(high, 2), np.round(low, 2)

    # ---- 股本与换手 ----
    total_shares = np.exp(log_mcap0) / close[0]
    float_shares = total_shares * float_ratio
    base_turn = 0.008 * np.exp(0.6 * _size_z_last(log_mcap0) + 0.3 * vol_z)
    turn = (
        base_turn
        * np.exp(0.35 * sent_z[months.get_indexer(month_id)])
        * (1 + 12 * np.abs(ret))
        * rng.lognormal(0, 0.25, (t_len, n))
    )
    volume = np.round(turn * float_shares / 100) * 100
    amount = volume * (open_ + close) / 2

    def frame(x: np.ndarray) -> pd.DataFrame:
        return pd.DataFrame(x, index=dates, columns=codes)

    wide = {
        "open": frame(open_),
        "high": frame(high),
        "low": frame(low),
        "close": frame(close),
        "adj_factor": frame(adj_factor),
        "volume": frame(volume),
        "amount": frame(amount),
        "float_shares": frame(np.tile(float_shares, (t_len, 1))),
        "total_shares": frame(np.tile(total_shares, (t_len, 1))),
    }

    # ---- 停牌与未上市 ----
    gone = pd.DataFrame(False, index=dates, columns=codes)
    for j, sym in enumerate(codes):
        gone.loc[: list_date[j] - pd.Timedelta(days=1), sym] = True
    for _ in range(20):
        j, a = int(rng.integers(n)), int(rng.integers(t_len - 70))
        gone.iloc[a : a + int(rng.integers(3, 60)), j] = True
    for fld in ("open", "high", "low", "close", "volume", "amount"):
        wide[fld] = wide[fld].mask(gone)

    info = pd.DataFrame(
        {
            "name": [f"合成{c}" for c in codes],
            "sector": sector,
            "industry": sector,
            "index": np.where(log_mcap0 >= np.median(log_mcap0), "沪深300", "中证500"),
            "board": board,
            "list_date": list_date,
        },
        index=pd.Index(codes, name="code"),
    )

    # ---- 财报 ----
    mcap_daily = pd.DataFrame(np.exp(log_mcap0) * adj_close / adj_close[0], index=dates, columns=codes)
    rows_list: list[pd.DataFrame] = []
    for k, d in enumerate(periods):
        if d >= dates[0]:
            mi_raw = months.get_loc(pd.Period(min(d, dates[-1]), "M"))
            assert isinstance(mi_raw, (int, np.integer))  # noqa: S101
            mi = int(mi_raw)
            mc = mcap_daily.asof(d).to_numpy()
        else:
            mi = 0
            mc = np.exp(log_mcap0)
        q_profit = ep_lat[mi] * mc / 4 * (1 + 0.6 * surprise[k])
        equity = np.maximum(ep_lat[mi], 0.01) / roe_lat[mi] * mc
        rows_list.append(
            pd.DataFrame({"code": codes, "end_date": d, "ann_date": ann[k], "q_profit": q_profit, "equity": equity})
        )
    fin = pd.concat(rows_list, ignore_index=True).sort_values(["code", "end_date"])
    fin["net_profit"] = fin.groupby(["code", fin["end_date"].dt.year])["q_profit"].cumsum()
    fin["revenue"] = fin["net_profit"] / 0.12
    shares_map = dict(zip(codes, total_shares, strict=True))
    fin["total_shares_end"] = fin["code"].map(shares_map)
    fin["eps"] = fin["net_profit"] / fin["total_shares_end"]
    fin["bvps"] = fin["equity"] / fin["total_shares_end"]
    fin["roe"] = fin["net_profit"] / fin["equity"] * 100
    revised = rng.random(len(fin)) < 0.3
    fin["latest_ann_date"] = pd.to_datetime(
        np.where(revised, fin["ann_date"] + pd.Timedelta(days=365), fin["ann_date"])
    )
    fin["ann_source"] = "实际披露"
    fin = fin[fin["ann_date"] >= fin["code"].map(dict(zip(codes, list_date, strict=True)))]
    fin = fin.drop(columns="q_profit").reset_index(drop=True)

    # ---- 基准指数 ----
    def index_path(level: float, beta_m: float, beta_s: float) -> tuple[np.ndarray, np.ndarray]:
        r = beta_m * mkt + beta_s * f["size"] + rng.normal(0, 0.002, t_len)
        c = level * np.cumprod(1 + r)
        o = np.concatenate([[level], c[:-1]]) * (1 + 0.2 * r)
        return o, c

    bench = pd.DataFrame(index=dates)
    for bname, (lv, bm, bs) in {
        "hs300": (3800.0, 1.0, 0.0),
        "zz500": (6000.0, 1.05, 0.5),
        "zz1000": (6500.0, 1.1, 0.9),
    }.items():
        o_arr, c_arr = index_path(lv, bm, bs)
        bench[f"{bname}_open"], bench[f"{bname}_close"] = o_arr, c_arr

    return FactorPanel(
        open=wide["open"],
        high=wide["high"],
        low=wide["low"],
        close=wide["close"],
        adj_factor=wide["adj_factor"],
        volume=wide["volume"],
        amount=wide["amount"],
        float_shares=wide["float_shares"],
        total_shares=wide["total_shares"],
        info=info,
        fin=fin,
        bench=bench,
        is_synthetic=True,
    )
