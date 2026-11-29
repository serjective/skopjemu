// Independent host/guest publication fixture. x0 = mailbox GPA, x1 = rounds.
// Executes continuously in HVF while the host copies payloads through the new
// concurrent memory port. No emulated MMIO or CPU rendezvous occurs per round.
.equ RAM_BASE, 0x40000000
.equ DESCRIPTOR_BLOCK, 1 // valid L1 block, bits[1:0]=01
.equ DESCRIPTOR_AF, (1 << 10) // stage-1 Access Flag
.equ DESCRIPTOR_INNER_SHAREABLE, (3 << 8) // SH[9:8]=11
.equ TCR_T0SZ_39_BIT, 25 // 64-25 bits, root at L1 with 4-KiB granule
.equ TCR_WBWA, ((1 << 8) | (1 << 10)) // inner/outer write-back, write-allocate
.equ TCR_INNER_SHAREABLE, (3 << 12)
.equ TCR_DISABLE_TTBR1, (1 << 23)
.equ TCR_IPS_40_BIT, (2 << 32)
.equ SCTLR_ENABLE, ((1 << 0) | (1 << 2) | (1 << 12)) // M, C, I
.equ REQUEST_SEQUENCE, 0
.equ RESPONSE_SEQUENCE, 8
.equ INPUT_BYTES, 65 // deliberately unaligned payloads
.equ OUTPUT_BYTES, 145
.equ PAYLOAD_LENGTH, 64

.section .text.start,"ax"
.global _start
_start:
    // Match the host's coherent, cacheable Normal memory attributes. One L1
    // block covers the fixture at 1 GiB; all other translations remain invalid.
    adrp x9, table
    ldr x10, =(RAM_BASE | DESCRIPTOR_BLOCK | DESCRIPTOR_AF | DESCRIPTOR_INNER_SHAREABLE)
    str x10, [x9, #8] // L1 entry 1 covers GPA/VA 0x40000000..0x7fffffff
    msr TTBR0_EL1, x9
    mov x10, #0xff // MAIR Attr0: Normal inner/outer WB cacheable
    msr MAIR_EL1, x10
    ldr x10, =(TCR_T0SZ_39_BIT | TCR_WBWA | TCR_INNER_SHAREABLE | TCR_DISABLE_TTBR1 | TCR_IPS_40_BIT)
    msr TCR_EL1, x10
    dsb ish
    isb
    mrs x10, SCTLR_EL1
    ldr x11, =SCTLR_ENABLE
    orr x10, x10, x11
    msr SCTLR_EL1, x10
    isb
    cbnz x2, virtqueue_start // x2 selects the actual device-DMA acceptance path
    mov x20, x0
    mov x21, #1
    add x22, x20, #INPUT_BYTES
    add x23, x20, #OUTPUT_BYTES
    add x24, x20, #RESPONSE_SEQUENCE
wait_request:
    ldar x3, [x20] // acquire host publication before reading its payload
    cmp x3, x21
    b.ne wait_request
    mov x4, #0
copy_payload:
    ldrb w5, [x22, x4]
    eor w6, w21, w4 // host must have published this round's entire payload
    and w6, w6, #255
    cmp w5, w6
    b.ne failure
    eor w5, w5, #255 // return independently transformed bytes
    strb w5, [x23, x4]
    add x4, x4, #1
    cmp x4, #PAYLOAD_LENGTH
    b.ne copy_payload
    stlr x21, [x24] // host may consume the response and then reuse input
    cmp x21, x1
    b.eq success
    add x21, x21, #1
    b wait_request
success:
    mov x0, #0
    hvc #0 // fixture terminal exit, handled by the host acceptance driver
failure:
    mov x0, #1
    hvc #0

// Independent VIRTIO split-ring fixture. Queue size2; descriptors are readable
// input then writable output. The host's actual Queue/Chain implementation must
// capture metadata and publish payload + used entry before its release of idx.
.equ VQ_DESCRIPTORS, 0x100
.equ VQ_AVAILABLE, 0x200
.equ VQ_USED, 0x300
.equ VQ_INPUT, 0x400
.equ VQ_OUTPUT, 0x500
virtqueue_start:
    mov x20, x0
    mov x21, #1
    add x22, x20, #VQ_INPUT
    add x23, x20, #VQ_OUTPUT
    add x24, x20, #VQ_AVAILABLE + 2 // avail.idx
    add x25, x20, #VQ_USED + 2 // used.idx
    add x9, x20, #VQ_DESCRIPTORS
    str x22, [x9]
    mov w10, #PAYLOAD_LENGTH
    str w10, [x9, #8]
    mov w11, #1
    strh w11, [x9, #12] // NEXT flag
    strh w11, [x9, #14] // next descriptor1
    str x23, [x9, #16]
    str w10, [x9, #24]
    mov w11, #2
    strh w11, [x9, #28] // WRITE flag
    // Both available slots name descriptor0 (demand-zero RAM).
virtqueue_prepare:
    mov x4, #0
virtqueue_fill:
    eor w5, w21, w4
    strb w5, [x22, x4]
    add x4, x4, #1
    cmp x4, #PAYLOAD_LENGTH
    b.ne virtqueue_fill
    stlrh w21, [x24] // transfer ownership of descriptors and input payload
virtqueue_wait:
    ldarh w3, [x25]
    cmp w3, w21
    b.ne virtqueue_wait
    sub x9, x21, #1
    and x9, x9, #1 // used ring slot = (sequence-1) modulo queue size2
    add x10, x20, #VQ_USED + 4
    ldr x11, [x10, x9, lsl #3]
    mov x12, #PAYLOAD_LENGTH
    lsl x12, x12, #32 // used.id=0, used.len=64
    cmp x11, x12
    b.ne failure
    mov x4, #0
virtqueue_check:
    ldrb w5, [x23, x4]
    eor w6, w21, w4
    eor w6, w6, #255
    and w6, w6, #255
    cmp w5, w6
    b.ne failure
    add x4, x4, #1
    cmp x4, #PAYLOAD_LENGTH
    b.ne virtqueue_check
    cmp x21, x1
    b.eq success
    add x21, x21, #1
    b virtqueue_prepare

.bss
.balign 4096 // root translation table, demand-zero RAM supplies unused entries
table: .skip 4096
