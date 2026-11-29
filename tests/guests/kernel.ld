/* Guest physical layout. ELF p_flags: 5=PF_R|PF_X, 6=PF_R|PF_W.
 * Code starts 512 KiB into RAM, above the first 64 KiB DTB reservation.
 * Page boundaries are 4 KiB so code/data can receive separate permissions. */
ENTRY(_start)
PHDRS { code PT_LOAD FLAGS(5); user PT_LOAD FLAGS(5); data PT_LOAD FLAGS(6); }
SECTIONS {
 . = 0x40080000;
 .text : { *(.text._start) *(EXCLUDE_FILE (*kernel_user*.o) .text .text.*) } :code
 .rodata : { *(EXCLUDE_FILE (*kernel_user*.o) .rodata .rodata.*) } :code
 ASSERT(. <= 0x400c0000, "kernel overlaps user code")
 . = 0x400c0000;
 .user_text : { KEEP(*kernel_user*.o(.text .text.*)) } :user
 .user_rodata : { *kernel_user*.o(.rodata .rodata.*) } :user
 ASSERT(SIZEOF(.user_text) > 0 && . <= 0x400c1000, "user text must occupy one page")
 /* Keep data below the six page-table pages starting at 0x40100000. */
 . = 0x400d0000;
 .data : { *(.data .data.*) } :data
 .bss : { *(.bss .bss.* COMMON) } :data
 ASSERT(. <= 0x40100000, "data overlaps page tables")
 /DISCARD/ : { *(.comment) *(.note.*) *(.eh_frame*) }
}
