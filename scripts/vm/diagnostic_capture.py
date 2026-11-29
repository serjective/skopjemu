from pathlib import Path
import re
import time

CAPTURE_STATE = 15  # test-only input protocol, tests/frontend/input/input_session.yugo
QUERY_STATE = 16
CAPTURE_SECONDS = 120  # includes sparse RAM write and file sync, not guest execution
CONTROL_SECONDS = 5
HEX_WORD = re.compile(r'[0-9a-f]{16}\Z')
NAME = re.compile(r'[A-Za-z0-9_.]+\Z')


class Capture:
    def __init__(self, prefix):
        self.prefix = Path(prefix)
        self.state_path = Path(str(prefix) + '.state')
        self.ram_path = Path(str(prefix) + '.ram')
        lines = self.state_path.read_text(encoding='ascii').splitlines()
        if not lines or lines[0] != 'skopjemu-state-v1' or lines[-1] != 'complete':
            raise ValueError('incomplete or unsupported diagnostic capture')
        self.values = {}
        for line in lines[1:-1]:
            fields = line.split('\t')
            if (len(fields) != 5 or not NAME.fullmatch(fields[0]) or not NAME.fullmatch(fields[2])
                    or not all(HEX_WORD.fullmatch(fields[index]) for index in (1, 3, 4))):
                raise ValueError('invalid diagnostic record: ' + line)
            section, instance, name, index, value = fields
            key = section, int(instance, 16), name, int(index, 16)
            if key in self.values:
                raise ValueError('duplicate diagnostic key: ' + str(key))
            self.values[key] = int(value, 16)
        self.regions = []
        next_offset = 0
        previous_end = 0
        for index in self.instances('memory.region'):
            if index != len(self.regions):
                raise ValueError('RAM region indices are not contiguous')
            gpa = self.get('memory.region', index, 'gpa')
            size = self.get('memory.region', index, 'bytes')
            offset = self.get('memory.region', index, 'file_offset')
            if not size or gpa < previous_end or gpa + size > 1 << 64 or offset != next_offset:
                raise ValueError('invalid RAM region layout')
            self.regions.append(dict(gpa=gpa, size=size, offset=offset))
            previous_end, next_offset = gpa + size, offset + size
        if not self.regions or self.ram_path.stat().st_size != next_offset:
            raise ValueError('RAM image length differs from diagnostic layout')

    def get(self, section, instance, name, index=0):
        return self.values[section, instance, name, index]

    def instances(self, section):
        return sorted({instance for group, instance, _, _ in self.values if group == section})

    def read_ram(self, gpa, size):
        for region in self.regions:
            if size >= 0 and gpa >= region['gpa'] and gpa + size <= region['gpa'] + region['size']:
                with self.ram_path.open('rb') as stream:
                    stream.seek(region['offset'] + gpa - region['gpa'])
                    data = stream.read(size)
                if len(data) != size:
                    raise ValueError('short RAM image read')
                return data
        raise ValueError('requested GPA extent is outside captured RAM')

    def summary(self):
        cpus = []
        for cpu in self.instances('aarch64.cpu'):
            # Single-CPU backends have no pool scheduler section. An offline
            # secondary's reset PC (often zero) must not be mistaken for a stall.
            online = self.values.get(('hvf.scheduler', cpu, 'online', 0), 1) != 0
            cpus.append(dict(cpu=cpu, online=online, pc=hex(self.get('aarch64.cpu', cpu, 'PC')),
                             pstate=hex(self.get('aarch64.cpu', cpu, 'PSTATE')),
                             next_intid=self.get('gic.cpu', cpu, 'next_intid')))
        return dict(cpus=cpus, regions=self.regions, records=len(self.values),
                    nvme_requesters=self.instances('nvme'), xhci_requesters=self.instances('xhci'),
                    tpm_bases=self.instances('tpm.crb'))


def wait_paused(guest):
    deadline = time.monotonic() + CONTROL_SECONDS
    while time.monotonic() < deadline:
        start = len(guest.stderr)
        guest.operation(QUERY_STATE)
        guest.expect(b'STATE_', diagnostic=True, start=start, timeout=CONTROL_SECONDS)
        if b'STATE_PAUSED' in guest.stderr[start:]:
            return
        guest.pump(timeout=0.02)
    raise AssertionError('worker did not publish paused state')


def capture(guest, prefix):
    start = len(guest.stderr)
    guest.operation(CAPTURE_STATE)
    deadline = time.monotonic() + CAPTURE_SECONDS
    while True:
        guest.pump()
        status = guest.stderr[start:]
        if b'STATE_CAPTURE_FAILED' in status or b'STATE_CAPTURE_REJECTED' in status:
            raise AssertionError(bytes(status))
        if b'STATE_CAPTURED' in status:
            break
        if time.monotonic() >= deadline or guest.process.poll() is not None:
            raise AssertionError(('capture did not complete', bytes(status)))
    wait_paused(guest)
    return Capture(prefix)
