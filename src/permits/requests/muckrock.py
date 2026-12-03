"""Opt-in MuckRock API v2 calls, without automatic submission retries."""

from datetime import date, datetime
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from permits.core.config import Settings

API_URL = "https://www.muckrock.com/api_v2/requests/"
SITE_URL = "https://www.muckrock.com"


class MuckRockError(ValueError):
    """A configuration, validation, or rejected API operation."""


class MuckRockAmbiguousSubmission(MuckRockError):
    """A request may exist remotely; reconcile manually before another send."""


class MuckRockDraftSaved(MuckRockError):
    """MuckRock saved a draft instead of filing the request."""

    def __init__(self, location: str) -> None:
        self.location = location
        super().__init__(f"MuckRock saved an unfiled draft: {location}. Do not resend.")


class MuckRockFiling(BaseModel):
    remote_id: int = Field(gt=0, strict=True)
    location: str


class MuckRockStatus(BaseModel):
    """External status only; records still need the normal ingest workflow."""

    model_config = ConfigDict(extra="ignore")

    id: int = Field(gt=0, strict=True)
    agency: int = Field(gt=0, strict=True)
    status: str = Field(min_length=1)
    datetime_submitted: datetime | None
    datetime_updated: datetime
    datetime_done: datetime | None
    date_due: date | None
    tracking_id: str


class _CreateResponse(BaseModel):
    status: str
    location: str
    requests: list[StrictInt] = Field(default_factory=list)


def _location(value: str) -> str:
    location = urljoin(SITE_URL, value)
    parsed = urlsplit(location)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.muckrock.com"
        or not parsed.path.startswith("/foi/")
    ):
        raise ValueError("Unexpected MuckRock request location")
    return location


class MuckRockAdapter:
    """Caller owns the client, durable send reservation, and host request budget."""

    def __init__(self, settings: Settings, client: httpx.Client) -> None:
        if not settings.muckrock_enabled:
            raise MuckRockError("MuckRock is disabled; set MUCKROCK_ENABLED=true")
        token = settings.muckrock_access_token
        if token is None or not token.get_secret_value().strip():
            raise MuckRockError("MUCKROCK_ACCESS_TOKEN is required")
        self._headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
        self._organization_id = settings.muckrock_organization_id
        self._client = client

    def file(
        self,
        *,
        agency_id: int,
        title: str,
        letter_text: str,
        confirm_send: bool = False,
    ) -> MuckRockFiling:
        """Submit one public request once. Never retry after an uncertain outcome."""
        if not confirm_send:
            raise MuckRockError(
                "Explicit confirmation is required to send a public request"
            )
        if self._organization_id is None:
            raise MuckRockError("MUCKROCK_ORGANIZATION_ID is required for filing")
        if agency_id <= 0 or not title.strip() or not letter_text.strip():
            raise MuckRockError(
                "A positive agency ID, title, and letter text are required"
            )
        try:
            response = self._client.post(
                API_URL,
                headers=self._headers,
                json={
                    "agencies": [agency_id],
                    "organization": self._organization_id,
                    "title": title,
                    "requested_docs": letter_text,
                    "edited_boilerplate": True,
                    "embargo_status": "public",
                },
                timeout=30,
                follow_redirects=False,
            )
        except httpx.RequestError:
            raise MuckRockAmbiguousSubmission(
                "MuckRock submission outcome is unknown. Reconcile remotely; do not resend."
            ) from None
        if response.status_code in {400, 401, 403, 404, 405, 429}:
            raise MuckRockError(
                f"MuckRock rejected filing with HTTP {response.status_code}"
            )
        if response.status_code not in {201, 402}:
            raise MuckRockAmbiguousSubmission(
                f"MuckRock filing returned HTTP {response.status_code}. Do not resend."
            )
        try:
            data = _CreateResponse.model_validate(response.json())
            location = _location(data.location)
            if response.status_code == 402:
                raise MuckRockDraftSaved(location)
            if (
                data.status != "FOI Request submitted"
                or len(data.requests) != 1
                or type(data.requests[0]) is not int
                or data.requests[0] <= 0
            ):
                raise ValueError("Missing single submitted request ID")
            return MuckRockFiling(remote_id=data.requests[0], location=location)
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, MuckRockDraftSaved):
                raise
            raise MuckRockAmbiguousSubmission(
                "MuckRock filing response is inconclusive. Reconcile remotely; do not resend."
            ) from None

    def poll(self, remote_id: int) -> MuckRockStatus:
        """Retrieve one existing request without sending any correspondence."""
        if remote_id <= 0:
            raise MuckRockError("A positive MuckRock request ID is required")
        try:
            response = self._client.get(
                f"{API_URL}{remote_id}/",
                headers=self._headers,
                timeout=30,
                follow_redirects=False,
            )
            response.raise_for_status()
            result = MuckRockStatus.model_validate(response.json())
            if result.id != remote_id:
                raise ValueError("MuckRock returned a different request ID")
            return result
        except (httpx.HTTPError, ValueError):
            raise MuckRockError(
                "MuckRock poll failed; local state was not changed"
            ) from None
