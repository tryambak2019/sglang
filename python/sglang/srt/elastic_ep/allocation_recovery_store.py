"""TCPStore-backed retained state for allocation-range recovery operations."""

from __future__ import annotations

import json
from dataclasses import asdict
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
        last_error=decoded["last_error"],
    )


def _store_or_raise():
    store = _get_global_tcp_store()
    if store is None:
        raise RuntimeError(
            "Elastic EP allocation recovery requires the global TCPStore."
        )
    return store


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
    return state
