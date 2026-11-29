#!/usr/bin/env python3
"""Git checkout/status, source extraction and real GCC builds on virtio-fs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client
from shared_fs_profile import phase_delta
from test_linux import ROOT
from test_shared_fs_linux import LoggedGuest, command, digest, PROMPT, BOOT_SECONDS

COMMAND_SECONDS = 600  # Software-emulated compiler and Git operations may be slow.


def project(export, home, units):
    repository = export / 'project'
    repository.mkdir()
    environment = {**os.environ, 'HOME': str(home), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                   'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
                   'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid',
                   'GIT_AUTHOR_DATE': '2001-01-01T00:00:00+0000', 'GIT_COMMITTER_DATE': '2001-01-01T00:00:00+0000'}
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repository), *args], env=environment, stderr=subprocess.STDOUT).decode().strip()
    git('init', '--initial-branch=main')
    (repository / '.gitignore').write_text('build/\n')
    (repository / 'Makefile').write_text('CC=gcc\nCFLAGS=-O2 -Wall -Werror\n'
        'SOURCES=$(wildcard *.c)\nOBJECTS=$(patsubst %.c,build/%.o,$(SOURCES))\n'
        'build/app: $(OBJECTS)\n\t$(CC) $(CFLAGS) $^ -o $@\n'
        'build/%.o: %.c project.h\n\tmkdir -p build\n\t$(CC) $(CFLAGS) -c $< -o $@\n')
    (repository / 'project.h').write_text(''.join(f'int unit_{index}(void);\n' for index in range(units)))
    (repository / 'main.c').write_text('#include <stdio.h>\n#include "project.h"\n'
        'int main(void) { printf("project-ok %d\\n", ' + '+'.join(f'unit_{index}()' for index in range(units)) + '); return 0; }\n')
    for index in range(units):
        (repository / f'unit-{index:02}.c').write_text(f'#include "project.h"\nint unit_{index}(void) {{ return {index + 1}; }}\n')
    git('add', '.')
    git('commit', '-m', 'Initial independent compilation fixture')
    first = git('rev-parse', 'HEAD')
    git('archive', '--format=tar', '--output=' + str(export / 'source.tar'), first)
    source = repository / 'unit-00.c'
    source.write_text(source.read_text().replace('return 1;', 'return 101;'))
    git('commit', '-am', 'Change one compilation unit')
    second = git('rev-parse', 'HEAD')
    git('gc')  # Exercise packed-object reads and Git's index/pack mappings.
    git('checkout', '--detach', first)
    return first, second


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'fixture', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--units', type=int, default=4, help='separate C compilation units, excluding main (default: 4)')
    args = parser.parse_args()
    if not 1 <= args.units <= 32:
        parser.error('--units must be in 1..32')
    initial_sum = args.units * (args.units + 1) // 2
    binary, fixture, output = args.binary.resolve(), args.fixture.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    manifest = json.loads((fixture / 'manifest.json').read_text())
    arm = manifest['arch'] == 'arm64'
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    record = {'passed': False, 'binary_sha256': digest(binary), 'fixture': manifest, 'units': args.units, 'phases': {}}
    (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    with tempfile.TemporaryDirectory(prefix='fs-development-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        export, home = root / 'export', root / 'home'
        export.mkdir()
        home.mkdir()
        first, second = project(export, home, args.units)
        record['commits'] = [first, second]
        monitor = root / 'monitor'
        argv = [str(binary), '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
                '--backend', 'hvf' if arm else 'jit', '--ram-mib', '1024', '--share-rw', f'files={export}',
                '--share-profile', '--monitor-dir', str(monitor), '--timeout-ms', '1800000',
                '--append', 'console=' + ('ttyAMA0' if arm else 'ttyS0,115200') + ' nokaslr']
        if arm:
            argv += ['--machine', 'virt-aarch64-v2']
        guest = LoggedGuest(argv, output, 0)
        try:
            guest.expect(PROMPT, timeout=BOOT_SECONDS)
            command(guest, 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME=/tmp GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null; '
                    '/bin/busybox --install -s /bin; mkdir /tmp/files && mount -t virtiofs files /tmp/files; '
                    f'/bin/busybox date -s @{int(time.time())}; '
                    'git --version && gcc --version && make --version')
            with Client(monitor) as client:
                def phase(name, text):
                    print('Starting', name, flush=True)
                    before = client.request({'command': 'fs.stats'})
                    started = time.monotonic()
                    report = command(guest, text, timeout=COMMAND_SECONDS)
                    elapsed = time.monotonic() - started
                    record['phases'][name] = {'seconds': elapsed, 'profile': phase_delta(before, client.request({'command': 'fs.stats'}))}
                    print(name, f'{elapsed:.3f}s', flush=True)
                    return report
                git = 'git -c safe.directory=/tmp/files/project -C /tmp/files/project '
                phase('checkout_second', git + 'checkout --detach ' + second)
                phase('status_clean', git + 'status --porcelain >/tmp/git-status && [ ! -s /tmp/git-status ]')
                phase('compile_second', f'cd /tmp/files/project && make -j1 && cp build/app /tmp/project-app && [ "$(/tmp/project-app)" = "project-ok {initial_sum + 100}" ]')
                # The current FOPEN_DIRECT_IO profile has no executable-mapping
                # promise. Keep this real limitation visible, rather than making
                # the local-copy check look like execution from the shared mount.
                phase('shared_execution_rejected', 'cd /tmp/files/project && ( build/app; [ "$?" = 126 ] )')
                record['execution_location'] = 'guest-local copy; direct execution from share returns ENOTSUP'
                phase('checkout_first', git + 'checkout --detach ' + first)
                phase('incremental_build', f'cd /tmp/files/project && make -j1 && cp build/app /tmp/project-app && [ "$(/tmp/project-app)" = "project-ok {initial_sum}" ]')
                phase('extract_source', 'mkdir /tmp/files/extracted && /bin/busybox tar xf /tmp/files/source.tar -C /tmp/files/extracted')
                phase('compile_extracted', f'cd /tmp/files/extracted && make -j1 && cp build/app /tmp/project-app && [ "$(/tmp/project-app)" = "project-ok {initial_sum}" ]')
                source = export / 'project/unit-00.c'
                original = source.read_bytes()
                replacement = source.with_name('.host-edit')
                replacement.write_bytes(original + b'/* concurrent host edit */\n')
                replacement.replace(source)
                phase('host_edit_visible', git + 'diff --exit-code --quiet; [ "$?" = 1 ]')
                source.write_bytes(original)
                phase('status_restored', git + 'status --porcelain >/tmp/git-status && [ ! -s /tmp/git-status ]')
                command(guest, 'cd / && umount /tmp/files')
                record['final_profile'] = client.request({'command': 'fs.stats'})
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert not guest.stderr, guest.stderr
            record['passed'] = True
        finally:
            guest.close()
            (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print(manifest['arch'], 'Git, archive and compiler workflow passed', flush=True)


if __name__ == '__main__':
    main()
