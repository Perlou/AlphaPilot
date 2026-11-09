"""每个顶层子包都要出现在 import-linter 的 L0 分层契约中（architecture.md §5.2）。"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = ROOT / "src" / "alphapilot"


def _layer_modules() -> set[str]:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    contracts = config["tool"]["importlinter"]["contracts"]
    layers = next(c for c in contracts if c["type"] == "layers")["layers"]
    return {name.strip() for layer in layers for name in layer.split("|")}


def test_every_top_level_package_is_in_layers() -> None:
    packages = {f"alphapilot.{p.name}" for p in PACKAGE_DIR.iterdir() if (p / "__init__.py").is_file()}
    assert packages
    assert packages == _layer_modules()
