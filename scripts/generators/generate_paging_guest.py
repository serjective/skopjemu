from pathlib import Path
import json
ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/'build/guests'
# Independent fixture definitions: do not import the interpreter's constants.
RAM = 0x40000000
PAGE = 1 << 12
# Five table pages at RAM+1 MiB; two noncontiguous data pages at RAM+2 MiB.
# TEST_VA/BLOCK_VA are low aliases; HIGH_ALIAS uses TTBR1's final L0/L1 entries.
L0, L1, L2, PAGES, HIGH_L1 = (RAM + 0x100000 + n*PAGE for n in range(5))
DATA, SECOND_DATA = RAM + 0x200000, RAM + 0x204000
TEST_VA, BLOCK_VA, HIGH_ALIAS = 0x20000000, 0x10000000, 0xffffffffc0200000
UART = 0x09000000
# Descriptor bits: valid[0], table/page[1], AttrIndx[4:2]=1, Access Flag[10].
VALID, TABLE_OR_PAGE, NORMAL, AF = 1, 1 << 1, 1 << 2, 1 << 10
# AP[1]/AP[2] at bits 6/7; leaf execute-never at bits 53/54.
USER, READONLY, PXN, UXN = 1 << 6, 1 << 7, 1 << 53, 1 << 54
# Table-level inherited PXN, UXN, AP.privileged, AP.read-only restrictions.
TABLE_PXN, TABLE_UXN, TABLE_PRIVILEGED, TABLE_READONLY = (1 << n for n in (59,60,61,62))
SCTLR_BOOT = 0x30d00800 # Baseline RES1 bits 29,28,23,22,20,11.
SCTLR_M, SCTLR_A, SCTLR_WXN = 1, 1 << 1, 1 << 19
# T0SZ=T1SZ=16 -> 48-bit VA; TG0=00/TG1=10 -> 4 KiB; IPS=5 -> 48-bit PA.
TCR_LOW_HIGH_48 = 16 | (16 << 16) | (2 << 30) | (5 << 32)
# Compare NZCV[31:28], IL[20], DAIF[9:6], mode[3:0]; exclude optional BTI.
PSTATE_EL1H_MASKED, PSTATE_PROFILE_MASK = 5 | (15 << 6), 0xf01003cf
EC_INSTRUCTION_ABORT_LOWER, EC_DATA_ABORT_LOWER, EC_SVC = 0x20, 0x24, 0x15
ESR_IL, ISS_WRITE = 1 << 25, 1 << 6

def table(pa): return pa | VALID | TABLE_OR_PAGE

def page(pa, user=True, readonly=False, normal=True):
    return table(pa) | AF | (USER if user else 0) | (READONLY if readonly else 0) | (NORMAL if normal else 0)

def block(pa, user=False, readonly=False, normal=True):
    return page(pa, user, readonly, normal) & ~TABLE_OR_PAGE

# Four MOVZ/MOVK imm16 lanes construct a 64-bit constant without a literal pool.
def imm(reg,value):
    return [f'movz {reg}, #{value&65535}']+[f'movk {reg}, #{(value>>shift)&65535}, lsl #{shift}' for shift in (16,32,48)]
def write(address,value):return [*imm('x8',address),*imm('x9',value),('str w9,[x8]' if address&7 else 'str x9,[x8]')]
def generate():
    OUT.mkdir(parents=True,exist_ok=True)
    # Clear 24 KiB: 0x3000/8 loop iterations, each storing 16 bytes. This
    # covers all five table pages plus a spare page; entry stride below is 8.
    lines=['.include "common.inc"','.section .text.start,"ax"','.global _start','_start:','uart_init','adr x0,vectors','msr VBAR_EL1,x0','mov x23,sp',
           *imm('x8',L0),'mov x9,#0x3000','1: stp xzr,xzr,[x8],#16','subs x9,x9,#8','b.ne 1b']
    for address,value in [(L0,table(L1)),((L0 + 511*8),table(HIGH_L1)),(L1,table(L2)),
                          ((L2 + (UART >> 21)*8),(block(UART, normal=False))),((L2 + (BLOCK_VA >> 21)*8),block(DATA)),((HIGH_L1 + 511*8),block(RAM))]:lines+=write(address,value)
    cases=[]
    # MAIR=0xff00 gives Attr0=device nGnRnE, Attr1=normal WB; data patterns
    # have distinguishable bytes to expose cross-page assembly errors.
    def case(name,insns,*,va=TEST_VA,mode=5,desc=page(DATA),setup=(),fault=None,fetch=False,sctlr=(SCTLR_BOOT | SCTLR_M),result=None):
        n=len(cases);label=f'case_{n}';success=f'success_{n}'
        lines.extend([f'// {name}',*imm('x0',SCTLR_BOOT),'msr SCTLR_EL1,x0','isb',
                      *write((L1 + 8),(block(RAM, user=True, readonly=True)) if mode==0 else ((block(RAM, readonly=True)) if sctlr&SCTLR_WXN else block(RAM))),
                      *write((L2 + (TEST_VA >> 21)*8),table(PAGES)),*write(PAGES,desc),*write((PAGES + 8),page(SECOND_DATA)),
                      *write(DATA,0x1122334455667788),*write((DATA + PAGE - 4),0xaabbccdd),*write(SECOND_DATA,0x0102030405060708),
                      *imm('x0',L0),'msr TTBR0_EL1,x0','msr TTBR1_EL1,x0',*imm('x0',TCR_LOW_HIGH_48),'msr TCR_EL1,x0',
                      'mov x0,#0xff00','msr MAIR_EL1,x0',*setup,
                      'tlbi vmalle1','dsb sy','isb',*imm('x0',sctlr),'msr SCTLR_EL1,x0','isb',
                      f'mov x20,#{n}',f'adr x22,resume_{n}',f'adr x28,{success}',*imm('x1',va),'mov x2,#68','msr NZCV,xzr'])
        lines.extend([*imm('x21',va)] if fetch and fault else [f'adr x21,{label if fault else success}'])
        if mode==0:lines.extend([f'adr x0,{label}','msr ELR_EL1,x0','msr SPSR_EL1,xzr','eret'])
        lines.extend([label+':',*insns,success+':','svc #0x777','b .',f'resume_{n}:'])
        ec=(EC_INSTRUCTION_ABORT_LOWER if fetch else EC_DATA_ABORT_LOWER)+(0 if mode==0 else 1)
        cases.append(dict(name=name,esr=((ec<<26)|ESR_IL|fault[0]) if fault else ((EC_SVC << 26) | ESR_IL | 0x777),
                          delta=0 if fault else 4,far=fault[1] if fault else None,vector=0x400 if mode==0 else 0x200,
                          spsr=0 if mode==0 else PSTATE_EL1H_MASKED,result=result))
    case('nonidentity read',['ldr x2,[x1]'],result=[TEST_VA,0x1122334455667788])
    # Two assembled encodings: MOV X2,#67; BR X28 (return to the success label).
    case('nonidentity instruction fetch',['br x1'],fetch=True,desc=(page(DATA, user=False, readonly=True)),setup=write(DATA,0xd61f0380d2800862),result=[TEST_VA,67])
    case('TTBR1 high alias',['ldr x2,[x1]'],va=HIGH_ALIAS,result=[HIGH_ALIAS,0x1122334455667788])
    case('2 MiB block',['ldr x2,[x1]'],va=BLOCK_VA,result=[BLOCK_VA,0x1122334455667788])
    case('1 GiB block',['ldr x2,[x1]'],va=DATA,result=[DATA,0x1122334455667788])
    case('EL0 read',['ldr x2,[x1]'],mode=0,result=[TEST_VA,0x1122334455667788])
    # FSC: translation=4+level, access flag=8+level, permission=12+level;
    # alignment=0x21, address size=level. ISS.WnR[6] marks stores.
    for name,va,status,setup in [('L0',0x8000000000,4,()),('L1',0x80000000,5,()),('L2',TEST_VA,6,write((L2 + (TEST_VA >> 21)*8),0)),('L3',TEST_VA,7,write(PAGES,0)),('VA range',0x1000000000000,4,())]:
        case(name+' translation fault',['ldr x2,[x1]'],va=va,setup=setup,fault=(status,va))
    case('access flag',['ldr x2,[x1]'],desc=(page(DATA) & ~AF),fault=(11,TEST_VA))
    case('readonly store',['str x2,[x1]'],desc=(page(DATA, readonly=True)),fault=(15|ISS_WRITE,TEST_VA))
    case('EL0 privileged page',['ldr x2,[x1]'],mode=0,desc=(page(DATA, user=False)),fault=(15,TEST_VA))
    case('EL1 cannot execute user-writable page',['br x1'],fault=(15,TEST_VA),fetch=True)
    case('PXN',['br x1'],desc=(page(DATA, user=False, readonly=True))|PXN,fault=(15,TEST_VA),fetch=True)
    case('UXN',['br x1'],mode=0,desc=page(DATA)|UXN,fault=(15,TEST_VA),fetch=True)
    case('WXN',['br x1'],desc=(page(DATA, user=False)),sctlr=(SCTLR_BOOT | SCTLR_M | SCTLR_WXN),fault=(15,TEST_VA),fetch=True)
    case('APTable readonly',['str x2,[x1]'],setup=write((L2 + (TEST_VA >> 21)*8),table(PAGES)|TABLE_READONLY),fault=(15|ISS_WRITE,TEST_VA))
    case('APTable privileged',['ldr x2,[x1]'],mode=0,setup=write((L2 + (TEST_VA >> 21)*8),table(PAGES)|TABLE_PRIVILEGED),fault=(15,TEST_VA))
    case('PXNTable',['br x1'],desc=(page(DATA, user=False, readonly=True)),setup=write((L2 + (TEST_VA >> 21)*8),table(PAGES)|TABLE_PXN),fault=(15,TEST_VA),fetch=True)
    case('UXNTable',['br x1'],mode=0,setup=write((L2 + (TEST_VA >> 21)*8),table(PAGES)|TABLE_UXN),fault=(15,TEST_VA),fetch=True)
    case('SCTLR alignment',['ldr x2,[x1]'],va=(TEST_VA + 1),sctlr=(SCTLR_BOOT | SCTLR_M | SCTLR_A),fault=(0x21,(TEST_VA + 1)))
    case('device alignment',['ldr x2,[x1]'],va=(TEST_VA + 1),desc=(page(DATA, normal=False)),fault=(0x21,(TEST_VA + 1)))
    case('cross page postindex',['ldr x2,[x1],#8'],va=(TEST_VA + PAGE - 4),result=[(TEST_VA + PAGE + 4),0x05060708aabbccdd])
    case('cross page preindex',['ldr x2,[x1,#8]!'],va=(TEST_VA + PAGE - 12),result=[(TEST_VA + PAGE - 4),0x05060708aabbccdd])
    case('cross page pair',['ldp x2,x4,[x1],#16'],va=(TEST_VA + PAGE - 8),result=[(TEST_VA + PAGE + 8),0xaabbccdd00000000])
    # Signed pairs use word alignment even though their destinations are X
    # registers. Normal-memory unaligned loads remain valid with A clear.
    case('signed pair word alignment', ['ldpsw x2,x4,[x1]'], va=TEST_VA+4,
         sctlr=SCTLR_BOOT | SCTLR_M | SCTLR_A, result=[TEST_VA+4,0x11223344])
    case('signed pair unaligned normal memory', ['ldpsw x2,x4,[x1]'], va=TEST_VA+1,
         result=[TEST_VA+1,0x44556677])
    case('signed pair alignment fault', ['ldpsw x2,x4,[x1],#8'], va=TEST_VA+2,
         sctlr=SCTLR_BOOT | SCTLR_M | SCTLR_A, fault=(0x21,TEST_VA+2), result=[TEST_VA+2,68])
    case('cross page signed pair first', ['ldpsw x2,x4,[x1],#8'], va=TEST_VA+PAGE-4,
         result=[TEST_VA+PAGE+4,0xffffffffaabbccdd])
    case('cross page signed pair second', ['ldpsw x4,x2,[x1],#8'], va=TEST_VA+PAGE-4,
         result=[TEST_VA+PAGE+4,0x05060708])
    for register, width in [('w',4),('x',8)]:
        first = 0xaabbccdd if width == 4 else 0xaabbccdd00000000
        case('cross page non-temporal '+register, [f'ldnp {register}2,{register}4,[x1]'],
             va=TEST_VA+PAGE-width, result=[TEST_VA+PAGE-width,first])
        case('non-temporal store and reload '+register,
             [f'stnp {register}2,{register}2,[x1]', f'ldnp {register}4,{register}2,[x1]'],
             va=TEST_VA+PAGE-width, result=[TEST_VA+PAGE-width,68])
    for insn, width in [('ldpsw x2,x4,[x1],#8',4), ('ldnp w2,w4,[x1]',4),
                        ('stnp w2,w4,[x1]',4), ('ldnp x2,x4,[x1]',8), ('stnp x2,x4,[x1]',8)]:
        case('fault pair '+insn, [insn], va=TEST_VA+PAGE-width, setup=write(PAGES+8,0),
             fault=(7 | (ISS_WRITE if insn.startswith('st') else 0), TEST_VA+PAGE))
        # Hardware may commit the first load before the second-page abort.
        # Compare defined exception/writeback state, not permitted partial data.
        cases[-1]['ignore_x2'] = insn.startswith('ld')
    for insn,offset in [('ldr x2,[x1],#8',4),('str x2,[x1],#8',4),('ldp x2,x4,[x1],#16',8),('stp x2,x4,[x1],#16',8),
                        ('ldr x2,[x1,#8]!',12),('str x2,[x1,#8]!',12),('ldp x2,x4,[x1,#8]!',16),('stp x2,x4,[x1,#8]!',16)]:
        case('fault writeback '+insn,[insn],va=TEST_VA+PAGE-offset,setup=write(PAGES+8,0),fault=(7|(ISS_WRITE if insn.startswith('st') else 0),TEST_VA+PAGE))
    case('remap and TLBI',[*write(PAGES,page(SECOND_DATA)),'dsb ishst','lsr x9,x1,#12','tlbi vae1is,x9','dsb ish','isb','ldr x2,[x1]'],result=[TEST_VA,0x0102030405060708])
    case('39-bit root', ['ldr x2,[x1]'], setup=[*imm('x0',L1),'msr TTBR0_EL1,x0',*imm('x0',25 | (1<<23) | (5<<32)),'msr TCR_EL1,x0'],result=[TEST_VA,0x1122334455667788])
    case('invalid L3 descriptor', ['ldr x2,[x1]'], desc=page(DATA)&~TABLE_OR_PAGE, fault=(7,TEST_VA))
    case('block offset bits do not form the output address', ['ldr x2,[x1]'], setup=write(L2+(TEST_VA>>21)*8,block(DATA+PAGE)), result=[TEST_VA,0x1122334455667788])
    case('physical address size', ['ldr x2,[x1]'], desc=page(1<<32), setup=[*imm('x0',TCR_LOW_HIGH_48 & ~(7<<32)),'msr TCR_EL1,x0'], fault=(3,TEST_VA))
    case('translated MMIO',['ldr w2,[x1,#0x30]'],desc=(page(UART, normal=False)),result=[TEST_VA,0x301])
    case('EL0 denied MMIO',['ldr w2,[x1,#0x30]'],mode=0,desc=(page(UART, user=False, normal=False)),fault=(15,(TEST_VA + 0x30)))
    for entry in cases:
        entry['ignore_x2'] = entry.get('ignore_x2', False) or entry['name'].startswith('fault writeback ldp')
    lines.extend(['off','handler:','mrs x0,ESR_EL1','bl word','mrs x0,FAR_EL1','bl word','mrs x0,ELR_EL1','sub x0,x0,x21','bl word',
                  'mrs x0,SPSR_EL1','bl word','mov x0,x27','bl word','mov x0,x1','bl word','mov x0,x2','bl word',
                  'msr ELR_EL1,x22',f'mov x0,#{PSTATE_EL1H_MASKED}','msr SPSR_EL1,x0','eret',
                  'word:','mov x3,#8','1: strb w0,[x10]','lsr x0,x0,#8','subs x3,x3,#1','b.ne 1b','ret','.balign 2048','vectors:'])
    # VBAR: sixteen 128-byte slots; MOV+branch consumes 8, leaving 0x78 pad.
    for offset in range(0,0x800,0x80):lines.extend([f'mov x27,#{offset}','b handler','.space 0x78'])
    out=OUT/'paging.S';out.write_text('\n'.join(lines)+'\n');(OUT/'paging-cases.json').write_text(json.dumps(cases,indent=2)+'\n')
    return out
if __name__=='__main__':print(generate())
