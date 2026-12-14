"""另类数据源协议：东财实时采集（可选网络）与确定性合成语料生成器（严守 R2 & 诚实性原则六）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time
from typing import Literal, Protocol

import numpy as np
import pandas as pd

from alphapilot.data.alt.models import AltDocType, AltDocument
from alphapilot.data.panel import FactorPanel
from alphapilot.quant.alt.pit import SHANGHAI_TZ, map_effective_trade_date


class AltDataSource(Protocol):
    """另类数据采集源统一接口。"""

    source_name: str
    is_synthetic: bool

    def fetch_documents(
        self,
        *,
        symbols: Sequence[str],
        start: date,
        end: date,
        calendar: Sequence[date],
        doc_types: Sequence[AltDocType] = ("news", "announcement", "report"),
    ) -> list[AltDocument]: ...


_POS_NEWS_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("公司订单增长显著，主营业务毛利率提升", "机构调研显示公司核心产品需求强劲，现金流改善且产能扩张稳步推进。"),
    ("龙头企业业绩预增超预期，新产品获批落地", "受下游景气度回升带动，公司营收增长显著，盈利能力创新高。"),
    ("多家机构上调评级，战略合作打开成长空间", "公司稳健增长趋势明确，高分红方案提升股东回报。"),
)

_NEG_NEWS_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("公司业绩预亏且净利润下滑，毛利率下滑承压", "下游需求疲软导致订单不及预期，公司面临资产减值与现金流恶化压力。"),
    ("重要股东减持计划落地，监管问询引发市场担忧", "公告披露存在商誉减值与重大诉讼风险，机构下调评级。"),
    ("部分产线停产影响当期交付，亏损幅度扩大", "公司短期经营承压，债务违约与警示函风险仍待化解。"),
)

_NEU_NEWS_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("公司召开年度股东大会并例行披露经营简报", "会议审议通过常规治理议案，公司日常生产经营保持平稳运行。"),
    ("行业协会发布季度运行数据，产业链库存趋于平稳", "报告总结行业供需结构变化，各环节报价维持区间震荡。"),
)

_POS_ANN_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("关于业绩预增与股份回购方案的公告", "公司预计本期净利润大幅增长，拟以自有资金实施股份回购并推动现金分红。"),
    ("关于重大中标及股东增持进展的公告", "控股股东完成增持计划，同时公司签署重大中标合同，订单增长明确。"),
)

_NEG_ANN_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("关于业绩预亏与商誉减值计提的公告", "因核心子公司经营不及预期，预计计提大额商誉减值导致当期亏损。"),
    ("关于收到行政处罚及股东减持提示性公告", "公司收到监管警示函与行政处罚决定书，部分股东拟实施减持。"),
)

_REPORT_THEMES: tuple[tuple[str, str, str], ...] = (
    (
        "低波动红利与自由现金流因子深度研究",
        "自由现金流充沛且历史波动率偏低的优质蓝筹在震荡市中展现显著防御溢价。"
        "通过剔除高换手投机标的并结合现金分红稳定性，可有效降低组合回撤并提升夏普比率。",
        "lowvol_dividend",
    ),
    (
        "业绩预增公告漂移与盈余动量专题研报",
        "A 股业绩预增与超预期公告发布后存在显著盈余公告后漂移效应（PEAD）。"
        "在严格遵守 15:00 收盘后事件顺延至下一交易日的口径下，公告情绪与成交量确认可形成稳定超额收益。",
        "earnings_pead",
    ),
    (
        "高换手反转与流动性冲击实证分析",
        "短期换手率异常放大往往伴随情绪过热与筹码松动，次月横截面往往呈现显著均值回归特征。"
        "结合停牌过滤与市值中性化后，低换手因子在沪深全市场样本内具备较高信息比率。",
        "turnover_reversal",
    ),
)


class SyntheticAltSource:
    """确定性合成另类数据源（支持纯噪声模式与植入情绪信号模式，严格标记 `is_synthetic=True`）。"""

    source_name: str = "synthetic"
    is_synthetic: bool = True

    def __init__(
        self,
        *,
        panel: FactorPanel | None = None,
        seed: int = 20261214,
        mode: Literal["null", "planted"] = "planted",
        signal_strength: float = 0.75,
        future_canary_date: date | None = None,
        future_canary_marker: str = "FUTURE_CANARY_QUANTUM_2099",
    ) -> None:
        self._panel = panel
        self._seed = seed
        self._mode = mode
        self._signal_strength = signal_strength
        self._future_canary_date = future_canary_date
        self._future_canary_marker = future_canary_marker

    def fetch_documents(  # noqa: PLR0912, PLR0915
        self,
        *,
        symbols: Sequence[str],
        start: date,
        end: date,
        calendar: Sequence[date],
        doc_types: Sequence[AltDocType] = ("news", "announcement", "report"),
    ) -> list[AltDocument]:
        rng = np.random.default_rng(self._seed)
        cal = [d for d in sorted(set(calendar)) if start <= d <= end]
        if not cal or not symbols:
            return []

        docs: list[AltDocument] = []
        want = set(doc_types)

        # 若为植入模式且提供了行情面板，用未来 5 日真实超额收益的方向生成“盘前/盘中已发布”的利好/利空新闻与公告
        fwd_dir: pd.DataFrame | None = None
        if self._mode == "planted" and self._panel is not None:
            fwd5 = self._panel.adj_close.shift(-5) / self._panel.adj_close - 1.0
            cs_med = fwd5.median(axis=1)
            fwd_dir = fwd5.sub(cs_med, axis=0)

        sym_list = [str(s) for s in symbols]
        if "news" in want or "announcement" in want:
            for d_idx, td in enumerate(cal):
                # 每天抽样部分标的生成事件，保证覆盖度与运行速度平衡
                sample_n = min(len(sym_list), max(6, len(sym_list) // 2))
                chosen = rng.choice(sym_list, size=sample_n, replace=False)
                for sym in chosen:
                    polarity = 0
                    if self._mode == "planted" and fwd_dir is not None:
                        ts = pd.Timestamp(td)
                        if ts in fwd_dir.index and sym in fwd_dir.columns:
                            v = fwd_dir.loc[ts, sym]
                            if pd.notna(v) and rng.random() < self._signal_strength:
                                polarity = 1 if float(v) >= 0.0 else -1
                            else:
                                polarity = int(rng.choice([-1, 0, 1]))
                        else:
                            polarity = int(rng.choice([-1, 0, 1]))
                    else:
                        # 纯噪声（零信号）模式：独立于未来收益随机生成
                        polarity = int(rng.choice([-1, 0, 1]))

                    # 80% 在盘中（10:00-14:30）发布，20% 在盘后（16:00-20:00）发布（用于检验 15:00 顺延）
                    after_close = bool(rng.random() < 0.2)
                    hour = int(rng.integers(16, 21)) if after_close else int(rng.integers(9, 15))
                    minute = int(rng.integers(0, 55))
                    pub_dt = datetime.combine(td, time(hour, minute, 0), tzinfo=SHANGHAI_TZ)
                    eff_d = map_effective_trade_date(pub_dt, cal, calendar_sorted=True)

                    is_ann = ("announcement" in want) and (
                        "news" not in want or (d_idx + int(rng.integers(0, 3))) % 3 == 0
                    )
                    if is_ann:
                        tpl_pool = _POS_ANN_TEMPLATES if polarity > 0 else _NEG_ANN_TEMPLATES
                        if polarity == 0:
                            tpl_pool = _NEU_NEWS_TEMPLATES
                        t_idx = int(rng.integers(0, len(tpl_pool)))
                        title, body = tpl_pool[t_idx]
                        docs.append(
                            AltDocument.create(
                                doc_type="announcement",
                                source="synthetic",
                                symbol=str(sym),
                                title=f"[{sym}] {title}",
                                body=body,
                                published_at=pub_dt,
                                timestamp_precision="exact",
                                effective_trade_date=eff_d,
                                is_synthetic=True,
                                metadata={"synthetic_mode": self._mode},
                            )
                        )
                    elif "news" in want:
                        tpl_pool = (
                            _POS_NEWS_TEMPLATES
                            if polarity > 0
                            else (_NEG_NEWS_TEMPLATES if polarity < 0 else _NEU_NEWS_TEMPLATES)
                        )
                        t_idx = int(rng.integers(0, len(tpl_pool)))
                        title, body = tpl_pool[t_idx]
                        docs.append(
                            AltDocument.create(
                                doc_type="news",
                                source="synthetic",
                                symbol=str(sym),
                                title=f"[{sym}] {title}",
                                body=body,
                                published_at=pub_dt,
                                timestamp_precision="exact",
                                effective_trade_date=eff_d,
                                is_synthetic=True,
                                metadata={"synthetic_mode": self._mode},
                            )
                        )

        if "report" in want:
            n_reports = min(len(cal), 12)
            step = max(1, len(cal) // max(1, n_reports))
            for r_i, td in enumerate(cal[::step]):
                title, body, theme = _REPORT_THEMES[r_i % len(_REPORT_THEMES)]
                sym = sym_list[r_i % len(sym_list)]
                pub_dt = datetime.combine(td, time(10, 30, 0), tzinfo=SHANGHAI_TZ)
                eff_d = map_effective_trade_date(pub_dt, cal)
                docs.append(
                    AltDocument.create(
                        doc_type="report",
                        source="synthetic",
                        symbol=sym,
                        title=f"{title}（{td.isoformat()} 标的 {sym}）",
                        body=f"{body} 覆盖标的 {sym}，评估基准日 {td.isoformat()}。",
                        published_at=pub_dt,
                        timestamp_precision="exact",
                        effective_trade_date=eff_d,
                        is_synthetic=True,
                        metadata={"theme": theme, "broker": "合成研究所"},
                    )
                )

            if self._future_canary_date is not None:
                c_dt = datetime.combine(self._future_canary_date, time(18, 30, 0), tzinfo=SHANGHAI_TZ)
                eff_c = map_effective_trade_date(c_dt, cal)
                docs.append(
                    AltDocument.create(
                        doc_type="report",
                        source="synthetic",
                        symbol=sym_list[0],
                        title=f"未来专题研报 {self._future_canary_marker}",
                        body=(
                            f"包含绝密未来关键词 {self._future_canary_marker}，发布于 {c_dt.isoformat()}，"
                            "严禁被早于该时间点的 Point-in-Time RAG 检索召回。"
                        ),
                        published_at=c_dt,
                        timestamp_precision="exact",
                        effective_trade_date=eff_c,
                        is_synthetic=True,
                        metadata={"canary": True},
                    )
                )

        return docs


class EastmoneyAltSource:
    """东财另类数据源（基于 AKShare 延迟导入；离线环境下显式报错，不静默回退）。"""

    source_name: str = "eastmoney"
    is_synthetic: bool = False

    def fetch_documents(
        self,
        *,
        symbols: Sequence[str],
        start: date,
        end: date,
        calendar: Sequence[date],
        doc_types: Sequence[AltDocType] = ("news", "announcement", "report"),
    ) -> list[AltDocument]:
        import akshare as ak

        cal = sorted(set(calendar))
        docs: list[AltDocument] = []
        want = set(doc_types)

        if "news" in want:
            for sym in symbols:
                df = ak.stock_news_em(symbol=str(sym))
                if df is None or df.empty:
                    continue
                for _, row in df.iterrows():
                    raw_ts = str(row.get("发布时间", "")).strip()
                    title = str(row.get("新闻标题", "")).strip()
                    body = str(row.get("新闻内容", "")).strip()
                    if not raw_ts or not title:
                        continue
                    parsed = pd.to_datetime(raw_ts, errors="coerce")
                    if pd.isna(parsed):
                        continue
                    has_time = ":" in raw_ts
                    precision: Literal["exact", "date_only"] = "exact" if has_time else "date_only"
                    pub_dt = parsed.to_pydatetime().replace(tzinfo=SHANGHAI_TZ)
                    if not (start <= pub_dt.date() <= end):
                        continue
                    eff_d = map_effective_trade_date(pub_dt, cal, precision=precision)
                    docs.append(
                        AltDocument.create(
                            doc_type="news",
                            source="eastmoney_news",
                            symbol=str(sym),
                            title=title,
                            body=body,
                            published_at=pub_dt,
                            timestamp_precision=precision,
                            effective_trade_date=eff_d,
                            is_synthetic=False,
                        )
                    )
        return docs
