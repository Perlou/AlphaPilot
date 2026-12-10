"""试验日志接口 TrialSink 与离线 JSONL 实现（统一 mini_quant 与 ai_tools 两份 TrialLog）。"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd


class TrialSink(Protocol):
    """只追加试验记录接口（M1 离线用 JsonlTrialLog，M2+ 生产环境由 tools 层注入 Ledger）。"""

    def log(self, record: Mapping[str, Any]) -> int: ...


class JsonlTrialLog:
    """离线 JSONL 试验日志：每次尝试（含失败）全部落盘。"""

    def __init__(self, path: Path, *, fresh: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if fresh and self.path.exists():
            self.path.unlink()
        self.records: list[dict[str, Any]] = []

    def log(self, record: Mapping[str, Any]) -> int:
        trial_id = len(self.records) + 1
        clean: dict[str, Any] = {"trial_id": trial_id}
        for k, v in record.items():
            if isinstance(v, float) and not np.isfinite(v):
                clean[str(k)] = None
            else:
                clean[str(k)] = v
        self.records.append(clean)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(clean, ensure_ascii=False, default=str) + "\n")
        return trial_id

    def frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.records)

    def __len__(self) -> int:
        return len(self.records)
