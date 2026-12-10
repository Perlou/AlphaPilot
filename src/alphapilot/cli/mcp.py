"""MCP CLI：`ap mcp serve --profile research|ops --transport stdio|http`（tools-and-mcp.md §5.3）。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

import typer
import uvicorn

from alphapilot.core.errors import ConfigError
from alphapilot.core.ids import new_id
from alphapilot.core.logging import configure_logging
from alphapilot.core.settings import get_settings
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, load_course_panel
from alphapilot.data.snapshot import FileSnapshotRepository
from alphapilot.data.sources.fallback import SyntheticPolicy, policy_from_env
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.mcp.auth import InMemoryApiKeyRepository, current_mcp_actor
from alphapilot.mcp.server import build_http_app, build_server
from alphapilot.mcp.sessions import SessionRegistry
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.tools.catalog import build_default_registry
from alphapilot.tools.gateway import InProcessGateway
from alphapilot.tools.memory_store import InMemoryStores

mcp_app = typer.Typer(help="启动 AlphaPilot MCP Server（research / ops）。", no_args_is_help=True)


def _load_mcp_panel(lake_dir: Path | None, *, force_synthetic: bool) -> tuple[FactorPanel, str, list[str]]:
    policy = SyntheticPolicy.FORCE if force_synthetic else policy_from_env(SyntheticPolicy.AUTO)
    if policy is SyntheticPolicy.FORCE:
        panel = synthetic_panel()
        snap_id = panel.snapshot_id or new_id("snap")
        return panel, snap_id, ["当前运行使用合成数据（synthetic），仅供离线联调。"]

    root = lake_dir if lake_dir is not None else get_settings().lake_dir
    lake = Lake(root, read_only=True)
    if lake.symbols("daily/"):
        repo = FileSnapshotRepository(lake.snapshots_dir)
        manifests = repo.list_manifests()
        latest = manifests[-1] if manifests else None
        panel = load_course_panel(lake, manifest=latest)
        snap_id = (latest.snapshot_id if latest and latest.snapshot_id else panel.snapshot_id) or new_id("snap")
        biases = [b.detail for b in latest.known_biases] if latest is not None else []
        return panel, snap_id, biases

    if policy is SyntheticPolicy.NEVER:
        raise ConfigError(f"数据湖 {root} 为空且 AP_SYNTHETIC_FALLBACK=never；请先执行 `ap data import-qtc`")
    panel = synthetic_panel()
    snap_id = panel.snapshot_id or new_id("snap")
    return panel, snap_id, ["数据湖为空，已回退至合成数据（synthetic）。"]


@mcp_app.command("serve")
def cmd_mcp_serve(
    *,
    profile: Annotated[
        Literal["research", "ops"],
        typer.Option("--profile", help="暴露的 MCP 工具 profile：research 或 ops。"),
    ] = "research",
    transport: Annotated[
        Literal["stdio", "http"],
        typer.Option("--transport", help="传输模式：stdio（默认，本机 Claude Code）或 http（streamable-http）。"),
    ] = "stdio",
    host: Annotated[str, typer.Option("--host", help="http 模式绑定地址。")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="http 模式监听端口。")] = 8765,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    synthetic: Annotated[bool, typer.Option("--synthetic", help="强制使用合成面板启动（离线调试）。")] = False,
) -> None:
    """启动 AlphaPilot MCP Server；stdio 模式严格保证 stdout 仅输出 JSON-RPC。"""
    settings = get_settings()
    # 日志一律写 stderr，避免污染 stdio JSON-RPC 流
    configure_logging(settings)

    research_cfg = settings.research
    guards_cfg = research_cfg.get("guards", {}) if isinstance(research_cfg, dict) else {}
    mcp_cfg = research_cfg.get("mcp", {}) if isinstance(research_cfg, dict) else {}
    res_section = research_cfg.get("research", {}) if isinstance(research_cfg, dict) else {}

    daily_cap = int(guards_cfg.get("daily_trial_cap", 200))
    key_cap = int(guards_cfg.get("api_key_daily_cap", 60))
    default_budget = int(mcp_cfg.get("default_trial_budget", 20))
    horizon = int(res_section.get("horizon", 5))
    sample_every = int(res_section.get("sample_every", 5))

    panel, snap_id, biases = _load_mcp_panel(lake_dir, force_synthetic=synthetic)
    split = qtc09_split(data_end=panel.dates[-1].date())
    stores = InMemoryStores(
        default_run_max_trials=default_budget,
        daily_trial_cap=daily_cap,
        api_key_daily_cap=key_cap,
    )
    services = stores.build_services(panel, known_biases=biases)
    gw = InProcessGateway(build_default_registry())

    actor_resolver = current_mcp_actor.get if transport == "http" else None
    sessions = SessionRegistry(
        stores=stores,
        services=services,
        snapshot_id=snap_id,
        split=split,
        default_trial_budget=default_budget,
        horizon=horizon,
        sample_every=sample_every,
        actor_resolver=actor_resolver,
    )

    try:
        if transport == "stdio":
            server = build_server(profile, gw, sessions)
            server.run(transport="stdio")
        else:
            api_key = os.environ.get("AP_API_KEY", "").strip()
            if not api_key:
                raise ConfigError("MCP http 模式必须通过环境变量 AP_API_KEY 提供访问密钥（spec §7）")
            repo = InMemoryApiKeyRepository()
            repo.add(
                key_id="env_key",
                user_id=sessions.local_user_id,
                raw_key=api_key,
                roles=frozenset({"researcher", "admin"}),
            )
            asgi_app = build_http_app(profile, gw, sessions, repo, host=host)
            uvicorn.run(asgi_app, host=host, port=port, log_level="warning")
    finally:
        sessions.close_all()
