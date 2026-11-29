/* Standalone process VAs, unrelated to the Arm virt board's physical RAM. */
ENTRY(_start)
PHDRS { text PT_LOAD FLAGS(5); data PT_LOAD FLAGS(6); }
SECTIONS {
    . = 0x10000; /* 64-KiB aligned executable test entry. */
    .text : { *(.text.start) *(.text*) *(.rodata*) } :text
    . = ALIGN(0x10000); /* Separate writable data permissions. */
    .data : { *(.data*) } :data
    .bss : { *(.bss*) *(COMMON) } :data
    /DISCARD/ : { *(.comment) *(.note*) *(.eh_frame*) }
}
