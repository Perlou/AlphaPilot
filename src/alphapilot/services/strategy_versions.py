"""不可变策略版本管理服务（纯 DB/YAML 层，供审批事务与生产流水线共用，遵守 R9）。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.ids import new_id
from alphapilot.db.audit import append_audit_async

_DEFAULT_STRATEGY_YAML = Path("configs/strategy.yaml")


def _load_base_strategy_yaml(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or _DEFAULT_STRATEGY_YAML
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return dict(raw)
    return {
        "name": "mq_multifactor",
        "factors": ["ep", "bp", "roe", "mom_12_1", "rev_1m", "lowvol", "lowturn", "size"],
        "neutralize": True,
        "model": "ridge",
        "train_window": 36,
        "min_train": 10,
        "retrain_every": 1,
        "n_top": 20,
        "weighting": "equal",
        "max_weight": 0.10,
        "max_turnover": 0.5,
        "capital": 1_000_000,
        "min_order_value": 3000,
        "slippage": 0.001,
        "is_start": "2020-01-01",
        "is_end": "2022-12-31",
        "oos_start": "2023-01-01",
        "oos_end": "2024-12-31",
        "seed": 42,
    }


def _render_config_yaml(cfg_dict: dict[str, Any]) -> tuple[str, str]:
    rendered = yaml.safe_dump(cfg_dict, sort_keys=True, allow_unicode=True)
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    return rendered, digest


async def _load_production_factor_rows(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                """
                SELECT id, name, kind::text AS kind, expr, canonical_hash, canonical_version,
                       family, description
                  FROM ap.factors
                 WHERE status = 'production'
                 ORDER BY CASE WHEN kind = 'builtin' THEN 0 ELSE 1 END, id ASC
                """
            )
        )
    ).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "factor_id": int(r.id),
            "name": str(r.name),
            "kind": str(r.kind),
            "family": str(r.family or ""),
            "description": str(r.description or ""),
        }
        if str(r.kind) == "dsl":
            item["expr"] = str(r.expr or "")
            item["canonical_hash"] = str(r.canonical_hash or "")
            item["canonical_version"] = int(r.canonical_version or 1)
        out.append(item)
    return out


async def list_strategy_versions(session: AsyncSession, *, limit: int = 50) -> list[dict[str, Any]]:
    """按版本号降序列出全部不可变策略版本。"""
    rows = (
        await session.execute(
            text("SELECT * FROM ap.strategy_versions ORDER BY seq DESC LIMIT :lim"),
            {"lim": max(1, min(limit, 200))},
        )
    ).all()
    return [
        {
            "id": str(row.id),
            "seq": int(row.seq),
            "name": str(row.name),
            "parent_id": str(row.parent_id) if row.parent_id else None,
            "factor_set": list(row.factor_set) if isinstance(row.factor_set, list) else [],
            "config_hash": str(row.config_hash),
            "effective_from": row.effective_from.isoformat(),
            "approval_id": str(row.approval_id) if row.approval_id else None,
            "status": str(row.status),
            "created_by": str(row.created_by),
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


async def get_active_strategy_version(session: AsyncSession) -> dict[str, Any] | None:
    """读取当前唯一活跃的策略版本。"""
    row = (await session.execute(text("SELECT * FROM ap.strategy_versions WHERE status = 'active' LIMIT 1"))).first()
    if row is None:
        return None
    return {
        "id": str(row.id),
        "seq": int(row.seq),
        "name": str(row.name),
        "parent_id": str(row.parent_id) if row.parent_id else None,
        "factor_set": list(row.factor_set) if isinstance(row.factor_set, list) else [],
        "config_yaml": str(row.config_yaml),
        "config_hash": str(row.config_hash),
        "effective_from": row.effective_from.isoformat(),
        "approval_id": str(row.approval_id) if row.approval_id else None,
        "status": str(row.status),
        "created_by": str(row.created_by),
        "created_at": row.created_at.isoformat(),
    }


async def ensure_initial_strategy_version(
    session: AsyncSession,
    *,
    created_by: str = "system:seed",
    effective_from: date | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """若尚无策略版本，按 configs/strategy.yaml 与当前内置 production 因子创建 seq=1 初始版本。"""
    existing = await get_active_strategy_version(session)
    if existing is not None:
        return existing

    base_cfg = _load_base_strategy_yaml(config_path)
    prod_rows = await _load_production_factor_rows(session)
    cfg_factors = [str(f) for f in base_cfg.get("factors", [])]
    selected = [r for r in prod_rows if r["name"] in cfg_factors] if cfg_factors else prod_rows
    if not selected:
        selected = prod_rows
    base_cfg["factors"] = [r["name"] for r in selected]
    cfg_yaml, cfg_hash = _render_config_yaml(base_cfg)

    sv_id = new_id("sv")
    eff_date = effective_from or datetime.now(UTC).date()
    sv_name = f"{base_cfg.get('name', 'mq_multifactor')}-v1"
    await session.execute(
        text(
            """
            INSERT INTO ap.strategy_versions (
              id, seq, name, parent_id, factor_set, config_yaml, config_hash,
              effective_from, approval_id, status, created_by
            ) VALUES (
              :id, 1, :name, NULL, CAST(:fset AS jsonb), :cyaml, :chash,
              :eff, NULL, 'active', :cby
            )
            """
        ),
        {
            "id": sv_id,
            "name": sv_name,
            "fset": json.dumps(selected, ensure_ascii=False),
            "cyaml": cfg_yaml,
            "chash": cfg_hash,
            "eff": eff_date,
            "cby": created_by,
        },
    )
    for pos, item in enumerate(selected, start=1):
        await session.execute(
            text(
                """
                INSERT INTO ap.strategy_version_factors (strategy_version_id, factor_id, position)
                VALUES (:sv, :fid, :pos)
                ON CONFLICT DO NOTHING
                """
            ),
            {"sv": sv_id, "fid": int(item["factor_id"]), "pos": pos},
        )
    res = await get_active_strategy_version(session)
    assert res is not None  # noqa: S101
    return res


async def create_strategy_version_from_production(
    session: AsyncSession,
    *,
    approval_id: str,
    actor: str,
    effective_from: date | None = None,
    config_path: Path | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """基于当前全部 production 因子生成新不可变策略版本，并原子切换 active 指针（同一事务）。"""
    prev = (
        await session.execute(text("SELECT * FROM ap.strategy_versions WHERE status = 'active' FOR UPDATE"))
    ).first()
    max_seq = int((await session.execute(text("SELECT coalesce(max(seq), 0) FROM ap.strategy_versions"))).scalar_one())
    next_seq = max_seq + 1

    if prev is not None and prev.config_yaml:
        raw_prev = yaml.safe_load(str(prev.config_yaml))
        base_cfg: dict[str, Any] = (
            dict(raw_prev) if isinstance(raw_prev, dict) else _load_base_strategy_yaml(config_path)
        )
    else:
        base_cfg = _load_base_strategy_yaml(config_path)

    # 汇总当前所有 production 因子：保留原配置中仍为 production 的因子 + 新上线的 production DSL 因子
    prod_rows = await _load_production_factor_rows(session)
    prev_names = [str(f) for f in base_cfg.get("factors", [])]
    prod_by_name = {r["name"]: r for r in prod_rows}

    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in prev_names:
        if name in prod_by_name and name not in seen:
            ordered.append(prod_by_name[name])
            seen.add(name)
    for r in prod_rows:
        if r["kind"] == "dsl" and r["name"] not in seen:
            ordered.append(r)
            seen.add(r["name"])
    if not ordered:
        ordered = prod_rows

    base_cfg["factors"] = [r["name"] for r in ordered]
    cfg_yaml, cfg_hash = _render_config_yaml(base_cfg)

    parent_id = str(prev.id) if prev is not None else None
    if prev is not None:
        await session.execute(
            text("UPDATE ap.strategy_versions SET status = 'superseded' WHERE id = :id"),
            {"id": parent_id},
        )

    sv_id = new_id("sv")
    eff_date = effective_from or datetime.now(UTC).date()
    sv_name = f"{base_cfg.get('name', 'mq_multifactor')}-v{next_seq}"

    await session.execute(
        text(
            """
            INSERT INTO ap.strategy_versions (
              id, seq, name, parent_id, factor_set, config_yaml, config_hash,
              effective_from, approval_id, status, created_by
            ) VALUES (
              :id, :seq, :name, :pid, CAST(:fset AS jsonb), :cyaml, :chash,
              :eff, :aid, 'active', :cby
            )
            """
        ),
        {
            "id": sv_id,
            "seq": next_seq,
            "name": sv_name,
            "pid": parent_id,
            "fset": json.dumps(ordered, ensure_ascii=False),
            "cyaml": cfg_yaml,
            "chash": cfg_hash,
            "eff": eff_date,
            "aid": approval_id,
            "cby": actor,
        },
    )
    for pos, item in enumerate(ordered, start=1):
        await session.execute(
            text(
                """
                INSERT INTO ap.strategy_version_factors (strategy_version_id, factor_id, position)
                VALUES (:sv, :fid, :pos)
                ON CONFLICT DO NOTHING
                """
            ),
            {"sv": sv_id, "fid": int(item["factor_id"]), "pos": pos},
        )

    # 仅同步未锁定的活跃 forward 模拟盘账户（pin_strategy_version=true 保持原版本用于 A/B 对比）
    await session.execute(
        text(
            """
            UPDATE ap.paper_accounts
               SET strategy_version_id = :sv, version = version + 1, updated_at = now()
             WHERE mode = 'forward' AND status = 'active' AND NOT pin_strategy_version
            """
        ),
        {"sv": sv_id},
    )

    await append_audit_async(
        session,
        actor=actor,
        action="strategy_version.create",
        subject=f"strategy_version:{sv_id}",
        before={"active_strategy_version_id": parent_id},
        after={
            "strategy_version_id": sv_id,
            "seq": next_seq,
            "factors": [r["name"] for r in ordered],
            "approval_id": approval_id,
        },
        request_id=request_id,
    )
    res = await get_active_strategy_version(session)
    assert res is not None  # noqa: S101
    return res
