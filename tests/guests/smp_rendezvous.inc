// Independent multi-phase rendezvous: one SGI enters each secondary handler,
// then all CPUs publish/check shared data through repeated acquire/release
// barriers. No emulator constants, Windows code, or PMU are required. YIELD is
// only an architectural hint; peers must get native run time.
.include "common.inc"
.equ GICD_BASE, 0x08000000 // v2 board distributor guest physical address
.equ GICR_BASE, 0x080a0000 // first redistributor guest physical address
.equ UART_BASE, 0x09000000 // PL011 guest physical address; DR is at offset zero
.equ GICR_STRIDE_SHIFT, 17 // 128 KiB per redistributor
.equ GICR_SGI_FRAME, 0x10000 // private interrupt registers in the second 64-KiB frame
.equ GICR_WAKER, 0x14 // redistributor power-management register offset
.equ GICR_SLEEP_BITS, ((1 << 1) | (1 << 2)) // ProcessorSleep, ChildrenAsleep
.equ GIC_IGROUPR0, 0x80 // bit n selects Group 1 for private interrupt n
.equ GIC_ISENABLER0, 0x100 // bit n enables private interrupt n
.equ SGI_ID, 2 // fixture-owned software interrupt, in the architectural SGI range 0..15
.equ ROUNDS, 64 // two barriers per round: publish, then finish checking
.equ MAXIMUM_CPUS, 4 // fixture storage, independent of production limits
.equ SLOT_SHIFT, 3 // naturally aligned 64-bit per-CPU publication slots
.equ PSCI_FAST32, 0x8400 // upper half of standard SMC32 fast-call function IDs
.equ PSCI_FAST64, 0xc400 // upper half of standard SMC64 fast-call function IDs

.section .text.start,"ax"
.global _start
_start:
    uart_init
    adr x0, vectors
    msr VBAR_EL1, x0
    isb
.ifdef MEMORY_TEST
    bl build_memory_tables
    bl enable_memory_translation
.endif
    mov x19, #0 // logical CPU index, preserved by the barrier helper
    mov x9, #GICD_BASE
    mov w0, #2 // GICD_CTLR.EnableGrp1; this board fixes DS and ARE
    str w0, [x9]
    mov x20, #1
start_secondary:
    mov w0, #3 // PSCI CPU_ON64(target, entry, context)
    movk w0, #PSCI_FAST64, lsl #16
    mov x1, x20
    adr x2, secondary
    mov x3, x20
    smc #0
    cbnz x0, fail
    add x20, x20, #1
    cmp x20, #CPU_COUNT
    b.ne start_secondary
    adr x9, ready
    mov x20, #1
wait_ready:
    add x0, x9, x20, lsl #SLOT_SHIFT
    ldar x1, [x0]
    cbz x1, wait_ready
    add x20, x20, #1
    cmp x20, #CPU_COUNT
    b.ne wait_ready
.ifdef LIFECYCLE_TEST
    emit 80 // P: all four CPUs have started, ready for lifecycle stress
.endif
    mrs x22, cntfrq_el0
    isb
    mrs x21, cntvct_el0 // measure SGI dispatch through final handler completion
    mov x0, #((1 << CPU_COUNT) - 2) // TargetList excludes the initiator
    movk x0, #(SGI_ID << 8), lsl #16 // SGI1R.INTID[27:24]
    msr ICC_SGI1R_EL1, x0
    b participate

secondary:
    mov x19, x0 // CPU_ON context must match the actual affinity
.ifdef MEMORY_TEST
    bl enable_memory_translation
.endif
    mrs x1, MPIDR_EL1
    and x1, x1, #255 // Aff0; other MPIDR fields are not logical CPU indices
    cmp x1, x19
    b.ne fail
    mov x9, #GICR_BASE
    add x9, x9, x19, lsl #GICR_STRIDE_SHIFT
    ldr w0, [x9, #GICR_WAKER]
    tst w0, #GICR_SLEEP_BITS // PSCI must already have completed the wake handshake
    b.ne fail
    add x9, x9, #GICR_SGI_FRAME
    mov w0, #(1 << SGI_ID)
    str w0, [x9, #GIC_IGROUPR0]
    str w0, [x9, #GIC_ISENABLER0]
    mov x0, #255 // permit every implemented interrupt priority
    msr ICC_PMR_EL1, x0
    mov x0, #1
    msr ICC_IGRPEN1_EL1, x0
    adr x0, vectors
    msr VBAR_EL1, x0
    isb
    adr x0, ready
    add x0, x0, x19, lsl #SLOT_SHIFT
    mov x1, #1
    stlr x1, [x0]
    msr DAIFClr, #2 // permit IRQ entry; no timer or other interrupt is enabled
idle:
    wfi
    b idle
handler:
    mrs x0, ICC_IAR1_EL1
    cmp x0, #SGI_ID
    b.ne fail
    // The handler never returns to idle. It uses no stack or FP/SIMD state.
participate:
    mov x20, #1 // publication generation, one-based for the zeroed BSS slots
    mov w24, #0 // per-CPU barrier generation; bounded acceptance cannot wrap u32
round:
    adr x0, values
    add x0, x0, x19, lsl #SLOT_SHIFT
    stlr x20, [x0]
.ifdef MEMORY_TEST
    adr x0, atomic_count
    mov x25, #ATOMIC_INCREMENTS
increment_atomic:
    ldaxr x1, [x0]
    add x1, x1, #1
    stlxr w2, x1, [x0]
    cbnz w2, increment_atomic
    subs x25, x25, #1
    b.ne increment_atomic
    ldr x0, =ALIAS_VA
    ldr x1, [x0] // warm this CPU's old translation before CPU0 replaces it
.endif
    bl barrier
.ifdef MEMORY_TEST
    cbnz x19, wait_mapping
    bl remap_alias
wait_mapping:
    bl barrier // release/acquire publication of the completed broadcast TLBI
    isb
    ldr x0, =ALIAS_VA
    ldr x1, [x0]
    cmp x1, x20
    b.ne fail
.endif
    adr x9, values
    mov x23, #0
check_values:
    add x0, x9, x23, lsl #SLOT_SHIFT
    ldar x1, [x0]
    cmp x1, x20
    b.ne fail
    add x23, x23, #1
    cmp x23, #CPU_COUNT
    b.ne check_values
    // No CPU may overwrite its slot before every peer finishes checking it.
    bl barrier
    add x20, x20, #1
.ifdef LIFECYCLE_TEST
    b round // all CPUs remain active until the host pauses, resets or stops them
.else
    cmp x20, #(ROUNDS + 1)
    b.ne round
.endif
    cbz x19, finish_primary
    mov x0, #SGI_ID
    msr ICC_EOIR1_EL1, x0
    adr x0, finished
    add x0, x0, x19, lsl #SLOT_SHIFT
    mov x1, #1
    stlr x1, [x0]
    mov w0, #2 // PSCI CPU_OFF must not return
    movk w0, #PSCI_FAST32, lsl #16
    smc #0
    b fail

// Accept later generations: a peer may already be entering the next barrier.
// Single-writer slots avoid exclusive accesses to MMU-off Device memory, which fault on this HVF host.
barrier:
    add w24, w24, #1
    adr x3, generations
    add x0, x3, x19, lsl #SLOT_SHIFT
    stlr w24, [x0]
    mov x2, #0
next_peer:
    add x0, x3, x2, lsl #SLOT_SHIFT
wait_peer:
    ldar w1, [x0]
    cmp w1, w24
    b.hs peer_arrived
    yield // no WFE: this deliberately exercises peers spinning inside an ISR
    b wait_peer
peer_arrived:
    add x2, x2, #1
    cmp x2, #CPU_COUNT
    b.ne next_peer
    ret

finish_primary:
    adr x9, finished
    mov x20, #1
wait_finished:
    add x0, x9, x20, lsl #SLOT_SHIFT
    ldar x1, [x0]
    cbz x1, wait_finished
    add x20, x20, #1
    cmp x20, #CPU_COUNT
    b.ne wait_finished
    isb
    mrs x0, cntvct_el0
    sub x21, x0, x21
.ifdef MEMORY_TEST
    emit 77 // ASCII M: cached Normal memory, atomics and broadcast TLBI
.else
    emit 82 // ASCII R: MMU-off publication barriers
.endif
    emit (48 + CPU_COUNT)
    emit 32
    mov x0, x21
    bl hex64
    emit 32
    mov x0, x22
    bl hex64
    emit 32
    mov x0, x24
    bl hex64
    emit 10
    off
.ifdef MEMORY_TEST
.include "smp_memory.inc"
.endif
hex64:
    mov x1, #60 // start at the high nibble of a 64-bit counter value
hex_digit:
    lsr x2, x0, x1
    and x2, x2, #15
    cmp x2, #10
    add x3, x2, #48 // decimal ASCII digit
    add x2, x2, #87 // 'a' minus ten for hexadecimal digits 10..15
    csel x2, x3, x2, lo
    strb w2, [x10]
    subs x1, x1, #4
    b.ge hex_digit
    ret
fail:
    mov x10, #UART_BASE // PL011 diagnostic path is valid on any CPU
    emit 70 // F: startup, SGI identity, or publication invariant failed
    emit 10
    off
sync_failure:
    mov x10, #UART_BASE
    emit 69 // E: print the architectural exception, then its faulting guest PC
    emit 32
    mrs x0, ESR_EL1
    bl hex64
    emit 32
    mrs x0, ELR_EL1
    bl hex64
    emit 10
    off
.balign 2048 // VBAR alignment; current-EL SPx IRQ entry is at offset 0x280
vectors:
    .space 0x200 // current-EL SPx synchronous exception
    b sync_failure
    .space 0x280 - 0x204
    b handler
    .space 0x800 - 0x284
.section .bss,"aw",%nobits
.balign 64 // keep the generation/publication arrays independently aligned
generations: .space MAXIMUM_CPUS * 8
.balign 64
ready: .space MAXIMUM_CPUS * 8
.balign 64
values: .space MAXIMUM_CPUS * 8
.balign 64
finished: .space MAXIMUM_CPUS * 8
.ifdef MEMORY_TEST
.balign 64
atomic_count: .space 8 // naturally aligned 64-bit shared exclusive-access target
.endif
