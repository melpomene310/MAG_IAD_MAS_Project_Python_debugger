"""Resource accounting shared by all roles in a repository episode."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from debugmas.llm.usage import Usage


@dataclass
class Budget:
    token_limit: int
    call_limit: int
    time_limit_s: float
    usage: Usage = field(default_factory=Usage, init=False)
    provider_priced_usage: Usage = field(default_factory=Usage, init=False)
    provider_cost_usd: float = field(default=0.0, init=False)
    calls: int = field(default=0, init=False)
    unreported_tokens: int = field(default=0, init=False)
    started: float = field(default_factory=time.monotonic, init=False)
    _stage_deadline: float | None = field(default=None, init=False)

    @property
    def tokens_spent(self) -> int:
        return self.usage.total + self.unreported_tokens

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.token_limit - self.tokens_spent)

    @property
    def remaining_calls(self) -> int:
        return max(0, self.call_limit - self.calls)

    @property
    def remaining_time_s(self) -> float:
        deadline = self.started + self.time_limit_s
        if self._stage_deadline is not None:
            deadline = min(deadline, self._stage_deadline)
        return max(0, deadline - time.monotonic())

    @contextmanager
    def time_box(self, seconds: float | None) -> Iterator[None]:
        previous = self._stage_deadline
        if seconds is not None:
            self._stage_deadline = time.monotonic() + min(self.remaining_time_s, seconds)
        try:
            yield
        finally:
            self._stage_deadline = previous

    @property
    def remaining_token_fraction(self) -> float:
        return self.remaining_tokens / self.token_limit if self.token_limit else 0.0

    def exhausted(self) -> bool:
        return not (self.remaining_calls and self.remaining_tokens and self.remaining_time_s)

    def allocate(self, *, estimated_input: int, max_output: int, role_remaining: int | None) -> int:
        if self.exhausted():
            return 0
        remaining = self.remaining_tokens
        if role_remaining is not None:
            remaining = min(remaining, role_remaining)
        output = min(remaining - estimated_input, max_output)
        if output > 0:
            self.calls += 1
        return max(output, 0)

    def record(self, usage: Usage, reserved: int, *, provider_cost: object = None) -> None:
        self.usage = self.usage + usage
        if (
            type(provider_cost) in (float, int)
            and math.isfinite(provider_cost)
            and provider_cost >= 0
        ):
            self.provider_cost_usd += provider_cost
            self.provider_priced_usage = self.provider_priced_usage + usage
        if usage.unknown_requests:
            # Keep the cap conservative while reporting only measured tokens.
            self.unreported_tokens += reserved

    def usd(self, prices: tuple[float, float, float]) -> float:
        estimated = (self.usage - self.provider_priced_usage).cost(*prices)
        return self.provider_cost_usd + estimated
