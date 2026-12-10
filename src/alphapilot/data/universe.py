"""股票池规格、行业映射与财报法定披露截止日（迁移自 factor_data.py）。"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import yaml

from alphapilot.core.errors import ConfigError

PRICE_START_DEFAULT = "2018-01-01"
PRICE_END_DEFAULT = "2025-02-28"
FACTOR_START_DEFAULT = "2019-01-01"
FACTOR_END_DEFAULT = "2024-12-31"

BENCH_CODES: dict[str, str] = {"hs300": "000300", "zz500": "000905", "zz1000": "000852"}

# 东方财富二级行业 → 11 个大类行业（保留与 qtc 完全一致的映射）
SECTORS: dict[str, str] = {
    "金融": "证券Ⅱ 银行Ⅱ 多元金融 保险Ⅱ",
    "地产建筑": "房地产开发 房地产服务 基础建设 专业工程 房屋建设Ⅱ 装修建材 装修装饰Ⅱ 水泥 玻璃玻纤 工程咨询服务Ⅱ",
    "公用交运": "电力 燃气Ⅱ 航运港口 航空机场 铁路公路 物流 环境治理 环保设备Ⅱ 水务及水治理",
    "周期资源": "煤炭开采 焦炭Ⅱ 炼化及贸易 油服工程 油气开采Ⅱ 工业金属 小金属 贵金属 能源金属 "
    "普钢 特钢Ⅱ 冶钢原料 金属新材料",
    "化工材料": "化学制品 化学原料 农化制品 化学纤维 塑料 橡胶 非金属材料Ⅱ 造纸 包装印刷",
    "医药": "化学制药 中药Ⅱ 生物制品 医疗服务 医疗器械 医药商业 医疗美容",
    "消费": "白酒Ⅱ 非白酒 饮料乳品 食品加工 调味发酵品Ⅱ 休闲食品 养殖业 饲料 种植业 农产品加工 "
    "动物保健Ⅱ 白色家电 小家电 黑色家电 家电零部件Ⅱ 厨卫电器 一般零售 旅游零售Ⅱ 互联网电商 "
    "服装家纺 纺织制造 饰品 家居用品 化妆品 个护用品 旅游及景区 酒店餐饮 文娱用品 教育",
    "电力设备": "电池 光伏设备 电网设备 风电设备 其他电源设备Ⅱ 电机Ⅱ",
    "机械军工汽车": "汽车零部件 乘用车 商用车 摩托车及其他 汽车服务 工程机械 通用设备 专用设备 自动化设备 "
    "轨交设备Ⅱ 航空装备Ⅱ 军工电子Ⅱ 航天装备Ⅱ 航海装备Ⅱ 地面兵装Ⅱ 专业服务 综合Ⅱ",
    "电子": "半导体 消费电子 元件 光学光电子 其他电子Ⅱ 电子化学品Ⅱ",
    "TMT": "通信设备 通信服务 软件开发 IT服务Ⅱ 计算机设备 游戏Ⅱ 影视院线 数字媒体 出版 广告营销 电视广播Ⅱ",
}

INDUSTRY_TO_SECTOR: dict[str, str] = {ind: sec for sec, inds in SECTORS.items() for ind in inds.split()}


@dataclass(frozen=True)
class UniverseSpec:
    """股票池定义（来自 configs/universe.yaml）。"""

    id: str
    kind: Literal["static_list", "index_current"]
    price_start: date
    price_end: date | None = None
    index_code: str | None = None
    as_of: date | None = None
    source: str | None = None


def report_deadline(end_date: pd.Series) -> pd.Series:
    """法定财报披露截止日：一季报 4/30、半年报 8/31、三季报 10/31、年报次年 4/30。"""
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


def select_course_universe(
    latest_yjbb: pd.DataFrame,
    listed_2019: set[str],
    cons: pd.DataFrame,
    *,
    per_sector_per_index: int = 6,
) -> pd.DataFrame:
    """按课程面板规则在各行业 × 指数中按代码均匀抽样。"""
    df = cons.drop_duplicates("code").copy()
    ind = latest_yjbb.drop_duplicates("股票代码").set_index("股票代码")["所处行业"]
    df["industry"] = df["code"].map(ind)
    df["sector"] = df["industry"].map(INDUSTRY_TO_SECTOR)
    df = df[df["sector"].notna() & df["code"].isin(listed_2019) & df["code"].str[0].isin(["0", "3", "6"])]

    picked = []
    for _, grp in df.sort_values("code").groupby(["sector", "index"], sort=True):
        k = min(per_sector_per_index, len(grp))
        pos = np.unique(np.linspace(0, len(grp) - 1, k).round().astype(int))
        picked.append(grp.iloc[pos])
    if not picked:
        return pd.DataFrame(columns=["name", "index", "industry", "sector"])
    return pd.concat(picked).set_index("code").sort_index()


def _parse_opt_date(val: object) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, date):
        return val
    return pd.Timestamp(str(val)).date()


def load_universe_specs(path: Path) -> tuple[str, dict[str, UniverseSpec]]:
    """从 configs/universe.yaml 读取股票池规格。"""
    if not path.exists():
        raise ConfigError(f"股票池配置文件不存在：{path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    default_id = str(raw.get("default", "course_panel_v1"))
    universes_raw = raw.get("universes") or {}
    specs: dict[str, UniverseSpec] = {}
    for uid, entry in universes_raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(f"股票池配置项非法：{uid}")
        kind = entry.get("kind", "static_list")
        if kind not in ("static_list", "index_current"):
            raise ConfigError(f"未知的股票池类型：{kind!r}")
        p_start = _parse_opt_date(entry.get("price_start")) or date(2018, 1, 1)
        specs[str(uid)] = UniverseSpec(
            id=str(uid),
            kind=kind,
            price_start=p_start,
            price_end=_parse_opt_date(entry.get("price_end")),
            index_code=str(entry["index_code"]) if entry.get("index_code") else None,
            as_of=_parse_opt_date(entry.get("as_of")),
            source=str(entry["source"]) if entry.get("source") else None,
        )
    if default_id not in specs:
        raise ConfigError(f"默认股票池 {default_id!r} 未在 universes 中定义")
    return default_id, specs
