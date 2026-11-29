.equ CPU_COUNT, 4 // initiator plus three SGI participants
.equ MEMORY_TEST, 1 // cached Normal RAM, exclusive accesses and broadcast TLBI
.include "smp_rendezvous.inc"
