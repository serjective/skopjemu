#!/usr/bin/env python3
"""Build pinned optional TPM/signing tools entirely under an ignored build directory.

The emulator neither links these libraries nor downloads tools during CMake.
Host OpenSSL, GLib/json-glib, libtasn1, autoconf, libtool and pkg-config must exist.
Only the external TPM engine and offline acceptance tooling use these C projects.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
SOURCES = {
    'automake-1.18.1': ('https://mirrors.kernel.org/gnu/automake/automake-1.18.1.tar.xz', '168aa363278351b89af56684448f525a5bce5079d0b6842bd910fdd3f1646887'),
    'libtpms-0.10.2': ('https://github.com/stefanberger/libtpms/archive/refs/tags/v0.10.2.tar.gz', 'edac03680f8a4a1c5c1d609a10e3f41e1a129e38ff5158f0c8deaedc719fb127'),
    'swtpm-0.10.2': ('https://github.com/stefanberger/swtpm/archive/refs/tags/v0.10.2.tar.gz', 'f61cf6f1e9bbcb4cefb30b70cafaf1c4df54c6961e65cfa63830e8ad0e220134'),
    'osslsigncode-2.14': ('https://github.com/mtrojnar/osslsigncode/archive/refs/tags/2.14.tar.gz', '0f033fd6069387d2e489fbd2187e62f624764eb8c2758ee94e3e793e5150b5c5'),
}


def source(output, name):
    url, digest = SOURCES[name]
    archive = output / (name + ('.tar.xz' if url.endswith('.xz') else '.tar.gz'))
    if not archive.exists():
        subprocess.run(['curl', '-fL', '--retry', '2', '--connect-timeout', '20', url, '-o', str(archive)], check=True)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise SystemExit(f'archive hash mismatch: {archive}')
    destination = output / name
    if not destination.exists():
        with tarfile.open(archive) as bundle:
            bundle.extractall(output, filter='data')
    if not destination.is_dir():
        raise SystemExit(f'unexpected source archive layout: {archive}')
    return destination


def build(commands, directory, environment, log):
    print(f'Building {directory.name}; log: {log}', flush=True)
    with log.open('wb') as output:
        for command in commands:
            result = subprocess.run(command, cwd=directory, env=environment, stdout=output, stderr=subprocess.STDOUT)
            if result.returncode:
                raise SystemExit(f'build failed; see {log}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'build/security-tools')
    parser.add_argument('--jobs', type=int, default=2)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    output = args.output.resolve()
    if not output.is_relative_to((ROOT / 'build').resolve()):
        parser.error('keep downloaded sources and tools under this project’s build directory')
    for tool in ('curl', 'make', 'cmake', 'autoconf', 'pkg-config'):
        if not shutil.which(tool):
            parser.error(f'missing build tool: {tool}')
    output.mkdir(parents=True, exist_ok=True)
    stamp = output / 'inputs.json'
    identity = {'sources': SOURCES, 'builder_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    if stamp.exists() and json.loads(stamp.read_text()) != json.loads(json.dumps(identity)):
        parser.error('builder inputs changed; choose a fresh --output directory')
    stamp.write_text(json.dumps(identity, indent=2) + '\n')
    prefix = output / 'prefix'
    environment = os.environ.copy()
    environment['PATH'] = str(output / 'tools/bin') + os.pathsep + environment['PATH']
    environment['PKG_CONFIG_PATH'] = os.pathsep.join([str(prefix / 'lib/pkgconfig'), '/opt/homebrew/lib/pkgconfig', environment.get('PKG_CONFIG_PATH', '')])
    environment['ACLOCAL_PATH'] = os.pathsep.join(['/opt/homebrew/share/aclocal', str(Path.home() / '.homebrew/share/aclocal'), environment.get('ACLOCAL_PATH', '')])
    libtoolize = shutil.which('glibtoolize') or shutil.which('libtoolize')
    if not libtoolize:
        parser.error('missing libtoolize/glibtoolize')
    environment['LIBTOOLIZE'] = libtoolize
    # libtpms' configure checks -lcrypto before consulting pkg-config, so make
    # the installed OpenSSL include/library paths explicit for that first probe.
    for variable, option in [('CPPFLAGS', '--cflags'), ('LDFLAGS', '--libs-only-L')]:
        flags = subprocess.check_output(['pkg-config', option, 'openssl'], env=environment, text=True).strip()
        environment[variable] = ' '.join([environment.get(variable, ''), flags]).strip()
    if not shutil.which('automake'):
        build([['./configure', '--prefix=' + str(output / 'tools')], ['make', f'-j{args.jobs}'], ['make', 'install']],
              source(output, 'automake-1.18.1'), environment, output / 'automake.log')
    for name, flags in [('libtpms-0.10.2', ['--with-tpm2', '--without-tpm1', '--with-openssl']),
                        ('swtpm-0.10.2', ['--with-openssl', '--without-cuse', '--without-gnutls', '--without-selinux', '--without-seccomp', '--disable-tests'])]:
        build([['./autogen.sh', '--prefix=' + str(prefix), *flags], ['make', f'-j{args.jobs}'], ['make', 'install']],
              source(output, name), environment, output / (name + '.log'))
    signing = source(output, 'osslsigncode-2.14')
    openssl_prefix = subprocess.check_output(['pkg-config', '--variable=prefix', 'openssl'], env=environment, text=True).strip()
    build([['cmake', '-S', str(signing), '-B', str(output / 'signing-build'), '-DCMAKE_BUILD_TYPE=Release', '-DBUILD_TESTING=OFF',
            '-DCMAKE_INSTALL_PREFIX=' + str(prefix), '-DOPENSSL_ROOT_DIR=' + openssl_prefix, '-DCMAKE_PREFIX_PATH=/opt/homebrew'],
           ['cmake', '--build', str(output / 'signing-build'), '-j', str(args.jobs)],
           ['cmake', '--install', str(output / 'signing-build')]], signing, environment, output / 'osslsigncode.log')
    manifest = {**identity, 'swtpm': subprocess.check_output([str(prefix / 'bin/swtpm'), '--version'], text=True).strip(),
                'openssl': subprocess.check_output(['openssl', 'version'], text=True).strip()}
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'Optional tools ready: {prefix / "bin"}')


if __name__ == '__main__':
    main()
