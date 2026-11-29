#!/usr/bin/env python3
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from test_pc_cli import bzimage

# The pre-workaround Debug binary overflows before reaching CLI;HLT. After
# moving retained JIT contexts into bounded heap storage, the expected result
# is the launcher's ordinary timeout (124) and its deadline diagnostic.
with tempfile.TemporaryDirectory(prefix='x86-profile-stack-') as temporary:
    kernel = Path(temporary) / 'halt.bzImage'
    kernel.write_bytes(bzimage(b'\xfa\xf4'))  # CLI; HLT, no guest stack use.
    result = subprocess.run([str(Path(sys.argv[1]).resolve()), '--kernel', str(kernel),
                             '--ram-mib', '16', '--timeout-ms', '100'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    assert result.returncode == 124 and result.stderr.startswith(b'PC execution timed out\n'), (result.returncode, result.stderr)
    print('PC worker construction completed within the normal thread stack')
