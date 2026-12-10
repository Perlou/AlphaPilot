"""CAS Parquet 数据湖（按 symbol/year 分片，对象内容寻址，DuckDB 只读视图）。

布局（quant-core.md §4.4）：
    {root}/
      objects/ab/abcdef...parquet    # 内容寻址对象，只增不改
      heads/HEAD.json                # 逻辑路径 -> 对象 sha256（原子替换）
      snapshots/{snapshot_id}.json   # 快照清单
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pyarrow.parquet as pq

if TYPE_CHECKING:
    from alphapilot.data.snapshot import SnapshotManifest

DAILY_ARROW_SCHEMA = pa.schema(
    [
        ("symbol", pa.dictionary(pa.int32(), pa.string())),
        ("trade_date", pa.date32()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("volume", pa.float64()),
        ("amount", pa.float64()),
        ("source", pa.dictionary(pa.int32(), pa.string())),
    ]
)

ADJ_FACTOR_ARROW_SCHEMA = pa.schema(
    [
        ("symbol", pa.dictionary(pa.int32(), pa.string())),
        ("trade_date", pa.date32()),
        ("adj_factor", pa.float64()),
    ]
)

SHARES_ARROW_SCHEMA = pa.schema(
    [
        ("symbol", pa.dictionary(pa.int32(), pa.string())),
        ("trade_date", pa.date32()),
        ("total_shares", pa.float64()),
        ("float_shares", pa.float64()),
    ]
)

CALENDAR_ARROW_SCHEMA = pa.schema([("trade_date", pa.date32())])


@dataclass(frozen=True)
class WriteResult:
    """一次写入数据湖的统计结果。"""

    logical_paths: tuple[str, ...]
    object_hashes: tuple[str, ...]
    rows_written: int
    objects_created: int


def upsert(
    existing: pd.DataFrame,
    incoming: pd.DataFrame,
    key: Sequence[str] = ("symbol", "trade_date"),
) -> pd.DataFrame:
    """按主键合并新旧表：新数据优先（drop_duplicates keep='last'），按主键排序。"""
    key_list = list(key)
    if existing.empty:
        combined = incoming.copy()
    elif incoming.empty:
        combined = existing.copy()
    else:
        combined = pd.concat([existing, incoming], ignore_index=True)
    if combined.empty:
        return combined
    combined = combined.drop_duplicates(subset=key_list, keep="last")
    return combined.sort_values(key_list).reset_index(drop=True)


def canonical_table_hash(table: pa.Table) -> str:
    """计算规范化 Arrow Table 的内容 sha256（解码字典列 + 规范化空值缓冲 + 无压缩 IPC stream）。"""
    cols: list[pa.Array] = []
    normalized_fields: list[pa.Field] = []
    for idx, field in enumerate(table.schema):
        target_type = field.type.value_type if pa.types.is_dictionary(field.type) else field.type
        arr = table.column(idx).cast(target_type).combine_chunks()
        buffers = arr.buffers()
        # 含 null（或冗余全 1 有效性位图）的列通过 Python 值重建，消除 null 槽位残留字节差异
        if arr.null_count > 0 or (buffers and buffers[0] is not None):
            arr = pa.array(arr.to_pylist(), type=target_type, from_pandas=False)
        normalized_fields.append(pa.field(field.name, target_type, nullable=True))
        cols.append(arr)
    clean_table = pa.Table.from_arrays(cols, schema=pa.schema(normalized_fields))
    sink = pa.BufferOutputStream()
    with pa_ipc.new_stream(sink, clean_table.schema) as writer:
        writer.write_table(clean_table)
    return hashlib.sha256(sink.getvalue().to_pybytes()).hexdigest()


def _to_date_series(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series).dt.date


def _normalize_bars(df: pd.DataFrame, symbol: str, *, source: str) -> pd.DataFrame:
    out = df.copy()
    if "trade_date" not in out.columns:
        if "date" in out.columns:
            out["trade_date"] = out["date"]
        else:
            out["trade_date"] = out.index
    out["trade_date"] = _to_date_series(out["trade_date"])
    out["symbol"] = str(symbol)
    if "source" not in out.columns:
        out["source"] = str(source)
    else:
        out["source"] = out["source"].fillna(str(source)).astype(str)
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col not in out.columns:
            out[col] = float("nan")
        else:
            out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)
    cols = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "source"]
    out = out[cols].dropna(subset=["trade_date"]).drop_duplicates(["symbol", "trade_date"], keep="last")
    return out.sort_values(["symbol", "trade_date"]).reset_index(drop=True)


def _bars_to_arrow(df: pd.DataFrame) -> pa.Table:
    arrays = [
        pa.array(df["symbol"].astype(str), type=pa.string()).dictionary_encode(),
        pa.array(df["trade_date"], type=pa.date32()),
        pa.array(df["open"].astype(float), type=pa.float64()),
        pa.array(df["high"].astype(float), type=pa.float64()),
        pa.array(df["low"].astype(float), type=pa.float64()),
        pa.array(df["close"].astype(float), type=pa.float64()),
        pa.array(df["volume"].astype(float), type=pa.float64()),
        pa.array(df["amount"].astype(float), type=pa.float64()),
        pa.array(df["source"].astype(str), type=pa.string()).dictionary_encode(),
    ]
    return pa.Table.from_arrays(arrays, schema=DAILY_ARROW_SCHEMA)


def _adj_to_arrow(df: pd.DataFrame) -> pa.Table:
    arrays = [
        pa.array(df["symbol"].astype(str), type=pa.string()).dictionary_encode(),
        pa.array(df["trade_date"], type=pa.date32()),
        pa.array(df["adj_factor"].astype(float), type=pa.float64()),
    ]
    return pa.Table.from_arrays(arrays, schema=ADJ_FACTOR_ARROW_SCHEMA)


def _shares_to_arrow(df: pd.DataFrame) -> pa.Table:
    arrays = [
        pa.array(df["symbol"].astype(str), type=pa.string()).dictionary_encode(),
        pa.array(df["trade_date"], type=pa.date32()),
        pa.array(df["total_shares"].astype(float), type=pa.float64()),
        pa.array(df["float_shares"].astype(float), type=pa.float64()),
    ]
    return pa.Table.from_arrays(arrays, schema=SHARES_ARROW_SCHEMA)


def _generic_to_arrow(df: pd.DataFrame) -> pa.Table:
    table = pa.Table.from_pandas(df, preserve_index=False)
    return table.replace_schema_metadata(None)


def _coerce_date(val: date | datetime | pd.Timestamp | str | None) -> date | None:
    if val is None:
        return None
    if isinstance(val, pd.Timestamp):
        return val.date()
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return pd.Timestamp(val).date()


class Lake:
    """内容寻址（CAS）Parquet 数据湖。"""

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root = Path(root)
        self.read_only = read_only
        self.objects_dir = self.root / "objects"
        self.heads_dir = self.root / "heads"
        self.head_file = self.heads_dir / "HEAD.json"
        self.snapshots_dir = self.root / "snapshots"
        self._batch_head: dict[str, str] | None = None
        if not read_only:
            self.objects_dir.mkdir(parents=True, exist_ok=True)
            self.heads_dir.mkdir(parents=True, exist_ok=True)
            self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_writable(self) -> None:
        if self.read_only:
            raise PermissionError("Lake 处于只读模式")

    def object_path(self, obj_hash: str) -> Path:
        return self.objects_dir / obj_hash[:2] / f"{obj_hash}.parquet"

    def head(self) -> dict[str, str]:
        """返回当前 HEAD 的逻辑路径 → 对象哈希映射。"""
        if self._batch_head is not None:
            return dict(self._batch_head)
        if not self.head_file.exists():
            return {}
        data = json.loads(self.head_file.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()}

    def _save_head(self, mapping: dict[str, str]) -> None:
        self._ensure_writable()
        if self._batch_head is not None:
            self._batch_head = dict(mapping)
            return
        self._atomic_write_head(mapping)

    def _atomic_write_head(self, mapping: dict[str, str]) -> None:
        self.heads_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.heads_dir / f".HEAD.{os.getpid()}.{time.time_ns()}.tmp"
        tmp.write_text(json.dumps(dict(sorted(mapping.items())), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.head_file)

    @contextmanager
    def batch(self) -> Iterator[Lake]:
        """批量写入上下文：退出时一次性原子替换 HEAD.json，减少频繁写盘。"""
        self._ensure_writable()
        if self._batch_head is not None:
            yield self
            return
        self._batch_head = self.head()
        try:
            yield self
            self._atomic_write_head(self._batch_head)
        finally:
            self._batch_head = None

    def _put_table(self, logical_path: str, table: pa.Table) -> tuple[str, bool]:
        self._ensure_writable()
        obj_hash = canonical_table_hash(table)
        path = self.object_path(obj_hash)
        created = False
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.parent / f".{obj_hash}.{os.getpid()}.{time.time_ns()}.tmp"
            pq.write_table(table, tmp, compression="snappy")
            os.replace(tmp, path)
            created = True
        head = self.head()
        head[logical_path] = obj_hash
        self._save_head(head)
        return obj_hash, created

    def _read_logical(self, logical_path: str, manifest: SnapshotManifest | None = None) -> pd.DataFrame | None:
        entries = dict(manifest.entries) if manifest is not None else self.head()
        obj_hash = entries.get(logical_path)
        if obj_hash is None:
            return None
        path = self.object_path(obj_hash)
        if not path.exists():
            raise FileNotFoundError(f"数据湖对象缺失：{logical_path} -> {obj_hash}")
        return pq.read_table(path).to_pandas()

    def _write_sharded_bars(
        self,
        prefix: str,
        symbol: str,
        df: pd.DataFrame,
        *,
        source: str,
    ) -> WriteResult:
        norm = _normalize_bars(df, symbol, source=source)
        if norm.empty:
            return WriteResult((), (), 0, 0)
        paths: list[str] = []
        hashes: list[str] = []
        created_count = 0
        total_rows = 0
        years = pd.to_datetime(norm["trade_date"]).dt.year
        with self.batch():
            for year, chunk in norm.groupby(years, sort=True):
                logical = f"{prefix}/{symbol}/{int(year)}.parquet"
                prev = self._read_logical(logical)
                merged = chunk.reset_index(drop=True)
                if prev is not None and not prev.empty:
                    prev_norm = _normalize_bars(prev, symbol, source=source)
                    merged = upsert(prev_norm, merged, key=("symbol", "trade_date"))
                obj_hash, created = self._put_table(logical, _bars_to_arrow(merged))
                paths.append(logical)
                hashes.append(obj_hash)
                total_rows += len(merged)
                created_count += int(created)
        return WriteResult(tuple(paths), tuple(hashes), total_rows, created_count)

    def write_daily(self, symbol: str, df: pd.DataFrame, *, source: str = "unknown") -> WriteResult:
        """按 symbol/year 分片 upsert 股票不复权日线。"""
        return self._write_sharded_bars("daily", symbol, df, source=source)

    def write_index(self, code: str, df: pd.DataFrame, *, source: str = "unknown") -> WriteResult:
        """按 code/year 分片 upsert 指数日线。"""
        return self._write_sharded_bars("index", code, df, source=source)

    def write_etf(self, symbol: str, df: pd.DataFrame, *, source: str = "unknown", variant: str = "raw") -> WriteResult:
        """按 symbol/year 分片 upsert ETF 日线（variant='raw' 或 'hfq'）。"""
        prefix = "etf" if variant == "raw" else f"etf_{variant}"
        return self._write_sharded_bars(prefix, symbol, df, source=source)

    def write_adj_factor(self, symbol: str, df: pd.DataFrame) -> WriteResult:
        """按 symbol 写入新浪等比后复权因子阶梯序列。"""
        out = df.copy()
        if "trade_date" not in out.columns:
            out["trade_date"] = out["date"] if "date" in out.columns else out.index
        out["trade_date"] = _to_date_series(out["trade_date"])
        out["symbol"] = str(symbol)
        out["adj_factor"] = pd.to_numeric(out["adj_factor"], errors="coerce").astype(float)
        out = out[["symbol", "trade_date", "adj_factor"]].dropna(subset=["trade_date", "adj_factor"])
        logical = f"adj_factor/{symbol}.parquet"
        prev = self._read_logical(logical)
        if prev is not None and not prev.empty:
            prev["trade_date"] = _to_date_series(prev["trade_date"])
            prev["symbol"] = prev["symbol"].astype(str)
            out = upsert(prev[["symbol", "trade_date", "adj_factor"]], out, key=("symbol", "trade_date"))
        else:
            out = out.drop_duplicates(["symbol", "trade_date"], keep="last").sort_values(["symbol", "trade_date"])
        obj_hash, created = self._put_table(logical, _adj_to_arrow(out.reset_index(drop=True)))
        return WriteResult((logical,), (obj_hash,), len(out), int(created))

    def write_shares(self, symbol: str, df: pd.DataFrame) -> WriteResult:
        """写入单只股票的逐日总股本/流通股本（meta/shares/{symbol}.parquet）。"""
        out = df.copy()
        if "trade_date" not in out.columns:
            out["trade_date"] = out["date"] if "date" in out.columns else out.index
        out["trade_date"] = _to_date_series(out["trade_date"])
        out["symbol"] = str(symbol)
        out["total_shares"] = pd.to_numeric(out["total_shares"], errors="coerce").astype(float)
        out["float_shares"] = pd.to_numeric(out["float_shares"], errors="coerce").astype(float)
        cols = ["symbol", "trade_date", "total_shares", "float_shares"]
        out = out[cols].dropna(subset=["trade_date"])
        logical = f"meta/shares/{symbol}.parquet"
        prev = self._read_logical(logical)
        if prev is not None and not prev.empty:
            prev["trade_date"] = _to_date_series(prev["trade_date"])
            prev["symbol"] = prev["symbol"].astype(str)
            out = upsert(prev[cols], out, key=("symbol", "trade_date"))
        else:
            out = out.drop_duplicates(["symbol", "trade_date"], keep="last").sort_values(["symbol", "trade_date"])
        obj_hash, created = self._put_table(logical, _shares_to_arrow(out.reset_index(drop=True)))
        return WriteResult((logical,), (obj_hash,), len(out), int(created))

    def write_universe(self, universe_id: str, members: pd.DataFrame) -> WriteResult:
        """写入股票池成员表（universe/{universe_id}.parquet）。"""
        logical = f"universe/{universe_id}.parquet"
        df = members.reset_index(drop=True)
        obj_hash, created = self._put_table(logical, _generic_to_arrow(df))
        return WriteResult((logical,), (obj_hash,), len(df), int(created))

    def write_meta(self, name: str, df: pd.DataFrame) -> WriteResult:
        """写入元数据表（如 trade_calendar、instruments、fin/all）。"""
        logical = f"meta/{name}.parquet" if not name.endswith(".parquet") else f"meta/{name}"
        if name == "trade_calendar":
            col = "trade_date" if "trade_date" in df.columns else df.columns[0]
            dates = sorted(set(_to_date_series(df[col]).dropna().tolist()))
            table = pa.Table.from_arrays([pa.array(dates, type=pa.date32())], schema=CALENDAR_ARROW_SCHEMA)
            obj_hash, created = self._put_table(logical, table)
            return WriteResult((logical,), (obj_hash,), len(dates), int(created))
        clean = df.reset_index(drop=True)
        obj_hash, created = self._put_table(logical, _generic_to_arrow(clean))
        return WriteResult((logical,), (obj_hash,), len(clean), int(created))

    def list_entries(self, prefix: str = "", *, manifest: SnapshotManifest | None = None) -> dict[str, str]:
        """按逻辑路径前缀筛选条目。"""
        entries = dict(manifest.entries) if manifest is not None else self.head()
        if not prefix:
            return entries
        return {k: v for k, v in entries.items() if k.startswith(prefix)}

    def symbols(self, prefix: str = "daily/", *, manifest: SnapshotManifest | None = None) -> list[str]:
        """返回数据湖中指定前缀下的全部标的代码。"""
        syms = {path.split("/")[1] for path in self.list_entries(prefix, manifest=manifest) if "/" in path}
        return sorted(syms)

    def _read_sharded_bars(
        self,
        prefix: str,
        symbols: Sequence[str] | None = None,
        start: date | datetime | pd.Timestamp | str | None = None,
        end: date | datetime | pd.Timestamp | str | None = None,
        *,
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        s_date, e_date = _coerce_date(start), _coerce_date(end)
        sym_set = set(symbols) if symbols is not None else None
        entries = self.list_entries(f"{prefix}/", manifest=manifest)
        frames: list[pd.DataFrame] = []
        for logical, obj_hash in sorted(entries.items()):
            parts = logical.split("/")
            if len(parts) != 3:
                continue
            sym = parts[1]
            if sym_set is not None and sym not in sym_set:
                continue
            year = int(parts[2].removesuffix(".parquet"))
            if s_date is not None and year < s_date.year:
                continue
            if e_date is not None and year > e_date.year:
                continue
            df = pq.read_table(self.object_path(obj_hash)).to_pandas()
            frames.append(df)
        if not frames:
            return pd.DataFrame(
                columns=["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "source"]
            )
        out = pd.concat(frames, ignore_index=True)
        out["symbol"] = out["symbol"].astype(str)
        out["source"] = out["source"].astype(str)
        out["trade_date"] = pd.to_datetime(out["trade_date"]).astype("datetime64[ns]")
        if s_date is not None:
            out = out[out["trade_date"] >= pd.Timestamp(s_date)]
        if e_date is not None:
            out = out[out["trade_date"] <= pd.Timestamp(e_date)]
        return out.sort_values(["symbol", "trade_date"]).reset_index(drop=True)

    def read_daily(
        self,
        symbols: Sequence[str] | None = None,
        start: date | datetime | pd.Timestamp | str | None = None,
        end: date | datetime | pd.Timestamp | str | None = None,
        *,
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        """读取不复权股票日线长表。"""
        return self._read_sharded_bars("daily", symbols=symbols, start=start, end=end, manifest=manifest)

    def read_index(
        self,
        codes: Sequence[str] | None = None,
        start: date | datetime | pd.Timestamp | str | None = None,
        end: date | datetime | pd.Timestamp | str | None = None,
        *,
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        """读取指数日线长表。"""
        return self._read_sharded_bars("index", symbols=codes, start=start, end=end, manifest=manifest)

    def read_etf(
        self,
        symbols: Sequence[str] | None = None,
        start: date | datetime | pd.Timestamp | str | None = None,
        end: date | datetime | pd.Timestamp | str | None = None,
        *,
        variant: str = "raw",
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        """读取 ETF 日线长表。"""
        prefix = "etf" if variant == "raw" else f"etf_{variant}"
        return self._read_sharded_bars(prefix, symbols=symbols, start=start, end=end, manifest=manifest)

    def read_adj_factor(
        self,
        symbols: Sequence[str] | None = None,
        *,
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        """读取后复权因子长表。"""
        sym_set = set(symbols) if symbols is not None else None
        entries = self.list_entries("adj_factor/", manifest=manifest)
        frames: list[pd.DataFrame] = []
        for logical, obj_hash in sorted(entries.items()):
            sym = logical.removeprefix("adj_factor/").removesuffix(".parquet")
            if sym_set is not None and sym not in sym_set:
                continue
            frames.append(pq.read_table(self.object_path(obj_hash)).to_pandas())
        if not frames:
            return pd.DataFrame(columns=["symbol", "trade_date", "adj_factor"])
        out = pd.concat(frames, ignore_index=True)
        out["symbol"] = out["symbol"].astype(str)
        out["trade_date"] = pd.to_datetime(out["trade_date"]).astype("datetime64[ns]")
        return out.sort_values(["symbol", "trade_date"]).reset_index(drop=True)

    def read_shares(
        self,
        symbols: Sequence[str] | None = None,
        *,
        manifest: SnapshotManifest | None = None,
    ) -> pd.DataFrame:
        """读取逐日总股本/流通股本长表。"""
        sym_set = set(symbols) if symbols is not None else None
        entries = self.list_entries("meta/shares/", manifest=manifest)
        frames: list[pd.DataFrame] = []
        for logical, obj_hash in sorted(entries.items()):
            sym = logical.removeprefix("meta/shares/").removesuffix(".parquet")
            if sym_set is not None and sym not in sym_set:
                continue
            frames.append(pq.read_table(self.object_path(obj_hash)).to_pandas())
        if not frames:
            return pd.DataFrame(columns=["symbol", "trade_date", "total_shares", "float_shares"])
        out = pd.concat(frames, ignore_index=True)
        out["symbol"] = out["symbol"].astype(str)
        out["trade_date"] = pd.to_datetime(out["trade_date"]).astype("datetime64[ns]")
        return out.sort_values(["symbol", "trade_date"]).reset_index(drop=True)

    def read_meta(self, name: str, *, manifest: SnapshotManifest | None = None) -> pd.DataFrame | None:
        """读取元数据表。"""
        logical = f"meta/{name}.parquet" if not name.endswith(".parquet") else f"meta/{name}"
        return self._read_logical(logical, manifest=manifest)

    def read_universe(self, universe_id: str, *, manifest: SnapshotManifest | None = None) -> pd.DataFrame | None:
        """读取股票池成员表。"""
        return self._read_logical(f"universe/{universe_id}.parquet", manifest=manifest)

    def last_date(self, symbol: str, *, manifest: SnapshotManifest | None = None) -> pd.Timestamp | None:
        """返回指定股票在数据湖中的最新交易日。"""
        df = self.read_daily(symbols=[symbol], manifest=manifest)
        if df.empty:
            return None
        return pd.Timestamp(df["trade_date"].max())

    def duckdb(self, manifest: SnapshotManifest | None = None) -> duckdb.DuckDBPyConnection:
        """返回挂好只读视图（daily、adj_factor、daily_adj、calendar、universe）的内存 DuckDB 连接。"""
        conn = duckdb.connect(":memory:")
        entries = dict(manifest.entries) if manifest is not None else self.head()

        def _paths_for(prefix: str) -> list[str]:
            return [str(self.object_path(h)) for k, h in sorted(entries.items()) if k.startswith(prefix)]

        daily_files = _paths_for("daily/")
        adj_files = _paths_for("adj_factor/")
        cal_files = _paths_for("meta/trade_calendar.parquet")
        uni_files = _paths_for("universe/")

        if daily_files:
            files_sql = ", ".join(f"'{p}'" for p in daily_files)
            sql = f"CREATE VIEW daily AS SELECT * FROM read_parquet([{files_sql}], union_by_name = true)"  # noqa: S608
            conn.execute(sql)
        else:
            conn.execute(
                "CREATE VIEW daily AS SELECT ''::VARCHAR AS symbol, DATE '1970-01-01' AS trade_date, "
                "0.0::DOUBLE AS open, 0.0::DOUBLE AS high, 0.0::DOUBLE AS low, 0.0::DOUBLE AS close, "
                "0.0::DOUBLE AS volume, 0.0::DOUBLE AS amount, ''::VARCHAR AS source WHERE FALSE"
            )

        if adj_files:
            files_sql = ", ".join(f"'{p}'" for p in adj_files)
            sql = f"CREATE VIEW adj_factor AS SELECT * FROM read_parquet([{files_sql}], union_by_name = true)"  # noqa: S608
            conn.execute(sql)
        else:
            conn.execute(
                "CREATE VIEW adj_factor AS SELECT ''::VARCHAR AS symbol, DATE '1970-01-01' AS trade_date, "
                "1.0::DOUBLE AS adj_factor WHERE FALSE"
            )

        conn.execute(
            """
            CREATE VIEW daily_adj AS
            SELECT d.*,
                   coalesce(f.adj_factor, 1.0) AS adj_factor,
                   d.close * coalesce(f.adj_factor, 1.0) AS adj_close,
                   d.open  * coalesce(f.adj_factor, 1.0) AS adj_open
            FROM daily d
            ASOF LEFT JOIN adj_factor f
              ON d.symbol = f.symbol AND d.trade_date >= f.trade_date
            """
        )

        if cal_files:
            conn.execute(f"CREATE VIEW calendar AS SELECT * FROM read_parquet('{cal_files[0]}')")  # noqa: S608
        else:
            conn.execute("CREATE VIEW calendar AS SELECT DATE '1970-01-01' AS trade_date WHERE FALSE")

        if uni_files:
            files_sql = ", ".join(f"'{p}'" for p in uni_files)
            sql = f"CREATE VIEW universe AS SELECT * FROM read_parquet([{files_sql}], union_by_name = true)"  # noqa: S608
            conn.execute(sql)
        else:
            conn.execute("CREATE VIEW universe AS SELECT ''::VARCHAR AS symbol WHERE FALSE")

        return conn

    def gc(self, keep: Iterable[SnapshotManifest] = (), *, grace_seconds: float = 3600.0) -> int:
        """清理未被 HEAD 或保留快照引用的 CAS 对象（保留最近 grace_seconds 内新写入对象）。"""
        self._ensure_writable()
        referenced: set[str] = set(self.head().values())
        for manifest in keep:
            referenced.update(manifest.entries.values())
        now = time.time()
        removed = 0
        if not self.objects_dir.exists():
            return 0
        for parquet_file in self.objects_dir.rglob("*.parquet"):
            obj_hash = parquet_file.stem
            if obj_hash in referenced:
                continue
            if grace_seconds > 0 and (now - parquet_file.stat().st_mtime) < grace_seconds:
                continue
            parquet_file.unlink()
            removed += 1
        return removed

    def stats(self) -> dict[str, Any]:
        """返回数据湖基础状态统计（供 `ap data status` 使用）。"""
        head = self.head()
        daily_syms = self.symbols("daily/")
        adj_syms = {k.removeprefix("adj_factor/").removesuffix(".parquet") for k in head if k.startswith("adj_factor/")}
        index_codes = self.symbols("index/")
        etf_syms = self.symbols("etf/")
        universes = sorted(
            k.removeprefix("universe/").removesuffix(".parquet") for k in head if k.startswith("universe/")
        )
        date_min: str | None = None
        date_max: str | None = None
        n_rows = 0
        if daily_syms:
            conn = self.duckdb()
            try:
                row = conn.execute("SELECT count(*), min(trade_date), max(trade_date) FROM daily").fetchone()
                if row is not None and row[0]:
                    n_rows = int(row[0])
                    date_min = str(row[1])
                    date_max = str(row[2])
            finally:
                conn.close()
        n_objects = len(list(self.objects_dir.rglob("*.parquet"))) if self.objects_dir.exists() else 0
        n_snapshots = len(list(self.snapshots_dir.glob("*.json"))) if self.snapshots_dir.exists() else 0
        return {
            "root": str(self.root),
            "entries": len(head),
            "objects": n_objects,
            "snapshots": n_snapshots,
            "daily_symbols": len(daily_syms),
            "adj_factor_symbols": len(adj_syms),
            "index_codes": len(index_codes),
            "etf_symbols": len(etf_syms),
            "universes": universes,
            "daily_rows": n_rows,
            "date_min": date_min,
            "date_max": date_max,
        }
