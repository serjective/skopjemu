#!/usr/bin/env python3
import argparse,json,struct,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
p=argparse.ArgumentParser();p.add_argument('--binary',type=Path,required=True);args=p.parse_args()
# Independent comparison masks: NZCV, IL, DAIF, EL/SP mode; optional BTI omitted.
PSTATE_PROFILE_MASK = (15 << 28) | (1 << 20) | (15 << 6) | 15
# ESR WFx EC=1, IL=1, CV=1, COND=AL (14), TI=1 identifies a trapped WFE.
WFE_TRAP_SYNDROME = (1 << 26) | (1 << 25) | (1 << 24) | (14 << 20) | 1
# Seven u64s: ESR, FAR, ELR delta, SPSR, vector offset, X1, X2.
RECORD_BYTES = 7 * 8
summary=[]
for suite in ('exceptions','paging'):
    cases=json.loads((ROOT/f'build/guests/{suite}-cases.json').read_text())
    records={}
    for backend in ('hvf','interp','jit'):
        out=subprocess.run([str(args.binary.resolve()),'--backend',backend,'--image',str(ROOT/f'build/guests/{suite}.elf'),'--timeout-ms','15000'],input=b'',capture_output=True,timeout=20)
        assert out.returncode==0 and not out.stderr,(suite,backend,len(out.stdout)//RECORD_BYTES,out.stderr)
        assert len(out.stdout)==len(cases)*RECORD_BYTES,(suite,backend,len(out.stdout),len(cases)*RECORD_BYTES)
        records[backend]=list(struct.iter_unpack('<7Q',out.stdout))
    for index,case in enumerate(cases):
        for backend in ('hvf','interp','jit'):
            esr,far,elr,spsr,vector,x1,x2=records[backend][index]
            normal = esr==case['esr'] and elr==case['delta']
            wfe_trap = case.get('spurious_wfe') and esr==WFE_TRAP_SYNDROME and elr==0
            assert (normal or wfe_trap) and spsr&PSTATE_PROFILE_MASK==case['spsr'] and vector==case['vector'],(backend,index,case,[hex(v) for v in records[backend][index]])
            if isinstance(case['far'],int):assert far==case['far'],(backend,index,case,hex(far))
            if case['result'] is not None:assert [x1,x2]==case['result'],(backend,index,case,x1,x2)
        for backend in ('interp', 'jit'):
            h=list(records['hvf'][index]);i=list(records[backend][index])
            # FAR is not defined for SVC/UDF/etc.; BTI is outside our shared profile.
            if case['far'] is None:h[1]=i[1]=0
            h[3]&=PSTATE_PROFILE_MASK;i[3]&=PSTATE_PROFILE_MASK
            if case.get('spurious_wfe'):h[0]=i[0]=h[2]=i[2]=0 # Either completion or a WFE trap is permitted.
            if case.get('ignore_x2'):h[6]=i[6]=0 # A pair can partially complete before abort.
            assert h==i,(backend,index,case,[hex(v) for v in h],[hex(v) for v in i])
    summary.append({'suite':suite,'cases':len(cases),'matched':True})
(ROOT/'build'/(args.binary.parent.name+'-system.json')).write_text(json.dumps(summary,indent=2)+'\n')
print(json.dumps(summary))
