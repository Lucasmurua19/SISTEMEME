"""Medición de órdenes sin firma: pide la orden, mide su margen y nunca firma ni envía."""

from __future__ import annotations

import hashlib

import base58
import httpx
import pytest
from sqlalchemy import select

from app.application.execution.probe import PreviewError
from app.bootstrap import check_probe_wallet
from app.domain.models import WSOL_MINT
from app.infrastructure import orm
from app.infrastructure.jupiter_quotes import JupiterClient, JupiterOrderPreview
from app.settings import Settings
from tests.harness import Harness
from tests.integration.test_shared_entry import run_until_signal

WALLET = base58.b58encode(hashlib.sha256(b"billetera").digest()).decode()
SECRET_KEY = base58.b58encode(hashlib.sha512(b"clave").digest()).decode()  # 64 bytes, como una clave privada
UNSIGNED_TX = "dHJhbnNhY2Npb24gc2luIGZpcm1hcg=="


def preview_with(body: dict, seen: list, status: int = 200) -> JupiterOrderPreview:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(status, json=body)

    client = JupiterClient(
        "https://x/swap/v2", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None
    )
    return JupiterOrderPreview(client, WALLET)


class Blocks:
    def get_block_height(self) -> int:
        return 1_000


ORDER = {
    "transaction": UNSIGNED_TX, "requestId": "r", "router": "metis", "outAmount": "52000000",
    "lastValidBlockHeight": "1140",
}  # fmt: skip


def probes(session_factory) -> list[dict]:
    with session_factory() as s:
        return [a.detail for a in s.scalars(select(orm.AuditLog).where(orm.AuditLog.action == "order_probe"))]


def run_entry(uow, **worker) -> Harness:
    harness = Harness(uow, only={"alpha_valid"})
    for name, value in worker.items():
        setattr(harness.worker, name, value)
    run_until_signal(harness)
    harness.clock.advance(5)
    harness.worker.jobs.run_due()
    harness.worker.jobs.run_due()  # la medición queda encolada y corre después de decidir
    return harness


def test_one_unsigned_order_per_signal_is_measured_after_the_paper_decision(uow, session_factory):
    seen: list = []
    run_entry(uow, order_preview=preview_with(ORDER, seen), block_heights=Blocks())

    (detail,) = probes(session_factory)  # dos sesiones comparten la entrada: una sola orden
    assert detail["has_transaction"] is True and detail["blocks_left"] == 140 and detail["router"] == "metis"
    assert detail["out_amount"] == "52000000" and int(detail["paper_out_amount"]) > 0
    assert detail["requested_at"] >= detail["decided_at"]
    assert UNSIGNED_TX not in str(detail) and WALLET not in str(detail)
    ((method, path, params),) = seen
    assert (method, path) == ("GET", "/swap/v2/order") and params["taker"] == WALLET and params["inputMint"] == WSOL_MINT
    with session_factory() as s:
        assert {p.status for p in s.scalars(select(orm.PaperPosition))} == {"open"}  # la simulación no cambia
        assert list(s.scalars(select(orm.ExecutionIntent))) == []  # no se reserva ni se ejecuta nada


def test_without_funds_it_records_the_price_and_the_error_code(uow, session_factory):
    body = {"transaction": "", "outAmount": "1", "errorCode": 1, "errorMessage": f"Insufficient funds {WALLET}"}
    run_entry(uow, order_preview=preview_with(body, []), block_heights=Blocks())
    (detail,) = probes(session_factory)
    assert detail["has_transaction"] is False and detail["error_code"] == 1 and "blocks_left" not in detail
    assert detail["error_message"] == "Insufficient funds <billetera>"


def test_a_provider_failure_is_recorded_and_does_not_touch_the_simulation(uow, session_factory):
    run_entry(uow, order_preview=preview_with({"error": "caído"}, [], status=400), block_heights=Blocks())
    (detail,) = probes(session_factory)
    assert detail["failure"].startswith("error:") and "response_s" not in detail
    with pytest.raises(PreviewError):
        preview_with({"error": "x"}, [], status=400).preview("mint", 1, 300)


def test_it_is_off_unless_configured(uow, session_factory):
    run_entry(uow)
    assert probes(session_factory) == []
    with session_factory() as s:
        assert [j for j in s.scalars(select(orm.Job)) if j.type == "order_probe"] == []


def settings(value: str, mode: str = "live") -> Settings:
    return Settings(execution_probe_wallet=value, data_mode=mode, _env_file=None)


def test_only_a_public_address_is_accepted_and_errors_never_echo_the_value():
    assert check_probe_wallet(settings("")) == "" and check_probe_wallet(settings(f" {WALLET} ")) == WALLET
    for wrong in (SECRET_KEY, "casa perro gato luna sol mar rio pan sal luz flor pez", "0OIl"):
        with pytest.raises(RuntimeError) as error:
            check_probe_wallet(settings(wrong))
        assert wrong not in str(error.value) and "no es una dirección pública" in str(error.value)
        assert wrong not in repr(settings(wrong))
    with pytest.raises(RuntimeError, match="DATA_MODE=live"):
        check_probe_wallet(settings(WALLET, mode="fixtures"))
