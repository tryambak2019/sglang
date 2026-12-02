"""Pure contracts for identity-preserving Elastic EP allocation recovery.

The transport and scheduler adapters live elsewhere. Keeping admission and lifecycle
rules free of CUDA, distributed, or server dependencies makes the safety boundary
directly testable.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from enum import Enum


def _validate_identity(value: str, label: str) -> None:
    if not value or not value.strip():
        raise ValueError(f"{label} must not be empty.")
    if len(value) > 256:
        raise ValueError(f"{label} must not exceed 256 characters.")
    if "/" in value:
        raise ValueError(f"{label} must not contain '/'.")


@dataclass(frozen=True, order=True)
class RecoveryRange:
    """One contiguous physical EP-rank range owned by an allocation."""

    rank_offset: int
    rank_count: int

    @property
    def end(self) -> int:
        return self.rank_offset + self.rank_count

    @property
    def ranks(self) -> tuple[int, ...]:
        return tuple(range(self.rank_offset, self.end))

    def validate(self, *, max_committed_ep_size: int) -> None:
        if self.rank_count <= 0:
            raise ValueError("Recovery rank count must be positive.")
        if self.rank_offset <= 0:
            raise ValueError(
                "Recovery range must exclude the primary/control rank at offset 0."
            )
        if max_committed_ep_size <= 0:
            raise ValueError("Committed EP capacity must be positive.")
        if self.end > max_committed_ep_size:
            raise ValueError(
                "Recovery range is outside committed EP capacity "
                f"(range=[{self.rank_offset}, {self.end}), "
                f"capacity={max_committed_ep_size})."
            )


@dataclass(frozen=True)
class RecoveryAdmissionContext:
    """Authoritative runtime/allocation state used for one admission decision."""

    runtime_instance_id: str
    topology_generation: int
    max_committed_ep_size: int
    allocation_id: str
    allocation_incarnation: str
    allocation_range: RecoveryRange
    unavailable_ranks: frozenset[int]


@dataclass(frozen=True)
class AllocationRecoveryOperation:
    """Caller-supplied identity and exact fixed-slot replacement intent."""

    runtime_instance_id: str
    operation_id: str
    allocation_id: str
    failed_allocation_incarnation: str
    replacement_allocation_incarnation: str
    topology_generation: int
    rank_range: RecoveryRange

    def validate_for_admission(self, context: RecoveryAdmissionContext) -> None:
        for value, label in (
            (self.runtime_instance_id, "Runtime instance ID"),
            (self.operation_id, "Recovery operation ID"),
            (self.allocation_id, "Recovery allocation ID"),
            (
                self.failed_allocation_incarnation,
                "Failed allocation incarnation",
            ),
            (
                self.replacement_allocation_incarnation,
                "Replacement allocation incarnation",
            ),
        ):
            _validate_identity(value, label)

        self.rank_range.validate(max_committed_ep_size=context.max_committed_ep_size)
        context.allocation_range.validate(
            max_committed_ep_size=context.max_committed_ep_size
        )

        if self.runtime_instance_id != context.runtime_instance_id:
            raise RuntimeError(
                "Recovery operation runtime instance is stale or mismatched."
            )
        if self.topology_generation != context.topology_generation:
            raise RuntimeError(
                "Recovery operation topology generation is stale or mismatched."
            )
        if self.allocation_id != context.allocation_id:
            raise RuntimeError("Recovery operation allocation identity is mismatched.")
        if self.failed_allocation_incarnation != context.allocation_incarnation:
            raise RuntimeError(
                "Recovery operation failed allocation incarnation is stale or "
                "mismatched."
            )
        if (
            self.replacement_allocation_incarnation
            == self.failed_allocation_incarnation
        ):
            raise ValueError(
                "Replacement allocation incarnation must differ from the failed "
                "allocation incarnation."
            )
        if self.rank_range != context.allocation_range:
            raise RuntimeError(
                "Recovery operation must cover the exact allocation range "
                f"(requested={self.rank_range}, expected={context.allocation_range})."
            )

        still_live = set(self.rank_range.ranks) - set(context.unavailable_ranks)
        if still_live:
            raise RuntimeError(
                "Allocation recovery requires the complete allocation to be "
                "unavailable; ranks "
                f"{sorted(still_live)} are still live and require partial "
                "allocation retirement."
            )


class RecoveryPhase(str, Enum):
    OBSERVED_UNAVAILABLE = "observed_unavailable"
    AUTHORIZED = "authorized"
    REPLACEMENT_ADMITTED = "replacement_admitted"
    MEMBERSHIP_COMMITTED = "membership_committed"
    WARMING_UP = "warming_up"
    READY = "ready"
    FAILED = "failed"


@dataclass
class AllocationRecoveryState:
    """Retained operation state with complete-range transition guards."""

    operation: AllocationRecoveryOperation
    phase: RecoveryPhase = RecoveryPhase.OBSERVED_UNAVAILABLE
    admitted_ranks: frozenset[int] = field(default_factory=frozenset)
    committed_ranks: frozenset[int] = field(default_factory=frozenset)
    ready_ranks: frozenset[int] = field(default_factory=frozenset)
    survivor_ranks: frozenset[int] = field(default_factory=frozenset)
    authorized_survivors: frozenset[int] = field(default_factory=frozenset)
    committed_survivors: frozenset[int] = field(default_factory=frozenset)
    committed_topology_generation: int | None = None
    warmup_correlation_id: str | None = None
    last_error: str | None = None

    @property
    def target_ranks(self) -> frozenset[int]:
        return frozenset(self.operation.rank_range.ranks)

    @property
    def is_terminal(self) -> bool:
        return self.phase in (RecoveryPhase.READY, RecoveryPhase.FAILED)

    def _require_phase(self, expected: RecoveryPhase) -> None:
        if self.is_terminal:
            raise RuntimeError(
                f"Recovery operation is terminal in phase {self.phase.value}."
            )
        if self.phase is not expected:
            raise RuntimeError(
                f"Invalid recovery transition from {self.phase.value}; "
                f"expected {expected.value}."
            )

    def _complete_target(self, ranks: Collection[int]) -> frozenset[int]:
        observed = frozenset(ranks)
        if observed != self.target_ranks:
            raise RuntimeError(
                "Recovery transition requires the complete target range "
                f"(observed={sorted(observed)}, "
                f"expected={sorted(self.target_ranks)})."
            )
        return observed

    def authorize(
        self,
        survivor_ranks: Collection[int] = (),
        accepted_survivors: Collection[int] | None = None,
    ) -> None:
        self._require_phase(RecoveryPhase.OBSERVED_UNAVAILABLE)
        survivors = frozenset(survivor_ranks)
        accepted = (
            survivors if accepted_survivors is None else frozenset(accepted_survivors)
        )
        overlap = survivors & self.target_ranks
        if overlap:
            raise RuntimeError(
                "Recovery survivors overlap the unavailable target range "
                f"(overlap={sorted(overlap)})."
            )
        if accepted != survivors:
            raise RuntimeError(
                "Recovery authorization requires one acknowledgement from every "
                f"survivor (accepted={sorted(accepted)}, "
                f"expected={sorted(survivors)})."
            )
        self.survivor_ranks = survivors
        self.authorized_survivors = accepted
        self.phase = RecoveryPhase.AUTHORIZED

    def admit_replacement(self, ranks: Collection[int]) -> None:
        self._require_phase(RecoveryPhase.AUTHORIZED)
        self.admitted_ranks = self._complete_target(ranks)
        self.phase = RecoveryPhase.REPLACEMENT_ADMITTED

    def commit_membership(
        self,
        ranks: Collection[int],
        survivor_acknowledgements: Collection[int] | None = None,
        committed_topology_generation: int | None = None,
    ) -> None:
        self._require_phase(RecoveryPhase.REPLACEMENT_ADMITTED)
        acknowledgements = (
            frozenset()
            if survivor_acknowledgements is None
            else frozenset(survivor_acknowledgements)
        )
        if acknowledgements != self.survivor_ranks:
            raise RuntimeError(
                "Recovery membership commit requires one acknowledgement from every "
                f"frozen survivor (acknowledged={sorted(acknowledgements)}, "
                f"expected={sorted(self.survivor_ranks)})."
            )
        self.committed_ranks = self._complete_target(ranks)
        self.committed_survivors = acknowledgements
        if committed_topology_generation is not None and (
            committed_topology_generation <= self.operation.topology_generation
        ):
            raise RuntimeError(
                "Committed recovery topology generation must advance the operation "
                "generation."
            )
        self.committed_topology_generation = committed_topology_generation
        self.phase = RecoveryPhase.MEMBERSHIP_COMMITTED

    def begin_warmup(self, correlation_id: str | None = None) -> None:
        self._require_phase(RecoveryPhase.MEMBERSHIP_COMMITTED)
        if correlation_id is not None:
            _validate_identity(correlation_id, "Recovery warmup correlation ID")
        self.warmup_correlation_id = correlation_id
        self.phase = RecoveryPhase.WARMING_UP

    def mark_ready(
        self,
        participating_ranks: Collection[int],
        correlation_id: str | None = None,
    ) -> None:
        self._require_phase(RecoveryPhase.WARMING_UP)
        if self.warmup_correlation_id is not None and (
            correlation_id != self.warmup_correlation_id
        ):
            raise RuntimeError(
                "Recovery warmup acknowledgement has the wrong correlation ID."
            )
        self.ready_ranks = self._complete_target(participating_ranks)
        self.phase = RecoveryPhase.READY

    def fail(self, error: str) -> None:
        if self.is_terminal:
            raise RuntimeError(
                f"Recovery operation is terminal in phase {self.phase.value}."
            )
        if not error:
            raise ValueError("Recovery failure must include an error.")
        self.last_error = error
        self.phase = RecoveryPhase.FAILED
