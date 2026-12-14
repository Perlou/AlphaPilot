"""vnpy 网关适配器与实盘接口预留（spec §5.2、ROADMAP M7、架构契约 R3）。

R3 约束：全仓库只有本模块允许导入 `vnpy`（延迟按需导入，未安装 `[vnpy]` extra 时仍可正常使用
`VnpyPaperBridge` 对接内部 `PaperGateway`）。CTP 与 XT 实盘接口仅保留契约占位，默认强制禁用。
"""

from __future__ import annotations

import importlib
from abc import ABC
from dataclasses import dataclass
from typing import Any, ClassVar

from alphapilot.trading.engine import EventEngine
from alphapilot.trading.gateway import BaseGateway
from alphapilot.trading.gateways.paper import PaperGateway, PaperState
from alphapilot.trading.models import (
    AccountData,
    Direction,
    Offset,
    OrderData,
    OrderRequest,
    PositionData,
    Status,
    TradeData,
    split_symbol,
)


def is_vnpy_installed() -> bool:
    """检测当前环境是否安装了可选依赖 `vnpy`。"""
    return importlib.util.find_spec("vnpy") is not None


@dataclass(frozen=True)
class VnpyOrderEnvelope:
    """与 vnpy `OrderRequest` / `OrderData` 字段对齐的轻量桥接结构体（无 vnpy 依赖时亦可测试）。"""

    symbol: str
    exchange: str
    direction: str  # "LONG" | "SHORT"
    offset: str
    price: float
    volume: float
    orderid: str
    status: str = "SUBMITTING"
    traded: float = 0.0
    gateway_name: str = "VNPY_PAPER"


def to_vnpy_order(order: OrderData, *, gateway_name: str = "VNPY_PAPER") -> VnpyOrderEnvelope:
    """将 AlphaPilot `OrderData` 转换为 vnpy 兼容结构。"""
    code, exch = split_symbol(order.symbol)
    return VnpyOrderEnvelope(
        symbol=code,
        exchange=exch,
        direction=order.direction.name,
        offset=order.offset.name,
        price=order.price,
        volume=order.volume,
        orderid=order.client_order_id,
        status=order.status.name,
        traded=order.traded,
        gateway_name=gateway_name,
    )


def from_vnpy_order_request(env: VnpyOrderEnvelope) -> OrderRequest:
    """将 vnpy 风格委托请求转换为 AlphaPilot `OrderRequest`。"""
    direction = Direction[env.direction] if env.direction in Direction.__members__ else Direction.LONG
    offset = Offset[env.offset] if env.offset in Offset.__members__ else Offset.NONE
    return OrderRequest(
        symbol=f"{env.symbol}.{env.exchange}",
        direction=direction,
        price=env.price,
        volume=env.volume,
        offset=offset,
        client_order_id=env.orderid,
        strategy=env.gateway_name,
    )


class VnpyPaperBridge(BaseGateway):
    """vnpy 协议桥接网关：底层委托给 AlphaPilot `PaperGateway`（对接 paper_account）。"""

    def __init__(
        self,
        event_engine: EventEngine,
        paper_gateway: PaperGateway,
        *,
        name: str = "VNPY_PAPER",
    ) -> None:
        super().__init__(event_engine, name)
        self.paper = paper_gateway
        self._vnpy_loaded = False

    @classmethod
    def from_paper_state(
        cls,
        event_engine: EventEngine,
        state: PaperState,
        *,
        name: str = "VNPY_PAPER",
    ) -> VnpyPaperBridge:
        """基于 `PaperState` 快捷构造对接模拟盘账户的 vnpy 桥接网关。"""
        pg = PaperGateway(event_engine, state, name=name)
        return cls(event_engine, pg, name=name)

    async def connect(self, setting: dict[str, Any] | None = None) -> None:
        if is_vnpy_installed():
            # 仅在安装 [vnpy] extra 时按需加载 vnpy 核心模块（遵守 R3）
            importlib.import_module("vnpy.trader.constant")
            self._vnpy_loaded = True
        await self.paper.connect(setting)

    async def close(self) -> None:
        await self.paper.close()

    async def subscribe(self, symbol: str) -> None:
        await self.paper.subscribe(symbol)

    async def send_order(self, req: OrderRequest) -> OrderData:
        return await self.paper.send_order(req)

    async def send_vnpy_order(self, env: VnpyOrderEnvelope) -> VnpyOrderEnvelope:
        """接收 vnpy 风格委托并通过底层 PaperGateway 撮合，返回 vnpy 风格回报。"""
        req = from_vnpy_order_request(env)
        ack = await self.send_order(req)
        return to_vnpy_order(ack, gateway_name=self.name)

    async def cancel_order(self, client_order_id: str) -> bool:
        return await self.paper.cancel_order(client_order_id)

    async def query_order(self, client_order_id: str) -> OrderData | None:
        return await self.paper.query_order(client_order_id)

    async def query_orders(self) -> list[OrderData]:
        return await self.paper.query_orders()

    async def query_trades(self, client_order_id: str | None = None) -> list[TradeData]:
        return await self.paper.query_trades(client_order_id)

    async def query_positions(self) -> list[PositionData]:
        return await self.paper.query_positions()

    async def query_account(self) -> AccountData:
        return await self.paper.query_account()


class _DisabledLiveGateway(BaseGateway, ABC):
    """实盘接口占位基类：默认禁用实盘连接，仅保留 vnpy CTP / 迅投 XT 扩展接口契约。"""

    gateway_label: str = "LIVE"

    async def connect(self, setting: dict[str, Any] | None = None) -> None:
        _ = setting
        raise NotImplementedError(
            f"{self.gateway_label} 实盘网关接口默认关闭（spec §1 非目标 / M7 仅保留接口）；"
            "请使用 PaperGateway 或 VnpyPaperBridge。"
        )

    async def close(self) -> None:
        return None

    async def subscribe(self, symbol: str) -> None:
        _ = symbol
        raise NotImplementedError(f"{self.gateway_label} 实盘订阅未启用")

    async def send_order(self, req: OrderRequest) -> OrderData:
        _ = req
        raise NotImplementedError(f"{self.gateway_label} 实盘发单未启用")

    async def cancel_order(self, client_order_id: str) -> bool:
        _ = client_order_id
        raise NotImplementedError(f"{self.gateway_label} 实盘撤单未启用")

    async def query_order(self, client_order_id: str) -> OrderData | None:
        _ = client_order_id
        return None

    async def query_orders(self) -> list[OrderData]:
        return []

    async def query_trades(self, client_order_id: str | None = None) -> list[TradeData]:
        _ = client_order_id
        return []

    async def query_positions(self) -> list[PositionData]:
        return []

    async def query_account(self) -> AccountData:
        return AccountData(account_id=f"{self.gateway_label.lower()}-disabled", balance=0.0)


class CtpGatewayInterface(_DisabledLiveGateway):
    """上期技术 CTP 网关接口预留（期货扩展，默认禁用）。"""

    gateway_label = "CTP"
    default_setting: ClassVar[dict[str, str | int | float | bool]] = {
        "userid": "",
        "password": "",
        "brokerid": "",
        "td_address": "",
        "md_address": "",
        "appid": "",
        "auth_code": "",
    }


class XtGatewayInterface(_DisabledLiveGateway):
    """迅投 MiniQMT / XT 网关接口预留（A 股实盘扩展，默认禁用）。"""

    gateway_label = "XT"
    default_setting: ClassVar[dict[str, str | int | float | bool]] = {
        "qmt_path": "",
        "account_id": "",
        "session_id": 0,
    }


__all__ = [
    "CtpGatewayInterface",
    "Status",
    "VnpyOrderEnvelope",
    "VnpyPaperBridge",
    "XtGatewayInterface",
    "from_vnpy_order_request",
    "is_vnpy_installed",
    "to_vnpy_order",
]
