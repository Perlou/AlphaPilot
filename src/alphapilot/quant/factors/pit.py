"""财报 Point-in-Time 对齐与 TTM/单季派生（迁移自 factor_tools.py，R15）。"""

from collections.abc import Sequence
from typing import Literal

import numpy as np
import pandas as pd

from alphapilot.quant.contracts import FactorPanelLike


def report_deadline(end_date: pd.Series) -> pd.Series:
    """法定披露截止日：一季报 4/30、半年报 8/31、三季报 10/31、年报次年 4/30。"""
    dt = pd.to_datetime(end_date)
    month = dt.dt.month
    year = dt.dt.year
    out = pd.Series(pd.NaT, index=dt.index, dtype="datetime64[ns]")
    for m, (dy, dm, dd) in {3: (0, 4, 30), 6: (0, 8, 31), 9: (0, 10, 31), 12: (1, 4, 30)}.items():
        sel = month == m
        if bool(sel.any()):
            out.loc[sel] = pd.to_datetime(
                pd.DataFrame({"year": year[sel] + dy, "month": dm, "day": dd}),
                errors="coerce",
            ).to_numpy()
    return out


def add_fin_derived(fin: pd.DataFrame) -> pd.DataFrame:
    """在累计值口径的财报长表上派生 net_profit_ttm、net_profit_q 与 np_q_yoy。"""
    df = fin.sort_values(["code", "end_date"]).reset_index(drop=True).copy()
    key = df.set_index(["code", "end_date"])["net_profit"]

    def _lookup(series: pd.Series, dates: pd.Series) -> np.ndarray:
        idx = pd.MultiIndex.from_arrays([df["code"], dates])
        return series.reindex(idx).to_numpy(dtype=float)

    ed = pd.to_datetime(df["end_date"])
    last_annual = pd.to_datetime(pd.DataFrame({"year": ed.dt.year - 1, "month": 12, "day": 31}))
    same_last = ed - pd.DateOffset(years=1)
    prev_q = ed - pd.offsets.QuarterEnd(1)
    np_arr = df["net_profit"].to_numpy(dtype=float)
    is_annual = (ed.dt.month == 12).to_numpy(dtype=bool)
    is_q1 = (ed.dt.month == 3).to_numpy(dtype=bool)

    df["net_profit_ttm"] = np.where(is_annual, np_arr, np_arr + _lookup(key, last_annual) - _lookup(key, same_last))
    df["net_profit_q"] = np.where(is_q1, np_arr, np_arr - _lookup(key, prev_q))

    q_key = df.set_index(["code", "end_date"])["net_profit_q"]
    q_last = _lookup(q_key, same_last)
    np_q = df["net_profit_q"].to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        df["np_q_yoy"] = np.where(np.abs(q_last) > 0, (np_q - q_last) / np.abs(q_last), np.nan)
    return df


def pit_merge(
    panel: FactorPanelLike,
    dates: pd.DatetimeIndex,
    cols: Sequence[str],
    *,
    how: Literal["ann", "deadline", "report"] = "ann",
    fin: pd.DataFrame | None = None,
    max_age_days: int = 500,
) -> dict[str, pd.DataFrame]:
    """把财报数据按 Point-in-Time 对齐到调仓日（R15：allow_exact_matches=False 且剔除报告期倒退）。"""
    fin_df = add_fin_derived(panel.fin) if fin is None else fin.copy()
    avail_map: dict[str, pd.Series] = {
        "ann": fin_df["ann_date"],
        "deadline": report_deadline(fin_df["end_date"]),
        "report": fin_df["end_date"],
    }
    avail = avail_map[how]
    col_list = list(cols)
    f = fin_df[["code", "end_date", *col_list]].assign(avail=pd.to_datetime(avail).astype("datetime64[ns]"))
    f = f.dropna(subset=["avail"]).sort_values(["avail", "end_date"])
    f = f[f["end_date"] >= f.groupby("code")["end_date"].cummax()]
    f["code"] = f["code"].astype(str)

    codes = panel.codes.astype(str)
    dates_ns = pd.DatetimeIndex(dates).astype("datetime64[ns]")
    left = pd.DataFrame(
        {
            "date": np.repeat(dates_ns.to_numpy(), len(codes)),
            "code": np.tile(codes.to_numpy(), len(dates_ns)),
        }
    )
    merged = pd.merge_asof(
        left,
        f,
        left_on="date",
        right_on="avail",
        by="code",
        direction="backward",
        allow_exact_matches=False,
    )
    stale = (merged["date"] - pd.to_datetime(merged["end_date"])).dt.days > max_age_days
    out: dict[str, pd.DataFrame] = {}
    for c in [*col_list, "end_date"]:
        vals = merged[c].where(~stale)
        piv = (
            pd.DataFrame({"date": merged["date"], "code": merged["code"], "v": vals})
            .pivot(index="date", columns="code", values="v")
            .reindex(index=dates, columns=panel.codes)
        )
        out[c] = piv
    return out
