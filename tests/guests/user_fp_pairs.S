// Independent assembler expectations for native S/D pairs. The second register
// is deliberately nonconsecutive; address writeback uses a separate GPR bank.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, buffer
    add x10, x10, :lo12:buffer
    fmov d0, #1.0
    fmov d7, #2.0
    fmov d1, #1.0
    fmov d2, #2.0
    stp d0, d7, [x10]
    mov x11, #1000
loop:
    ldp d0, d7, [x10]
    fadd d0, d0, d1
    fadd d7, d7, d2
    stp d0, d7, [x10]
    subs x11, x11, #1
    b.ne loop
    fcvtzu x0, d0
    cmp x0, #1001
    b.ne failed
    fcvtzu x0, d7
    cmp x0, #2002
    b.ne failed

    // Pair memory must preserve signaling-NaN payloads under DN/FZ without
    // setting FPSR. Warm RAM after each helper boundary to exercise native code.
    msr fpsr, xzr
    mov x9, #((1 << 24) | (1 << 25)) // FPCR.FZ and DN
    msr fpcr, x9
    ldr x0, =0x7ff0000000000042
    ldr x1, =0xfff0000000000089
    fmov d31, x0
    fmov d7, x1
    ldr x9, [x10]
    stp d31, d7, [x10, #32]
    ldp d30, d29, [x10, #32]
    fmov x9, d30
    cmp x9, x0
    b.ne failed
    fmov x9, d29
    cmp x9, x1
    b.ne failed

    mov x0, #0x7f800000
    add x0, x0, #0x42 // IEEE binary32 signaling NaN
    fmov d31, x0
    ldr x9, [x10]
    stp s31, s31, [x10, #52] // duplicate store sources are valid; offset is 4 mod 8
    movi v31.16b, #0xff
    movi v7.16b, #0xff
    ldr w9, [x10]
    ldp s31, s7, [x10, #52]
    fmov x9, d31
    cmp x9, x0
    b.ne failed
    fmov x9, d7
    cmp x9, x0
    b.ne failed
    umov x9, v31.d[1]
    cbnz x9, failed
    umov x9, v7.d[1]
    cbnz x9, failed

    add x0, x10, #128
    ldr x9, [x0]
    stp d1, d2, [x0, #-8]! // element-aligned, not 16-byte aligned
    ldp d0, d7, [x0], #16 // Rn=X0 and Rt=D0 do not overlap
    add x9, x10, #136
    cmp x0, x9
    b.ne failed
    fcmp d0, d1
    b.ne failed
    fcmp d7, d2
    b.ne failed
    fmov s0, #1.0
    fmov s7, #2.0
    add x0, x10, #192
    ldr w9, [x0]
    stp s0, s7, [x0, #-4]!
    ldp s0, s7, [x0], #8
    add x9, x10, #196
    cmp x0, x9
    b.ne failed
    fcmp s0, #0.0
    b.le failed
    fcmp s7, s0
    b.le failed

    // Non-temporal hints have no cache-timing effect in this machine profile.
    ldr x9, [x10]
    stnp d1, d2, [x10, #256]
    ldnp d30, d31, [x10, #256]
    fcmp d30, d1
    b.ne failed
    fcmp d31, d2
    b.ne failed
    ldr w9, [x10]
    stnp s0, s7, [x10, #240] // signed imm7 scaled by four; maximum positive S offset is 252
    ldnp s30, s31, [x10, #240]
    fcmp s30, s0
    b.ne failed
    fcmp s31, s7
    b.ne failed

    sub sp, sp, #32
    ldr x9, [sp]
    stp d1, d2, [sp, #8]
    ldp d30, d31, [sp, #8]
    add sp, sp, #32
    fcmp d30, d1
    b.ne failed
    fcmp d31, d2
    b.ne failed
    // A valid cross-page pair deliberately takes the full-transfer helper.
    // Both pages are backed and writable; neither a guard miss nor the page
    // boundary may turn a supported pair into an unsupported instruction.
    add x12, x10, #4096
    sub x12, x12, #8
    stp d1, d2, [x12]
    ldp d30, d31, [x12]
    fcmp d30, d1
    b.ne failed
    fcmp d31, d2
    b.ne failed
    mrs x9, fpsr
    cbnz x9, failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096
buffer: .skip 8192 // two guest pages for the deliberate crossing above
