/* Guest physical layout. ELF p_flags: 5=PF_R|PF_X, 6=PF_R|PF_W.
 * Code starts 512 KiB into RAM, above the first 64 KiB DTB reservation.
 * Page boundaries are 4 KiB so code/data can receive separate permissions. */
ENTRY(_start)
PHDRS { code PT_LOAD FLAGS(5); data PT_LOAD FLAGS(6); }
SECTIONS {
 . = 0x40080000;
 .text : { *(.text.start) *(.text .text.*) } :code
 .rodata : { *(.rodata .rodata.*) } :code
 . = ALIGN(0x1000);
 .data : { *(.data .data.*) } :data
 .bss : { *(.bss .bss.* COMMON) } :data
 /DISCARD/ : { *(.comment) *(.eh_frame*) }
}
