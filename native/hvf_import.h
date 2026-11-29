#include <Hypervisor/Hypervisor.h>
#include <mach/mach_time.h>

// Bindgen cannot import Apple's ext_vector_type(16); adapt only the vector ABI.
hv_return_t skopjemu_hvf_get_vector(hv_vcpu_t cpu, uint32_t reg, uint8_t bytes[16]);
hv_return_t skopjemu_hvf_set_vector(hv_vcpu_t cpu, uint32_t reg, const uint8_t bytes[16]);
