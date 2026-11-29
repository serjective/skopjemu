.equ CPU_COUNT, 2 // initiator plus one SGI participant
.equ MEMORY_TEST, 1 // cached Normal RAM, exclusive accesses and broadcast TLBI
.include "smp_rendezvous.inc"
