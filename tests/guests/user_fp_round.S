// All baseline round-to-integral forms run in linked native blocks. Reenter
// the same current-rounding instructions after FPCR writes to test boundaries.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, results
    add x10, x10, :lo12:results
    fmov d1, #2.5
    fmov s3, #-2.5
    mov x11, #1000
loop:
    frintn d0, d1
    frintp d2, d1
    frintm s4, s3
    frintz s5, s3
    frinta d6, d1
    frinti d7, d1
    frintx s8, s3
    stp d0, d2, [x10]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x2, [x10]
    ldr x1, =0x4000000000000000 // +2, nearest-even tie
    cmp x0, x1
    b.ne failed
    ldr x1, =0x4008000000000000 // +3, toward +infinity
    cmp x2, x1
    b.ne failed
    fmov x0, d4 // S destinations must clear unused upper bits
    mov w1, #0xc0400000 // -3, toward -infinity
    cmp x0, x1
    b.ne failed
    fmov x0, d5
    mov w1, #0xc0000000 // -2, toward zero
    cmp x0, x1
    b.ne failed
    fmov x0, d6
    ldr x1, =0x4008000000000000 // +3, nearest ties away
    cmp x0, x1
    b.ne failed
    fmov x0, d7
    ldr x1, =0x4000000000000000 // +2, current nearest-even
    cmp x0, x1
    b.ne failed
    fmov x0, d8
    mov w1, #0xc0000000 // -2, current nearest-even with IXC
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cmp x0, #(1 << 4) // FPSR.IXC from FRINTX
    b.ne failed

    mov x0, #(1 << 22) // FPCR.RMode=01, toward +infinity
    msr fpcr, x0
    bl round_current
    fmov x0, d2
    ldr x1, =0x4008000000000000 // +3
    cmp x0, x1
    b.ne failed
    fmov x0, d4
    mov w1, #0xc0000000 // -2
    cmp x0, x1
    b.ne failed
    mov x0, #(2 << 22) // FPCR.RMode=10, toward -infinity
    msr fpcr, x0
    bl round_current
    fmov x0, d2
    ldr x1, =0x4000000000000000 // +2
    cmp x0, x1
    b.ne failed
    fmov x0, d4
    mov w1, #0xc0400000 // -3
    cmp x0, x1
    b.ne failed

    msr fpcr, xzr
    msr fpsr, xzr
    frinti d0, d1
    mrs x0, fpsr
    cbnz x0, failed // nonexact FRINTI suppresses IXC
    frintx d0, d1
    fmov d0, #1.0 // dead numerical result must still publish IXC
    mrs x0, fpsr
    cmp x0, #(1 << 4)
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
round_current:
    frinti d2, d1
    frintx s4, s3
    ret
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096
results: .skip 4096 // Whole writable page for native paired stores.
