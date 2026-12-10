"""可交易性过滤（迁移自 factor_tools.py，依赖 quant.contracts.FactorPanelLike 保持 quant 零依赖 data）。"""

import numpy as np
import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike
from alphapilot.quant.rules.board import CHINEXT_20PCT_DATE, ST_RULE_CHANGE_DATE


def infer_st(panel: FactorPanelLike, window: int = 60) -> pd.DataFrame:
    """用过去 window 个交易日的 ±5% 涨跌停特征反推主板 ST 状态（只用过去数据）。

    2026-07-06 起主板 ST 涨跌幅改为 ±10%，反推法失效，该日期及之后一律返回 False（K4）。
    """
    close = panel.close
    prev = close.ffill().shift(1)
    up5 = (prev * 1.05).round(2)
    dn5 = (prev * 0.95).round(2)
    at_limit = (((close - up5).abs() < 0.001) & (close >= panel.high - 0.001)) | (
        ((close - dn5).abs() < 0.001) & (close <= panel.low + 0.001)
    )
    ex_day = panel.adj_factor.ne(panel.adj_factor.shift(1))
    big = ((close / prev - 1.0).abs() > 0.0525) & ~ex_day
    hits = at_limit.astype(float).rolling(window, min_periods=1).sum()
    bigs = big.astype(float).rolling(window, min_periods=1).sum()
    main = (panel.info["board"] == "主板").reindex(panel.codes).fillna(False).to_numpy(dtype=bool)
    inferred = (hits >= 2) & (bigs == 0) & close.notna() & main
    cutoff = pd.Timestamp(ST_RULE_CHANGE_DATE)
    inferred.loc[inferred.index >= cutoff, :] = False
    return inferred


def limit_pct_panel(panel: FactorPanelLike, st: pd.DataFrame | None = None) -> pd.DataFrame:
    """宽表涨跌幅限制：主板 10%；创业板 2020-08-24 起 20%；科创板 20%；北交所 30%；主板 ST 在 2026-07-06 前 5%。"""
    cal = panel.dates
    board = panel.info["board"].reindex(panel.codes)
    lim = pd.DataFrame(0.10, index=cal, columns=panel.codes)
    lim.loc[:, (board == "科创板").fillna(False).to_numpy(dtype=bool)] = 0.20
    lim.loc[:, (board == "北交所").fillna(False).to_numpy(dtype=bool)] = 0.30
    lim.loc[cal >= pd.Timestamp(CHINEXT_20PCT_DATE), (board == "创业板").fillna(False).to_numpy(dtype=bool)] = 0.20
    if st is not None:
        st_lim = pd.Series(np.where(cal < pd.Timestamp(ST_RULE_CHANGE_DATE), 0.05, 0.10), index=cal)
        lim = lim.mask(st.shift(1, fill_value=False), st_lim, axis=0)
    return lim


def tradable_status(
    panel: FactorPanelLike,
    dates: pd.DatetimeIndex,
    min_list_days: int = 365,
) -> dict[str, pd.DataFrame]:
    """调仓日 t 的可交易性布尔宽表集合：listed、trading、not_st、buyable 与 all。"""
    cal = panel.dates
    pos = cal.get_indexer(dates)
    st = infer_st(panel)
    lim = limit_pct_panel(panel, st)
    list_date = pd.to_datetime(panel.info["list_date"]).reindex(panel.codes)
    listed = pd.DataFrame(
        (dates.to_numpy()[:, None] - list_date.to_numpy()[None, :]) >= np.timedelta64(min_list_days, "D"),
        index=dates,
        columns=panel.codes,
    )
    trading = panel.volume.iloc[pos].set_axis(dates).gt(0)
    not_st = ~st.iloc[pos].set_axis(dates)
    nxt = np.minimum(pos + 1, len(cal) - 1)
    close_t = panel.close.iloc[pos].to_numpy(dtype=float)
    up_next = np.round(close_t * (1.0 + lim.iloc[nxt].to_numpy(dtype=float)), 2)
    open_next = panel.open.iloc[nxt].to_numpy(dtype=float)
    with np.errstate(invalid="ignore"):
        buyable = pd.DataFrame(
            ~np.isnan(open_next) & (open_next < up_next - 0.001),
            index=dates,
            columns=panel.codes,
        )
    all_ok = listed & trading & not_st & buyable
    return {"listed": listed, "trading": trading, "not_st": not_st, "buyable": buyable, "all": all_ok}


def tradable_mask(panel: FactorPanelLike, dates: pd.DatetimeIndex, min_list_days: int = 365) -> pd.DataFrame:
    return tradable_status(panel, dates, min_list_days=min_list_days)["all"]
