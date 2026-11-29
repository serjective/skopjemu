#!/usr/bin/env python3
import unittest
from desktop_profile import parse_profile


def profile(*, buffers=True, updates=2):
    # Minimal independent expectations, not copied from the emitter's counters.
    counts = dict(buffers_enabled=int(buffers), buffers_pending=0, buffer_failures=0,
                  buffer_submissions=2 if buffers else 0, buffer_busy=0,
                  buffer_allocations=1 if buffers else 0, buffer_reuses=1 if buffers else 0,
                  buffer_upload_bytes=4096 if buffers else 0,
                  buffer_live_bytes=8192 if buffers else 0, buffer_peak_bytes=8192 if buffers else 0,
                  updates=updates, images=0 if buffers else 2, layer_updates=2,
                  refresh_slots=2, timer_slots=0, suspended_polls=0, omitted_samples=0, polls=2)
    fields = [f"{name}=0x{value:x}" for name, value in counts.items()]
    # Synthetic nanoseconds in the emitter's hexadecimal text format: one
    # 16 ns update interval and 2/4 ns polls make nearest-rank results exact.
    fields += ["update_interval_ns=0x10"] * (updates - 1)
    fields += ["poll_duration_ns=0x2", "poll_duration_ns=0x4"]
    return ("PROFILE_BEGIN\n" + "\n".join(fields) + "\nPROFILE_END\n").encode()


class Profiles(unittest.TestCase):
    def test_both_presenters(self):
        for presenter in ("tiles", "buffers"):
            result = parse_profile(profile(buffers=presenter == "buffers"), presenter)
            self.assertEqual(result["poll_duration_ns_p50"], 2)
            self.assertEqual(result["poll_duration_ns_p95"], 4)

    def test_single_update_resize(self):
        result = parse_profile(profile(updates=1), "buffers", scrolling=False)
        self.assertIsNone(result["update_interval_ns_p95"])
        with self.assertRaises(AssertionError):
            parse_profile(profile(updates=1), "buffers")

    def test_invalid_measurements(self):
        changes = ((b"buffers_pending=0x0", b"buffers_pending=0x1"),
                   (b"buffer_failures=0x0", b"buffer_failures=0x1"),
                   (b"buffer_submissions=0x2", b"buffer_submissions=0x0"),
                   (b"suspended_polls=0x0", b"suspended_polls=0x1"),
                   (b"omitted_samples=0x0", b"omitted_samples=0x1"),
                   (b"update_interval_ns=0x10", b""),
                   (b"poll_duration_ns=0x2", b""),
                   (b"PROFILE_END", b""),
                   (b"updates=0x2", b"updates=0x2\nupdates=0x2"))
        for old, new in changes:
            with self.subTest(old=old), self.assertRaises(AssertionError):
                parse_profile(profile().replace(old, new), "buffers")
        with self.assertRaises(AssertionError):
            parse_profile(profile(), "tiles")
        with self.assertRaises(AssertionError):
            parse_profile(profile(buffers=False), "buffers")


if __name__ == "__main__":
    unittest.main()
