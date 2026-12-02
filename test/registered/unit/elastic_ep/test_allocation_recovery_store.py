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
    advance_recovery_from_acknowledgements,
    begin_recovery_warmup,
    complete_recovery_warmup_from_acknowledgements,
    get_recovery_state,
    get_recovery_state_for_replacement,
    persist_recovery_state,
    record_recovery_acknowledgement,
    register_recovery_operation,
)
from sglang.srt.elastic_ep.runtime_topology import (
    RuntimeTopology,
    publish_runtime_topology,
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
        self.topology_patch = patch(
            "sglang.srt.elastic_ep.runtime_topology._get_global_tcp_store",
            return_value=self.store,
        )
        self.topology_patch.start()
        self.addCleanup(self.topology_patch.stop)
        publish_runtime_topology(
            RuntimeTopology(
                runtime_instance_id="runtime-1",
                initial_ep_size=8,
                allocation_width=2,
                effective_ep_size=8,
                max_committed_ep_size=8,
                topology_generation=7,
            )
        )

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

    def test_replacement_launch_resolves_only_exact_authorized_identity(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize()
        persist_recovery_state(state)
        resolved = get_recovery_state_for_replacement(
            runtime_instance_id="runtime-1",
            topology_generation=7,
            rank_range=RecoveryRange(4, 2),
            allocation_id="allocation-2",
            replacement_allocation_incarnation="allocation-2-v2",
        )
        self.assertEqual(resolved.phase, RecoveryPhase.AUTHORIZED)
        self.assertIsNone(
            get_recovery_state_for_replacement(
                runtime_instance_id="runtime-1",
                topology_generation=7,
                rank_range=RecoveryRange(4, 2),
                allocation_id="allocation-2",
                replacement_allocation_incarnation="allocation-2-stale",
            )
        )

    def test_replacement_restart_resolves_committed_successor_generation(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize(survivor_ranks={0, 1, 2, 3, 6, 7})
        state = persist_recovery_state(state)
        for rank in (4, 5):
            record_recovery_acknowledgement(
                state, stage="replacement_admitted", rank=rank
            )
        state = advance_recovery_from_acknowledgements("runtime-1", "recover-a2")
        for rank in (0, 1, 2, 3, 6, 7):
            record_recovery_acknowledgement(
                state, stage="membership_committed", rank=rank
            )
        state = advance_recovery_from_acknowledgements("runtime-1", "recover-a2")

        resolved = get_recovery_state_for_replacement(
            runtime_instance_id="runtime-1",
            topology_generation=8,
            rank_range=RecoveryRange(4, 2),
            allocation_id="allocation-2",
            replacement_allocation_incarnation="allocation-2-v2",
        )
        self.assertEqual(resolved.phase, RecoveryPhase.MEMBERSHIP_COMMITTED)
        self.assertEqual(resolved.committed_topology_generation, 8)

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

    def test_registration_and_transitions_emit_correlated_logs(self):
        logger_name = "sglang.srt.elastic_ep.allocation_recovery_store"
        with self.assertLogs(logger_name, level="INFO") as captured:
            state = register_recovery_operation(_operation(), _context())
            state.authorize(survivor_ranks={0, 1, 2, 3, 6, 7})
            persist_recovery_state(state)

        rendered = "\n".join(captured.output)
        self.assertIn("operation=recover-a2", rendered)
        self.assertIn("allocation=allocation-2", rendered)
        self.assertIn("range=[4,6)", rendered)
        self.assertIn("phase=unregistered->observed_unavailable", rendered)
        self.assertIn("phase=observed_unavailable->authorized", rendered)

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

    def test_survivor_consensus_and_warmup_correlation_survive_restart(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize(survivor_ranks={0, 1, 2, 3, 6, 7})
        persist_recovery_state(state)
        state.admit_replacement({4, 5})
        persist_recovery_state(state)
        state.commit_membership({4, 5}, survivor_acknowledgements={0, 1, 2, 3, 6, 7})
        persist_recovery_state(state)
        state.begin_warmup("warmup-recover-a2")
        persist_recovery_state(state)

        restored = get_recovery_state("runtime-1", "recover-a2")
        self.assertEqual(
            restored.committed_survivors,
            frozenset({0, 1, 2, 3, 6, 7}),
        )
        self.assertEqual(restored.warmup_correlation_id, "warmup-recover-a2")

    def test_member_acknowledgements_advance_only_complete_stages(self):
        state = register_recovery_operation(_operation(), _context())
        state.authorize(survivor_ranks={0, 1, 2, 3, 6, 7})
        state = persist_recovery_state(state)

        self.assertFalse(
            record_recovery_acknowledgement(state, stage="replacement_admitted", rank=4)
        )
        self.assertEqual(
            advance_recovery_from_acknowledgements("runtime-1", "recover-a2").phase,
            RecoveryPhase.AUTHORIZED,
        )
        self.assertTrue(
            record_recovery_acknowledgement(state, stage="replacement_admitted", rank=5)
        )
        state = advance_recovery_from_acknowledgements("runtime-1", "recover-a2")
        self.assertEqual(state.phase, RecoveryPhase.REPLACEMENT_ADMITTED)

        for rank in (0, 1, 2, 3, 6):
            self.assertFalse(
                record_recovery_acknowledgement(
                    state, stage="membership_committed", rank=rank
                )
            )
        self.assertTrue(
            record_recovery_acknowledgement(state, stage="membership_committed", rank=7)
        )
        state = advance_recovery_from_acknowledgements("runtime-1", "recover-a2")
        self.assertEqual(state.phase, RecoveryPhase.MEMBERSHIP_COMMITTED)
        self.assertEqual(state.committed_topology_generation, 8)

        state = begin_recovery_warmup("runtime-1", "recover-a2", "warmup-recover-a2")
        self.assertEqual(state.phase, RecoveryPhase.WARMING_UP)
        self.assertFalse(
            record_recovery_acknowledgement(state, stage="warmup_ready", rank=4)
        )
        self.assertEqual(
            complete_recovery_warmup_from_acknowledgements(
                "runtime-1", "recover-a2"
            ).phase,
            RecoveryPhase.WARMING_UP,
        )
        self.assertTrue(
            record_recovery_acknowledgement(state, stage="warmup_ready", rank=5)
        )
        self.assertEqual(
            complete_recovery_warmup_from_acknowledgements(
                "runtime-1", "recover-a2"
            ).phase,
            RecoveryPhase.READY,
        )


if __name__ == "__main__":
    unittest.main()
