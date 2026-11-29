"""Runtime topology and range-membership persistence for allocation recovery."""

import unittest
from unittest.mock import patch

from sglang.srt.elastic_ep.allocation_recovery import RecoveryRange
from sglang.srt.elastic_ep.runtime_topology import (
    AllocationMembershipObservation,
    ElasticEPRecoveryRequiredError,
    RuntimeTopology,
    commit_runtime_topology,
    get_membership_observation,
    get_runtime_topology,
    initialize_runtime_topology,
    publish_membership_observation,
    publish_runtime_topology,
    validate_append_candidate,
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


def _topology(*, effective=8, maximum=8, generation=3):
    return RuntimeTopology(
        runtime_instance_id="runtime-1",
        initial_ep_size=8,
        allocation_width=2,
        effective_ep_size=effective,
        max_committed_ep_size=maximum,
        topology_generation=generation,
    )


def _observation(*, epoch=1, generation=3, incarnation="allocation-2-v1"):
    return AllocationMembershipObservation(
        runtime_instance_id="runtime-1",
        topology_generation=generation,
        allocation_id="allocation-2",
        rank_range=RecoveryRange(4, 2),
        failed_allocation_incarnation=incarnation,
        membership_epoch=epoch,
    )


class TestRuntimeTopology(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.patch = patch(
            "sglang.srt.elastic_ep.runtime_topology._get_global_tcp_store",
            return_value=self.store,
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_publish_read_and_commit_advance_generation(self):
        publish_runtime_topology(_topology())
        self.assertEqual(get_runtime_topology(), _topology())

        committed = commit_runtime_topology(6)
        self.assertEqual(committed.effective_ep_size, 6)
        self.assertEqual(committed.max_committed_ep_size, 8)
        self.assertEqual(committed.topology_generation, 4)

    def test_concurrent_scheduler_startup_adopts_first_runtime_identity(self):
        first = initialize_runtime_topology(_topology())
        candidate = RuntimeTopology(
            **{**_topology().__dict__, "runtime_instance_id": "runtime-racer"}
        )
        second = initialize_runtime_topology(candidate)
        self.assertEqual(first.runtime_instance_id, "runtime-1")
        self.assertEqual(second, first)

    def test_same_generation_conflict_is_rejected(self):
        publish_runtime_topology(_topology())
        with self.assertRaisesRegex(RuntimeError, "same generation"):
            publish_runtime_topology(_topology(effective=6))

    def test_generation_regression_is_rejected(self):
        publish_runtime_topology(_topology(generation=4))
        with self.assertRaisesRegex(RuntimeError, "regress"):
            publish_runtime_topology(_topology(generation=3))

    def test_previously_occupied_offset_requires_recovery(self):
        with self.assertRaisesRegex(
            ElasticEPRecoveryRequiredError, "recovery mode is required"
        ):
            validate_append_candidate(
                _topology(effective=8, maximum=10),
                rank_offset=8,
                allocation_width=2,
                initial_ep_size=8,
            )


class TestAllocationMembershipObservation(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.patch = patch(
            "sglang.srt.elastic_ep.runtime_topology._get_global_tcp_store",
            return_value=self.store,
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        publish_runtime_topology(_topology())

    def test_publish_and_read_exact_range_observation(self):
        observation = _observation()
        publish_membership_observation(observation)

        self.assertEqual(
            get_membership_observation(
                runtime_instance_id="runtime-1",
                topology_generation=3,
                allocation_id="allocation-2",
                rank_range=RecoveryRange(4, 2),
            ),
            observation,
        )

    def test_exact_replay_is_idempotent(self):
        observation = _observation()
        first = publish_membership_observation(observation)
        second = publish_membership_observation(observation)
        self.assertEqual(first, second)

    def test_stale_epoch_is_rejected(self):
        publish_membership_observation(_observation(epoch=2))
        with self.assertRaisesRegex(ValueError, "Stale"):
            publish_membership_observation(_observation(epoch=1))

    def test_incarnation_change_requires_newer_epoch(self):
        publish_membership_observation(_observation(epoch=2))
        with self.assertRaisesRegex(ValueError, "newer membership epoch"):
            publish_membership_observation(
                _observation(epoch=2, incarnation="allocation-2-v2")
            )

    def test_wrong_generation_or_width_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "generation"):
            publish_membership_observation(_observation(generation=2))

        wrong_width = AllocationMembershipObservation(
            **{**_observation().__dict__, "rank_range": RecoveryRange(4, 1)}
        )
        with self.assertRaisesRegex(ValueError, "allocation width"):
            publish_membership_observation(wrong_width)

    def test_observation_builds_admission_context(self):
        observation = _observation()
        context = observation.admission_context(
            _topology(), unavailable_ranks={4, 5, 7}
        )
        self.assertEqual(context.allocation_range, RecoveryRange(4, 2))
        self.assertEqual(context.unavailable_ranks, frozenset({4, 5, 7}))


if __name__ == "__main__":
    unittest.main()
