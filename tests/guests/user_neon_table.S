.equ iterations, 1000
.equ result_bytes, 80 // Five complete vector results, including cleared upper lanes.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    ldr x0, =0x0800009f // FPSR.QC, IDC and all cumulative arithmetic flags.
    msr fpsr, x0
    mov x0, #(15 << 22) // FPCR RMode/FZ/DN do not affect byte lookup.
    msr fpcr, x0
    ldr x11, =iterations
    movi v6.16b, #0xa5 // Out-of-range TBX lanes retain this sentinel across iterations.
    movi v31.16b, #0x7e
loop:
    ldp q0, q1, [x10] // Full table bytes 0..63, including upper halves for Q=0.
    ldp q2, q3, [x10, #32]
    ldr q5, [x10, #64]
    tbl v4.16b, {v0.16b, v1.16b, v2.16b, v3.16b}, v5.16b
    tbx v6.16b, {v0.16b, v1.16b, v2.16b, v3.16b}, v5.16b
    tbl v7.8b, {v0.16b, v1.16b, v2.16b}, v5.8b
    tbx v0.8b, {v31.16b, v0.16b}, v5.8b // Wrapped table includes old destination.
    tbl v5.16b, {v4.16b, v5.16b, v6.16b, v7.16b}, v5.16b // Index/destination/table alias.
    stp q4, q6, [x12]
    stp q7, q0, [x12, #32]
    str q5, [x12, #64]
    subs x11, x11, #1
    b.ne loop
    adrp x13, expected
    add x13, x13, :lo12:expected
    mov x14, #result_bytes
check:
    ldrb w0, [x12], #1
    ldrb w1, [x13], #1
    cmp w0, w1
    b.ne failed
    subs x14, x14, #1
    b.ne check
    mrs x0, fpsr
    ldr x1, =0x0800009f
    cmp x0, x1
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.section .rodata
.balign 16
inputs:
    .byte 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
    .byte 16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    .byte 32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47
    .byte 48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63
    .byte 0,15,16,31,32,47,48,63,64,127,128,255,1,14,49,62
expected:
    // Independent byte selections: TBL4, TBX4, TBL3.8B, wrapped TBX2.8B,
    // then TBL4 with V5 as both indices, destination and second table member.
    .byte 0,15,16,31,32,47,48,63,0,0,0,0,1,14,49,62
    .byte 0,15,16,31,32,47,48,63,165,165,165,165,1,14,49,62
    .byte 0,15,16,31,32,47,0,0,0,0,0,0,0,0,0,0
    .byte 126,126,0,15,4,5,6,7,0,0,0,0,0,0,0,0
    .byte 0,62,0,62,0,62,0,0,0,0,0,0,15,49,15,0
.bss
.balign 4096
results: .skip 4096 // Writable page for guarded Q transfers.
