"""Typed configuration.

Two rules that keep configuration from rotting:

1. **Fail at startup, not at 3am.** Everything is validated when the process
   boots. A missing encryption key or an impossible lease/heartbeat ratio stops
   the process immediately, rather than surfacing as corruption under load.

2. **Secrets are ``SecretStr``.** They do not appear in ``repr``, in a logged
   settings dump, or in a traceback. The only way to read one is to call
   ``.get_secret_value()``, which is greppable in review.

Settings are read from the environment with an ``ANYAGENT_`` prefix and ``__`` as
the nesting delimiter, e.g. ``ANYAGENT_DATABASE__POOL_SIZE=20``.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal, Self

from pydantic import BaseModel, Field, PostgresDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]


class DatabaseSettings(BaseSettings):
    """PostgreSQL. The single datastore: relational state, work queue, pub/sub, vectors."""

    dsn: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://anyagent:anyagent@localhost:5432/anyagent"),
        description="Async DSN used by the application.",
    )
    pool_size: int = Field(default=10, ge=1, le=100)
    max_overflow: int = Field(default=5, ge=0, le=100)
    pool_timeout_seconds: float = Field(default=10.0, gt=0)
    #: Recycle below typical proxy/firewall idle timeouts to avoid dead sockets.
    pool_recycle_seconds: int = Field(default=1800, gt=0)
    echo_sql: bool = False
    statement_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Server-side statement timeout. A runaway query must never pin a worker.",
    )

    @property
    def sync_dsn(self) -> str:
        """Alembic and ``LISTEN/NOTIFY`` need a synchronous driver."""
        return str(self.dsn).replace("+asyncpg", "+psycopg")


class SecuritySettings(BaseSettings):
    """Authentication, session and credential encryption."""

    #: The operator password. There is exactly one identity, because the
    #: connectors are the operator's own accounts. Required in every environment:
    #: without it the API is open to whoever finds the URL.
    access_password: SecretStr = Field(default=SecretStr(""))

    jwt_secret: SecretStr = Field(default=SecretStr(""))
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = Field(default=3600, ge=60)
    refresh_token_ttl_seconds: int = Field(default=1_209_600, ge=3600)  # 14 days

    #: Root key for envelope-encrypting stored OAuth tokens and API keys.
    #: Per-credential data keys are derived from it, so rotation re-wraps data
    #: keys rather than re-encrypting every secret.
    credential_encryption_key: SecretStr = Field(default=SecretStr(""))
    credential_key_version: int = Field(default=1, ge=1)

    #: Public origin the webhook receiver is reachable on. Used to build the
    #: callback URLs registered with Slack, GitHub and Google.
    public_base_url: str = Field(default="http://localhost:8000")
    #: Rejects replayed webhook deliveries whose signed timestamp is older than this.
    webhook_replay_window_seconds: int = Field(default=300, ge=30, le=900)

    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])

    @model_validator(mode="after")
    def _require_keys_outside_local(self) -> Self:
        # Deliberately not defaulted to a dev value: a placeholder key that works
        # locally is exactly the one that reaches production.
        for name in ("jwt_secret", "credential_encryption_key"):
            secret: SecretStr = getattr(self, name)
            if len(secret.get_secret_value()) < 32:
                raise ValueError(
                    f"security.{name} must be at least 32 characters. Generate one with: "
                    f"python -c 'import secrets; print(secrets.token_urlsafe(48))'"
                )
        return self


class OrchestratorSettings(BaseSettings):
    """Durability parameters. These numbers decide the crash-recovery guarantee."""

    #: How long a claimed work item stays owned without a heartbeat. This is the
    #: worst-case recovery delay after a worker dies: the plan's budget is 30s.
    lease_ttl_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    #: Must be comfortably below the TTL so a brief GC pause does not lose a lease.
    heartbeat_interval_seconds: float = Field(default=8.0, ge=1.0)
    #: How often the reaper scans for expired leases.
    reaper_interval_seconds: float = Field(default=10.0, ge=1.0)

    worker_concurrency: int = Field(default=8, ge=1, le=128)
    #: Fallback poll cadence. Normal wake-ups come from LISTEN/NOTIFY; this only
    #: bounds latency if a notification is missed.
    queue_poll_interval_seconds: float = Field(default=2.0, gt=0)
    timer_poll_interval_seconds: float = Field(default=1.0, gt=0)
    outbox_batch_size: int = Field(default=100, ge=1, le=1000)

    default_node_timeout_seconds: float = Field(default=300.0, gt=0)
    default_run_timeout_seconds: float = Field(default=86_400.0, gt=0)
    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay_seconds: float = Field(default=2.0, gt=0)
    retry_max_delay_seconds: float = Field(default=300.0, gt=0)

    # --- Circuit breakers against runaway execution --------------------------
    #: Ceiling on how many times one node may execute in a single run. Catches
    #: cyclic graphs and models that loop on a tool call.
    max_node_visits: int = Field(default=25, ge=1)
    #: How deep runs may spawn runs. Stops the "agent triggers agent" cascade.
    max_run_depth: int = Field(default=5, ge=1, le=20)
    #: Guards trigger cycles — e.g. we email someone whose autoresponder emails us.
    max_runs_per_trigger_window: int = Field(default=20, ge=1)
    trigger_window_seconds: int = Field(default=3600, ge=60)

    @model_validator(mode="after")
    def _heartbeat_must_beat_ttl(self) -> Self:
        # Three heartbeats per TTL: two may be lost to a pause and the lease holds.
        if self.heartbeat_interval_seconds * 3 > self.lease_ttl_seconds:
            raise ValueError(
                f"heartbeat_interval_seconds ({self.heartbeat_interval_seconds}s) must be at "
                f"most a third of lease_ttl_seconds ({self.lease_ttl_seconds}s), otherwise a "
                f"single missed beat loses the lease and duplicates work."
            )
        if self.retry_base_delay_seconds > self.retry_max_delay_seconds:
            raise ValueError("retry_base_delay_seconds must not exceed retry_max_delay_seconds")
        return self


class BudgetSettings(BaseSettings):
    """Pre-flight spend ceilings.

    Checked *before* dispatching a provider call, never after. Breaching one parks
    the run for a human decision instead of failing it, so completed work is kept.
    """

    max_tokens_per_run: int = Field(default=500_000, ge=1000)
    max_cost_usd_per_run: float = Field(default=5.0, gt=0)
    max_cost_usd_per_day: float = Field(default=50.0, gt=0)
    max_llm_calls_per_run: int = Field(default=200, ge=1)
    #: Fraction of a ceiling at which we emit a warning event to the dashboard.
    warn_at_fraction: float = Field(default=0.8, gt=0, lt=1)
    enforce: bool = True

    #: Runs a single caller may start per hour. A public URL without this is an
    #: open tap on the provider balance.
    max_runs_per_hour: int = Field(default=30, ge=1)


Provider = Literal["nvidia", "openrouter", "openai", "groq", "ollama"]


class ResolvedProvider(BaseModel):
    """The provider actually selected, flattened for the adapter."""

    name: str
    base_url: str
    api_key: SecretStr
    model: str
    #: OpenRouter attributes traffic to an app via these. Harmless elsewhere.
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @property
    def usable(self) -> bool:
        """Ollama needs no key; everything else does."""
        return self.name == "ollama" or bool(self.api_key.get_secret_value())


class ProviderSettings(BaseSettings):
    """LLM providers.

    Every provider here speaks the OpenAI ``/chat/completions`` shape, so one
    adapter serves all of them and switching is genuinely a configuration change —
    ``resolve()`` is the only place that knows the difference.
    """

    #: Which provider to use. The rest are inert configuration.
    default_provider: Provider = "nvidia"

    nvidia_api_key: SecretStr = Field(default=SecretStr(""))
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "meta/llama-3.3-70b-instruct"

    openrouter_api_key: SecretStr = Field(default=SecretStr(""))
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    #: Reliable at tool calling and inexpensive. Any OpenRouter model id works;
    #: the ones that struggle are the small open-weight ones, which emit
    #: malformed tool calls often enough to matter.
    openrouter_model: str = "openai/gpt-4o-mini"
    #: Tried when the primary returns a retryable error. Leave empty to disable.
    #: Strongly recommended when the primary is a `:free` model — those rate
    #: limit under ordinary load and a four-agent run needs four or more calls.
    fallback_model: str = ""

    openai_api_key: SecretStr = Field(default=SecretStr(""))
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"

    groq_api_key: SecretStr = Field(default=SecretStr(""))
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "llama-3.3-70b-versatile"

    #: host.docker.internal, not localhost — the worker runs in a container and
    #: localhost there is the container, not the machine running Ollama.
    ollama_base_url: str = "http://host.docker.internal:11434/v1"
    ollama_model: str = "llama3.1:8b"

    request_timeout_seconds: float = Field(default=120.0, gt=0)

    def resolve(self) -> ResolvedProvider:
        """Flatten the selected provider into what the adapter needs."""
        table: dict[str, ResolvedProvider] = {
            "nvidia": ResolvedProvider(
                name="nvidia",
                base_url=self.nvidia_base_url,
                api_key=self.nvidia_api_key,
                model=self.nvidia_model,
            ),
            "openrouter": ResolvedProvider(
                name="openrouter",
                base_url=self.openrouter_base_url,
                api_key=self.openrouter_api_key,
                model=self.openrouter_model,
                extra_headers={
                    "HTTP-Referer": "https://github.com/anyagent",
                    "X-Title": "Anyagent",
                },
            ),
            "openai": ResolvedProvider(
                name="openai",
                base_url=self.openai_base_url,
                api_key=self.openai_api_key,
                model=self.openai_model,
            ),
            "groq": ResolvedProvider(
                name="groq",
                base_url=self.groq_base_url,
                api_key=self.groq_api_key,
                model=self.groq_model,
            ),
            "ollama": ResolvedProvider(
                name="ollama",
                base_url=self.ollama_base_url,
                api_key=SecretStr("ollama"),
                model=self.ollama_model,
            ),
        }
        return table[self.default_provider]


class ConnectorSettings(BaseSettings):
    """Static credentials for the three integrations.

    Static tokens rather than OAuth: for a single operator there is no second
    account to authorise, and OAuth would add a consent screen, a callback URL and
    a refresh lifecycle to reach exactly the same APIs.

    Every field is a ``SecretStr``, so a token cannot reach a log line, a
    traceback or an event payload by accident. An unset connector is simply absent
    from the tool registry.
    """

    #: Slack bot token (xoxb-). Scopes: channels:read, channels:history, chat:write.
    slack_bot_token: SecretStr = Field(default=SecretStr(""))

    #: Gmail address plus an app password — requires 2FA on the account. Used for
    #: IMAP reads and SMTP sends; no Google Cloud project needed.
    gmail_address: str = ""
    gmail_app_password: SecretStr = Field(default=SecretStr(""))

    #: GitHub PAT (ghp_). Scope: repo, or public_repo if that is sufficient.
    github_token: SecretStr = Field(default=SecretStr(""))

    #: Ceiling on tool calls in a single agent turn. Bounds the cost of a model
    #: that loops on a tool, which is the common failure mode of a tool loop.
    max_tool_iterations: int = Field(default=8, ge=1, le=30)

    @property
    def enabled(self) -> list[str]:
        """Which connectors have credentials. Surfaced in logs and on /health so
        "the agent cannot see my email" is one request to diagnose."""
        names = []
        if self.slack_bot_token.get_secret_value():
            names.append("slack")
        if self.gmail_address and self.gmail_app_password.get_secret_value():
            names.append("gmail")
        if self.github_token.get_secret_value():
            names.append("github")
        return names


class ObservabilitySettings(BaseSettings):
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    #: JSON in every environment except local, where human-readable wins.
    json_logs: bool = True
    otlp_endpoint: str | None = None
    trace_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    metrics_port: int = Field(default=9090, ge=1024, le=65535)
    #: Redact known-sensitive keys from structured log fields.
    redact_keys: list[str] = Field(
        default_factory=lambda: [
            "password",
            "token",
            "api_key",
            "secret",
            "authorization",
            "refresh_token",
            "access_token",
            "client_secret",
        ]
    )


class RetentionSettings(BaseSettings):
    """Data retention. The system reads personal mail, so this is not optional."""

    run_events_days: int = Field(default=90, ge=1)
    llm_call_payloads_days: int = Field(
        default=30,
        ge=1,
        description="Full prompt/response bodies kept for replay, then purged. "
        "Aggregate token and cost rows are retained separately and indefinitely.",
    )
    #: Raw third-party content (email bodies, PR diffs) — the most sensitive class.
    ingested_content_days: int = Field(default=30, ge=1)
    audit_log_days: int = Field(default=365, ge=90)
    purge_interval_seconds: int = Field(default=3600, ge=60)


class Settings(BaseSettings):
    """Root settings object. Construct once at startup and inject."""

    model_config = SettingsConfigDict(
        env_prefix="ANYAGENT_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    environment: Environment = "local"
    service_name: str = "anyagent"
    debug: bool = False

    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    orchestrator: OrchestratorSettings = Field(default_factory=OrchestratorSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    connectors: ConnectorSettings = Field(default_factory=ConnectorSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)

    @model_validator(mode="after")
    def _production_hardening(self) -> Self:
        if self.environment == "production":
            if self.debug:
                raise ValueError("debug must be disabled in production")
            if self.security.public_base_url.startswith("http://"):
                raise ValueError(
                    "public_base_url must be https in production — webhook signatures "
                    "do not protect payloads in transit"
                )
            if any(o == "*" for o in self.security.cors_origins):
                raise ValueError("wildcard CORS origin is not permitted in production")
        return self

    @property
    def is_local(self) -> bool:
        return self.environment in ("local", "test")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton.

    Cached because construction reads the environment and validates; the cache is
    cleared in tests via ``get_settings.cache_clear()``.
    """
    return Settings()
