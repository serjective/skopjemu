"""Validate desktop presenter counters and summarize their timing samples."""
import math
import re

SAMPLE_NAMES = ("update_interval_ns", "poll_duration_ns")
BUFFER_COUNTERS = ("buffer_submissions", "buffer_busy", "buffer_failures", "buffer_allocations",
                   "buffer_reuses", "buffer_upload_bytes", "buffer_live_bytes", "buffer_peak_bytes")


def percentiles(name, values):
    """Nearest rank retains actual samples; one-update modesets have no intervals."""
    ordered = sorted(values)
    return {f"{name}_p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] if ordered else None
            for p in (50, 95, 99, 100)}


def parse_profile(log, presenter, *, scrolling=True):
    assert log.count(b"PROFILE_BEGIN") == 1 and log.count(b"PROFILE_END") == 1, "incomplete/duplicate profile"
    fields = re.findall(rb"(\w+)=0x([0-9a-f]+)", log.split(b"PROFILE_BEGIN", 1)[1].split(b"PROFILE_END", 1)[0])
    counts, samples = {}, {name: [] for name in SAMPLE_NAMES}
    for raw_name, raw_value in fields:
        name, value = raw_name.decode(), int(raw_value, 16)
        if name in samples:
            samples[name].append(value)
        else:
            assert name not in counts, f"duplicate profile field: {name}"
            counts[name] = value
    assert counts["buffers_enabled"] == (presenter == "buffers"), "wrong presenter binary"
    assert counts["buffers_pending"] == 0 and counts["buffer_failures"] == 0, counts
    assert counts["updates"] >= (2 if scrolling else 1), counts
    if presenter == "buffers":
        assert counts["buffer_submissions"] > 0 and counts["buffer_upload_bytes"] > 0, counts
        assert counts["buffer_live_bytes"] > 0 and counts["buffer_peak_bytes"] >= counts["buffer_live_bytes"], counts
    else:
        assert all(counts[name] == 0 for name in BUFFER_COUNTERS), counts
        assert counts["images"] > 0 and counts["layer_updates"] > 0, counts
    assert counts["suspended_polls"] == 0, "occluded measurement"
    assert counts["updates"] <= counts["refresh_slots"] + counts["timer_slots"], counts
    assert counts["omitted_samples"] == 0, "increase sample capacity or shorten workload"
    assert len(samples["update_interval_ns"]) == counts["updates"] - 1, "missing update samples"
    assert len(samples["poll_duration_ns"]) == counts["polls"] > 0, "missing poll samples"
    result = dict(counts, samples=samples)
    for name, values in samples.items():
        result.update(percentiles(name, values))
    return result
