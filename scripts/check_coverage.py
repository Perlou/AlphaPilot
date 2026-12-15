"""分包与整体代码覆盖率门禁检查脚本（testing-and-evals.md §9.2、§10.1）。

从 pytest-cov / coverage.py 生成的 Cobertura XML 报告中按包统计行+分支覆盖率，
校验 `core`、`quant`、`tools` 等关键模块及整体覆盖率是否达到门槛。

用法：
    uv run python scripts/check_coverage.py coverage-unit.xml \\
        --package core=85 --package quant=85 --package tools=85
    uv run python scripts/check_coverage.py coverage-combined.xml --overall 75
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

_BRANCH_RE = re.compile(r"\((\d+)/(\d+)\)")


@dataclass(frozen=True)
class CoverageStats:
    """单个包或整体的语句/分支统计。"""

    lines_valid: int = 0
    lines_covered: int = 0
    branches_valid: int = 0
    branches_covered: int = 0

    @property
    def total_valid(self) -> int:
        return self.lines_valid + self.branches_valid

    @property
    def total_covered(self) -> int:
        return self.lines_covered + self.branches_covered

    @property
    def percent(self) -> float:
        if self.total_valid == 0:
            return 100.0
        return (self.total_covered / self.total_valid) * 100.0

    def __add__(self, other: CoverageStats) -> CoverageStats:
        return CoverageStats(
            lines_valid=self.lines_valid + other.lines_valid,
            lines_covered=self.lines_covered + other.lines_covered,
            branches_valid=self.branches_valid + other.branches_valid,
            branches_covered=self.branches_covered + other.branches_covered,
        )


def parse_package_spec(spec: str) -> tuple[str, float]:
    """解析形如 `core=85` 或 `quant=85.5` 的命令行参数。"""
    if "=" not in spec:
        raise ValueError(f"无效的 --package 参数：{spec!r}（应为 <pkg>=<threshold>，例如 core=85）")
    pkg, raw_threshold = spec.split("=", 1)
    pkg = pkg.strip().strip("/").removeprefix("alphapilot.").removeprefix("alphapilot/")
    if not pkg:
        raise ValueError(f"无效的包名：{spec!r}")
    threshold = float(raw_threshold)
    if not (0.0 <= threshold <= 100.0):
        raise ValueError(f"阈值必须在 [0, 100] 范围内：{spec!r}")
    return pkg, threshold


def _normalize_filename(filename: str) -> str:
    norm = filename.replace("\\", "/").lstrip("./")
    if norm.startswith("src/alphapilot/"):
        return norm.removeprefix("src/alphapilot/")
    if norm.startswith("alphapilot/"):
        return norm.removeprefix("alphapilot/")
    return norm


def _matches_package(rel_path: str, package: str) -> bool:
    pkg_path = package.replace(".", "/").strip("/")
    return rel_path == f"{pkg_path}.py" or rel_path.startswith(f"{pkg_path}/")


def _stats_from_class(cls_elem: ET.Element) -> CoverageStats:
    lines_valid = 0
    lines_covered = 0
    branches_valid = 0
    branches_covered = 0

    lines_elem = cls_elem.find("lines")
    if lines_elem is None:
        return CoverageStats()

    for line in lines_elem.findall("line"):
        lines_valid += 1
        if int(line.attrib.get("hits", "0")) > 0:
            lines_covered += 1
        if line.attrib.get("branch", "false").lower() == "true":
            cond = line.attrib.get("condition-coverage", "")
            m = _BRANCH_RE.search(cond)
            if m is not None:
                branches_covered += int(m.group(1))
                branches_valid += int(m.group(2))

    return CoverageStats(
        lines_valid=lines_valid,
        lines_covered=lines_covered,
        branches_valid=branches_valid,
        branches_covered=branches_covered,
    )


def load_coverage_by_file(xml_path: Path) -> dict[str, CoverageStats]:
    """解析 Cobertura XML，返回 `{相对 alphapilot 的文件路径: CoverageStats}`。"""
    tree = ET.parse(xml_path)  # noqa: S314
    root = tree.getroot()
    by_file: dict[str, CoverageStats] = {}
    for cls in root.findall(".//class"):
        raw_name = cls.attrib.get("filename", "")
        if not raw_name:
            continue
        rel = _normalize_filename(raw_name)
        stats = _stats_from_class(cls)
        by_file[rel] = by_file.get(rel, CoverageStats()) + stats
    return by_file


def evaluate_thresholds(
    by_file: dict[str, CoverageStats],
    package_thresholds: list[tuple[str, float]],
    overall_threshold: float | None = None,
) -> tuple[bool, list[tuple[str, CoverageStats, float, bool]]]:
    """核验分包与整体覆盖率门槛，返回 `(all_passed, rows)`。"""
    rows: list[tuple[str, CoverageStats, float, bool]] = []
    all_passed = True

    for pkg, threshold in package_thresholds:
        agg = CoverageStats()
        for rel, st in by_file.items():
            if _matches_package(rel, pkg):
                agg = agg + st
        ok = agg.total_valid > 0 and agg.percent >= threshold
        all_passed = all_passed and ok
        rows.append((f"alphapilot.{pkg}", agg, threshold, ok))

    if overall_threshold is not None:
        total = CoverageStats()
        for st in by_file.values():
            total = total + st
        ok = total.total_valid > 0 and total.percent >= overall_threshold
        all_passed = all_passed and ok
        rows.append(("TOTAL", total, overall_threshold, ok))

    return all_passed, rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 Cobertura XML 覆盖率分包与整体门槛。")
    parser.add_argument("xml_path", type=Path, help="Cobertura XML 报告路径（例如 coverage-unit.xml）")
    parser.add_argument(
        "--package",
        action="append",
        default=[],
        metavar="PKG=MIN",
        help="分包门槛，可重复指定（例如 --package core=85 --package quant=85）",
    )
    parser.add_argument(
        "--overall",
        type=float,
        default=None,
        help="整体覆盖率门槛（百分比，例如 75）",
    )
    args = parser.parse_args(argv)

    if not args.xml_path.exists():
        print(f"错误：找不到覆盖率报告文件：{args.xml_path}", file=sys.stderr)
        return 2

    try:
        pkg_specs = [parse_package_spec(s) for s in args.package]
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if not pkg_specs and args.overall is None:
        print("错误：至少需要指定一个 --package 或 --overall 门槛", file=sys.stderr)
        return 2

    by_file = load_coverage_by_file(args.xml_path)
    passed, rows = evaluate_thresholds(by_file, pkg_specs, args.overall)

    print(f"{'Scope':<24} {'Lines':>11} {'Branches':>11} {'Combined':>9} {'Min':>7} {'Status':>8}")
    print("-" * 76)
    for name, st, threshold, ok in rows:
        lines_s = f"{st.lines_covered}/{st.lines_valid}"
        br_s = f"{st.branches_covered}/{st.branches_valid}"
        status = "PASS" if ok else "FAIL"
        print(f"{name:<24} {lines_s:>11} {br_s:>11} {st.percent:>8.2f}% {threshold:>6.1f}% {status:>8}")

    if not passed:
        print("\n覆盖率门禁未通过！", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
