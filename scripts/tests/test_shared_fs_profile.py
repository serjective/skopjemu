#!/usr/bin/env python3
import unittest

from shared_fs_profile import COUNTERS, STAGES, phase_delta, summarize


def sample(count, total, maximum):
    row = {'opcode': 15, **{key: count for key in COUNTERS},
           **{key: {'samples': count, 'total_ns': total, 'maximum_ns': maximum} for key in STAGES}}
    return {'filesystems': [{'tag': 'files', 'profiling': True, 'resets': 0, 'operations': [row]}]}


class ProfileTests(unittest.TestCase):
    def test_cumulative_maximum_is_not_a_phase_maximum(self):
        result = phase_delta(sample(2, 90, 80), sample(5, 120, 80))
        row = result['filesystems'][0]['operations'][0]
        self.assertEqual(row['operation'], 'read')
        self.assertEqual(row['completed'], 3)
        self.assertEqual(row['backend'], {'samples': 3, 'total_ns': 30, 'mean_ns': 10})
        self.assertNotIn('maximum_ns', row['backend'])

    def test_disabled_and_restarted_profiles_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'backwards'):
            phase_delta(sample(5, 120, 80), sample(2, 90, 80))
        disabled = sample(1, 1, 1)
        disabled['filesystems'][0]['profiling'] = False
        with self.assertRaisesRegex(ValueError, 'not enabled'):
            phase_delta(sample(1, 1, 1), disabled)

    def test_empty_and_new_operation_and_execution_samples(self):
        after = sample(1, 0, 0)
        after['backend_run'] = {'samples': 2, 'total_ns': 30, 'maximum_ns': 20}
        result = phase_delta({'filesystems': []}, after)
        self.assertEqual(result['backend_run']['mean_ns'], 15)
        self.assertEqual(result['filesystems'][0]['operations'][0]['queue']['mean_ns'], 0)
        self.assertEqual(phase_delta(after, after)['filesystems'][0]['operations'], [])

    def test_summary_reports_median_and_range(self):
        self.assertEqual(summarize([{'timings': {'read': value}} for value in (10, 2, 3)]),
                         {'read': {'median': 3, 'minimum': 2, 'maximum': 10}})


if __name__ == '__main__':
    unittest.main()
