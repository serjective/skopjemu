// Independent reproduction of the former unsupported ISV=0 paired-MMIO exit.
// GICD_CTLR and GICD_TYPER are adjacent readable 32-bit device registers.
// No TPM, firmware, Windows image or guest page tables are needed to trigger it.
.equ GICD_BASE, 0x08000000 // virt board's guest physical distributor base
.section .text.start,"ax"
.global _start
_start:
    mov x10, #GICD_BASE
    ldp w1, w8, [x10]     // two 32-bit reads; ESR_EL2.ISV is zero on this host
unexpected_resume:
    wfi                   // supported pair reaches here and parks until timeout
    b unexpected_resume
