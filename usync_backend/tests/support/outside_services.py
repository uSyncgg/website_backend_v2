import asyncio
import socket
from typing import Protocol

import httpx
import httpx2
import pytest

from tests.support import local_database
from tests.support.fake_nominatim import FakeNominatim
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeService(Protocol):
    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        """The service's reply, or None for a call the fake doesn't know."""


class OutsideServices:
    """
    Answers the app's calls to Stripe, Resend, OpenAI and Nominatim, and blocks every other call out of this
    process except to the local database. Blocked calls are remembered, so they fail the test even
    when the app catches the error.
    """

    def __init__(self) -> None:
        self.stripe = FakeStripe()
        self.resend = FakeResend()
        self.openai = FakeOpenAI()
        self.nominatim = FakeNominatim()
        self.unexpected_calls: list[str] = []
        self._fakes: dict[str, FakeService] = {
            "api.stripe.com": self.stripe,
            "api.resend.com": self.resend,
            "api.openai.com": self.openai,
            "nominatim.openstreetmap.org": self.nominatim,
        }

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # OpenAI's library uses httpx2; Stripe's, Resend's and the app itself use httpx.
        for library in (httpx, httpx2):
            self._replace_transports(library, monkeypatch)
        self._guard_sockets(monkeypatch)

    def allow(self, host: str, fake: FakeService) -> None:
        """Answers calls to another host, in this test only."""

        self._fakes[host] = fake

    def fail_if_unexpected(self) -> None:
        if self.unexpected_calls:
            pytest.fail(f"Unexpected outside calls: {', '.join(self.unexpected_calls)}")

    def _replace_transports(self, library, monkeypatch: pytest.MonkeyPatch) -> None:
        def respond(request, body: bytes) -> OutsideResponse:
            outside_request = OutsideRequest(
                request.method,
                request.url.host,
                request.url.path,
                dict(request.url.params),
                dict(request.headers),
                body,
            )
            fake = self._fakes.get(outside_request.host)
            response = fake.respond(outside_request) if fake else None
            if response is None:
                self.unexpected_calls.append(
                    f"{outside_request.method} {outside_request.host}{outside_request.path}"
                )
                raise library.ConnectError("Blocked: tests can't make outside calls")
            return response

        def handle_request(transport, request):
            response = respond(request, request.read())
            if response.before_response is not None:
                problem = (
                    f"before_response set on a sync call to {request.url.host}{request.url.path}"
                )
                self.unexpected_calls.append(problem)
                raise RuntimeError(problem)
            return library.Response(response.status, json=response.body)

        async def handle_async_request(transport, request):
            response = respond(request, await request.aread())
            sent = library.Response(response.status, json=response.body)
            if response.before_response is not None:
                try:
                    await response.before_response()
                except Exception as error:
                    # Otherwise the app's client could take it for a network error and retry.
                    self.unexpected_calls.append(f"before_response failed: {error!r}")
                    raise
            return sent

        monkeypatch.setattr(library.HTTPTransport, "handle_request", handle_request)
        monkeypatch.setattr(
            library.AsyncHTTPTransport, "handle_async_request", handle_async_request
        )

    def _guard_sockets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        real_getaddrinfo = socket.getaddrinfo

        def refuse(target: object) -> None:
            self.unexpected_calls.append(f"connection to {target}")
            raise ConnectionRefusedError("Blocked: tests can't make outside calls")

        def check(address: object) -> None:
            if address != (local_database.HOST, local_database.PORT):
                refuse(address)

        def connect(connection: socket.socket, address) -> None:
            check(address)
            real_connect(connection, address)

        def connect_ex(connection: socket.socket, address) -> int:
            check(address)
            return real_connect_ex(connection, address)

        # Otherwise looking up a host would fail before connecting, and go unnoticed, when offline.
        def getaddrinfo(host, *args, **kwargs):
            if host != local_database.HOST:
                refuse(host)
            return real_getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def finish_background_tasks() -> None:
    """
    Waits for work the app left running, such as chat broadcasts, so its outside calls count
    against the test that caused them.
    """

    while tasks := asyncio.all_tasks() - {asyncio.current_task()}:
        _, unfinished = await asyncio.wait(tasks, timeout=5)
        if unfinished:
            for task in unfinished:
                task.cancel()
            pytest.fail(f"Still running after the test: {unfinished}")
