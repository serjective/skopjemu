from pathlib import Path
import json
ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/'build/guests'
# ESR exception classes and PSTATE fields from the A64 architectural profile.
EC_UNKNOWN, EC_WFX, EC_ILLEGAL, EC_SVC, EC_SYSREG = 0, 1, 0x0e, 0x15, 0x18
EC_PC_ALIGN, EC_SP_ALIGN, EC_BRK = 0x22, 0x26, 0x3c
ESR_IL = 1 << 25
ISS_WFX_UNCONDITIONAL = (1 << 24) | (14 << 20) # CV=1, condition=AL.
PSTATE_EL1H_MASKED = 5 | (15 << 6)

def generate():
    OUT.mkdir(parents=True,exist_ok=True)
    lines=['.include "common.inc"','.section .text.start,"ax"','.global _start','_start:',
           'uart_init','adr x0, vectors','msr VBAR_EL1, x0','mov x23, sp']
    cases=[]
    # PSTATE.M: EL1h=5, EL1t=4, EL0t=0. SVC #0x777 is the success marker;
    # 67/68 are arbitrary input/output sentinels; SP_EL0 is scratch RAM+1 MiB.
    def case(name, instructions, *, mode=5, ec=EC_SVC, iss=0x777, delta=4, far=None, setup=(), success=False, saved=None, result=None, spurious_wfe=False):
        n=len(cases); label=f'case_{n}'
        lines.extend([f'// {name}',f'mov x20, #{n}',f'adr x21, {label}',f'adr x22, resume_{n}',
                      'mov x0, #0x40100000','msr SP_EL0, x0','mov x1, #67','mov x2, #68',
                      'msr CNTKCTL_EL1, xzr', 'mov x0, #0x800','movk x0, #0x30d0, lsl #16','msr SCTLR_EL1, x0',
                      'msr NZCV, xzr',*setup])
        if mode!=5:
            lines.extend([f'adr x0, {label}', 'msr ELR_EL1, x0', f'mov x0, #{mode}', 'msr SPSR_EL1, x0','eret'])
        lines.extend([label+':',*instructions])
        if success: lines.append(f'adr x21, success_{n}')
        lines.extend([f'success_{n}:','svc #0x777','b .',f'resume_{n}:','mov sp, x23'])
        cases.append(dict(name=name,esr=(ec<<26)|ESR_IL|iss,delta=delta,far=far,
                          vector=0x400 if mode==0 else (0 if mode==4 else 0x200),
                          spsr=(mode if mode!=5 else PSTATE_EL1H_MASKED) if saved is None else saved,result=result,spurious_wfe=spurious_wfe))
    for mode in (5,4,0):
        case(f'SVC EL{mode}', ['svc #42'], mode=mode,iss=42)
        case(f'UDF EL{mode}', ['udf #67'], mode=mode,ec=EC_UNKNOWN,iss=0,delta=0)
        case(f'BRK EL{mode}', ['brk #67'], mode=mode,ec=EC_BRK,iss=67,delta=0)
    for insn in ('mrs x2, SCTLR_EL1','msr TTBR0_EL1, x1','mrs x2, CurrentEL','msr SPSel, #1','eret','smc #0','tlbi vmalle1','mrs x2, ICC_IAR1_EL1'):
        case('EL0 '+insn,[insn],mode=0,ec=EC_UNKNOWN,iss=0,delta=0)
    # Independently assembled MRS/MSR words below carry the expected trap ISS.
    # Keep these separate from the interpreter decoder so field bugs can differ.
    for insn,enc in [('mrs x2, CNTVCT_EL0',0xd53be042),('mrs x2, CNTFRQ_EL0',0xd53be002),('msr CNTV_CTL_EL0, x1',0xd51be321),('mrs x2, DAIF',0xd53b4222),('msr DAIFSet, #2',0xd50342df)]:
        # Instruction selector[20:5] -> ESR ISS op0[21:20], op2[19:17],
        # op1[16:14], CRn[13:10], Rt[9:5], CRm[4:1], direction[0].
        selector = (enc >> 5) & 0xffff
        op0, op1, crn, crm, op2 = selector >> 14, (selector >> 11) & 7, (selector >> 7) & 15, (selector >> 3) & 15, selector & 7
        iss = (op0 << 20) | (op2 << 17) | (op1 << 14) | (crn << 10) | ((enc & 31) << 5) | (crm << 1) | ((enc >> 21) & 1)
        case('EL0 trap '+insn,[insn],mode=0,ec=EC_SYSREG,iss=iss,delta=0)
    case('EL0 wfi',['wfi'],mode=0,ec=EC_WFX,iss=ISS_WFX_UNCONDITIONAL,delta=0)
    case('EL0 wfe',['wfe'],mode=0,success=True,spurious_wfe=True)
    case('EL0 NZCV',['msr NZCV, x1','mrs x2, NZCV'], mode=0,success=True, setup=['mov x1, #0xa0000000'],saved=0xa0000000,result=[0xa0000000,0xa0000000])
    case('EL0 permitted counter',['mrs x2, CNTFRQ_EL0','mov x2, #68'],mode=0,success=True,setup=['mov x0,#2','msr CNTKCTL_EL1,x0'])
    case('EL1t SP_EL0 register undefined',['mrs x2, SP_EL0'],mode=4,ec=EC_UNKNOWN,iss=0,delta=0)
    # SPSR M=9 requests EL2h; retained EL1h plus IL[20] gives 0x100005.
    case('illegal ERET',['eret','nop'],ec=EC_ILLEGAL,iss=0,delta=4,saved=0x100005,
         setup=['add x0,x21,#4','msr ELR_EL1,x0','mov x0,#9','msr SPSR_EL1,x0'])
    case('PC alignment',['br x1'],ec=EC_PC_ALIGN,iss=0,delta=1,setup=['add x1,x21,#1'],far='pc+1')
    case('SP alignment',['ldr x2,[sp]'],ec=EC_SP_ALIGN,iss=0,delta=0,setup=['sub sp,sp,#8','mrs x0,SCTLR_EL1','orr x0,x0,#8','msr SCTLR_EL1,x0'])
    # Record seven little-endian u64s: ESR,FAR,ELR delta,SPSR,vector,X1,X2.
    # Return in EL1h with DAIF masked (0x3c5) before resetting each fixture.
    lines.extend(['off','handler:', 'mrs x0, ESR_EL1','bl word','mrs x0,FAR_EL1','bl word',
                  'mrs x0,ELR_EL1','sub x0,x0,x21','bl word','mrs x0,SPSR_EL1','bl word',
                  'mov x0,x27','bl word','mov x0,x1','bl word','mov x0,x2','bl word',
                  'msr ELR_EL1,x22','mov x0,#0x3c5','msr SPSR_EL1,x0','eret',
                  'word:','mov x3,#8','1: strb w0,[x10]','lsr x0,x0,#8','subs x3,x3,#1','b.ne 1b','ret',
                  '.balign 2048','vectors:'])
    # Sixteen 128-byte vector slots in a 2 KiB table; MOV+branch uses 8 bytes.
    for offset in range(0,0x800,0x80): lines.extend([f'mov x27,#{offset}','b handler','.space 0x78'])
    out=OUT/'exceptions.S';out.write_text('\n'.join(lines)+'\n')
    (OUT/'exceptions-cases.json').write_text(json.dumps(cases,indent=2)+'\n')
    return out
if __name__=='__main__': print(generate())
