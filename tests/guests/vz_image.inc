// VZ loads an uncompressed arm64 Image at a 2-MiB boundary plus text_offset.
// Position-independent probes ignore placement; Apple's PSCI conduit is HVC.
 .macro vz_image_header entry
 b \entry
 .word 0
 .quad 0                        // text_offset from the 2 MiB-aligned RAM base
 .quad 65536                    // image_size, including zero-filled space
 .quad 10                       // flags: little endian, 4 KiB pages, any base
 .quad 0, 0, 0                  // reserved header words
 .word 0x644d5241               // little-endian "ARM\x64" Image magic
 .word 0                        // no PE/COFF header
 .endm
 .macro psci_hvc function_low
 mov w0, #\function_low
 movk w0, #0x8400, lsl #16      // PSCI 0.2 SMC32 function range 0x8400_00xx
 hvc #0
 .endm
