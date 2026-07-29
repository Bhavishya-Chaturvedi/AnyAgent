"""Shared model foundations.

Domain models are **frozen** by default. In a system that checkpoints state to
disk and resumes it on a different machine, an object mutated in place after being
serialised is a state-divergence bug that only shows up after a crash. Immutability
turns that class of bug into a ``ValidationError`` at the mutation site.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, model_validator

# Money is Decimal, never float. Cost accounting summed over millions of provider
# calls drifts visibly with binary floats, and "your bill is wrong" destroys trust
# in every other number on the dashboard.
Usd = Annotated[
    Decimal,
    Field(ge=0, max_digits=18, decimal_places=8),
    PlainSerializer(lambda v: str(v), return_type=str, when_used="json"),
]


def utcnow() -> datetime:
    """The only sanctioned way to read the clock in domain code.

    Always timezone-aware. Naive datetimes are banned by the ``DTZ`` lint rules
    because comparing a naive timestamp against an aware one raises at runtime —
    typically inside a timer comparison, at the worst possible moment.
    """
    return datetime.now(UTC)


class DomainModel(BaseModel):
    """Base for all domain models: immutable, strict, no silent extra fields."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_default=True,
        use_enum_values=False,
        populate_by_name=True,
    )

    def evolve(self, **changes: Any) -> Self:
        """Return a copy with ``changes`` applied, re-validated.

        The sanctioned replacement for mutation. Re-validates rather than using
        ``model_copy(update=...)``, which bypasses validators and would let an
        invalid state slip into a checkpoint.
        """
        return type(self).model_validate({**self.model_dump(), **changes})


class MutableModel(BaseModel):
    """Escape hatch for genuinely mutable accumulators (in-flight run state).

    Deliberately rare. If you reach for this, check first whether ``evolve`` on a
    frozen model does the job.
    """

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class TokenUsage(DomainModel):
    """Token counts for one or more provider calls.

    Cached and reasoning tokens are tracked separately because they price
    differently; folding them into ``input_tokens`` would silently overstate cost
    on providers that discount cache reads.
    """

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.reasoning_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )

    @classmethod
    def zero(cls) -> TokenUsage:
        return cls()


class CostBreakdown(DomainModel):
    """What a call or a run actually cost."""

    input_cost: Usd = Decimal(0)
    output_cost: Usd = Decimal(0)
    total_cost: Usd = Decimal(0)
    currency: str = "USD"

    @model_validator(mode="after")
    def _total_must_reconcile(self) -> Self:
        expected = self.input_cost + self.output_cost
        # A mismatch means the pricing table and the arithmetic disagree; surfacing
        # it here beats discovering it in a monthly cost report.
        if abs(self.total_cost - expected) > Decimal("0.00000001"):
            raise ValueError(
                f"total_cost {self.total_cost} does not reconcile with input+output {expected}"
            )
        return self

    def __add__(self, other: CostBreakdown) -> CostBreakdown:
        if self.currency != other.currency:
            raise ValueError(f"cannot add {self.currency} to {other.currency}")
        return CostBreakdown(
            input_cost=self.input_cost + other.input_cost,
            output_cost=self.output_cost + other.output_cost,
            total_cost=self.total_cost + other.total_cost,
            currency=self.currency,
        )

    @classmethod
    def zero(cls) -> CostBreakdown:
        return cls()


class Timestamped(DomainModel):
    """Mixin for entities that record their own lifecycle."""

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _require_aware_timestamps(self) -> Self:
        for name in ("created_at", "updated_at"):
            value: datetime = getattr(self, name)
            if value.tzinfo is None:
                raise ValueError(f"{name} must be timezone-aware")
        return self
