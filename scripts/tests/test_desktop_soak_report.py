#!/usr/bin/env python3
import unittest
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from desktop_control import parse_status
from test_desktop_soak import memory_summary, observed_shift, MIB


def checkpoints(*sizes_mib):
    return [dict(cycle=i, rss_bytes=int(size * MIB)) for i, size in enumerate(sizes_mib)]


class Memory(unittest.TestCase):
    def test_stable_and_reclaimed_memory(self):
        result = memory_summary(checkpoints(600, 610, 605, 600), 16 * MIB)
        self.assertTrue(result["within_limit"])
        self.assertEqual(result["max_growth_bytes"], 10 * MIB)
        self.assertEqual(result["final_bytes"], 600 * MIB)
        self.assertEqual(memory_summary(checkpoints(600, 590), 0)["max_growth_bytes"], 0)

    def test_growth_does_not_hide_in_a_final_drop(self):
        result = memory_summary(checkpoints(600, 620, 600), 16 * MIB)
        self.assertFalse(result["within_limit"])
        self.assertEqual(result["max_growth_bytes"], 20 * MIB)

    def test_linear_trend_and_exact_envelope(self):
        result = memory_summary(checkpoints(600, 608, 616), 16 * MIB)
        self.assertTrue(result["within_limit"])
        self.assertEqual(result["slope_bytes_per_cycle"], 8 * MIB)
        with self.assertRaises(AssertionError):
            memory_summary(checkpoints(0, 1), MIB)


# Deliberately independent hexadecimal text fixture: epoch 2, frozen tick 16,
# publication 3 already submitted, zero dropped bytes and no surface candidate.
PAUSED = b"""DESKTOP_STATUS_BEGIN
paused=0x1
running=0x0
epoch=0x2
ticks=0x10
dropped=0x0
source_revision=0x3
presented_revision=0x3
buffers_enabled=0x0
buffers_pending=0x0
DESKTOP_STATUS_END
"""


class Status(unittest.TestCase):
    def test_shift_is_observed_in_pointer_state(self):
        self.assertFalse(observed_shift(b"MotionNotify event\n state 0x0, same_screen YES\n"))
        self.assertTrue(observed_shift(b"MotionNotify event\n state 0x1, same_screen YES\n"))
        # X11 LockMask is bit 1; Caps Lock alone must not satisfy the held-Shift check.
        self.assertFalse(observed_shift(b"MotionNotify event\n state 0x2, same_screen YES\n"))
        self.assertFalse(observed_shift(b"KeyPress event\n state 0x1, same_screen YES\n"))

    def test_quiescent_state(self):
        result = parse_status(PAUSED)
        self.assertEqual((result["paused"], result["running"], result["ticks"]), (1, 0, 16))

    def test_incomplete_or_inconsistent(self):
        for old, new in ((b"DESKTOP_STATUS_END", b""), (b"epoch=0x2\n", b""),
                         (b"paused=0x1", b"paused=0x2"), (b"running=0x0", b"running=0x1"),
                         (b"ticks=0x10", b"ticks=0x10\nticks=0x10")):
            with self.subTest(old=old), self.assertRaises(AssertionError):
                parse_status(PAUSED.replace(old, new))


if __name__ == "__main__":
    unittest.main()
