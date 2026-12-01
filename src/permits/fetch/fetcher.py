"""Task-scoped access to validated, saved responses."""

from contextlib import AbstractContextManager
from typing import Protocol

from permits.core.models import Fetched, Params, Task
from permits.db.hosts import Hosts
from permits.fetch.validators import Validator
from permits.storage.raw import RawStore
from permits.storage.staging import Staging


class Fetcher(Protocol):
    """Use the global host budget and return only after upload and staging succeed."""

    def get(
        self,
        url: str,
        *,
        params: Params | None = None,
        validate: Validator | None = None,
    ) -> Fetched:
        """GET a resource with standard access checks and any supplied body validator."""
        raise NotImplementedError

    def post(
        self, url: str, *, data: Params, validate: Validator | None = None
    ) -> Fetched:
        """POST platform parameters and save the validated response."""
        raise NotImplementedError

    def browser(self, url: str, *, validate: Validator | None = None) -> Fetched:
        """Fetch a browser-lane resource under the same request and persistence rules."""
        raise NotImplementedError


def open_fetcher(
    task: Task, connector_version: str, hosts: Hosts, raw: RawStore, staging: Staging
) -> AbstractContextManager[Fetcher]:
    """Bind task provenance and close response streams when the task scope exits."""
    raise NotImplementedError
