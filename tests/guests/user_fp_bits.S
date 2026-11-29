// Scalar transfers form one linked native loop. Signaling NaNs are data here:
// neither default-NaN/flush controls nor selection may quiet their payloads.
.section .text.start,"ax"
.global _start
_start:
    mov x20, sp
    ldr x0, =0x7ff000007f800042 // signaling NaN in both S and D interpretations
    ldr x1, =0xfedcba9876543210 // independent high-lane payload
    ldr x9, =((1 << 27) | 2) // FPSR.QC | DZC; preserve exactly
    msr fpsr, x9
    mov x9, #((1 << 24) | (1 << 25)) // FPCR.FZ | DN
    msr fpcr, x9
    mov x11, #1000
    cmp x11, #0 // NE true at the first iteration
loop:
    fmov d0, x0
    fmov v0.d[1], x1
    fmov x2, v0.d[1]
    fmov d3, d0
    fabs d3, d3
    fneg d4, d3
    fcsel d5, d0, d4, ne
    fmov x3, d5
    fmov s6, w0
    fmov w4, s6
    fmov s7, s6
    fmov d8, #1.5
    subs x11, x11, #1
    b.ne loop
    cmp x2, x1
    b.ne failed
    cmp x3, x0
    b.ne failed
    mov w5, w0
    cmp x4, x5 // W destination zero-extends
    b.ne failed
    fmov x6, d7
    cmp x6, x5 // S destination clears bits [63:32]
    b.ne failed
    fmov x6, v3.d[1]
    cbnz x6, failed // scalar copy cleared the old high lane
    fmov x6, d4
    eor x7, x0, #0x8000000000000000 // FNEG toggles only the D sign bit
    cmp x6, x7
    b.ne failed
    fmov x6, d8
    ldr x7, =0x3ff8000000000000 // immediate 1.5
    cmp x6, x7
    b.ne failed
    fmov s31, wzr
    fmov xzr, d31
    fmov v31.d[1], xzr
    fmov xzr, v31.d[1]
    fmov x6, d31
    cbnz x6, failed
    mov x21, sp
    cmp x21, x20 // GP register 31 never selected SP in FMOV
    b.ne failed
    mrs x6, fpsr
    ldr x7, =((1 << 27) | 2)
    cmp x6, x7
    b.ne failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
