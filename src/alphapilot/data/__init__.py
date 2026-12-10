"""数据层：多源行情、等比复权、CAS Parquet 数据湖、面板构建、质量检查与不可变快照。"""

from alphapilot.data.adjust import AdjFactorMissing, add_reference_columns, attach_adj_factor, etf_corrected_returns
from alphapilot.data.lake import Lake, WriteResult, upsert
from alphapilot.data.panel import FactorPanel, PanelDataSource, build_panel, load_course_panel
from alphapilot.data.quality import QualityItem, QualityReport, check_quality, panel_quality_report, summarize
from alphapilot.data.snapshot import (
    FileSnapshotRepository,
    KnownBias,
    KnownBiasCode,
    SnapshotManifest,
    SnapshotRepository,
    create_snapshot,
    default_biases,
    snapshot_content_hash,
    verify_snapshot,
)
from alphapilot.data.universe import (
    BENCH_CODES,
    INDUSTRY_TO_SECTOR,
    SECTORS,
    UniverseSpec,
    load_universe_specs,
    report_deadline,
    select_course_universe,
)

__all__ = [
    "BENCH_CODES",
    "INDUSTRY_TO_SECTOR",
    "SECTORS",
    "AdjFactorMissing",
    "FactorPanel",
    "FileSnapshotRepository",
    "KnownBias",
    "KnownBiasCode",
    "Lake",
    "PanelDataSource",
    "QualityItem",
    "QualityReport",
    "SnapshotManifest",
    "SnapshotRepository",
    "UniverseSpec",
    "WriteResult",
    "add_reference_columns",
    "attach_adj_factor",
    "build_panel",
    "check_quality",
    "create_snapshot",
    "default_biases",
    "etf_corrected_returns",
    "load_course_panel",
    "load_universe_specs",
    "panel_quality_report",
    "report_deadline",
    "select_course_universe",
    "snapshot_content_hash",
    "summarize",
    "upsert",
    "verify_snapshot",
]
