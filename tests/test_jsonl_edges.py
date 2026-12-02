"""Edge cases of the file-backed trail and of the wrappers that feed it.

What is exercised here is what only shows up at the margins: a value no JSON
encoder knows, a newline inside a payload, an amount a float would round, a
path that cannot be opened, two writers on one file, and the lines a retry
leaves behind.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from payment_gateways import (
    AuditedProvider,
    AuditRecord,
    FakeProvider,
    JsonlAuditSink,
    Money,
    NetworkError,
    Operation,
    PaymentResult,
    PaymentStatus,
    ProviderRequest,
    ProviderResponse,
    RetryingProvider,
    record_to_dict,
)


def money(amount: str, currency: str = "EUR") -> Money:
    return Money(Decimal(amount), currency)


def read(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "audit.jsonl"


def hold(
    provider: Any,
    *,
    key: str = "hold-order-1",
    order_id: str = "order-1",
    **kwargs: Any,
) -> Any:
    return provider.hold(
        order_id=order_id, amount=money("40.00"), idempotency_key=key, **kwargs
    )


class Scripted:
    """A provider that answers with the response a test wrote, or raises it."""

    name = "scripted"

    def __init__(self, answer: ProviderResponse | Exception) -> None:
        self._answer = answer

    def hold(
        self,
        *,
        order_id: str,
        amount: Money,
        idempotency_key: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> ProviderResponse:
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


def answer(raw: Mapping[Any, Any]) -> ProviderResponse:
    request = ProviderRequest(
        operation=Operation.HOLD,
        provider="scripted",
        idempotency_key="hold-order-1",
        order_id="order-1",
        amount=money("40.00"),
    )
    return ProviderResponse(
        request=request,
        result=PaymentResult(
            transaction_id="scripted-1",
            status=PaymentStatus.AUTHORIZED,
            amount=money("40.00"),
            provider="scripted",
            raw=raw,
        ),
    )


# --- the file, before and against the margins -----------------------------


def test_the_file_is_there_and_empty_before_the_first_record(path: Path) -> None:
    with JsonlAuditSink(path) as sink:
        assert sink.path.exists()
        assert read(path) == []


def test_a_path_that_cannot_be_opened_fails_at_construction(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        JsonlAuditSink(tmp_path / "no-such-directory" / "audit.jsonl")


def test_a_newline_in_a_payload_stays_inside_its_line(path: Path) -> None:
    with JsonlAuditSink(path) as sink:
        hold(
            AuditedProvider(FakeProvider(), sink),
            metadata={"note": "first\nsecond"},
        )

    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert read(path)[0]["request"]["metadata"]["note"] == "first\nsecond"


def test_an_exception_of_two_lines_is_still_written_as_one(path: Path) -> None:
    with JsonlAuditSink(path) as sink:
        provider = AuditedProvider(
            Scripted(RuntimeError("socket closed\nmid-answer")), sink
        )
        with pytest.raises(RuntimeError):
            hold(provider)

    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert read(path)[0]["exception"] == "RuntimeError: socket closed\nmid-answer"


def test_text_outside_ascii_is_written_as_itself(path: Path) -> None:
    with JsonlAuditSink(path) as sink:
        hold(AuditedProvider(FakeProvider(), sink), metadata={"payer": "Łukasz Ωmega"})

    assert "Łukasz Ωmega" in path.read_text(encoding="utf-8")
    assert read(path)[0]["request"]["metadata"]["payer"] == "Łukasz Ωmega"


def test_amounts_a_float_would_round_survive_the_file(path: Path) -> None:
    amounts = ("0.07", "12345678901234.56", "1.005")

    with JsonlAuditSink(path) as sink:
        provider = AuditedProvider(FakeProvider(), sink)
        for index, amount in enumerate(amounts):
            provider.hold(
                order_id=f"order-{index}",
                amount=money(amount),
                idempotency_key=f"hold-{index}",
            )

    written = [line["request"]["amount"]["amount"] for line in read(path)]
    assert written == list(amounts)
    assert [Decimal(value) for value in written] == [Decimal(a) for a in amounts]


# --- values a payload can carry -------------------------------------------


def test_money_nested_in_a_payload_keeps_its_currency(path: Path) -> None:
    payload = {"settlement": money("36.00", "USD"), "rate": Decimal("0.9")}

    with JsonlAuditSink(path) as sink:
        hold(AuditedProvider(Scripted(answer(payload)), sink))

    raw = read(path)[0]["response"]["result"]["raw"]
    assert raw["settlement"] == {"amount": "36.00", "currency": "USD"}
    assert raw["rate"] == "0.9"


def test_enums_and_timestamps_in_a_payload_become_their_text(path: Path) -> None:
    moment = datetime(2026, 5, 17, 12, 0, tzinfo=timezone.utc)
    payload = {
        "previous": PaymentStatus.PENDING,
        "operation": Operation.HOLD,
        "seen_at": moment,
        "local": datetime(2026, 5, 17, 12, 0),
    }

    with JsonlAuditSink(path) as sink:
        hold(AuditedProvider(Scripted(answer(payload)), sink))

    raw = read(path)[0]["response"]["result"]["raw"]
    assert raw["previous"] == "pending"
    assert raw["operation"] == "hold"
    assert raw["seen_at"] == "2026-05-17T12:00:00+00:00"
    assert raw["local"] == "2026-05-17T12:00:00"


def test_a_key_that_is_not_text_is_written_as_text(path: Path) -> None:
    with JsonlAuditSink(path) as sink:
        hold(AuditedProvider(Scripted(answer({7: "seven", "ok": True})), sink))

    assert read(path)[0]["response"]["result"]["raw"] == {"7": "seven", "ok": True}


def test_a_tuple_in_a_payload_is_written_as_a_list() -> None:
    request = ProviderRequest(
        operation=Operation.HOLD,
        provider="fake",
        idempotency_key="hold-1",
        order_id="order-1",
        metadata={"attempts": (1, 2)},
    )

    payload = record_to_dict(AuditRecord(request=request))

    assert payload["request"]["metadata"] == {"attempts": [1, 2]}


# --- the shape of a record at its edges -----------------------------------


def test_the_echoed_request_is_not_written_twice() -> None:
    request = ProviderRequest(
        operation=Operation.STATUS, provider="fake", transaction_id="fake-1"
    )
    response = ProviderResponse(
        request=request, error=NetworkError("gateway timeout", code="E7")
    )

    payload = record_to_dict(AuditRecord(request=request, response=response))

    assert "request" not in payload["response"]
    assert payload["request"]["transaction_id"] == "fake-1"
    assert payload["response"]["error"] == {
        "kind": "network",
        "message": "gateway timeout",
        "code": "E7",
        "raw": {},
    }


def test_a_record_without_an_answer_renders_as_one() -> None:
    payload = record_to_dict(
        AuditRecord(
            request=ProviderRequest(
                operation=Operation.HOLD,
                provider="fake",
                idempotency_key="hold-1",
                order_id="order-1",
            )
        )
    )

    assert payload["response"] is None
    assert payload["duration_ms"] is None
    assert payload["exception"] is None
    assert not payload["ok"]
    assert payload["origin"] == "call"
    assert json.loads(json.dumps(payload))["request"]["order_id"] == "order-1"


# --- more than one writer, and more than one attempt ----------------------


def test_two_sinks_on_one_file_lose_no_line(path: Path) -> None:
    first = JsonlAuditSink(path)
    second = JsonlAuditSink(path)
    try:
        hold(AuditedProvider(FakeProvider(), first), key="hold-1")
        hold(AuditedProvider(FakeProvider(), second), key="hold-2")
        hold(AuditedProvider(FakeProvider(), first), key="hold-3")
    finally:
        first.close()
        second.close()

    assert [line["request"]["idempotency_key"] for line in read(path)] == [
        "hold-1",
        "hold-2",
        "hold-3",
    ]


def test_closing_the_sink_mid_run_keeps_what_it_already_wrote(path: Path) -> None:
    sink = JsonlAuditSink(path)
    provider = AuditedProvider(FakeProvider(), sink)
    hold(provider, key="hold-1")

    sink.close()
    later = hold(provider, key="hold-2", order_id="order-2")

    assert later.unwrap().status is PaymentStatus.AUTHORIZED
    assert [line["request"]["idempotency_key"] for line in read(path)] == ["hold-1"]


def test_every_attempt_of_a_retry_reaches_the_file(path: Path) -> None:
    inner = FakeProvider()
    inner.fail_next(Operation.HOLD, NetworkError("gateway timeout"))

    with JsonlAuditSink(path) as sink:
        provider = RetryingProvider(
            AuditedProvider(inner, sink), attempts=3, backoff=0, sleep=lambda _: None
        )
        assert hold(provider).ok

    lines = read(path)
    assert [line["ok"] for line in lines] == [False, True]
    assert {line["request"]["idempotency_key"] for line in lines} == {"hold-order-1"}
    assert lines[0]["response"]["error"]["kind"] == "network"
    assert lines[1]["response"]["result"]["status"] == "authorized"
