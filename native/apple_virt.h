#ifndef SKOPJEMU_APPLE_VIRT_H
#define SKOPJEMU_APPLE_VIRT_H
#include <stdint.h>

// Main-thread only: VZ callbacks run inside sk_vz_pump and enqueue events; they never enter Yugolang.
// Descriptor arguments are duplicated; the caller retains ownership of the originals.
// Failures copy a NUL-terminated, possibly truncated UTF-8 reason into the supplied error buffer.
enum { SK_VZ_OK = 0, SK_VZ_FAILED = -1 };
// Bounded copies only; not VZ limits. Event text is diagnostic, never parsed.
enum { SK_VZ_MESSAGE_CAPACITY = 512 };

typedef struct sk_vz_host_limits {
    int32_t supported; // +[VZVirtualMachine isSupported]: hardware and OS support
    uint32_t minimum_cpus;
    uint32_t maximum_cpus;
    uint64_t minimum_memory_bytes;
    uint64_t maximum_memory_bytes;
} sk_vz_host_limits;
void sk_vz_host_limits_get(sk_vz_host_limits *limits);
int32_t sk_vz_live_optical_supported(void);

enum {
    SK_VZ_DISK_VIRTIO = 0, // VZVirtioBlockDeviceConfiguration
    SK_VZ_DISK_USB = 1,    // VZUSBMassStorageDeviceConfiguration (macOS 13)
    SK_VZ_DISK_NVME = 2    // VZNVMExpressControllerDeviceConfiguration (macOS 14)
};
enum {
    SK_VZ_GRAPHICS_VIRTIO = 0, // VZVirtioGraphicsDeviceConfiguration, one scanout
    SK_VZ_GRAPHICS_MAC = 1     // VZMacGraphicsDeviceConfiguration, one display
};
enum {
    SK_VZ_INPUT_USB = 0, // USB keyboard plus absolute screen-coordinate pointer
    SK_VZ_INPUT_MAC = 1  // Mac keyboard (macOS 14) plus Mac trackpad
};
void *sk_vz_configuration_create(void);
void sk_vz_configuration_release(void *configuration);
int32_t sk_vz_configuration_set_resources(void *configuration, uint32_t cpus, uint64_t memory_bytes);
// initrd may be NULL.
int32_t sk_vz_configuration_set_linux_boot(void *configuration, const char *kernel, const char *initrd,
                                           const char *command_line, char *error, int32_t capacity);
int32_t sk_vz_configuration_set_efi_boot(void *configuration, const char *variable_store, char *error, int32_t capacity);
int32_t sk_vz_configuration_set_macos_boot(void *configuration);
// A generic-platform identifier is VZGenericMachineIdentifier.dataRepresentation.
int32_t sk_vz_configuration_set_generic_platform(void *configuration, const uint8_t *identifier, int32_t identifier_bytes,
                                                 char *error, int32_t capacity);
int32_t sk_vz_configuration_set_macos_platform(void *configuration, const uint8_t *hardware_model, int32_t model_bytes,
                                               const uint8_t *machine_identifier, int32_t identifier_bytes,
                                               const char *auxiliary_storage, char *error, int32_t capacity);
int32_t sk_vz_configuration_add_disk_image(void *configuration, const char *path, int32_t read_only, int32_t bus,
                                           char *error, int32_t capacity);
int32_t sk_vz_configuration_empty_optical(void *configuration);
// url accepts NBD URIs such as nbd+unix:///export?socket=/path.
int32_t sk_vz_configuration_add_disk_nbd(void *configuration, const char *url, int32_t read_only, int32_t bus,
                                         int32_t timeout_seconds, int32_t device, char *error, int32_t capacity);
// Stream socket carrying the guest's virtio console (Linux hvc0).
int32_t sk_vz_configuration_add_serial(void *configuration, int32_t descriptor, char *error, int32_t capacity);
// Named virtio-console port (for example com.redhat.spice.0) over a stream socket.
int32_t sk_vz_configuration_add_console_port(void *configuration, const char *name, int32_t descriptor,
                                             char *error, int32_t capacity);
// Connected datagram socket: one Ethernet frame per datagram, without FCS.
int32_t sk_vz_configuration_add_network_descriptor(void *configuration, int32_t descriptor, const uint8_t *mac,
                                                   char *error, int32_t capacity);
int32_t sk_vz_configuration_add_network_nat(void *configuration, const uint8_t *mac, char *error, int32_t capacity);
int32_t sk_vz_configuration_add_share(void *configuration, const char *tag, const char *path, int32_t read_only,
                                      char *error, int32_t capacity);
// macOS guests mount VZVirtioFileSystemDeviceConfiguration.macOSGuestAutomountTag
// as /Volumes/My Shared Files/NAME.
int32_t sk_vz_configuration_add_automount_share(void *configuration, const char *name, const char *path, int32_t read_only,
                                                char *error, int32_t capacity);
int32_t sk_vz_configuration_add_entropy(void *configuration);
int32_t sk_vz_configuration_add_graphics(void *configuration, int32_t kind, int32_t width, int32_t height,
                                         int32_t pixels_per_inch);
int32_t sk_vz_configuration_add_input(void *configuration, int32_t kind);
// Assemble and validate. With save_restore nonzero, also require
// -[VZVirtualMachineConfiguration validateSaveRestoreSupportWithError:].
int32_t sk_vz_configuration_validate(void *configuration, int32_t save_restore, char *error, int32_t capacity);

// Fresh identifiers; return the byte count written, or SK_VZ_FAILED.
int32_t sk_vz_generic_identifier_create(uint8_t *identifier, int32_t capacity);
int32_t sk_vz_efi_variable_store_create(const char *path, char *error, int32_t capacity);

void *sk_vz_machine_create(void *configuration, char *error, int32_t capacity);
void sk_vz_machine_release(void *machine);
uint32_t sk_vz_machine_instance(void *machine);
// Asynchronous; completion arrives as an event. SK_VZ_FAILED means VZ refused
// the request immediately (for example canPause is false).
int32_t sk_vz_machine_start(void *machine);
// A NULL path detaches the managed read-only installer image.
int32_t sk_vz_machine_change_optical(void *machine, const char *path, char *error, int32_t capacity);
int32_t sk_vz_machine_pause(void *machine);
int32_t sk_vz_machine_resume(void *machine);
int32_t sk_vz_machine_stop(void *machine);
int32_t sk_vz_machine_save(void *machine, const char *path);
int32_t sk_vz_machine_restore(void *machine, const char *path);
// Synchronous: asks the guest to stop (Linux sees a power-key press).
int32_t sk_vz_machine_request_stop(void *machine, char *error, int32_t capacity);
enum {
    SK_VZ_STATE_STOPPED = 0, SK_VZ_STATE_RUNNING = 1, SK_VZ_STATE_PAUSED = 2, SK_VZ_STATE_ERROR = 3,
    SK_VZ_STATE_STARTING = 4, SK_VZ_STATE_PAUSING = 5, SK_VZ_STATE_RESUMING = 6, SK_VZ_STATE_STOPPING = 7,
    SK_VZ_STATE_SAVING = 8, SK_VZ_STATE_RESTORING = 9
}; // VZVirtualMachineState values
int32_t sk_vz_machine_state(void *machine);

enum {
    SK_VZ_EVENT_STARTED = 1,
    SK_VZ_EVENT_START_FAILED = 2,
    SK_VZ_EVENT_PAUSED = 3,
    SK_VZ_EVENT_PAUSE_FAILED = 4,
    SK_VZ_EVENT_RESUMED = 5,
    SK_VZ_EVENT_RESUME_FAILED = 6,
    SK_VZ_EVENT_STOPPED = 7,            // host stop completed
    SK_VZ_EVENT_STOP_FAILED = 8,
    SK_VZ_EVENT_GUEST_STOPPED = 9,      // guest powered off
    SK_VZ_EVENT_STOPPED_WITH_ERROR = 10, // VZ stopped the VM after an internal error
    SK_VZ_EVENT_SAVED = 11,
    SK_VZ_EVENT_SAVE_FAILED = 12,
    SK_VZ_EVENT_RESTORED = 13,          // restored VM is paused
    SK_VZ_EVENT_RESTORE_FAILED = 14,
    SK_VZ_EVENT_WINDOW_CLOSE = 15,
    SK_VZ_EVENT_CLIPBOARD_COPY = 16,
    SK_VZ_EVENT_CLIPBOARD_PASTE = 17,
    SK_VZ_EVENT_DISPLAY_RESIZED = 18,   // first = width, second = height in pixels
    SK_VZ_EVENT_NETWORK_DISCONNECTED = 19,
    SK_VZ_EVENT_DISK_CONNECTED = 20,    // device = caller's NBD device number
    SK_VZ_EVENT_DISK_FAILED = 21,
    SK_VZ_EVENT_RESTORE_IMAGE_LOADED = 22,
    SK_VZ_EVENT_RESTORE_IMAGE_FAILED = 23,
    SK_VZ_EVENT_INSTALLED = 24,
    SK_VZ_EVENT_INSTALL_FAILED = 25,
    SK_VZ_EVENT_OVERFLOW = 26,          // older events were discarded
    SK_VZ_EVENT_OPTICAL_CHANGED = 27,
    SK_VZ_EVENT_OPTICAL_FAILED = 28
};
typedef struct sk_vz_event {
    int32_t kind;
    uint32_t instance; // machine instance; zero for window and installer events
    int32_t device;
    int32_t reserved;
    int64_t first;
    int64_t second;
} sk_vz_event;
// Returns 1 and fills event/message when an event was pending, otherwise 0.
int32_t sk_vz_next_event(sk_vz_event *event, char *message, int32_t capacity);
// Run main-queue work and, once a window exists, at most 64 AppKit events,
// without intentionally waiting.
void sk_vz_pump(void);

enum {
    SK_VZ_SCALING_NONE = 0, // pinned: one guest pixel per host backing pixel
    SK_VZ_SCALING_FIT = 1   // explicit opt-in: resizable, VZ scales the image
};
// width and height are the guest display's configured extent in pixels.
void *sk_vz_window_open(int32_t scaling, int32_t width, int32_t height, const char *title,
                        char *error, int32_t capacity);
void sk_vz_window_close(void *window);
// NULL detaches the view. A restarted machine replaces the previous one.
void sk_vz_window_attach(void *window, void *machine);
void sk_vz_window_clipboard_state(void *window, int32_t copy, int32_t paste);
void *sk_vz_window_controls(void *window);

int32_t sk_vz_mac_machine_identifier_create(uint8_t *identifier, int32_t capacity);
// Loads the IPSW asynchronously; RESTORE_IMAGE_LOADED/FAILED follows.
int32_t sk_vz_restore_image_load(const char *path, char *error, int32_t capacity);
typedef struct sk_vz_macos_requirements {
    uint32_t minimum_cpus;
    uint64_t minimum_memory_bytes;
    int32_t supported; // hardware model is supported on this host
} sk_vz_macos_requirements;
// Valid after RESTORE_IMAGE_LOADED. Returns the hardware model's byte count.
int32_t sk_vz_restore_image_requirements(sk_vz_macos_requirements *requirements, uint8_t *hardware_model,
                                         int32_t capacity, char *error, int32_t capacity_error);
int32_t sk_vz_mac_auxiliary_storage_create(const char *path, const uint8_t *hardware_model, int32_t model_bytes,
                                           char *error, int32_t capacity);
// Starts VZMacOSInstaller on a stopped macOS machine; INSTALLED/FAILED follows.
int32_t sk_vz_macos_install(void *machine, const char *ipsw, char *error, int32_t capacity);
// Installer progress in parts per million, or SK_VZ_FAILED without an installer.
int32_t sk_vz_macos_install_progress(void);
#endif
