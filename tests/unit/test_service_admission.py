"""Bound active HTTP work separately from the embedded production pipeline."""

import asyncio
import threading
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile

from pdffast.service import app as service


def upload(name):
    return UploadFile(file=BytesIO(b"%PDF-test"), filename=name + ".pdf")


@pytest.fixture
def blocked(monkeypatch):
    monkeypatch.setenv("PDFFAST_MAX_CONCURRENT_PARSES", "1")
    monkeypatch.setenv("PDFFAST_MAX_QUEUED_PARSES", "2")
    monkeypatch.setenv("PDFFAST_QUEUE_TIMEOUT_SECONDS", "2")
    calls = []
    release = threading.Event()

    class Parser:
        def parse(self, path, *, run_id, case_id):
            calls.append(case_id)
            if not release.wait(4):
                raise AssertionError("test never released parser")
            return SimpleNamespace(markdown=case_id, canonical={}, audit={})

    monkeypatch.setattr(service, "create_parser", Parser)
    try:
        yield calls, release
    finally:
        release.set()


async def start(blocked):
    request = asyncio.create_task(service.parse_pdf(upload("first")))
    async with asyncio.timeout(2):
        while not blocked[0]:
            await asyncio.sleep(0.001)
    return request


async def rejected(request, file):
    with pytest.raises(HTTPException) as exc:
        await request
    assert exc.value.status_code == 503
    assert int(exc.value.headers["Retry-After"]) > 0
    assert file.file.closed


def test_fifo_bounds_and_cancelled_waiter(blocked):
    async def exercise():
        async with service.service_lifespan(service.app):
            first = await start(blocked)
            cancelled = upload("cancelled")
            queued = asyncio.create_task(service.parse_pdf(cancelled))
            second = asyncio.create_task(service.parse_pdf(upload("second")))
            await asyncio.sleep(0)
            overflow = upload("overflow")
            await rejected(service.parse_pdf(overflow), overflow)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            assert cancelled.file.closed
            third = asyncio.create_task(service.parse_pdf(upload("third")))
            await asyncio.sleep(0)
            assert len(service.app.state.parse_operations) == 1
            blocked[1].set()
            await asyncio.gather(first, second, third)
            assert blocked[0] == ["first.pdf", "second.pdf", "third.pdf"]
            assert not service.app.state.parse_operations
    asyncio.run(exercise())


def test_wait_timeout_never_submits_a_parse(monkeypatch, blocked):
    monkeypatch.setenv("PDFFAST_QUEUE_TIMEOUT_SECONDS", "0.02")

    async def exercise():
        async with service.service_lifespan(service.app):
            first = await start(blocked)
            waiting = upload("late")
            await rejected(service.parse_pdf(waiting), waiting)
            blocked[1].set()
            await first
            await service.parse_pdf(upload("next"))
            assert blocked[0] == ["first.pdf", "next.pdf"]
    asyncio.run(exercise())


def test_repeated_cancel_does_not_free_live_thread(monkeypatch, blocked):
    monkeypatch.setenv("PDFFAST_MAX_QUEUED_PARSES", "0")

    async def exercise():
        async with service.service_lifespan(service.app):
            first = await start(blocked)
            first.cancel()
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            rejected_file = upload("overlap")
            await rejected(service.parse_pdf(rejected_file), rejected_file)
            assert blocked[0] == ["first.pdf"]
            blocked[1].set()
            await asyncio.gather(*service.app.state.parse_operations)
            await service.parse_pdf(upload("next"))
    asyncio.run(exercise())


def test_shutdown_rejects_pending_work(blocked):
    async def exercise():
        async with service.service_lifespan(service.app):
            first = await start(blocked)
            waiting = upload("pending")
            queued = asyncio.create_task(service.parse_pdf(waiting))
            await asyncio.sleep(0)
            asyncio.get_running_loop().call_soon(blocked[1].set)
        await rejected(queued, waiting)
        await first
        assert blocked[0] == ["first.pdf"]
    asyncio.run(exercise())


@pytest.mark.parametrize(("key", "value"), [
    ("MAX_CONCURRENT_PARSES", "0"), ("MAX_QUEUED_PARSES", "-1"),
    ("QUEUE_TIMEOUT_SECONDS", "nan"), ("QUEUE_TIMEOUT_SECONDS", "0"),
])
def test_invalid_limits_fail_at_startup(monkeypatch, key, value):
    monkeypatch.setenv("PDFFAST_" + key, value)

    async def exercise():
        with pytest.raises(ValueError, match=key):
            async with service.service_lifespan(service.app):
                pass
    asyncio.run(exercise())


def test_http_profile_is_explicit_and_optional(monkeypatch):
    monkeypatch.delenv("PDFFAST_PROVIDER_PROFILE", raising=False)
    assert service.create_parser().provider_profile is None
    profile = "configs/profiles/production.indra-triple.json"
    monkeypatch.setenv("PDFFAST_PROVIDER_PROFILE", profile)
    assert service.create_parser().provider_profile == service.PROJECT_ROOT / profile


@pytest.mark.parametrize("close", [False, True])
def test_shutdown_or_cancel_at_exact_slot_handoff(monkeypatch, close):
    from pdffast.service.admission import ParseAdmission

    monkeypatch.setenv("PDFFAST_MAX_CONCURRENT_PARSES", "1")

    async def exercise():
        slots = ParseAdmission()
        assert await slots.acquire()
        enqueue = asyncio.create_task(slots.acquire())
        await asyncio.sleep(0)
        slots.release()
        if close:
            slots.close()
            assert not await enqueue
            assert not await slots.acquire()
        else:
            enqueue.cancel()
            with pytest.raises(asyncio.CancelledError):
                await enqueue
            assert await slots.acquire()
            slots.release()
        assert not slots.waiters and slots.running == 0

    asyncio.run(exercise())


def test_http_busy_response_has_retry_header(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("PDFFAST_MAX_CONCURRENT_PARSES", "1")
    monkeypatch.setenv("PDFFAST_MAX_QUEUED_PARSES", "0")
    with TestClient(service.app) as client:
        slots = service.app.state.admission
        assert client.portal.call(slots.acquire)
        try:
            response = client.post("/parse", files={"file": ("busy.pdf", b"%PDF", "application/pdf")})
            assert response.status_code == 503 and int(response.headers["Retry-After"]) == 1
        finally:
            client.portal.call(slots.release)
