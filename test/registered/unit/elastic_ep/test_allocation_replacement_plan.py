"""Planning and state tests for allocation-atomic replacement."""

import unittest

from sglang.srt.elastic_ep.allocation_recovery import RecoveryRange
from sglang.srt.elastic_ep.allocation_replacement import (
    AllocationRetirementPlan,
    AllocationRetirementState,
    RetirementPhase,
)
from sglang.test.ci.ci_register import register_cpu_ci

register_cpu_ci(est_time=3, suite="base-a-test-cpu")


def _plan(
    *,
    rank_offset=4,
    rank_count=2,
    unavailable=(4,),
    active=(0, 1, 2, 3, 5),
    committed_width=6,
):
    return AllocationRetirementPlan.build(
        rank_range=RecoveryRange(rank_offset, rank_count),
        unavailable_ranks=unavailable,
        active_ranks=active,
        committed_width=committed_width,
    )


class TestAllocationRetirementPlan(unittest.TestCase):
    def test_partial_tail_splits_semantic_and_live_sets(self):
        plan = _plan()
        self.assertEqual(plan.unavailable_retirees, frozenset({4}))
        self.assertEqual(plan.live_retirees, frozenset({5}))
        self.assertEqual(plan.survivors, frozenset({0, 1, 2, 3}))
        self.assertEqual(plan.barrier_participants, frozenset({0, 1, 2, 3, 5}))
        self.assertTrue(plan.is_high_suffix)

    def test_partial_non_tail_preserves_higher_survivors(self):
        plan = _plan(
            rank_offset=2,
            rank_count=2,
            unavailable=(2,),
            active=(0, 1, 3, 4, 5),
        )
        self.assertEqual(plan.live_retirees, frozenset({3}))
        self.assertEqual(plan.survivors, frozenset({0, 1, 4, 5}))
        self.assertFalse(plan.is_high_suffix)

    def test_fully_unavailable_allocation_routes_to_fixed_slot_recovery(self):
        with self.assertRaisesRegex(RuntimeError, "fixed-slot recovery"):
            _plan(unavailable=(4, 5), active=(0, 1, 2, 3))

    def test_fully_live_allocation_is_not_a_replacement_candidate(self):
        with self.assertRaisesRegex(RuntimeError, "at least one unavailable"):
            _plan(unavailable=(), active=(0, 1, 2, 3, 4, 5))

    def test_unavailable_rank_outside_selection_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "outside"):
            _plan(unavailable=(1, 4), active=(0, 2, 3, 5))

    def test_primary_must_remain_a_survivor(self):
        with self.assertRaisesRegex(RuntimeError, "primary"):
            AllocationRetirementPlan.build(
                rank_range=RecoveryRange(1, 2),
                unavailable_ranks=(0, 1),
                active_ranks=(2, 3),
                committed_width=4,
            )

    def test_membership_snapshot_must_cover_committed_width(self):
        with self.assertRaisesRegex(RuntimeError, "complete committed membership"):
            _plan(active=(0, 1, 3, 5))


class TestAllocationRetirementState(unittest.TestCase):
    def test_safe_range_is_published_only_after_survivor_commit(self):
        state = AllocationRetirementState(_plan())
        state.begin_drain()
        self.assertEqual(state.safe_to_terminate_ranks, frozenset())
        state.mark_live_retirees_drained({5})
        self.assertEqual(state.safe_to_terminate_ranks, frozenset())
        state.commit_survivor_membership({0, 1, 2, 3})
        self.assertEqual(state.phase, RetirementPhase.COMMITTED)
        self.assertEqual(state.safe_to_terminate_ranks, frozenset({4, 5}))

    def test_unavailable_rank_is_never_awaited_as_a_live_retiree(self):
        state = AllocationRetirementState(_plan())
        state.begin_drain()
        with self.assertRaisesRegex(RuntimeError, "live retirees"):
            state.mark_live_retirees_drained({4, 5})

    def test_partial_survivor_commit_fails_closed(self):
        state = AllocationRetirementState(_plan())
        state.begin_drain()
        state.mark_live_retirees_drained({5})
        with self.assertRaisesRegex(RuntimeError, "all survivors"):
            state.commit_survivor_membership({0, 1, 2})
        self.assertEqual(state.safe_to_terminate_ranks, frozenset())

    def test_failure_never_publishes_safe_termination(self):
        state = AllocationRetirementState(_plan())
        state.begin_drain()
        state.fail("barrier timed out")
        self.assertEqual(state.phase, RetirementPhase.FAILED)
        self.assertEqual(state.safe_to_terminate_ranks, frozenset())
        self.assertEqual(state.last_error, "barrier timed out")


if __name__ == "__main__":
    unittest.main()
