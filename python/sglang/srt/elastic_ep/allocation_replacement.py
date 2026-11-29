"""Pure planning contracts for allocation-atomic Elastic EP replacement."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from enum import Enum

from sglang.srt.elastic_ep.allocation_recovery import RecoveryRange


@dataclass(frozen=True)
class AllocationRetirementPlan:
    """One frozen membership split for retiring a partially failed allocation."""

    rank_range: RecoveryRange
    unavailable_retirees: frozenset[int]
    live_retirees: frozenset[int]
    survivors: frozenset[int]
    barrier_participants: frozenset[int]
    committed_width: int
    is_high_suffix: bool

    @classmethod
    def build(
        cls,
        *,
        rank_range: RecoveryRange,
        unavailable_ranks: Collection[int],
        active_ranks: Collection[int],
        committed_width: int,
    ) -> AllocationRetirementPlan:
        rank_range.validate(max_committed_ep_size=committed_width)
        committed = frozenset(range(committed_width))
        unavailable = frozenset(unavailable_ranks)
        active = frozenset(active_ranks)

        if unavailable & active:
            overlap = sorted(unavailable & active)
            raise RuntimeError(
                f"Ranks {overlap} cannot be both active and unavailable."
            )
        if unavailable | active != committed:
            missing = sorted(committed - (unavailable | active))
            extra = sorted((unavailable | active) - committed)
            raise RuntimeError(
                "Retirement planning requires one complete committed membership "
                f"snapshot (missing={missing}, extra={extra})."
            )
        if 0 not in active:
            raise RuntimeError(
                "The primary/control rank must remain an active survivor."
            )

        target = frozenset(rank_range.ranks)
        unavailable_outside = unavailable - target
        if unavailable_outside:
            raise RuntimeError(
                "Cannot retire one allocation while unavailable ranks remain outside "
                f"its range: {sorted(unavailable_outside)}."
            )

        unavailable_retirees = unavailable & target
        live_retirees = active & target
        survivors = active - target

        if not unavailable_retirees:
            raise RuntimeError(
                "Allocation replacement requires at least one unavailable member."
            )
        if not live_retirees:
            raise RuntimeError(
                "The complete allocation is already unavailable; use Milestone 1 "
                "recovery directly."
            )
        return cls(
            rank_range=rank_range,
            unavailable_retirees=unavailable_retirees,
            live_retirees=live_retirees,
            survivors=survivors,
            barrier_participants=survivors | live_retirees,
            committed_width=committed_width,
            is_high_suffix=rank_range.end == committed_width,
        )


class RetirementPhase(str, Enum):
    SELECTED = "selected"
    DRAINING = "draining"
    RETIRING = "retiring"
    COMMITTED = "committed"
    FAILED = "failed"


@dataclass
class AllocationRetirementState:
    """Fail-closed retirement state; safe termination appears only after commit."""

    plan: AllocationRetirementPlan
    phase: RetirementPhase = RetirementPhase.SELECTED
    drained_ranks: frozenset[int] = field(default_factory=frozenset)
    committed_survivors: frozenset[int] = field(default_factory=frozenset)
    safe_to_terminate_ranks: frozenset[int] = field(default_factory=frozenset)
    last_error: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.phase in (RetirementPhase.COMMITTED, RetirementPhase.FAILED)

    def _require_phase(self, expected: RetirementPhase) -> None:
        if self.is_terminal:
            raise RuntimeError(
                f"Allocation retirement is terminal in phase {self.phase.value}."
            )
        if self.phase is not expected:
            raise RuntimeError(
                f"Invalid retirement transition from {self.phase.value}; "
                f"expected {expected.value}."
            )

    def begin_drain(self) -> None:
        self._require_phase(RetirementPhase.SELECTED)
        self.phase = RetirementPhase.DRAINING

    def mark_live_retirees_drained(self, ranks: Collection[int]) -> None:
        self._require_phase(RetirementPhase.DRAINING)
        observed = frozenset(ranks)
        if observed != self.plan.live_retirees:
            raise RuntimeError(
                "Retirement drain requires exactly the live retirees "
                f"(observed={sorted(observed)}, "
                f"expected={sorted(self.plan.live_retirees)})."
            )
        self.drained_ranks = observed
        self.phase = RetirementPhase.RETIRING

    def commit_survivor_membership(self, survivor_ranks: Collection[int]) -> None:
        self._require_phase(RetirementPhase.RETIRING)
        observed = frozenset(survivor_ranks)
        if observed != self.plan.survivors:
            raise RuntimeError(
                "Retirement commit requires acknowledgements from all survivors "
                f"(observed={sorted(observed)}, "
                f"expected={sorted(self.plan.survivors)})."
            )
        self.committed_survivors = observed
        self.safe_to_terminate_ranks = frozenset(self.plan.rank_range.ranks)
        self.phase = RetirementPhase.COMMITTED

    def fail(self, error: str) -> None:
        if self.is_terminal:
            raise RuntimeError(
                f"Allocation retirement is terminal in phase {self.phase.value}."
            )
        if not error:
            raise ValueError("Retirement failure must include an error.")
        self.last_error = error
        self.safe_to_terminate_ranks = frozenset()
        self.phase = RetirementPhase.FAILED
