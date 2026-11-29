// Independent macOS/HVF contract check for the backing replacement used by
// host_ram: stable VA, released residency, preserved neighbors, fresh CPU reads.
#include <Hypervisor/Hypervisor.h>
#include <assert.h>
#include <stdint.h>
#include <sys/mman.h>
#include <unistd.h>

static uint64_t guest_read(hv_vcpu_t cpu, hv_vcpu_exit_t *exit, uint64_t code_gpa,
                           uint64_t data_gpa) {
    assert(hv_vcpu_set_reg(cpu, HV_REG_PC, code_gpa) == HV_SUCCESS);
    assert(hv_vcpu_set_reg(cpu, HV_REG_X1, data_gpa) == HV_SUCCESS);
    assert(hv_vcpu_run(cpu) == HV_SUCCESS);
    const uint64_t ec_shift = 26; // ESR_EL2.EC[31:26]
    const uint64_t hvc_aarch64 = 0x16;
    assert(exit->reason == HV_EXIT_REASON_EXCEPTION);
    assert((exit->exception.syndrome >> ec_shift) == hvc_aarch64);
    uint64_t value = 0;
    assert(hv_vcpu_get_reg(cpu, HV_REG_X0, &value) == HV_SUCCESS);
    return value;
}

int main(void) {
    const size_t page = (size_t)getpagesize();
    const size_t bytes = 4 * page; // code, left neighbor, balloon, right neighbor
    const uint64_t ram_gpa = 0x40000000;
    const size_t target = 2 * page;
    const hv_memory_flags_t access = HV_MEMORY_READ | HV_MEMORY_WRITE | HV_MEMORY_EXEC;
    uint8_t *ram = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_ANON | MAP_PRIVATE, -1, 0);
    assert(ram != MAP_FAILED);
    // Independent raw guest instructions; no production decoder/encoder used.
    ((uint32_t *)ram)[0] = 0xf9400020; // LDR X0, [X1], unsigned immediate offset=0
    ((uint32_t *)ram)[1] = 0xd4000002; // HVC #0, stops the fixture vCPU
    ram[page] = 11;
    *(uint64_t *)(ram + target) = 22;
    ram[3 * page] = 33;
    assert(hv_vm_create(NULL) == HV_SUCCESS);
    assert(hv_vm_map(ram, ram_gpa, bytes, access) == HV_SUCCESS);
    hv_vcpu_t cpu;
    hv_vcpu_exit_t *exit;
    assert(hv_vcpu_create(&cpu, &exit, NULL) == HV_SUCCESS);
    const uint64_t el1h = 5; // PSTATE.M[3:0] selects EL1 with SP_EL1
    const uint64_t daif_masked = 15 << 6; // PSTATE.DAIF[9:6]; no guest interrupt handlers
    assert(hv_vcpu_set_reg(cpu, HV_REG_CPSR, el1h | daif_masked) == HV_SUCCESS);
    // Arm ARM SCTLR_EL1 reset RES1 bits for the base Armv8-A profile. Leave
    // M[0], C[2], I[12] clear; fixture addresses are physical, without caches.
    const uint64_t sctlr_res1 = (1ULL << 11) | (1ULL << 20) | (1ULL << 22) |
                               (1ULL << 23) | (1ULL << 28) | (1ULL << 29);
    assert(hv_vcpu_set_sys_reg(cpu, HV_SYS_REG_SCTLR_EL1, sctlr_res1) == HV_SUCCESS);
    assert(guest_read(cpu, exit, ram_gpa, ram_gpa + target) == 22);

    // No vCPU runs while backing is replaced. HVF unmap must invalidate its
    // cached translation; the new anonymous mapping must not allocate on remap.
    assert(hv_vm_unmap(ram_gpa + target, page) == HV_SUCCESS);
    assert(mmap(ram + target, page, PROT_READ | PROT_WRITE,
                MAP_ANON | MAP_PRIVATE | MAP_FIXED, -1, 0) == ram + target);
    char resident = 0;
    assert(mincore(ram + target, page, &resident) == 0);
    assert(!(resident & MINCORE_INCORE));
    assert(hv_vm_map(ram + target, ram_gpa + target, page, access) == HV_SUCCESS);
    assert(mincore(ram + target, page, &resident) == 0);
    assert(!(resident & MINCORE_INCORE));
    assert(ram[page] == 11 && ram[3 * page] == 33);
    assert(guest_read(cpu, exit, ram_gpa, ram_gpa + target) == 0);
    *(uint64_t *)(ram + target) = 44;
    assert(guest_read(cpu, exit, ram_gpa, ram_gpa + target) == 44);
    assert(hv_vcpu_destroy(cpu) == HV_SUCCESS);
    assert(hv_vm_unmap(ram_gpa, bytes) == HV_SUCCESS);
    assert(hv_vm_destroy() == HV_SUCCESS);
    assert(munmap(ram, bytes) == 0);
    return 0;
}
