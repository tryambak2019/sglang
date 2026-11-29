"""Persistent Elastic EP runtime topology and allocation membership observations."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from typing import Any
from urllib.parse import quote

from sglang.srt.elastic_ep.allocation_recovery import (
    RecoveryAdmissionContext,
    RecoveryRange,
)

_RUNTIME_TOPOLOGY_KEY = "elastic_ep/runtime_topology"
_MEMBERSHIP_PREFIX = "elastic_ep/allocation_membership"
_MEMBERSHIP_EPOCH_PREFIX = "elastic_ep/allocation_membership_epoch"


def _get_global_tcp_store():
    # Lazy so the pure topology contract can be tested without importing the
    # CUDA/Triton-bearing distributed package.
    from sglang.srt.distributed.utils import get_global_tcp_store

    return get_global_tcp_store()


class ElasticEPRecoveryRequiredError(RuntimeError):
    """The requested allocation range was occupied before and must be recovered."""


@dataclass(frozen=True)
class RuntimeTopology:
    runtime_instance_id: str
    initial_ep_size: int
    allocation_width: int
    effective_ep_size: int
    max_committed_ep_size: int
    topology_generation: int = 0

    def validate(self) -> None:
        if not self.runtime_instance_id:
            raise ValueError("Elastic EP runtime instance ID must not be empty.")
        if self.initial_ep_size <= 0:
            raise ValueError("Elastic EP initial size must be positive.")
        if self.allocation_width <= 0:
            raise ValueError("Elastic EP allocation width must be positive.")
        if self.initial_ep_size % self.allocation_width:
            raise ValueError(
                "Elastic EP initial size must be divisible by allocation width "
                f"(initial={self.initial_ep_size}, width={self.allocation_width})."
            )
        if not (0 < self.effective_ep_size <= self.max_committed_ep_size):
            raise ValueError(
                "Elastic EP topology requires "
                "0 < effective_ep_size <= max_committed_ep_size "
                f"(effective={self.effective_ep_size}, "
                f"maximum={self.max_committed_ep_size})."
            )
        if self.max_committed_ep_size % self.allocation_width:
            raise ValueError(
                "Maximum committed EP size must align to allocation width "
                f"(maximum={self.max_committed_ep_size}, "
                f"width={self.allocation_width})."
            )
        if self.topology_generation < 0:
            raise ValueError("Elastic EP topology generation must be non-negative.")


@dataclass(frozen=True)
class AllocationMembershipObservation:
    """Externally fenced membership fact for one complete allocation range."""

    runtime_instance_id: str
    topology_generation: int
    allocation_id: str
    rank_range: RecoveryRange
    failed_allocation_incarnation: str
    membership_epoch: int

    def validate(self, topology: RuntimeTopology) -> None:
        if self.runtime_instance_id != topology.runtime_instance_id:
            raise ValueError("Membership observation runtime instance is stale.")
        if self.topology_generation != topology.topology_generation:
            raise ValueError("Membership observation topology generation is stale.")
        if not self.allocation_id:
            raise ValueError("Membership observation allocation ID is required.")
        if not self.failed_allocation_incarnation:
            raise ValueError(
                "Membership observation allocation incarnation is required."
            )
        if self.membership_epoch < 0:
            raise ValueError("Membership observation epoch must be non-negative.")
        self.rank_range.validate(max_committed_ep_size=topology.max_committed_ep_size)
        if self.rank_range.rank_count != topology.allocation_width:
            raise ValueError(
                "Membership observation must cover one complete allocation width "
                f"(range_count={self.rank_range.rank_count}, "
                f"allocation_width={topology.allocation_width})."
            )
        if self.rank_range.rank_offset % topology.allocation_width:
            raise ValueError(
                "Membership observation rank offset must align to allocation width."
            )

    def admission_context(
        self,
        topology: RuntimeTopology,
        *,
        unavailable_ranks: set[int] | frozenset[int],
    ) -> RecoveryAdmissionContext:
        self.validate(topology)
        return RecoveryAdmissionContext(
            runtime_instance_id=topology.runtime_instance_id,
            topology_generation=topology.topology_generation,
            max_committed_ep_size=topology.max_committed_ep_size,
            allocation_id=self.allocation_id,
            allocation_incarnation=self.failed_allocation_incarnation,
            allocation_range=self.rank_range,
            unavailable_ranks=frozenset(unavailable_ranks),
        )


def _topology_payload(topology: RuntimeTopology) -> bytes:
    return json.dumps(asdict(topology), sort_keys=True).encode()


def _decode_topology(value: bytes) -> RuntimeTopology:
    topology = RuntimeTopology(**json.loads(value.decode()))
    topology.validate()
    return topology


def _read_topology(store: Any) -> RuntimeTopology | None:
    if not store.check([_RUNTIME_TOPOLOGY_KEY]):
        return None
    return _decode_topology(store.get(_RUNTIME_TOPOLOGY_KEY))


def get_runtime_topology() -> RuntimeTopology | None:
    store = _get_global_tcp_store()
    if store is None:
        return None
    return _read_topology(store)


def publish_runtime_topology(topology: RuntimeTopology) -> None:
    topology.validate()
    store = _get_global_tcp_store()
    if store is None:
        raise RuntimeError("Elastic EP requires the global TCPStore.")

    existing = _read_topology(store)
    if existing is not None:
        if existing.runtime_instance_id != topology.runtime_instance_id:
            raise RuntimeError(
                "Elastic EP runtime topology belongs to runtime instance "
                f"{existing.runtime_instance_id}, not "
                f"{topology.runtime_instance_id}."
            )
        if topology.topology_generation < existing.topology_generation:
            raise RuntimeError(
                "Elastic EP topology generation cannot regress "
                f"({topology.topology_generation} < "
                f"{existing.topology_generation})."
            )
        if (
            topology.topology_generation == existing.topology_generation
            and topology != existing
        ):
            raise RuntimeError(
                "Conflicting Elastic EP topology was published at the same generation."
            )
    store.set(_RUNTIME_TOPOLOGY_KEY, _topology_payload(topology))


def initialize_runtime_topology(topology: RuntimeTopology) -> RuntimeTopology:
    """Publish initial topology once and reconcile concurrent scheduler startup."""
    topology.validate()
    store = _get_global_tcp_store()
    if store is None:
        raise RuntimeError("Elastic EP requires the global TCPStore.")
    payload = _topology_payload(topology)
    if hasattr(store, "compare_set"):
        stored = store.compare_set(_RUNTIME_TOPOLOGY_KEY, b"", payload)
        retained = _decode_topology(stored)
    else:
        retained = _read_topology(store)
        if retained is None:
            store.set(_RUNTIME_TOPOLOGY_KEY, payload)
            retained = topology
    if (
        retained.initial_ep_size != topology.initial_ep_size
        or retained.allocation_width != topology.allocation_width
        or retained.effective_ep_size != topology.effective_ep_size
        or retained.max_committed_ep_size != topology.max_committed_ep_size
        or retained.topology_generation != topology.topology_generation
    ):
        raise RuntimeError(
            "Elastic EP schedulers observed conflicting initial runtime topology."
        )
    return retained


def commit_runtime_topology(effective_ep_size: int) -> RuntimeTopology:
    topology = get_runtime_topology()
    if topology is None:
        raise RuntimeError("Elastic EP runtime topology has not been published.")
    committed = replace(
        topology,
        effective_ep_size=effective_ep_size,
        max_committed_ep_size=max(
            topology.max_committed_ep_size,
            effective_ep_size,
        ),
        topology_generation=topology.topology_generation + 1,
    )
    publish_runtime_topology(committed)
    return committed


def validate_append_candidate(
    topology: RuntimeTopology,
    *,
    rank_offset: int,
    allocation_width: int,
    initial_ep_size: int,
) -> None:
    if topology.initial_ep_size != initial_ep_size:
        raise RuntimeError(
            "Joining allocation initial EP size does not match the runtime "
            f"(joiner={initial_ep_size}, runtime={topology.initial_ep_size})."
        )
    if topology.allocation_width != allocation_width:
        raise RuntimeError(
            "Joining allocation width does not match the runtime "
            f"(joiner={allocation_width}, runtime={topology.allocation_width})."
        )
    if (
        rank_offset != topology.effective_ep_size
        or rank_offset != topology.max_committed_ep_size
    ):
        raise ElasticEPRecoveryRequiredError(
            "Elastic EP allocation offset "
            f"{rank_offset} was previously occupied or is not the next append "
            "position; recovery mode is required "
            f"(effective={topology.effective_ep_size}, "
            f"maximum={topology.max_committed_ep_size})."
        )


def _range_token(rank_range: RecoveryRange) -> str:
    return f"{rank_range.rank_offset}-{rank_range.rank_count}"


def _membership_key(
    *,
    runtime_instance_id: str,
    topology_generation: int,
    allocation_id: str,
    rank_range: RecoveryRange,
) -> str:
    return (
        f"{_MEMBERSHIP_PREFIX}/{quote(runtime_instance_id, safe='')}/"
        f"{topology_generation}/{_range_token(rank_range)}/"
        f"{quote(allocation_id, safe='')}"
    )


def _membership_epoch_key(
    *, runtime_instance_id: str, allocation_id: str, rank_range: RecoveryRange
) -> str:
    return (
        f"{_MEMBERSHIP_EPOCH_PREFIX}/{quote(runtime_instance_id, safe='')}/"
        f"{_range_token(rank_range)}/{quote(allocation_id, safe='')}"
    )


def _observation_payload(observation: AllocationMembershipObservation) -> bytes:
    value = asdict(observation)
    return json.dumps(value, sort_keys=True).encode()


def _decode_observation(value: bytes) -> AllocationMembershipObservation:
    decoded = json.loads(value.decode())
    decoded["rank_range"] = RecoveryRange(**decoded["rank_range"])
    return AllocationMembershipObservation(**decoded)


def publish_membership_observation(
    observation: AllocationMembershipObservation,
) -> str:
    topology = get_runtime_topology()
    if topology is None:
        raise RuntimeError("Elastic EP runtime topology has not been published.")
    observation.validate(topology)
    store = _get_global_tcp_store()
    if store is None:
        raise RuntimeError("Elastic EP requires the global TCPStore.")

    key = _membership_key(
        runtime_instance_id=observation.runtime_instance_id,
        topology_generation=observation.topology_generation,
        allocation_id=observation.allocation_id,
        rank_range=observation.rank_range,
    )
    epoch_key = _membership_epoch_key(
        runtime_instance_id=observation.runtime_instance_id,
        allocation_id=observation.allocation_id,
        rank_range=observation.rank_range,
    )
    payload = _observation_payload(observation)

    existing = _decode_observation(store.get(key)) if store.check([key]) else None
    previous_epoch = (
        int(store.get(epoch_key).decode()) if store.check([epoch_key]) else -1
    )
    if observation.membership_epoch < previous_epoch:
        raise ValueError(
            "Stale allocation membership observation "
            f"({observation.membership_epoch} < {previous_epoch})."
        )
    if existing == observation:
        return key
    if (
        existing is not None
        and observation.membership_epoch == previous_epoch
        and observation.failed_allocation_incarnation
        != existing.failed_allocation_incarnation
    ):
        raise ValueError(
            "A changed allocation incarnation requires a newer membership epoch."
        )
    if existing is not None and observation.membership_epoch == previous_epoch:
        raise ValueError("Conflicting allocation membership observation.")

    if hasattr(store, "compare_set") and not store.check([key]):
        stored = store.compare_set(key, b"", payload)
        if stored != payload:
            registered = _decode_observation(stored)
            if registered != observation:
                raise ValueError("Conflicting allocation membership observation.")
    else:
        store.set(key, payload)
    store.set(epoch_key, str(observation.membership_epoch).encode())
    return key


def get_membership_observation(
    *,
    runtime_instance_id: str,
    topology_generation: int,
    allocation_id: str,
    rank_range: RecoveryRange,
) -> AllocationMembershipObservation | None:
    store = _get_global_tcp_store()
    if store is None:
        return None
    key = _membership_key(
        runtime_instance_id=runtime_instance_id,
        topology_generation=topology_generation,
        allocation_id=allocation_id,
        rank_range=rank_range,
    )
    if not store.check([key]):
        return None
    observation = _decode_observation(store.get(key))
    topology = get_runtime_topology()
    if topology is None:
        return None
    observation.validate(topology)
    return observation
