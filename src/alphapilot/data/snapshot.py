"""不可变数据快照：内容哈希、已知偏差目录（spec §8.7）、清单校验与本地持久化。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

import pyarrow.parquet as pq

from alphapilot.core.ids import new_id
from alphapilot.data.lake import Lake, canonical_table_hash
from alphapilot.data.quality import QualityReport
from alphapilot.data.universe import UniverseSpec
from alphapilot.quant.rules.board import ST_RULE_CHANGE_DATE


class KnownBiasCode(StrEnum):
    """已知偏差标准编码（quant-core.md §4.6 / spec §8.7）。"""

    SURVIVORSHIP_CURRENT_CONSTITUENTS = "survivorship_current_constituents"
    CONSTITUENT_LOOKAHEAD = "constituent_lookahead"
    UNIVERSE_SECTOR_SAMPLED = "universe_sector_sampled"
    CURRENT_INDUSTRY_CLASSIFICATION = "current_industry_classification"
    FINANCIALS_RESTATED = "financials_restated"
    ANN_DATE_IMPUTED = "ann_date_imputed"
    ST_INFERRED = "st_inferred_from_price_limits"
    ST_UNDETECTABLE_AFTER_RULE_CHANGE = "st_undetectable_after_2026_07_06"
    SUSPENSION_HANDLING = "suspension_nan_valued_at_last_close"
    DELISTED_EXCLUDED = "delisted_excluded"
    CALENDAR_FROM_INDEX = "calendar_from_hs300"
    ADJ_FACTOR_MISSING = "adj_factor_missing"
    MIXED_SOURCES = "mixed_sources"
    SYNTHETIC_DATA = "synthetic_data"
    SMALL_UNIVERSE = "small_universe"


@dataclass(frozen=True)
class KnownBias:
    """单条已知偏差披露。"""

    code: KnownBiasCode
    severity: Literal["info", "warn", "critical"]
    detail: str
    affects: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "severity": self.severity,
            "detail": self.detail,
            "affects": list(self.affects),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> KnownBias:
        return cls(
            code=KnownBiasCode(str(data["code"])),
            severity=data["severity"],
            detail=str(data["detail"]),
            affects=tuple(str(x) for x in data.get("affects", ())),
        )


@dataclass(frozen=True)
class SnapshotManifest:
    """不可变数据快照清单。"""

    schema_version: int
    universe_id: str
    entries: Mapping[str, str]
    date_min: date
    date_max: date
    as_of: date
    n_symbols: int
    is_synthetic: bool
    synthetic_symbols: tuple[str, ...]
    known_biases: tuple[KnownBias, ...]
    sources: Mapping[str, int]
    quality: Mapping[str, Any]
    content_hash: str
    snapshot_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "schema_version": self.schema_version,
            "universe_id": self.universe_id,
            "entries": dict(sorted(self.entries.items())),
            "date_min": self.date_min.isoformat(),
            "date_max": self.date_max.isoformat(),
            "as_of": self.as_of.isoformat(),
            "n_symbols": self.n_symbols,
            "is_synthetic": self.is_synthetic,
            "synthetic_symbols": list(self.synthetic_symbols),
            "known_biases": [b.to_dict() for b in self.known_biases],
            "sources": dict(sorted(self.sources.items())),
            "quality": dict(self.quality),
            "content_hash": self.content_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SnapshotManifest:
        return cls(
            snapshot_id=str(data["snapshot_id"]) if data.get("snapshot_id") else None,
            schema_version=int(data["schema_version"]),
            universe_id=str(data["universe_id"]),
            entries={str(k): str(v) for k, v in data["entries"].items()},
            date_min=date.fromisoformat(str(data["date_min"])),
            date_max=date.fromisoformat(str(data["date_max"])),
            as_of=date.fromisoformat(str(data["as_of"])),
            n_symbols=int(data["n_symbols"]),
            is_synthetic=bool(data["is_synthetic"]),
            synthetic_symbols=tuple(str(x) for x in data.get("synthetic_symbols", ())),
            known_biases=tuple(KnownBias.from_dict(b) for b in data.get("known_biases", ())),
            sources={str(k): int(v) for k, v in data.get("sources", {}).items()},
            quality=dict(data.get("quality", {})),
            content_hash=str(data["content_hash"]),
        )


class SnapshotRepository(Protocol):
    """快照元数据存储接口（db 层实现，M1 提供本地 JSON 文件实现）。"""

    def get_by_hash(self, content_hash: str) -> str | None: ...

    def insert(self, manifest: SnapshotManifest) -> str: ...


class FileSnapshotRepository:
    """基于数据湖 snapshots/ 目录的本地快照仓储（幂等，M1/离线默认）。"""

    def __init__(self, snapshots_dir: Path) -> None:
        self.snapshots_dir = Path(snapshots_dir)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    def get_by_hash(self, content_hash: str) -> str | None:
        for path in sorted(self.snapshots_dir.glob("snap_*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("content_hash") == content_hash:
                return str(data.get("snapshot_id") or path.stem)
        return None

    def insert(self, manifest: SnapshotManifest) -> str:
        existing = self.get_by_hash(manifest.content_hash)
        if existing is not None:
            return existing
        snap_id = manifest.snapshot_id or new_id("snap")
        payload = manifest.to_dict()
        payload["snapshot_id"] = snap_id
        out = self.snapshots_dir / f"{snap_id}.json"
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return snap_id

    def load(self, snapshot_id: str) -> SnapshotManifest:
        path = self.snapshots_dir / f"{snapshot_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"快照不存在：{snapshot_id}")
        return SnapshotManifest.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_manifests(self) -> list[SnapshotManifest]:
        return [
            SnapshotManifest.from_dict(json.loads(p.read_text(encoding="utf-8")))
            for p in sorted(self.snapshots_dir.glob("snap_*.json"))
        ]


def snapshot_content_hash(universe_id: str, as_of: date, entries: Mapping[str, str]) -> str:
    """快照内容哈希（quant-core.md §4.6）：只对数据路径与对象哈希求和，不含偏差描述与质量元数据。"""
    lines = [f"apsnap:v1\n{universe_id}\n{as_of.isoformat()}\n"]
    lines.extend(f"{path}\t{obj_hash}\n" for path, obj_hash in sorted(entries.items()))
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def default_biases(
    universe: UniverseSpec | str,
    *,
    is_synthetic: bool = False,
    date_max: date | None = None,
    n_symbols: int = 0,
    imputed_ann_count: int = 0,
) -> list[KnownBias]:
    """根据股票池与元数据生成默认已知偏差清单（spec §8.7）。"""
    if is_synthetic:
        return [
            KnownBias(
                KnownBiasCode.SYNTHETIC_DATA,
                "critical",
                "当前快照为合成数据，仅用于验证流程，不能得出任何真实市场结论。",
                ("all",),
            )
        ]

    uid = universe.id if isinstance(universe, UniverseSpec) else str(universe)
    biases: list[KnownBias] = [
        KnownBias(
            KnownBiasCode.SURVIVORSHIP_CURRENT_CONSTITUENTS,
            "critical",
            "股票池基于当前成分股回溯历史，存在幸存者偏差。",
            ("returns", "universe"),
        ),
        KnownBias(
            KnownBiasCode.CONSTITUENT_LOOKAHEAD,
            "warn",
            "个股入选当前指数成分本身包含未来信息（成分股前视偏差）。",
            ("universe",),
        ),
        KnownBias(
            KnownBiasCode.CURRENT_INDUSTRY_CLASSIFICATION,
            "warn",
            "行业分类使用当前东方财富分类，非历史时点分类。",
            ("neutralization",),
        ),
        KnownBias(
            KnownBiasCode.FINANCIALS_RESTATED,
            "warn",
            "业绩报表数值可能包含事后重述修订版。",
            ("fundamental_factors",),
        ),
        KnownBias(
            KnownBiasCode.ANN_DATE_IMPUTED,
            "info",
            f"缺失首次披露日的财报按法定披露截止日补齐（补齐 {imputed_ann_count} 条）。",
            ("fundamental_factors",),
        ),
        KnownBias(
            KnownBiasCode.ST_INFERRED,
            "warn",
            "无历史 ST 名单，主板 ST 状态由过去 60 日 ±5% 涨跌停特征近似反推。",
            ("tradability",),
        ),
        KnownBias(
            KnownBiasCode.SUSPENSION_HANDLING,
            "info",
            "停牌日行情记为 NaN，持仓估值沿用最近收盘价。",
            ("valuation", "returns"),
        ),
        KnownBias(
            KnownBiasCode.DELISTED_EXCLUDED,
            "warn",
            "样本未包含样本期内已退市公司。",
            ("returns", "universe"),
        ),
        KnownBias(
            KnownBiasCode.CALENDAR_FROM_INDEX,
            "info",
            "交易日历以沪深 300 指数交易日近似。",
            ("calendar",),
        ),
    ]
    if uid == "course_panel_v1":
        biases.append(
            KnownBias(
                KnownBiasCode.UNIVERSE_SECTOR_SAMPLED,
                "warn",
                "课程面板按行业与指数均匀抽样（每行业每指数至多 6 只），非全市场覆盖。",
                ("universe",),
            )
        )
    if 0 < n_symbols < 200:
        biases.append(
            KnownBias(
                KnownBiasCode.SMALL_UNIVERSE,
                "warn",
                f"股票池仅 {n_symbols} 只股票（< 200），截面统计功效有限。",
                ("statistics",),
            )
        )
    if date_max is not None and date_max >= ST_RULE_CHANGE_DATE:
        biases.append(
            KnownBias(
                KnownBiasCode.ST_UNDETECTABLE_AFTER_RULE_CHANGE,
                "critical",
                "2026-07-06 起主板 ST 涨跌幅放宽至 ±10%，价格反推 ST 方法失效。",
                ("tradability",),
            )
        )
    return biases


def create_snapshot(
    lake: Lake,
    *,
    universe_id: str,
    as_of: date | None = None,
    quality: QualityReport | None = None,
    known_biases: Sequence[KnownBias] | None = None,
    is_synthetic: bool = False,
    synthetic_symbols: Sequence[str] = (),
    repo: SnapshotRepository | None = None,
) -> tuple[str, SnapshotManifest]:
    """为数据湖当前 HEAD 创建内容寻址快照（幂等：相同 content_hash 复用既有 snap_<ULID>）。"""
    head = lake.head()
    if not head:
        raise ValueError("数据湖为空，无法创建快照")

    daily_syms = lake.symbols("daily/")
    if not daily_syms:
        raise ValueError("数据湖中没有日线数据，无法创建快照")

    conn = lake.duckdb()
    try:
        row = conn.execute("SELECT min(trade_date), max(trade_date) FROM daily").fetchone()
        src_rows = conn.execute("SELECT source, count(DISTINCT symbol) FROM daily GROUP BY source").fetchall()
    finally:
        conn.close()

    if row is None or row[0] is None or row[1] is None:
        raise ValueError("数据湖日线表为空")
    date_min = row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
    date_max = row[1] if isinstance(row[1], date) else date.fromisoformat(str(row[1]))
    snap_as_of = as_of or date_max
    sources = {str(s): int(c) for s, c in src_rows}

    biases = (
        tuple(known_biases)
        if known_biases is not None
        else tuple(
            default_biases(
                universe_id,
                is_synthetic=is_synthetic,
                date_max=date_max,
                n_symbols=len(daily_syms),
            )
        )
    )
    if is_synthetic and not any(b.code is KnownBiasCode.SYNTHETIC_DATA for b in biases):
        biases = (
            *biases,
            KnownBias(KnownBiasCode.SYNTHETIC_DATA, "critical", "当前快照包含合成数据。", ("all",)),
        )

    c_hash = snapshot_content_hash(universe_id, snap_as_of, head)
    quality_summary = quality.summary() if quality is not None else {"passed": True, "issue_count": 0, "items": []}

    store = repo if repo is not None else FileSnapshotRepository(lake.snapshots_dir)
    existing_id = store.get_by_hash(c_hash)
    snap_id = existing_id if existing_id is not None else new_id("snap")

    manifest = SnapshotManifest(
        snapshot_id=snap_id,
        schema_version=1,
        universe_id=universe_id,
        entries=dict(sorted(head.items())),
        date_min=date_min,
        date_max=date_max,
        as_of=snap_as_of,
        n_symbols=len(daily_syms),
        is_synthetic=is_synthetic,
        synthetic_symbols=tuple(synthetic_symbols),
        known_biases=biases,
        sources=sources,
        quality=quality_summary,
        content_hash=c_hash,
    )
    if existing_id is None:
        snap_id = store.insert(manifest)
        manifest = SnapshotManifest(**{**manifest.__dict__, "snapshot_id": snap_id})
    return snap_id, manifest


def verify_snapshot(lake: Lake, manifest: SnapshotManifest) -> list[str]:
    """校验快照：重算每个引用的 CAS 对象哈希与快照内容哈希，返回全部不一致项。"""
    errors: list[str] = []
    expected_snap_hash = snapshot_content_hash(manifest.universe_id, manifest.as_of, manifest.entries)
    if expected_snap_hash != manifest.content_hash:
        errors.append(f"content_hash 不一致：期望 {expected_snap_hash}，实际 {manifest.content_hash}")

    for logical, expected_obj_hash in sorted(manifest.entries.items()):
        path = lake.object_path(expected_obj_hash)
        if not path.exists():
            errors.append(f"对象文件缺失：{logical} -> {expected_obj_hash}")
            continue
        actual_hash = canonical_table_hash(pq.read_table(path))
        if actual_hash != expected_obj_hash:
            errors.append(f"对象内容被篡改：{logical} 期望 {expected_obj_hash}，实际 {actual_hash}")
    return errors
