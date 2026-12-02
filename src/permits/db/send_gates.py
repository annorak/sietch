"""Retain host send locks through worker-local monotonic cooldowns."""

import heapq
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from math import isfinite
from threading import TIMEOUT_MAX, Condition, Thread
from types import TracebackType
from typing import Self

import structlog
from psycopg import Connection
from psycopg.pq import TransactionStatus

_log = structlog.get_logger()


class SendGates:
    """Own one dedicated autocommit connection and its cooldown thread.

    Never use or close the connection elsewhere. Context exit closes it promptly,
    leaving interrupted cooldown markers intact. retire() instead lets existing
    cooldowns finish before the scheduler closes its connection and stops.
    Terminal failures signal on_failure and surface on a clean context exit.
    """

    def __init__(
        self, connection: Connection, on_failure: Callable[[], None] | None = None
    ) -> None:
        if (
            not connection.autocommit
            or connection.info.transaction_status != TransactionStatus.IDLE
        ):
            raise ValueError("Send gates require an idle autocommit connection")
        self._connection = connection
        self._on_failure = on_failure
        self._condition = Condition()
        self._owned: set[str] = set()
        self._cooling: set[str] = set()
        self._deadlines: list[tuple[float, str]] = []
        self._error: Exception | None = None
        self._is_stopping = False
        self._is_retiring = False
        self._thread = Thread(target=self._run, name="send-cooldowns", daemon=True)

    def __enter__(self) -> Self:
        with self._operation():
            self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with self._condition:
            self._is_stopping = True
            self._condition.notify_all()
        self._thread.join()
        if exc_type is None and self._error is not None:
            raise RuntimeError("Send gate connection failed") from self._error

    def try_acquire(self, host: str) -> bool:
        """Borrow an unowned host lock without waiting for another session."""
        with self._operation():
            if self._is_retiring or host in self._owned:
                return False
            (acquired,) = next(
                self._connection.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (host,)
                )
            )
            if acquired:
                self._owned.add(host)
            return bool(acquired)

    def release(self, host: str) -> None:
        """Return a borrowed lock without changing its durable marker."""
        with self._operation():
            if host in self._cooling:
                raise ValueError(f"Host is already cooling: {host}")
            self._unlock(host)
            self._condition.notify_all()

    def cool(self, host: str, seconds: float) -> None:
        """Keep a borrowed lock until its monotonic cooldown has elapsed."""
        with self._operation():
            if not isfinite(seconds) or seconds < 0:
                raise ValueError("Cooldown must be finite and nonnegative")
            if host not in self._owned or host in self._cooling:
                raise ValueError(f"Host is not borrowed: {host}")
            self._cooling.add(host)
            heapq.heappush(self._deadlines, (time.monotonic() + seconds, host))
            self._condition.notify_all()

    def retire(self) -> None:
        """Reject new borrowers and close after existing hosts are returned."""
        with self._condition:
            self._is_retiring = True
            self._condition.notify_all()

    @contextmanager
    def _operation(self) -> Iterator[None]:
        with self._condition:
            if self._error is not None:
                raise RuntimeError("Send gate connection failed") from self._error
            if self._is_stopping:
                raise RuntimeError("Send gates are closed")
            try:
                yield
            except Exception as error:
                self._error = error
                self._is_stopping = True
                _log.exception("send_gate_failed")
                self._connection.close()
                self._condition.notify_all()
                if self._on_failure is not None:
                    self._on_failure()
                raise

    def _unlock(self, host: str) -> None:
        if host not in self._owned:
            raise ValueError(f"Host is not borrowed: {host}")
        (released,) = next(
            self._connection.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (host,)
            )
        )
        if not released:
            raise RuntimeError(f"Host send lock was lost: {host}")
        self._owned.remove(host)

    def _serve(self) -> None:
        with self._operation():
            while not self._is_stopping:
                if self._is_retiring and not self._owned:
                    break
                if not self._deadlines:
                    self._condition.wait()
                    continue
                deadline, host = self._deadlines[0]
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._condition.wait(min(remaining, TIMEOUT_MAX))
                    continue
                heapq.heappop(self._deadlines)
                updated = self._connection.execute(
                    "UPDATE hosts SET request_in_flight = false WHERE host = %s",
                    (host,),
                )
                if updated.rowcount != 1:
                    raise RuntimeError(f"Host budget is missing: {host}")
                self._unlock(host)
                self._cooling.remove(host)

    def _run(self) -> None:
        try:
            self._serve()
        except Exception:  # noqa: BLE001 - _operation already reports thread failures
            return
        finally:
            with self._condition:
                self._is_stopping = True
                self._connection.close()
                self._owned.clear()
                self._cooling.clear()
                self._deadlines.clear()
                self._condition.notify_all()
