"""运行清单与代码指纹（architecture.md §7.1、quant-core.md §1）。"""

import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def file_sha256(path: Path, *, length: int = 12) -> str:
    """计算文件内容的 sha256 十六进制前缀。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()[:length]


def code_fingerprint(package_root: Path | None = None) -> str:
    """对包内全部 .py 源码计算确定性 sha256 指纹（12 位）。"""
    root = package_root or _PACKAGE_ROOT
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def _git_commit(cwd: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
            text=True,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _pkg_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


def run_manifest(
    config: Mapping[str, Any],
    *,
    data_files: Sequence[Path] | None = None,
    extra: Mapping[str, Any] | None = None,
    package_root: Path | None = None,
) -> dict[str, Any]:
    """生成一次运行的可复现 manifest。"""
    root = package_root or _PACKAGE_ROOT
    data_hashes = {Path(p).name: file_sha256(Path(p)) for p in (data_files or ()) if Path(p).exists()}
    manifest: dict[str, Any] = {
        "git_commit": _git_commit(root),
        "code_sha256": code_fingerprint(root),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": {
            "pandas": _pkg_version("pandas"),
            "numpy": _pkg_version("numpy"),
            "scikit-learn": _pkg_version("scikit-learn"),
            "scipy": _pkg_version("scipy"),
        },
        "config": dict(config),
        "data_hashes": data_hashes,
    }
    if extra:
        manifest.update(extra)
    return manifest


def manifest_json(manifest: Mapping[str, Any]) -> str:
    """将 manifest 序列化为可读的 UTF-8 JSON 字符串。"""
    return json.dumps(manifest, ensure_ascii=False, indent=2, default=str)
