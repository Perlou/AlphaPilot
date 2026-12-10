"""交易事件日志 Protocol 与本地实现（JSONL fsync + 尾行修复、SQLite WAL，T8）。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from alphapilot.trading.models import OrderData, OrderRequest, PositionData, TradeData, from_dict, to_dict
from alphapilot.trading.oms import OMS


class EventLog(Protocol):
    """追加写事件日志接口（生产环境由 db 层实现 PgEventLog，内核只依赖此 Protocol）。"""

    def append(self, etype: str, payload: dict[str, Any]) -> int: ...

    def replay(self, etype: str | None = None) -> Iterator[dict[str, Any]]: ...


class JsonlEventLog:
    """每行一个 JSON 事件；写入后 fsync，打开时自动修复崩溃留下的残缺尾行。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.repaired_bytes = self._repair_tail()
        self._seq = sum(1 for _ in self.path.open(encoding="utf-8")) if self.path.exists() else 0

    def _repair_tail(self) -> int:
        if not self.path.exists():
            return 0
        data = self.path.read_bytes()
        keep = data.rfind(b"\n") + 1
        if keep == len(data):
            return 0
        with self.path.open("r+b") as f:
            f.truncate(keep)
        return len(data) - keep

    def append(self, etype: str, payload: dict[str, Any]) -> int:
        self._seq += 1
        line = json.dumps({"seq": self._seq, "ts": time.time(), "type": etype, "payload": payload}, ensure_ascii=False)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        return self._seq

    def replay(self, etype: str | None = None) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if etype is None or rec["type"] == etype:
                    yield rec


class SqliteEventLog:
    """SQLite WAL 事件日志。"""

    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, type TEXT, payload TEXT)"
        )

    def append(self, etype: str, payload: dict[str, Any]) -> int:
        cur = self.db.execute(
            "INSERT INTO events (ts, type, payload) VALUES (?, ?, ?)",
            (time.time(), etype, json.dumps(payload, ensure_ascii=False)),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def replay(self, etype: str | None = None) -> Iterator[dict[str, Any]]:
        sql = "SELECT seq, ts, type, payload FROM events"
        rows = (
            self.db.execute(sql + " WHERE type = ? ORDER BY seq", (etype,))
            if etype
            else self.db.execute(sql + " ORDER BY seq")
        )
        for seq, ts, t, payload in rows:
            yield {"seq": seq, "ts": ts, "type": t, "payload": json.loads(payload)}

    def close(self) -> None:
        self.db.close()


def record(log: EventLog, etype: str, obj: Any) -> int:
    """将模型对象序列化并追加写入事件日志。"""
    if etype == "positions_snapshot":
        return log.append(etype, {"positions": [to_dict(p) for p in obj]})
    return log.append(etype, to_dict(obj))


def rebuild_oms(log: EventLog) -> OMS:
    """按顺序回放事件日志，重建 OMS 状态。"""
    oms = OMS()
    for rec in log.replay():
        etype, payload = rec["type"], rec["payload"]
        if etype == "positions_snapshot":
            oms.positions.load([from_dict(PositionData, p) for p in payload["positions"]])
        elif etype == "order_request":
            oms.create_order(from_dict(OrderRequest, payload))
        elif etype == "order":
            oms.on_order(from_dict(OrderData, payload))
        elif etype == "trade":
            oms.on_trade(from_dict(TradeData, payload))
    return oms
