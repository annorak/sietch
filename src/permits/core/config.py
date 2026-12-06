"""Settings used at process startup."""

from datetime import date
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from permits.core.models import BuiltinFinder, Lane

DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD = 50
VENDORS_AWAITING_STAGING = frozenset({"accela", "energov", "opengov"})


class FinderLimits(BaseModel):
    """Maximum physical sends and fixed-price spending for one finder run."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    request_limit: int = Field(default=1_000, ge=0, le=2**63 - 1)
    dollar_limit: Decimal = Field(default=Decimal(0), ge=0)
    dollars_per_request: Decimal = Field(default=Decimal(0), ge=0)
    daily_dollar_limit: Decimal | None = Field(default=None, ge=0)


class SearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    storage_rights: bool = False
    brave_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    account_scope: str = Field(default="default", min_length=1)
    cache_days: int = Field(default=7, ge=0, le=2**31 - 1)
    search_max_dollars: Decimal = Field(default=Decimal("0.005"), ge=Decimal("0.005"))


class Settings(BaseSettings):
    """Validate environment variables and optional local .env values at startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        env_nested_delimiter="__",
    )

    environment: Literal["local", "staging", "prod"] = Field(
        default="local", validation_alias="permits_env"
    )
    database_url: SecretStr = SecretStr(
        "postgresql://permits:permits@127.0.0.1:5432/permits"
    )
    data_gov_api_key: SecretStr | None = None
    search: SearchSettings = Field(default_factory=SearchSettings)
    finder_budgets: dict[BuiltinFinder, FinderLimits] = Field(default_factory=dict)
    common_crawl_cache_days: int = Field(default=7, ge=0, le=2**31 - 1)
    muckrock_enabled: bool = False
    muckrock_access_token: SecretStr | None = None
    muckrock_organization_id: int | None = Field(default=None, gt=0)
    s3_bucket: str = Field(default="permits-local", min_length=1)
    s3_endpoint: HttpUrl | None = HttpUrl("http://127.0.0.1:9000")
    s3_inventory_bucket: str | None = Field(default=None, min_length=1)
    iceberg_catalog: Literal["sql", "glue"] = "sql"
    backfill_as_of: date = date(2026, 11, 30)
    crawler_contact_url: HttpUrl = HttpUrl("https://crawler.invalid/contact")
    user_agent: str = "PermitsBackfill/0.1 (+https://crawler.invalid/contact)"
    lane: Lane = "http"
    worker_id: str = Field(default="local", min_length=1)

    empty_month_neighbor_threshold: int = Field(
        default=DEFAULT_EMPTY_MONTH_NEIGHBOR_THRESHOLD, ge=0
    )
    max_claim_seconds: int = Field(default=3600, gt=0)
    metrics_port: int = Field(default=9090, ge=0, le=65535)

    @property
    def disabled_platforms(self) -> frozenset[str]:
        """Hold vendor collection in production until staging acceptance."""
        return VENDORS_AWAITING_STAGING if self.environment == "prod" else frozenset()

    @model_validator(mode="before")
    @classmethod
    def require_deployment_settings(
        cls, values: dict[str, object]
    ) -> dict[str, object]:
        if values.get("permits_env") in ("staging", "prod"):
            required = {
                "database_url",
                "s3_bucket",
                "iceberg_catalog",
                "crawler_contact_url",
                "user_agent",
            }
            missing = required - values.keys()
            if missing:
                raise ValueError(
                    "Required deployment settings: " + ", ".join(sorted(missing))
                )
            values.setdefault("s3_endpoint", None)
        return values

    @model_validator(mode="after")
    def validate_environment(self) -> Self:
        registry = self.finder_budgets.get(BuiltinFinder.REGISTRY)
        if registry and (
            registry.request_limit
            or registry.dollar_limit
            or registry.dollars_per_request
        ):
            raise ValueError(
                "finder-registry reads local files and requires zero limits"
            )
        contact_url = str(self.crawler_contact_url).rstrip("/")
        if contact_url not in self.user_agent:
            raise ValueError("USER_AGENT must contain CRAWLER_CONTACT_URL")
        if not self.database_url.get_secret_value().startswith(
            ("postgresql://", "postgres://")
        ):
            raise ValueError("DATABASE_URL must be a PostgreSQL connection URL")
        if self.environment == "local":
            if self.iceberg_catalog != "sql":
                raise ValueError("local requires ICEBERG_CATALOG=sql")
            if self.s3_endpoint is None or self.s3_endpoint.host not in {
                "localhost",
                "127.0.0.1",
                "[::1]",
                "minio",
            }:
                raise ValueError("local requires a loopback or minio S3_ENDPOINT")
        elif self.iceberg_catalog != "glue":
            raise ValueError("staging and prod require ICEBERG_CATALOG=glue")
        return self


def load_settings() -> Settings:
    """Read process environment, taking precedence over .env and local defaults."""
    return Settings()
