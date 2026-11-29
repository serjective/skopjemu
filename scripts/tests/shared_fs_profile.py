"""Shared-folder counter deltas and timing summaries for tests and benchmarks."""
import statistics

STAGES = ('gather', 'queue', 'service', 'backend', 'delivery', 'scatter')
COUNTERS = ('submitted', 'completed', 'delivered', 'abandoned', 'errors', 'request_bytes', 'reply_bytes')
# Linux FUSE 7.31 opcodes; zero combines unknown/unsupported operation numbers.
OPCODES = dict(zip(
    (0, 1, 3, 4, 5, 6, 9, 10, 11, 12, 14, 15, 16, 17, 18, 20, 25, 26, 27, 28, 29, 30, 34, 35, 38, 45),
    ('other', 'lookup', 'getattr', 'setattr', 'readlink', 'symlink', 'mkdir', 'unlink', 'rmdir', 'rename',
     'open', 'read', 'write', 'statfs', 'release', 'fsync', 'flush', 'init', 'opendir', 'readdir',
     'releasedir', 'fsyncdir', 'access', 'create', 'destroy', 'rename2')))


def difference(before, after):
    result = after - before
    if result < 0:
        raise ValueError('filesystem counters moved backwards; samples must belong to the same session')
    return result


def timing_delta(before, after):
    samples = difference(before.get('samples', 0), after['samples'])
    total = difference(before.get('total_ns', 0), after['total_ns'])
    # Cumulative maxima cannot be subtracted to recover a phase maximum.
    return {'samples': samples, 'total_ns': total, 'mean_ns': total / samples if samples else None}


def phase_delta(before, after):
    result = {'filesystems': []}
    previous = {entry['tag']: entry for entry in before['filesystems']}
    for entry in after['filesystems']:
        if not entry['profiling']:
            raise ValueError('filesystem profiling is not enabled')
        old = previous.get(entry['tag'], {'operations': [], 'resets': 0})
        rows = {row['opcode']: row for row in old['operations']}
        observed = {'tag': entry['tag'], 'resets': difference(old['resets'], entry['resets']), 'operations': []}
        for row in entry['operations']:
            prior = rows.get(row['opcode'], {})
            changes = {key: difference(prior.get(key, 0), row[key]) for key in COUNTERS}
            stages = {stage: timing_delta(prior.get(stage, {}), row[stage]) for stage in STAGES}
            if any(changes.values()) or any(value['samples'] for value in stages.values()):
                observed['operations'].append({'opcode': row['opcode'], 'operation': OPCODES[row['opcode']],
                                               **changes, **stages})
        result['filesystems'].append(observed)
    if 'backend_run' in after:
        result['backend_run'] = timing_delta(before.get('backend_run', {}), after['backend_run'])
    return result


def summarize(runs):
    return {name: {'median': statistics.median(values), 'minimum': min(values), 'maximum': max(values)}
            for name in runs[0]['timings']
            for values in [[run['timings'][name] for run in runs]]}
