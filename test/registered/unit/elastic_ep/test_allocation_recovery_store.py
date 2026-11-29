"""Persistent recovery-operation registration and transition tests."""

import unittest
from unittest.mock import patch

from sglang.srt.elastic_ep.allocation_recovery import (
    AllocationRecoveryOperation,
    RecoveryAdmissionContext,
    RecoveryPhase,
    RecoveryRange,
)
from sglang.srt.elastic_ep.allocation_recovery_store import (
    get_recovery_state,
    persist_recovery_state,
    register_recovery_operation,
)
from sglang.test.ci.ci_register import register_cpu_ci

register_cpu_ci(est_time=3, suite="base-a-test-cpu")


class _Store:
    def __init__(self):
        self.values = {}

    def set(self, key, value):
        self.values[key] = value

    def check(self, keys):
        return all(key in self.values for key in keys)

    def get(self, key):
        return self.values[key]

    def compare_set(self, key, expected, desired):
        current = self.values.get(key, b"")
        if current == expected:
            self.values[key] = desired
            return desired
        return current


def _operation(*, operation_id="recover-a2", replacement="allocation-2-v2"):
    return AllocationRecoveryOperation(
        runtime_instance_id="runtime-1",
        operation_id=operation_id,
        allocation_id="allocation-2",
        failed_allocation_incarnation="allocation-2-v1",
        replacement_allocation_incarnation=replacement,
        topology_generation=7,
        rank_range=RecoveryRange(4, 2),
    )


def _context():
    return RecoveryAdmissionContext(
        runtime_instance_id="runtime-1",
        topology_generation=7,
        max_committed_ep_size=8,
        allocation_id="allocation-2",
        allocation_incarnation="allocation-2-v1",
        allocation_range=RecoveryRange(4, 2),
        unavailable_ranks=frozenset({4, 5}),
    )


class TestRecoveryOperationStore(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.patch = patch(
            "sglang.srt.elastic_ep.allocation_recovery_store._get_global_tcp_store",
            return_value=self.store,
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_exact_registration_replay_is_idempotent(self):
        first = register_recovery_operation(_operation(), _context())
        second = register_recovery_operation(_operation(), _context())
        self.assertEqual(first.operation, second.operation)
        self.assertEqual(first.phase, RecoveryPhase.OBSERVED_UNAVAILABLE)

    def test_operation_id_conflict_is_rejected(self):
        register_recovery_operation(_operation(), _context())
        with self.assertRaisesRegex(RuntimeError, "operation ID"):
            register_recovery_operation(
                _operation(replacement="allocation-2-v3"), _context()
            )

    def test_same_failed_incarnation_range_allows_only_one_operation(self):
        register_recovery_operation(_operation(), _context())
        with self.assertRaisesRegex(RuntimeError, "already bound"):
            register_recovery_operation(
                _operation(operation_id="recover-other"), _context()
            )

    def test_ordered_transitions_are_persisted(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize()
        persist_recovery_state(state)
        state.admit_replacement({4, 5})
        persist_recovery_state(state)
        state.commit_membership({4, 5})
        persist_recovery_state(state)
        state.begin_warmup()
        persist_recovery_state(state)
        state.mark_ready({4, 5})
        persisted = persist_recovery_state(state)

        self.assertEqual(persisted.phase, RecoveryPhase.READY)
        self.assertEqual(
            get_recovery_state("runtime-1", "recover-a2").ready_ranks,
            frozenset({4, 5}),
        )

    def test_transition_skip_is_rejected(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize()
        state.admit_replacement({4, 5})
        with self.assertRaisesRegex(RuntimeError, "transition"):
            persist_recovery_state(state)

    def test_identical_transition_replay_is_idempotent(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize()
        first = persist_recovery_state(state)
        second = persist_recovery_state(state)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
