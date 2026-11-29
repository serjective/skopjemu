// Independent Armv8-A stage-1 fixture. Four 4-KiB tables below the ELF image;
// low devices use Device-nGnRnE, RAM uses inner-shareable Normal WB memory.
// The L3 alias is warmed by every CPU, then remapped using break-before-make
// and broadcast VAAE1IS. This tests native atomics and cross-CPU TLB maintenance.
.equ TABLE_L0, 0x40010000
.equ TABLE_L1, (TABLE_L0 + 0x1000)
.equ TABLE_L2, (TABLE_L1 + 0x1000)
.equ TABLE_L3, (TABLE_L2 + 0x1000)
.equ TABLE_BYTES, (4 * 4096)
.equ DESC_TABLE_OR_PAGE, 3 // Valid[0], table/page[1]
.equ DESC_BLOCK, 1 // L1 block: Valid[0], bit1 clear
.equ DESC_AF, (1 << 10) // software-managed Access Flag
.equ DESC_NORMAL, (1 << 2) // AttrIndx[4:2]=1 -> MAIR Attr1=0xff (Normal WB)
.equ DESC_INNER_SHAREABLE, (3 << 8) // SH[9:8]=0b11
.equ NORMAL_FLAGS, (DESC_AF | DESC_NORMAL | DESC_INNER_SHAREABLE)
.equ RAM_BASE, 0x40000000 // identity-mapped 1-GiB block at L1 index1
.equ ALIAS_VA, 0x80000000 // L1 index2, L2/L3 index0; a single 4-KiB page
.equ PAGE_A_PA, 0x40200000 // separate backed pages beyond the ELF image
.equ PAGE_B_PA, (PAGE_A_PA + 4096)
.equ TCR_T0SZ, 16 // 48-bit low VA range, L0 first, 4-KiB granule (TG0=0)
.equ TCR_WALK_INNER_WB, (1 << 8) // IRGN0[9:8]=01, WB read/write allocate
.equ TCR_WALK_OUTER_WB, (1 << 10) // ORGN0[11:10]=01
.equ TCR_WALK_SHAREABLE, (3 << 12) // SH0[13:12]=11, inner-shareable
.equ TCR_DISABLE_HIGH, (1 << 23) // EPD1=1; no TTBR1 walks, IPS=0 (32-bit PA)
.equ SCTLR_TRANSLATION, (1 << 0) // M enables stage-1 translation
.equ SCTLR_DATA_CACHE, (1 << 2) // C enables Normal-memory data caching
.equ SCTLR_INSTRUCTION_CACHE, (1 << 12) // I enables instruction caching
.equ ATOMIC_INCREMENTS, 128 // per CPU per publication round

build_memory_tables:
    mov x0, #TABLE_L0
    mov x1, #(TABLE_BYTES / 16) // STP clears two 8-byte entries per iteration
zero_tables:
    stp xzr, xzr, [x0], #16
    subs x1, x1, #1
    b.ne zero_tables
    mov x0, #TABLE_L0
    ldr x1, =(TABLE_L1 | DESC_TABLE_OR_PAGE)
    str x1, [x0]
    ldr x0, =TABLE_L1
    mov x1, #(DESC_AF | DESC_BLOCK) // Attr0=Device, privileged RW, execute allowed
    str x1, [x0]
    ldr x1, =(RAM_BASE | NORMAL_FLAGS | DESC_BLOCK)
    str x1, [x0, #8]
    ldr x1, =(TABLE_L2 | DESC_TABLE_OR_PAGE)
    str x1, [x0, #16]
    ldr x0, =TABLE_L2
    ldr x1, =(TABLE_L3 | DESC_TABLE_OR_PAGE)
    str x1, [x0]
    ldr x0, =TABLE_L3
    ldr x1, =(PAGE_A_PA | NORMAL_FLAGS | DESC_TABLE_OR_PAGE)
    str x1, [x0]
    dsb sy // publish initialized tables before enabling walks or starting peers
    ret

enable_memory_translation:
    mov x0, #0xff00 // MAIR Attr0=0x00 Device-nGnRnE; Attr1=0xff Normal WB
    msr MAIR_EL1, x0
    ldr x0, =(TCR_T0SZ | TCR_WALK_INNER_WB | TCR_WALK_OUTER_WB | TCR_WALK_SHAREABLE | TCR_DISABLE_HIGH)
    msr TCR_EL1, x0
    mov x0, #TABLE_L0
    msr TTBR0_EL1, x0
    dsb sy
    tlbi vmalle1
    dsb sy
    isb
    mrs x0, SCTLR_EL1
    orr x0, x0, #SCTLR_TRANSLATION
    orr x0, x0, #SCTLR_DATA_CACHE
    orr x0, x0, #SCTLR_INSTRUCTION_CACHE
    msr SCTLR_EL1, x0 // preserve the backend's architectural RES1 reset bits
    isb
    ret

// Caller has completed the first barrier: every peer has warmed the old alias
// and finished its atomic increments. Peers stay in the next barrier until
// CPU0 publishes the new mapping. x20 is the expected publication generation.
remap_alias:
    adr x0, atomic_count
    ldar x1, [x0]
    mov x2, #(CPU_COUNT * ATOMIC_INCREMENTS)
    mul x2, x2, x20
    cmp x1, x2
    b.ne fail
    and x0, x20, #1
    mov x1, #PAGE_A_PA
    add x1, x1, x0, lsl #12 // alternate physical backing to detect stale TLB entries
    str x20, [x1]
    ldr x0, =TABLE_L3
    str xzr, [x0] // break: invalidate the existing leaf descriptor
    dsb ishst
    mov x2, #(ALIAS_VA >> 12) // VAAE1IS takes VA[55:12], all ASIDs, inner-shareable
    tlbi vaae1is, x2
    dsb ish
    mov x2, #(NORMAL_FLAGS | DESC_TABLE_OR_PAGE)
    orr x1, x1, x2
    str x1, [x0] // make: publish the replacement descriptor after invalidation completes
    dsb ishst
    isb
    ret
