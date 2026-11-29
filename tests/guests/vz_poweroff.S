.include "vz_image.inc"
.section .text.start,"ax"
.global _start
_start:
    vz_image_header poweroff
poweroff:
    psci_hvc 8                  // SYSTEM_OFF does not return on success
    b .
