import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alphapilot import __version__
from alphapilot.cli import main as cli_main
from alphapilot.core.errors import AlphaPilotError, ConfigError, SealedWindowError

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """切到空目录，避免读到开发者本机的 .env 和 configs/。"""
    monkeypatch.chdir(tmp_path)


def test_help_lists_commands() -> None:
    result = runner.invoke(cli_main.app, ["--help"])
    assert result.exit_code == 0
    assert "version" in result.output


def test_version_plain() -> None:
    result = runner.invoke(cli_main.app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_version_json() -> None:
    result = runner.invoke(cli_main.app, ["--json", "version"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"version": __version__}


@pytest.mark.parametrize(("exc", "code"), [(SealedWindowError("x"), 5), (ConfigError("x"), 1)])
def test_exit_code_for(exc: AlphaPilotError, code: int) -> None:
    assert cli_main.exit_code_for(exc) == code


def test_main_maps_business_errors_to_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom() -> None:
        raise SealedWindowError("区间与封存窗口重叠")

    monkeypatch.setattr(cli_main, "app", boom)
    with pytest.raises(SystemExit) as exc_info:
        cli_main.main()
    assert exc_info.value.code == 5
    assert "封存窗口" in capsys.readouterr().err
