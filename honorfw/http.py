"""Paced HTTP client that keeps "no answer" apart from "not there"."""

import http.client
import threading
import time
from collections.abc import Container, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

ATTEMPTS = 3
TIMEOUT = 20.0
LONGEST_PAUSE = 30.0
PATIENCE = 20  # attempts in a row without an answer before the client gives up
BLOCKED = frozenset({403, 429, 514, 567})
_KINDS = {"https": http.client.HTTPSConnection, "http": http.client.HTTPConnection}


class Unanswered(Exception):
    """No definite answer: a timeout, a refusal or a server error. It never means "absent"."""


class GaveUp(Unanswered):
    """The client has stopped trying, so no later request will be answered either."""


@dataclass(frozen=True)
class Reply:
    """What the server sent back. Headers are found whatever their case."""

    status: int
    headers: Mapping[str, str]
    body: bytes


class _Connections(threading.local):
    """Open connections by scheme and host, a separate set for every thread."""

    def __init__(self) -> None:
        self.open: dict[tuple[str, str], http.client.HTTPConnection] = {}


class Client:
    """Shares one request rate between threads and keeps one connection per thread and host.

    Unanswered attempts slow all threads down. After many in a row the client stops trying, so
    that a blocked or offline run ends soon instead of waiting for every remaining request.
    """

    def __init__(self, rate: float = 6.0) -> None:
        self._interval = 1.0 / rate
        self._lock = threading.Lock()
        self._next_turn = 0.0
        self._silence = 0
        self._connections = _Connections()

    def get(self, url: str, first: int | None = None, last: int | None = None) -> Reply:
        """Fetch a file, or the bytes first to last inclusive. The status is 200, 206 or 404."""
        headers = {}
        if first is not None:
            headers["Range"] = f"bytes={first}-{'' if last is None else last}"
        return self._send("GET", url, None, headers, {200, 206, 404})

    def post(self, url: str, body: bytes, headers: dict[str, str]) -> Reply:
        """Send a body and return the reply, whatever its status."""
        return self._send("POST", url, body, headers, range(1000))

    def _send(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: dict[str, str],
        accepted: Container[int],
    ) -> Reply:
        problem = ""
        for _ in range(ATTEMPTS):
            self._wait_for_turn()
            try:
                reply = self._exchange(method, url, body, headers)
            except (OSError, http.client.HTTPException) as error:
                problem = repr(error)
                self._note(answered=False)
                continue
            self._note(answered=reply.status < 500 and reply.status not in BLOCKED)
            if reply.status in accepted:
                return reply
            problem = f"HTTP {reply.status}"
        raise Unanswered(f"{url}: {problem}")

    def _wait_for_turn(self) -> None:
        with self._lock:
            if self._silence >= PATIENCE:
                raise GaveUp(f"gave up after {self._silence} unanswered attempts in a row")
            turn = max(self._next_turn, time.monotonic())
            self._next_turn = turn + self._interval
        time.sleep(max(0.0, turn - time.monotonic()))

    def _note(self, answered: bool) -> None:
        with self._lock:
            self._silence = 0 if answered else self._silence + 1
            if not answered:
                pause = min(LONGEST_PAUSE, 2.0**self._silence)
                self._next_turn = max(self._next_turn, time.monotonic() + pause)

    def _exchange(
        self, method: str, url: str, body: bytes | None, headers: dict[str, str]
    ) -> Reply:
        """One request and its reply. A kept connection that the server has closed is reopened."""
        parts = urlsplit(url)
        connection = self._connection(parts.scheme, parts.netloc)
        kept = connection.sock is not None
        path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
        try:
            connection.request(method, path, body, {"User-Agent": "honorfw", **headers})
            response = connection.getresponse()
            if response.status == 200 and "Range" in headers:
                raise http.client.HTTPException("the server ignored the byte range")
            return Reply(response.status, response.headers, response.read())
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            if kept and isinstance(error, ConnectionError):
                return self._exchange(method, url, body, headers)
            raise

    def _connection(self, scheme: str, host: str) -> http.client.HTTPConnection:
        connections = self._connections.open
        if (scheme, host) not in connections:
            # An IPv4 source address rules out IPv6 routes, which many runners do not have.
            connections[scheme, host] = _KINDS[scheme](
                host, timeout=TIMEOUT, source_address=("0.0.0.0", 0)
            )
        return connections[scheme, host]
