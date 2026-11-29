"""Medición de órdenes sin firma: cuánto tarda una orden ejecutable y si llegaría vigente.

Corre al lado de la simulación, después de cada decisión de entrada, y no la modifica. No firma ni envía nada: el
resultado queda en la auditoría, sin la transacción recibida.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Protocol

from app.application.ports import Clock, UnitOfWorkFactory
from app.domain.config import StrategyConfig

AUDIT_ACTION = "order_probe"


class PreviewError(Exception):
    """El proveedor no devolvió una respuesta utilizable."""


@dataclass(frozen=True)
class ExecutableQuote:
    has_transaction: bool  # el proveedor armó la transacción (falta saldo → precio sin transacción)
    error_code: int | None
    error_message: str | None
    router: str | None
    out_amount: int
    last_valid_block_height: int | None  # vencimiento de las rutas de agregador
    expire_at: str | None  # vencimiento de las cotizaciones de creadores de mercado


class OrderPreview(Protocol):
    def preview(self, mint: str, lamports_in: int, slippage_bps: int) -> ExecutableQuote: ...


class BlockHeights(Protocol):
    def get_block_height(self) -> int: ...


def probe_order(
    *,
    uow_factory: UnitOfWorkFactory,
    preview: OrderPreview,
    blocks: BlockHeights,
    clock: Clock,
    cfg_loader,
    signal_id: int,
    paper_out_amount: int,
    decided_at: datetime,
) -> dict:
    """Pide una orden sin firma por el monto de la señal y registra tiempos y margen de vigencia."""
    with uow_factory() as uow:
        signal = uow.signals.get(signal_id)
        pool = uow.chain.get_pool(signal.pool) if signal else None
    assert signal is not None and pool is not None
    cfg: StrategyConfig = cfg_loader(signal.strategy_version_id)

    requested_at = clock.now()
    detail: dict = {"decided_at": decided_at.isoformat(), "requested_at": requested_at.isoformat()}
    try:
        quote = preview.preview(pool.mint, signal.amount_lamports, cfg.slippage_bps)  # red
    except PreviewError as exc:
        detail["failure"] = str(exc)
    else:
        received_at = clock.now()
        detail |= asdict(quote) | {
            "received_at": received_at.isoformat(),
            "response_s": (received_at - requested_at).total_seconds(),
            "out_amount": str(quote.out_amount),
            "paper_out_amount": str(paper_out_amount),
        }
        if quote.has_transaction and quote.last_valid_block_height:
            try:
                height = blocks.get_block_height()  # red
            except Exception as exc:  # sin altura no se puede medir el margen; el resto del dato vale
                detail["height_failure"] = type(exc).__name__
            else:
                detail |= {"block_height": height, "blocks_left": quote.last_valid_block_height - height}
    with uow_factory() as uow:
        uow.audit.log("signal", str(signal_id), AUDIT_ACTION, None, None, detail, clock.now())
    return detail
