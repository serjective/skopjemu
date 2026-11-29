// An independently assembled Linux Image header and boot-contract probe.
// Everything is PC-relative so the test can vary text_offset in the header.
.include "common.inc"
.section .text.start,"ax"
.global _start
_start:
    b probe
    .word 0
    .quad 0                     // text_offset from a 2 MiB aligned RAM base
    .quad 65536                 // image_size includes zero-filled space
    .quad 10                    // little endian, 4 KiB pages, any physical base
    .quad 0, 0, 0               // reserved header words
    .word 0x644d5241             // little-endian "ARM\x64" Linux Image magic
    .word 0                     // no PE/COFF header

.macro emit_u64 reg
    mov x4, \reg
    mov x5, #8
1:
    strb w4, [x10]
    lsr x4, x4, #8
    subs x5, x5, #1
    b.ne 1b
.endm

probe:
    mov x20, x0                 // Linux x0 = physical DTB address
    orr x23, x1, x2
    orr x23, x23, x3            // Linux reserves x1-x3; all must be zero
    uart_init
    emit_u64 x20
    emit_u64 x23
    adr x22, _start
    mov x24, #65528             // last 8 bytes of the declared 64 KiB Image
    ldr x24, [x22, x24]
    emit_u64 x24
    sub x22, x20, #16, lsl #12  // tiny initrd starts one 64 KiB page below DTB
    ldr w24, [x22]
    emit_u64 x24
    ldr w21, [x20, #4]          // FDT totalsize is a big-endian u32
    rev w21, w21
1:
    ldrb w0, [x20], #1
    strb w0, [x10]
    subs w21, w21, #1
    b.ne 1b
    off
