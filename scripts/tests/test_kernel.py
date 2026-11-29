#!/usr/bin/env python3
import argparse,json,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser();p.add_argument('--binary',type=Path,required=True);args=p.parse_args()
expected=b'''Skopjemu paged Yugolang kernel
paging enabled
EL0 syscall ok
page fault repaired and retried
read-only, privileged, execute-never protected
EL0 timer IRQ return ok
PASS: paging, EL0, syscall, faults, timer
'''
results=[]
for backend in ('interp','jit','hvf'):
    for opt in (0,2):
        out=subprocess.run([str(args.binary.resolve()),'--backend',backend,'--image',str(ROOT/f'build/guests/kernel_O{opt}.elf'),'--timeout-ms','15000'],input=b'',capture_output=True,timeout=20)
        result=dict(backend=backend,optimization=opt,ok=out.returncode==0 and out.stdout==expected and not out.stderr,stdout=out.stdout.decode(errors='replace'),stderr=out.stderr.decode(errors='replace'))
        results.append(result);print(json.dumps(result),flush=True)
(ROOT/'build'/(args.binary.parent.name+'-kernel.json')).write_text(json.dumps(results,indent=2)+'\n')
raise SystemExit(0 if all(row['ok'] for row in results) else 1)
