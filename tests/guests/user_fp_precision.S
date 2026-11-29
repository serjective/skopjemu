// All six baseline FCVT precision bridges share native blocks with RAM and
// integer control flow. H operands use D bit transfers, not FP16 arithmetic.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, results
    add x10, x10, :lo12:results
    fmov d1, #1.5
    mov x11, #1000
loop:
    fcvt s0, d1
    fcvt h2, s0
    fcvt d3, h2
    fcvt h4, d3
    fcvt s5, h4
    fcvt d6, s5
    stp d3, d6, [x10]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x1, [x10]
    ldr x2, =0x3ff8000000000000 // 1.5 survived all six bridges exactly.
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    fmov x0, d2
    mov x1, #0x3e00 // Half 1.5, unused scalar bits clear.
    cmp x0, x1
    b.ne failed
    fmov x0, v2.d[1]
    cbnz x0, failed

    mov x0, #0x7c00 // IEEE half infinity; AHP half 65536.
    fmov d1, x0
    msr fpcr, xzr
    bl widen_half
    mov x1, #0x7f800000
    cmp x0, x1
    b.ne failed
    mov x0, #(1 << 26) // FPCR.AHP changes the same cached conversion's input.
    msr fpcr, x0
    bl widen_half
    mov x1, #0x47800000
    cmp x0, x1
    b.ne failed

    mov x0, #((1 << 24) | (1 << 25)) // FZ|DN: FZ does not flush H subnormals.
    msr fpcr, x0
    msr fpsr, xzr
    mov x0, #1 // Smallest half subnormal = 2^-24.
    fmov d1, x0
    fcvt d2, h1
    fmov x0, d2
    ldr x1, =0x3e70000000000000
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cbnz x0, failed

    ldr x0, =0x7f800042 // Narrowing a signaling NaN must retain IOC if dead.
    fmov d1, x0
    fcvt h0, s1
    fmov d0, #1.0
    mrs x0, fpsr
    cmp x0, #1 // FPSR.IOC.
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
widen_half:
    fcvt s2, h1
    fmov x0, d2
    ret
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096
results: .skip 4096 // Whole writable page for native pair stores.
