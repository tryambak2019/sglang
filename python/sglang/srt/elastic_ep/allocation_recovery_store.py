"""TCPStore-backed retained state for allocation-range recovery operations."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, replace
from typing import Any
from urllib.parse import quote

from sglang.srt.elastic_ep.allocation_recovery import (
    AllocationRecoveryOperation,
    AllocationRecoveryState,
    RecoveryAdmissionContext,
    RecoveryPhase,
    RecoveryRange,
)

_OPERATION_PREFIX = "elastic_ep/allocation_recovery/operation"
_RANGE_PREFIX = "elastic_ep/allocation_recovery/range"
_REPLACEMENT_PREFIX = "elastic_ep/allocation_recovery/replacement"
_ACK_PREFIX = "elastic_ep/allocation_recovery/ack"

logger = logging.getLogger(__name__)


def _log_transition(
    previous_phase: str | None,
    state: AllocationRecoveryState,
) -> None:
    operation = state.operation
    logger.info(
        "[Elastic EP][allocation-recovery] runtime=%s operation=%s "
        "allocation=%s failed_incarnation=%s replacement_incarnation=%s "
        "range=[%d,%d) generation=%d committed_generation=%s phase=%s->%s "
        "survivors=%s admitted=%s committed=%s ready=%s error=%r",
        operation.runtime_instance_id,
        operation.operation_id,
        operation.allocation_id,
        operation.failed_allocation_incarnation,
        operation.replacement_allocation_incarnation,
        operation.rank_range.rank_offset,
        operation.rank_range.end,
        operation.topology_generation,
        state.committed_topology_generation,
        previous_phase or "unregistered",
        state.phase.value,
        sorted(state.survivor_ranks),
        sorted(state.admitted_ranks),
        sorted(state.committed_ranks),
        sorted(state.ready_ranks),
        state.last_error,
    )


def _get_global_tcp_store():
    from sglang.srt.distributed.utils import get_global_tcp_store

    return get_global_tcp_store()


def _operation_key(runtime_instance_id: str, operation_id: str) -> str:
    return (
        f"{_OPERATION_PREFIX}/{quote(runtime_instance_id, safe='')}/"
        f"{quote(operation_id, safe='')}"
    )


def _range_key(operation: AllocationRecoveryOperation) -> str:
    rank_range = operation.rank_range
    return (
        f"{_RANGE_PREFIX}/{quote(operation.runtime_instance_id, safe='')}/"
        f"{operation.topology_generation}/{rank_range.rank_offset}-"
        f"{rank_range.rank_count}/"
        f"{quote(operation.failed_allocation_incarnation, safe='')}"
    )


def _replacement_lookup_key(
    *,
    runtime_instance_id: str,
    topology_generation: int,
    rank_range: RecoveryRange,
    allocation_id: str,
    replacement_allocation_incarnation: str,
) -> str:
    return (
        f"{_REPLACEMENT_PREFIX}/"
        f"{quote(runtime_instance_id, safe='')}/"
        f"{topology_generation}/{rank_range.rank_offset}-"
        f"{rank_range.rank_count}/{quote(allocation_id, safe='')}/"
        f"{quote(replacement_allocation_incarnation, safe='')}"
    )


def _replacement_key(operation: AllocationRecoveryOperation) -> str:
    return _replacement_lookup_key(
        runtime_instance_id=operation.runtime_instance_id,
        topology_generation=operation.topology_generation,
        rank_range=operation.rank_range,
        allocation_id=operation.allocation_id,
        replacement_allocation_incarnation=(
            operation.replacement_allocation_incarnation
        ),
    )


def _operation_from_dict(value: dict[str, Any]) -> AllocationRecoveryOperation:
    decoded = dict(value)
    decoded["rank_range"] = RecoveryRange(**decoded["rank_range"])
    return AllocationRecoveryOperation(**decoded)


def _state_payload(state: AllocationRecoveryState) -> bytes:
    return json.dumps(
        {
            "operation": asdict(state.operation),
            "phase": state.phase.value,
            "admitted_ranks": sorted(state.admitted_ranks),
            "committed_ranks": sorted(state.committed_ranks),
            "ready_ranks": sorted(state.ready_ranks),
            "survivor_ranks": sorted(state.survivor_ranks),
            "authorized_survivors": sorted(state.authorized_survivors),
            "committed_survivors": sorted(state.committed_survivors),
            "committed_topology_generation": state.committed_topology_generation,
            "warmup_correlation_id": state.warmup_correlation_id,
            "last_error": state.last_error,
        },
        sort_keys=True,
    ).encode()


def _decode_state(value: bytes) -> AllocationRecoveryState:
    decoded = json.loads(value.decode())
    return AllocationRecoveryState(
        operation=_operation_from_dict(decoded["operation"]),
        phase=RecoveryPhase(decoded["phase"]),
        admitted_ranks=frozenset(decoded["admitted_ranks"]),
        committed_ranks=frozenset(decoded["committed_ranks"]),
        ready_ranks=frozenset(decoded["ready_ranks"]),
        survivor_ranks=frozenset(decoded.get("survivor_ranks", [])),
        authorized_survivors=frozenset(decoded.get("authorized_survivors", [])),
        committed_survivors=frozenset(decoded.get("committed_survivors", [])),
        committed_topology_generation=decoded.get("committed_topology_generation"),
        warmup_correlation_id=decoded.get("warmup_correlation_id"),
        last_error=decoded["last_error"],
    )


def _store_or_raise():
    store = _get_global_tcp_store()
    if store is None:
        raise RuntimeError(
            "Elastic EP allocation recovery requires the global TCPStore."
        )
    return store


def _ack_key(state: AllocationRecoveryState, stage: str, rank: int) -> str:
    operation = state.operation
    return (
        f"{_ACK_PREFIX}/{quote(operation.runtime_instance_id, safe='')}/"
        f"{quote(operation.operation_id, safe='')}/{stage}/{rank}"
    )


def record_recovery_acknowledgement(
    state: AllocationRecoveryState,
    *,
    stage: str,
    rank: int,
) -> bool:
    """Retain one idempotent member acknowledgement and report stage completion."""
    expected_by_stage = {
        "replacement_admitted": state.target_ranks,
        "membership_committed": state.survivor_ranks,
        "warmup_ready": state.target_ranks,
    }
    if stage not in expected_by_stage:
        raise ValueError(f"Unknown recovery acknowledgement stage {stage!r}.")
    expected = expected_by_stage[stage]
    if rank not in expected:
        raise RuntimeError(f"Rank {rank} is not expected for recovery stage {stage!r}.")
    store = _store_or_raise()
    key = _ack_key(state, stage, rank)
    if hasattr(store, "compare_set"):
        stored = store.compare_set(key, b"", b"1")
        if stored != b"1":
            raise RuntimeError("Recovery acknowledgement key contains invalid data.")
    else:
        store.set(key, b"1")
    complete = all(store.check([_ack_key(state, stage, member)]) for member in expected)
    logger.debug(
        "[Elastic EP][allocation-recovery] acknowledgement operation=%s "
        "stage=%s rank=%d complete=%s expected=%s",
        state.operation.operation_id,
        stage,
        rank,
        complete,
        sorted(expected),
    )
    return complete


def advance_recovery_from_acknowledgements(
    runtime_instance_id: str,
    operation_id: str,
) -> AllocationRecoveryState:
    """Advance every now-complete retained stage without skipping a phase."""
    state = get_recovery_state(runtime_instance_id, operation_id)
    if state is None:
        raise RuntimeError(f"Recovery operation {operation_id!r} is not registered.")
    store = _store_or_raise()

    def complete(stage: str, expected: frozenset[int]) -> bool:
        return bool(expected) and all(
            store.check([_ack_key(state, stage, rank)]) for rank in expected
        )

    if state.phase is RecoveryPhase.AUTHORIZED and complete(
        "replacement_admitted", state.target_ranks
    ):
        state.admit_replacement(state.target_ranks)
        state = persist_recovery_state(state)
    if state.phase is RecoveryPhase.REPLACEMENT_ADMITTED and complete(
        "membership_committed", state.survivor_ranks
    ):
        committed_generation = state.operation.topology_generation + 1
        state.commit_membership(
            state.target_ranks,
            survivor_acknowledgements=state.survivor_ranks,
            committed_topology_generation=committed_generation,
        )
        state = persist_recovery_state(state)
    if state.phase is RecoveryPhase.MEMBERSHIP_COMMITTED:
        from sglang.srt.elastic_ep.runtime_topology import (
            get_runtime_topology,
            publish_runtime_topology,
        )

        topology = get_runtime_topology()
        if topology is None:
            raise RuntimeError("Elastic EP runtime topology has not been published.")
        committed_generation = state.committed_topology_generation
        if committed_generation is None:
            raise RuntimeError(
                "Recovery membership committed without a topology generation."
            )
        if topology.topology_generation == state.operation.topology_generation:
            publish_runtime_topology(
                replace(
                    topology,
                    topology_generation=committed_generation,
                )
            )
        elif topology.topology_generation != committed_generation:
            raise RuntimeError(
                "Recovery topology commit conflicts with the retained runtime "
                f"generation ({topology.topology_generation} != "
                f"{committed_generation})."
            )
    return state


def begin_recovery_warmup(
    runtime_instance_id: str,
    operation_id: str,
    correlation_id: str,
) -> AllocationRecoveryState:
    state = advance_recovery_from_acknowledgements(
        runtime_instance_id,
        operation_id,
    )
    if state.phase is RecoveryPhase.MEMBERSHIP_COMMITTED:
        state.begin_warmup(correlation_id)
        return persist_recovery_state(state)
    if (
        state.phase is RecoveryPhase.WARMING_UP
        and state.warmup_correlation_id == correlation_id
    ):
        return state
    raise RuntimeError(
        "Recovery warmup requires committed membership and an exact correlation ID."
    )


def complete_recovery_warmup_from_acknowledgements(
    runtime_instance_id: str,
    operation_id: str,
) -> AllocationRecoveryState:
    state = get_recovery_state(runtime_instance_id, operation_id)
    if state is None:
        raise RuntimeError(f"Recovery operation {operation_id!r} is not registered.")
    if state.phase is RecoveryPhase.READY:
        return state
    if state.phase is not RecoveryPhase.WARMING_UP:
        raise RuntimeError("Recovery is not in the warming_up phase.")
    store = _store_or_raise()
    if not all(
        store.check([_ack_key(state, "warmup_ready", rank)])
        for rank in state.target_ranks
    ):
        return state
    state.mark_ready(
        state.target_ranks,
        correlation_id=state.warmup_correlation_id,
    )
    return persist_recovery_state(state)


def fail_recovery_operation(
    runtime_instance_id: str,
    operation_id: str,
    error: str,
) -> AllocationRecoveryState:
    state = get_recovery_state(runtime_instance_id, operation_id)
    if state is None:
        raise RuntimeError(f"Recovery operation {operation_id!r} is not registered.")
    if state.phase is RecoveryPhase.FAILED:
        if state.last_error != error:
            raise RuntimeError("Recovery failure result is already terminal.")
        return state
    if state.phase is RecoveryPhase.READY:
        raise RuntimeError("Ready recovery operation cannot be failed.")
    state.fail(error)
    return persist_recovery_state(state)


def get_recovery_state(
    runtime_instance_id: str, operation_id: str
) -> AllocationRecoveryState | None:
    store = _get_global_tcp_store()
    if store is None:
        return None
    key = _operation_key(runtime_instance_id, operation_id)
    if not store.check([key]):
        return None
    return _decode_state(store.get(key))


def get_recovery_state_for_replacement(
    *,
    runtime_instance_id: str,
    topology_generation: int,
    rank_range: RecoveryRange,
    allocation_id: str,
    replacement_allocation_incarnation: str,
) -> AllocationRecoveryState | None:
    """Resolve a replacement launch to its exact retained authorization.

    The runtime generation advances when membership commits, before the
    correlated warmup completes.  A replacement process may therefore restart
    while the retained operation still owns its exact allocation incarnation,
    but after the topology has moved to the committed successor generation.
    """
    store = _get_global_tcp_store()
    if store is None:
        return None

    operation_id = None
    indexed_generation = None
    for candidate_generation in (topology_generation, topology_generation - 1):
        if candidate_generation < 0:
            continue
        key = _replacement_lookup_key(
            runtime_instance_id=runtime_instance_id,
            topology_generation=candidate_generation,
            rank_range=rank_range,
            allocation_id=allocation_id,
            replacement_allocation_incarnation=replacement_allocation_incarnation,
        )
        if store.check([key]):
            operation_id = store.get(key).decode()
            indexed_generation = candidate_generation
            break
    if operation_id is None or indexed_generation is None:
        return None
    state = get_recovery_state(runtime_instance_id, operation_id)
    if state is None:
        raise RuntimeError(
            "Replacement recovery index conflicts with the retained operation."
        )
    operation = state.operation
    if (
        operation.topology_generation != indexed_generation
        or operation.rank_range != rank_range
        or operation.allocation_id != allocation_id
        or operation.replacement_allocation_incarnation
        != replacement_allocation_incarnation
    ):
        raise RuntimeError(
            "Replacement recovery index conflicts with the retained operation."
        )
    if indexed_generation != topology_generation:
        if (
            state.committed_topology_generation != topology_generation
            or topology_generation != indexed_generation + 1
        ):
            raise RuntimeError(
                "Replacement recovery index does not belong to the current "
                "committed topology generation."
            )
    return state


def register_recovery_operation(
    operation: AllocationRecoveryOperation,
    context: RecoveryAdmissionContext,
) -> AllocationRecoveryState:
    operation.validate_for_admission(context)
    store = _store_or_raise()
    operation_key = _operation_key(
        operation.runtime_instance_id, operation.operation_id
    )
    range_key = _range_key(operation)
    replacement_key = _replacement_key(operation)
    desired = AllocationRecoveryState(operation)
    payload = _state_payload(desired)

    if store.check([operation_key]):
        existing = _decode_state(store.get(operation_key))
        if existing.operation != operation:
            raise RuntimeError(
                f"Recovery operation ID {operation.operation_id!r} conflicts with "
                "an existing operation."
            )
        return existing

    if store.check([range_key]):
        bound_operation_id = store.get(range_key).decode()
        if bound_operation_id != operation.operation_id:
            raise RuntimeError(
                "Recovery range and failed allocation incarnation are already bound "
                f"to operation {bound_operation_id!r}."
            )

    if hasattr(store, "compare_set"):
        registered = store.compare_set(operation_key, b"", payload)
        existing = _decode_state(registered)
        if existing.operation != operation:
            raise RuntimeError(
                f"Recovery operation ID {operation.operation_id!r} conflicts with "
                "an existing operation."
            )
    else:
        store.set(operation_key, payload)
        existing = desired

    if hasattr(store, "compare_set"):
        bound = store.compare_set(
            range_key, b"", operation.operation_id.encode()
        ).decode()
        if bound != operation.operation_id:
            raise RuntimeError(
                "Recovery range and failed allocation incarnation are already bound "
                f"to operation {bound!r}."
            )
    else:
        store.set(range_key, operation.operation_id.encode())

    if hasattr(store, "compare_set"):
        bound = store.compare_set(
            replacement_key, b"", operation.operation_id.encode()
        ).decode()
        if bound != operation.operation_id:
            raise RuntimeError(
                "Replacement allocation incarnation is already bound to recovery "
                f"operation {bound!r}."
            )
    else:
        store.set(replacement_key, operation.operation_id.encode())
    _log_transition(None, existing)
    return existing


_ALLOWED_TRANSITIONS = {
    RecoveryPhase.OBSERVED_UNAVAILABLE: {
        RecoveryPhase.AUTHORIZED,
        RecoveryPhase.FAILED,
    },
    RecoveryPhase.AUTHORIZED: {
        RecoveryPhase.REPLACEMENT_ADMITTED,
        RecoveryPhase.FAILED,
    },
    RecoveryPhase.REPLACEMENT_ADMITTED: {
        RecoveryPhase.MEMBERSHIP_COMMITTED,
        RecoveryPhase.FAILED,
    },
    RecoveryPhase.MEMBERSHIP_COMMITTED: {
        RecoveryPhase.WARMING_UP,
        RecoveryPhase.FAILED,
    },
    RecoveryPhase.WARMING_UP: {
        RecoveryPhase.READY,
        RecoveryPhase.FAILED,
    },
}


def persist_recovery_state(
    state: AllocationRecoveryState,
) -> AllocationRecoveryState:
    store = _store_or_raise()
    key = _operation_key(
        state.operation.runtime_instance_id,
        state.operation.operation_id,
    )
    if not store.check([key]):
        raise RuntimeError(
            f"Recovery operation {state.operation.operation_id!r} is not registered."
        )

    previous_payload = store.get(key)
    previous = _decode_state(previous_payload)
    desired_payload = _state_payload(state)
    if previous_payload == desired_payload:
        return previous
    if previous.operation != state.operation:
        raise RuntimeError("Recovery state operation identity cannot change.")
    allowed = _ALLOWED_TRANSITIONS.get(previous.phase, set())
    if state.phase not in allowed:
        raise RuntimeError(
            "Invalid persisted recovery transition "
            f"from {previous.phase.value} to {state.phase.value}."
        )

    if hasattr(store, "compare_set"):
        registered = store.compare_set(key, previous_payload, desired_payload)
        if registered != desired_payload:
            concurrent = _decode_state(registered)
            if concurrent == state:
                return concurrent
            raise RuntimeError(
                "Recovery state changed concurrently; reconcile the retained "
                "operation before retrying."
            )
    else:
        store.set(key, desired_payload)
    _log_transition(previous.phase.value, state)
    return state
