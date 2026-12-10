"""因子引擎：注册表 + 截面预处理（实现 quant.contracts.FactorEngine，修复 K7）。"""

from collections.abc import Sequence
from datetime import date

import pandas as pd

from alphapilot.quant.contracts import PanelDataSourceLike
from alphapilot.quant.factors.preprocess import preprocess_panel
from alphapilot.quant.factors.registry import FactorContext, FactorRegistry, default_registry


class RegistryFactorEngine:
    """基于 FactorRegistry 的因子引擎（缓存键含 snapshot_id 与预处理参数，K7 修复）。"""

    def __init__(
        self,
        source: PanelDataSourceLike,
        names: Sequence[str],
        *,
        neutralize: bool = True,
        registry: FactorRegistry | None = None,
        use_tradable_mask: bool = True,
    ) -> None:
        reg = registry if registry is not None else default_registry()
        missing = [n for n in names if n not in reg]
        if missing:
            raise KeyError(f"配置中启用了未注册的因子：{missing}")
        self.source = source
        self.names = list(names)
        self.neutralize = neutralize
        self.registry = reg
        self.use_tradable_mask = use_tradable_mask
        self._raw: dict[tuple[object, ...], dict[str, pd.DataFrame]] = {}
        self._contexts: dict[tuple[object, ...], FactorContext] = {}
        self._clean: dict[tuple[object, ...], dict[str, pd.DataFrame]] = {}

    def _snapshot_key(self) -> str:
        return str(getattr(self.source.panel, "snapshot_id", None) or id(self.source.panel))

    def raw(self, dates: pd.DatetimeIndex) -> dict[str, pd.DataFrame]:
        key = (self._snapshot_key(), tuple(dates))
        if key not in self._contexts:
            self._contexts[key] = FactorContext(self.source.panel, dates)
            self._raw[key] = {}
        ctx = self._contexts[key]
        store = self._raw[key]
        for name in self.names:
            if name not in store:
                store[name] = self.registry.compute(name, ctx)
        return {name: store[name] for name in self.names}

    def panel(self, dates: pd.DatetimeIndex) -> dict[str, pd.DataFrame]:
        """预处理后的因子宽表：仅在可交易股票上标准化。"""
        idx = pd.DatetimeIndex(dates)
        key = (self._snapshot_key(), tuple(idx), self.neutralize, self.use_tradable_mask)
        store = self._clean.setdefault(key, {})
        todo = [n for n in self.names if n not in store]
        if todo:
            raw_map = self.raw(idx)
            mask = self.source.tradable(idx)["all"] if self.use_tradable_mask else None
            for name in todo:
                store[name] = preprocess_panel(
                    raw_map[name],
                    self.source.panel,
                    mask,
                    neutral=self.neutralize,
                    size_neutral=(name != "size"),
                )
        return {name: store[name] for name in self.names}

    def long_frame(self, dates: pd.DatetimeIndex) -> pd.DataFrame:
        clean = self.panel(dates)
        out = pd.concat({name: df.stack(future_stack=True) for name, df in clean.items()}, axis=1)
        out.index.names = ["date", "code"]
        return out

    def compute(self, dt: date | pd.Timestamp | str) -> pd.DataFrame:
        """计算单日截面因子矩阵（K7：调仓日区间覆盖完整面板日历，兼容 2025+ forward 日期）。"""
        ts = pd.Timestamp(dt)
        cal = self.source.calendar
        start_s = str(cal[0].date())
        end_s = str(cal[-1].date())
        rebal = self.source.rebalance_dates(start=start_s, end=end_s)
        dates = rebal if ts in rebal else pd.DatetimeIndex([ts])
        clean = self.panel(dates)
        frame = pd.DataFrame({name: clean[name].loc[ts] for name in self.names})
        frame.index.name = "code"
        return frame
