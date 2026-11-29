"""Contract tests for identity-preserving allocation-range recovery."""

import unittest

from sglang.srt.elastic_ep.allocation_recovery import (
    AllocationRecoveryOperation,
    AllocationRecoveryState,
    RecoveryAdmissionContext,
    RecoveryPhase,
    RecoveryRange,
)
from sglang.test.ci.ci_register import register_cpu_ci

register_cpu_ci(est_time=3, suite="base-a-test-cpu")


def _operation(*, rank_offset: int = 2, rank_count: int = 2):
    return AllocationRecoveryOperation(
        runtime_instance_id="runtime-1",
        operation_id="recover-a2",
        allocation_id="allocation-2",
        failed_allocation_incarnation="allocation-2-v1",
        replacement_allocation_incarnation="allocation-2-v2",
        topology_generation=7,
        rank_range=RecoveryRange(rank_offset, rank_count),
    )


def _context(*, unavailable=(2, 3), rank_offset=2, rank_count=2):
    return RecoveryAdmissionContext(
        runtime_instance_id="runtime-1",
        topology_generation=7,
        max_committed_ep_size=8,
        allocation_id="allocation-2",
        allocation_incarnation="allocation-2-v1",
        allocation_range=RecoveryRange(rank_offset, rank_count),
        unavailable_ranks=frozenset(unavailable),
    )


class TestRecoveryRange(unittest.TestCase):
    def test_range_is_canonical_and_excludes_primary(self):
        rank_range = RecoveryRange(2, 3)
        self.assertEqual(rank_range.end, 5)
        self.assertEqual(rank_range.ranks, (2, 3, 4))
        rank_range.validate(max_committed_ep_size=8)

        with self.assertRaisesRegex(ValueError, "primary"):
            RecoveryRange(0, 1).validate(max_committed_ep_size=8)

    def test_range_must_fit_committed_capacity(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            RecoveryRange(7, 2).validate(max_committed_ep_size=8)


class TestAllocationRecoveryAdmission(unittest.TestCase):
    def test_complete_unavailable_allocation_is_admitted(self):
        _operation().validate_for_admission(_context())

    def test_one_rank_allocation_uses_the_same_contract(self):
        _operation(rank_offset=5, rank_count=1).validate_for_admission(
            _context(unavailable=(5,), rank_offset=5, rank_count=1)
        )

    def test_live_sibling_requires_milestone_two(self):
        with self.assertRaisesRegex(RuntimeError, "still live"):
            _operation().validate_for_admission(_context(unavailable=(2,)))

    def test_partial_or_superset_range_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "exact allocation range"):
            _operation(rank_count=1).validate_for_admission(_context())

    def test_stale_runtime_and_generation_are_rejected(self):
        stale_runtime = _context()
        stale_runtime = RecoveryAdmissionContext(
            **{**stale_runtime.__dict__, "runtime_instance_id": "runtime-2"}
        )
        with self.assertRaisesRegex(RuntimeError, "runtime"):
            _operation().validate_for_admission(stale_runtime)

        stale_generation = _context()
        stale_generation = RecoveryAdmissionContext(
            **{**stale_generation.__dict__, "topology_generation": 8}
        )
        with self.assertRaisesRegex(RuntimeError, "generation"):
            _operation().validate_for_admission(stale_generation)

    def test_replacement_incarnation_must_be_fresh(self):
        operation = _operation()
        operation = AllocationRecoveryOperation(
            **{
                **operation.__dict__,
                "replacement_allocation_incarnation": (
                    operation.failed_allocation_incarnation
                ),
            }
        )
        with self.assertRaisesRegex(ValueError, "must differ"):
            operation.validate_for_admission(_context())


class TestAllocationRecoveryState(unittest.TestCase):
    def test_complete_range_reaches_ready(self):
        state = AllocationRecoveryState(_operation())
        state.authorize()
        state.admit_replacement({2, 3})
        state.commit_membership({2, 3})
        state.begin_warmup()
        state.mark_ready({2, 3})

        self.assertEqual(state.phase, RecoveryPhase.READY)
        self.assertEqual(state.ready_ranks, frozenset({2, 3}))
        self.assertTrue(state.is_terminal)

    def test_partial_admission_or_warmup_cannot_advance(self):
        state = AllocationRecoveryState(_operation())
        state.authorize()
        with self.assertRaisesRegex(RuntimeError, "complete target range"):
            state.admit_replacement({2})

        state.admit_replacement({2, 3})
        state.commit_membership({2, 3})
        state.begin_warmup()
        with self.assertRaisesRegex(RuntimeError, "complete target range"):
            state.mark_ready({2})

    def test_failure_is_terminal_and_retains_error(self):
        state = AllocationRecoveryState(_operation())
        state.authorize()
        state.fail("replacement never arrived")
        self.assertEqual(state.phase, RecoveryPhase.FAILED)
        self.assertEqual(state.last_error, "replacement never arrived")
        self.assertTrue(state.is_terminal)
        with self.assertRaisesRegex(RuntimeError, "terminal"):
            state.admit_replacement({2, 3})

    def test_authorization_freezes_exact_non_tail_survivors(self):
        state = AllocationRecoveryState(_operation())
        state.authorize(
            survivor_ranks={0, 1, 4, 5},
            accepted_survivors={0, 1, 4, 5},
        )
        self.assertEqual(state.survivor_ranks, frozenset({0, 1, 4, 5}))

        missing = AllocationRecoveryState(_operation())
        with self.assertRaisesRegex(RuntimeError, "every survivor"):
            missing.authorize(
                survivor_ranks={0, 1, 4, 5},
                accepted_survivors={0, 1, 4},
            )

    def test_target_rank_cannot_acknowledge_as_survivor(self):
        state = AllocationRecoveryState(_operation())
        with self.assertRaisesRegex(RuntimeError, "overlap"):
            state.authorize(survivor_ranks={0, 2})

    def test_membership_commit_requires_frozen_survivor_consensus(self):
        state = AllocationRecoveryState(_operation())
        state.authorize(survivor_ranks={0, 1, 4, 5})
        state.admit_replacement({2, 3})
        with self.assertRaisesRegex(RuntimeError, "every frozen survivor"):
            state.commit_membership({2, 3}, survivor_acknowledgements={0, 1, 4})
        state.commit_membership({2, 3}, survivor_acknowledgements={0, 1, 4, 5})
        self.assertEqual(state.committed_survivors, frozenset({0, 1, 4, 5}))

    def test_warmup_is_correlated_and_all_member(self):
        state = AllocationRecoveryState(_operation())
        state.authorize()
        state.admit_replacement({2, 3})
        state.commit_membership({2, 3})
        state.begin_warmup("warmup-recover-a2")
        with self.assertRaisesRegex(RuntimeError, "correlation"):
            state.mark_ready({2, 3}, correlation_id="stale-warmup")
        state.mark_ready({2, 3}, correlation_id="warmup-recover-a2")
        self.assertEqual(state.phase, RecoveryPhase.READY)


if __name__ == "__main__":
    unittest.main()
