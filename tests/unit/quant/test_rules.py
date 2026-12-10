from datetime import date
from pathlib import Path

import pytest

from alphapilot.core.manifest import code_fingerprint, manifest_json, run_manifest
from alphapilot.quant.config import StrategyConfig, load_config
from alphapilot.quant.rules.board import (
    Board,
    board_of,
    board_rule,
    exchange_of,
    is_valid_lot,
    limit_prices,
    round_lot_buy,
    round_price,
)
from alphapilot.quant.rules.costs import CostModel, stamp_duty_rate_at


@pytest.mark.parametrize(
    ("symbol", "expected_board", "expected_exch"),
    [
        ("600519", Board.MAIN, "SSE"),
        ("000001", Board.MAIN, "SZSE"),
        ("300750", Board.CHINEXT, "SZSE"),
        ("302132", Board.CHINEXT, "SZSE"),
        ("688981", Board.STAR, "SSE"),
        ("830799", Board.BSE, "BSE"),
        ("920001", Board.BSE, "BSE"),
        ("430047", Board.BSE, "BSE"),
    ],
)
def test_board_and_exchange(symbol: str, expected_board: Board, expected_exch: str) -> None:
    assert board_of(symbol) is expected_board
    assert exchange_of(symbol) == expected_exch


@pytest.mark.parametrize(
    ("symbol", "is_st", "trade_date", "expected_limit"),
    [
        ("600519", False, date(2024, 1, 2), 0.10),
        ("600519", True, date(2026, 7, 3), 0.05),
        ("600519", True, date(2026, 7, 6), 0.10),
        ("300750", False, date(2020, 8, 21), 0.10),
        ("300750", False, date(2020, 8, 24), 0.20),
        ("302132", False, date(2026, 1, 5), 0.20),
        ("688981", False, date(2024, 1, 2), 0.20),
        ("920001", False, date(2024, 1, 2), 0.30),
    ],
)
def test_limit_pct_by_board_and_date(symbol: str, is_st: bool, trade_date: date, expected_limit: float) -> None:
    assert board_rule(symbol, is_st=is_st, trade_date=trade_date).limit_pct == expected_limit


def test_decimal_rounding_and_limit_prices() -> None:
    # 银行家舍入 round(1.005, 2) 可能得 1.0，交易所规则 ROUND_HALF_UP 必得 1.01
    assert round_price(1.005) == 1.01
    up, down = limit_prices(10.05, 0.10)
    assert up == 11.06
    assert down == 9.05


def test_round_lot_buy_and_is_valid_lot() -> None:
    assert round_lot_buy(250, board_rule("600519")) == 200
    assert round_lot_buy(99, board_rule("600519")) == 0
    assert round_lot_buy(253, board_rule("688981")) == 253
    assert round_lot_buy(199, board_rule("688981")) == 0
    assert is_valid_lot("600519", 200)
    assert not is_valid_lot("600519", 150)
    assert is_valid_lot("600519", 50, is_exit=True)
    assert is_valid_lot("688981", 201)


def test_cost_model_and_stamp_duty_history() -> None:
    assert stamp_duty_rate_at(date(2023, 8, 25)) == 0.001
    assert stamp_duty_rate_at(date(2023, 8, 28)) == 0.0005
    cm = CostModel()
    buy_fee = cm.fees(10_000.0, is_sell=False)
    assert buy_fee["commission"] == 5.0  # 最低 5 元
    assert buy_fee["stamp_duty"] == 0.0
    sell_before = cm.fees(100_000.0, is_sell=True, as_of=date(2023, 8, 1))
    sell_after = cm.fees(100_000.0, is_sell=True, as_of=date(2024, 1, 1))
    assert sell_before["stamp_duty"] == pytest.approx(100.0)
    assert sell_after["stamp_duty"] == pytest.approx(50.0)
    assert CostModel.zero().total(50_000.0, is_sell=True) == 0.0


def test_load_strategy_config_and_manifest(tmp_path: Path) -> None:
    cfg = load_config(Path("configs/strategy.yaml"))
    assert cfg.name == "mq_multifactor"
    assert cfg.n_top == 20
    assert cfg.with_(n_top=30).n_top == 30
    assert len(code_fingerprint()) == 12
    m = run_manifest(cfg.to_dict(), data_files=[tmp_path / "missing.parquet"])
    assert "code_sha256" in m
    assert '"mq_multifactor"' in manifest_json(m)
    bad = tmp_path / "bad.yaml"
    bad.write_text("unknown_field: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未知字段"):
        load_config(bad)
    assert isinstance(StrategyConfig().to_dict()["factors"], list)
