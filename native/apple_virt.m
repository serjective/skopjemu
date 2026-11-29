#import <AppKit/AppKit.h>
#import <Virtualization/Virtualization.h>
#include <fcntl.h>
#include <math.h>
#include <string.h>
#include <unistd.h>
#include "apple_virt.h"
#import "window_controls_objc.h"

static void copy_text(NSString *text, char *output, int32_t capacity) {
    if (!output || capacity <= 0) return;
    const char *bytes = text.UTF8String ?: "";
    size_t limit = (size_t)capacity - 1;
    size_t count = strnlen(bytes, limit);
    // Never split a UTF-8 sequence: drop continuation bytes (10xxxxxx) and the
    // lead byte before them when the cut would leave an incomplete character.
    if (count == limit && bytes[count] != 0) {
        while (count > 0 && ((unsigned char)bytes[count] & 0xC0) == 0x80) --count;
    }
    memcpy(output, bytes, count);
    output[count] = 0;
}
static int32_t fail(char *error, int32_t capacity, NSString *reason) {
    copy_text(reason, error, capacity);
    return SK_VZ_FAILED;
}
static NSString *describe(NSError *error) {
    if (!error) return @"unknown Virtualization.framework error";
    NSString *reason = error.localizedFailureReason;
    return reason.length ? [NSString stringWithFormat:@"%@ (%@)", error.localizedDescription, reason] :
        error.localizedDescription;
}
static NSString *exception_text(NSException *exception) {
    return [NSString stringWithFormat:@"Virtualization.framework raised %@: %@", exception.name, exception.reason];
}
static NSURL *file_url(const char *path) {
    return path ? [NSURL fileURLWithPath:@(path) isDirectory:NO] : nil;
}

@interface SKVZEvent : NSObject {
@public
    sk_vz_event value;
}
@property(nonatomic, copy) NSString *message;
@end
@implementation SKVZEvent
@end
// Bounded queue. VZ outcomes are rare and the Yugolang loop drains every
// iteration; overflow keeps the newest events and reports one OVERFLOW event.
static const NSUInteger event_capacity = 256;
static NSMutableArray<SKVZEvent *> *event_queue;
static BOOL event_overflow;
static void post(int32_t kind, uint32_t instance, int32_t device, int64_t first, int64_t second, NSString *message) {
    if (!event_queue) event_queue = [NSMutableArray array];
    if (event_queue.count >= event_capacity) {
        [event_queue removeObjectAtIndex:0];
        event_overflow = YES;
    }
    SKVZEvent *event = [SKVZEvent new];
    event->value = (sk_vz_event){.kind = kind, .instance = instance, .device = device, .first = first, .second = second};
    event.message = message ?: @"";
    [event_queue addObject:event];
}
int32_t sk_vz_next_event(sk_vz_event *event, char *message, int32_t capacity) {
    if (!event || ![NSThread isMainThread]) return 0;
    if (event_overflow) {
        event_overflow = NO;
        *event = (sk_vz_event){.kind = SK_VZ_EVENT_OVERFLOW};
        copy_text(@"Virtualization.framework event queue overflowed", message, capacity);
        return 1;
    }
    if (!event_queue.count) return 0;
    SKVZEvent *next = event_queue.firstObject;
    [event_queue removeObjectAtIndex:0];
    *event = next->value;
    copy_text(next.message, message, capacity);
    return 1;
}

void sk_vz_host_limits_get(sk_vz_host_limits *limits) {
    if (!limits) return;
    @autoreleasepool {
        limits->supported = VZVirtualMachine.isSupported ? 1 : 0;
        limits->minimum_cpus = (uint32_t)VZVirtualMachineConfiguration.minimumAllowedCPUCount;
        limits->maximum_cpus = (uint32_t)VZVirtualMachineConfiguration.maximumAllowedCPUCount;
        limits->minimum_memory_bytes = VZVirtualMachineConfiguration.minimumAllowedMemorySize;
        limits->maximum_memory_bytes = VZVirtualMachineConfiguration.maximumAllowedMemorySize;
    }
}

@interface SKVZConfiguration : NSObject
@property(nonatomic, strong) VZVirtualMachineConfiguration *configuration;
@property(nonatomic, strong) NSMutableArray *storage;
@property(nonatomic, strong) NSMutableArray *serial;
@property(nonatomic, strong) NSMutableArray<VZVirtioConsolePortConfiguration *> *ports;
@property(nonatomic, strong) NSMutableArray *network;
@property(nonatomic, strong) NSMutableArray *shares;
@property(nonatomic, strong) NSMutableArray *graphics;
@property(nonatomic, strong) NSMutableArray *keyboards;
@property(nonatomic, strong) NSMutableArray *pointing;
@property(nonatomic, strong) NSMutableArray *entropy;
// NBD attachments and the caller's device numbers, for connection events.
@property(nonatomic, strong) NSMutableArray<VZNetworkBlockDeviceStorageDeviceAttachment *> *nbd;
@property(nonatomic, strong) NSMutableArray<NSNumber *> *nbdDevices;
@property(nonatomic) BOOL usb;
@property(nonatomic, strong) VZUSBMassStorageDeviceConfiguration *optical;
@end
@implementation SKVZConfiguration
@end
static SKVZConfiguration *configuration_object(void *configuration) {
    return configuration ? (__bridge SKVZConfiguration *)configuration : nil;
}
void *sk_vz_configuration_create(void) {
    if (![NSThread isMainThread]) return NULL;
    @autoreleasepool {
        SKVZConfiguration *object = [SKVZConfiguration new];
        object.configuration = [[VZVirtualMachineConfiguration alloc] init];
        object.storage = [NSMutableArray array];
        object.serial = [NSMutableArray array];
        object.ports = [NSMutableArray array];
        object.network = [NSMutableArray array];
        object.shares = [NSMutableArray array];
        object.graphics = [NSMutableArray array];
        object.keyboards = [NSMutableArray array];
        object.pointing = [NSMutableArray array];
        object.entropy = [NSMutableArray array];
        object.nbd = [NSMutableArray array];
        object.nbdDevices = [NSMutableArray array];
        return (__bridge_retained void *)object;
    }
}
void sk_vz_configuration_release(void *configuration) {
    if (!configuration) return;
    @autoreleasepool {
        SKVZConfiguration *object = (__bridge_transfer SKVZConfiguration *)configuration;
        (void)object;
    }
}
int32_t sk_vz_configuration_set_resources(void *configuration, uint32_t cpus, uint64_t memory_bytes) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return SK_VZ_FAILED;
    object.configuration.CPUCount = cpus;
    object.configuration.memorySize = memory_bytes;
    return SK_VZ_OK;
}
int32_t sk_vz_configuration_set_linux_boot(void *configuration, const char *kernel, const char *initrd,
                                           const char *command_line, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !kernel || !command_line || ![NSThread isMainThread]) return fail(error, capacity, @"invalid Linux boot arguments");
    @autoreleasepool {
        @try {
            VZLinuxBootLoader *loader = [[VZLinuxBootLoader alloc] initWithKernelURL:file_url(kernel)];
            if (initrd) loader.initialRamdiskURL = file_url(initrd);
            loader.commandLine = @(command_line);
            object.configuration.bootLoader = loader;
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_configuration_set_efi_boot(void *configuration, const char *variable_store, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !variable_store || ![NSThread isMainThread]) return fail(error, capacity, @"invalid EFI boot arguments");
    @autoreleasepool {
        @try {
            VZEFIBootLoader *loader = [[VZEFIBootLoader alloc] init];
            loader.variableStore = [[VZEFIVariableStore alloc] initWithURL:file_url(variable_store)];
            object.configuration.bootLoader = loader;
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_configuration_set_macos_boot(void *configuration) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return SK_VZ_FAILED;
    object.configuration.bootLoader = [[VZMacOSBootLoader alloc] init];
    return SK_VZ_OK;
}
int32_t sk_vz_configuration_set_generic_platform(void *configuration, const uint8_t *identifier, int32_t identifier_bytes,
                                                 char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !identifier || identifier_bytes <= 0 || ![NSThread isMainThread])
        return fail(error, capacity, @"invalid generic machine identifier");
    @autoreleasepool {
        NSData *data = [NSData dataWithBytes:identifier length:(NSUInteger)identifier_bytes];
        VZGenericMachineIdentifier *machine = [[VZGenericMachineIdentifier alloc] initWithDataRepresentation:data];
        if (!machine) return fail(error, capacity, @"generic machine identifier data is not valid for this host");
        VZGenericPlatformConfiguration *platform = [[VZGenericPlatformConfiguration alloc] init];
        platform.machineIdentifier = machine;
        object.configuration.platform = platform;
        return SK_VZ_OK;
    }
}
int32_t sk_vz_configuration_set_macos_platform(void *configuration, const uint8_t *hardware_model, int32_t model_bytes,
                                               const uint8_t *machine_identifier, int32_t identifier_bytes,
                                               const char *auxiliary_storage, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !hardware_model || model_bytes <= 0 || !machine_identifier || identifier_bytes <= 0 ||
        !auxiliary_storage || ![NSThread isMainThread]) return fail(error, capacity, @"invalid macOS platform arguments");
    @autoreleasepool {
        @try {
            VZMacHardwareModel *model = [[VZMacHardwareModel alloc] initWithDataRepresentation:
                [NSData dataWithBytes:hardware_model length:(NSUInteger)model_bytes]];
            if (!model) return fail(error, capacity, @"macOS hardware model data is not valid");
            if (!model.isSupported) return fail(error, capacity, @"this host does not support the bundle's macOS hardware model");
            VZMacMachineIdentifier *machine = [[VZMacMachineIdentifier alloc] initWithDataRepresentation:
                [NSData dataWithBytes:machine_identifier length:(NSUInteger)identifier_bytes]];
            if (!machine) return fail(error, capacity, @"macOS machine identifier data is not valid");
            VZMacPlatformConfiguration *platform = [[VZMacPlatformConfiguration alloc] init];
            platform.hardwareModel = model;
            platform.machineIdentifier = machine;
            platform.auxiliaryStorage = [[VZMacAuxiliaryStorage alloc] initWithURL:file_url(auxiliary_storage)];
            object.configuration.platform = platform;
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
static VZStorageDeviceConfiguration *storage_device(VZStorageDeviceAttachment *attachment, int32_t bus) {
    if (bus == SK_VZ_DISK_USB) return [[VZUSBMassStorageDeviceConfiguration alloc] initWithAttachment:attachment];
    if (bus == SK_VZ_DISK_NVME) return [[VZNVMExpressControllerDeviceConfiguration alloc] initWithAttachment:attachment];
    if (bus == SK_VZ_DISK_VIRTIO) return [[VZVirtioBlockDeviceConfiguration alloc] initWithAttachment:attachment];
    return nil;
}
int32_t sk_vz_live_optical_supported(void) {
    if (@available(macOS 15.0, *)) return 1;
    return 0;
}
int32_t sk_vz_configuration_empty_optical(void *configuration) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread] || !sk_vz_live_optical_supported()) return SK_VZ_FAILED;
    object.usb = YES;
    return SK_VZ_OK;
}
int32_t sk_vz_configuration_add_disk_image(void *configuration, const char *path, int32_t read_only, int32_t bus,
                                           char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !path || ![NSThread isMainThread]) return fail(error, capacity, @"invalid disk image arguments");
    @autoreleasepool {
        @try {
            NSError *failure = nil;
            // Full synchronization: a guest flush reaches permanent storage
            // (VZDiskImageSynchronizationModeFull), matching Skopjemu's own
            // storage flush semantics. Host caching stays automatic.
            VZDiskImageStorageDeviceAttachment *attachment = [[VZDiskImageStorageDeviceAttachment alloc]
                initWithURL:file_url(path) readOnly:read_only != 0 cachingMode:VZDiskImageCachingModeAutomatic
                synchronizationMode:VZDiskImageSynchronizationModeFull error:&failure];
            if (!attachment) return fail(error, capacity, describe(failure));
            VZStorageDeviceConfiguration *device = storage_device(attachment, bus);
            if (!device) return fail(error, capacity, @"unknown disk bus");
            if (bus == SK_VZ_DISK_USB && sk_vz_live_optical_supported()) {
                object.usb = YES;
                object.optical = (VZUSBMassStorageDeviceConfiguration *)device;
                return SK_VZ_OK;
            }
            [object.storage addObject:device];
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_configuration_add_disk_nbd(void *configuration, const char *url, int32_t read_only, int32_t bus,
                                         int32_t timeout_seconds, int32_t device_number, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !url || timeout_seconds <= 0 || ![NSThread isMainThread]) return fail(error, capacity, @"invalid NBD disk arguments");
    @autoreleasepool {
        @try {
            NSURL *location = [NSURL URLWithString:@(url)];
            NSError *failure = nil;
            if (!location || ![VZNetworkBlockDeviceStorageDeviceAttachment validateURL:location error:&failure])
                return fail(error, capacity, failure ? describe(failure) : @"invalid NBD URL");
            VZNetworkBlockDeviceStorageDeviceAttachment *attachment = [[VZNetworkBlockDeviceStorageDeviceAttachment alloc]
                initWithURL:location timeout:timeout_seconds forcedReadOnly:read_only != 0
                synchronizationMode:VZDiskSynchronizationModeFull error:&failure];
            if (!attachment) return fail(error, capacity, describe(failure));
            VZStorageDeviceConfiguration *device = storage_device(attachment, bus);
            if (!device) return fail(error, capacity, @"unknown disk bus");
            if (bus == SK_VZ_DISK_USB) object.usb = YES;
            [object.storage addObject:device];
            [object.nbd addObject:attachment];
            [object.nbdDevices addObject:@(device_number)];
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
// Each attachment owns a close-on-exec duplicate; the caller keeps its own
// descriptor so a restarted machine can attach again without new sockets.
static NSFileHandle *duplicate_handle(int32_t descriptor) {
    int copy = fcntl(descriptor, F_DUPFD_CLOEXEC, 0);
    if (copy < 0) return nil;
    return [[NSFileHandle alloc] initWithFileDescriptor:copy closeOnDealloc:YES];
}
int32_t sk_vz_configuration_add_serial(void *configuration, int32_t descriptor, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return fail(error, capacity, @"invalid serial arguments");
    @autoreleasepool {
        NSFileHandle *handle = duplicate_handle(descriptor);
        if (!handle) return fail(error, capacity, @"could not duplicate the serial socket");
        VZVirtioConsoleDeviceSerialPortConfiguration *serial = [[VZVirtioConsoleDeviceSerialPortConfiguration alloc] init];
        serial.attachment = [[VZFileHandleSerialPortAttachment alloc] initWithFileHandleForReading:handle fileHandleForWriting:handle];
        [object.serial addObject:serial];
        return SK_VZ_OK;
    }
}
int32_t sk_vz_configuration_add_console_port(void *configuration, const char *name, int32_t descriptor,
                                             char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !name || ![NSThread isMainThread]) return fail(error, capacity, @"invalid console port arguments");
    @autoreleasepool {
        NSFileHandle *handle = duplicate_handle(descriptor);
        if (!handle) return fail(error, capacity, @"could not duplicate the console port socket");
        VZVirtioConsolePortConfiguration *port = [[VZVirtioConsolePortConfiguration alloc] init];
        port.name = @(name);
        port.attachment = [[VZFileHandleSerialPortAttachment alloc] initWithFileHandleForReading:handle fileHandleForWriting:handle];
        [object.ports addObject:port];
        return SK_VZ_OK;
    }
}
static VZMACAddress *mac_address(const uint8_t *mac) {
    ether_addr_t address;
    memcpy(address.octet, mac, sizeof address.octet);
    return [[VZMACAddress alloc] initWithEthernetAddress:address];
}
int32_t sk_vz_configuration_add_network_descriptor(void *configuration, int32_t descriptor, const uint8_t *mac,
                                                   char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !mac || ![NSThread isMainThread]) return fail(error, capacity, @"invalid network arguments");
    @autoreleasepool {
        NSFileHandle *handle = duplicate_handle(descriptor);
        if (!handle) return fail(error, capacity, @"could not duplicate the network socket");
        VZVirtioNetworkDeviceConfiguration *device = [[VZVirtioNetworkDeviceConfiguration alloc] init];
        device.attachment = [[VZFileHandleNetworkDeviceAttachment alloc] initWithFileHandle:handle];
        device.MACAddress = mac_address(mac);
        [object.network addObject:device];
        return SK_VZ_OK;
    }
}
int32_t sk_vz_configuration_add_network_nat(void *configuration, const uint8_t *mac, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !mac || ![NSThread isMainThread]) return fail(error, capacity, @"invalid network arguments");
    @autoreleasepool {
        VZVirtioNetworkDeviceConfiguration *device = [[VZVirtioNetworkDeviceConfiguration alloc] init];
        device.attachment = [[VZNATNetworkDeviceAttachment alloc] init];
        device.MACAddress = mac_address(mac);
        [object.network addObject:device];
        return SK_VZ_OK;
    }
}
static int32_t add_share(SKVZConfiguration *object, NSString *tag, VZDirectoryShare *share, char *error, int32_t capacity) {
    NSError *failure = nil;
    if (![VZVirtioFileSystemDeviceConfiguration validateTag:tag error:&failure]) return fail(error, capacity, describe(failure));
    VZVirtioFileSystemDeviceConfiguration *device = [[VZVirtioFileSystemDeviceConfiguration alloc] initWithTag:tag];
    device.share = share;
    [object.shares addObject:device];
    return SK_VZ_OK;
}
int32_t sk_vz_configuration_add_share(void *configuration, const char *tag, const char *path, int32_t read_only,
                                      char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !tag || !path || ![NSThread isMainThread]) return fail(error, capacity, @"invalid share arguments");
    @autoreleasepool {
        @try {
            VZSharedDirectory *directory = [[VZSharedDirectory alloc] initWithURL:[NSURL fileURLWithPath:@(path) isDirectory:YES]
                                                                         readOnly:read_only != 0];
            return add_share(object, @(tag), [[VZSingleDirectoryShare alloc] initWithDirectory:directory], error, capacity);
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_configuration_add_automount_share(void *configuration, const char *name, const char *path, int32_t read_only,
                                                char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || !name || !path || ![NSThread isMainThread]) return fail(error, capacity, @"invalid share arguments");
    @autoreleasepool {
        @try {
            // One automount device per VM: append to an existing multi-directory share.
            NSString *tag = VZVirtioFileSystemDeviceConfiguration.macOSGuestAutomountTag;
            VZSharedDirectory *directory = [[VZSharedDirectory alloc] initWithURL:[NSURL fileURLWithPath:@(path) isDirectory:YES]
                                                                         readOnly:read_only != 0];
            for (VZVirtioFileSystemDeviceConfiguration *device in object.shares) {
                if ([device.tag isEqualToString:tag] && [device.share isKindOfClass:VZMultipleDirectoryShare.class]) {
                    VZMultipleDirectoryShare *existing = (VZMultipleDirectoryShare *)device.share;
                    NSMutableDictionary *directories = [existing.directories mutableCopy];
                    directories[@(name)] = directory;
                    device.share = [[VZMultipleDirectoryShare alloc] initWithDirectories:directories];
                    return SK_VZ_OK;
                }
            }
            return add_share(object, tag, [[VZMultipleDirectoryShare alloc] initWithDirectories:@{@(name): directory}], error, capacity);
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_configuration_add_entropy(void *configuration) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return SK_VZ_FAILED;
    [object.entropy addObject:[[VZVirtioEntropyDeviceConfiguration alloc] init]];
    return SK_VZ_OK;
}
int32_t sk_vz_configuration_add_graphics(void *configuration, int32_t kind, int32_t width, int32_t height,
                                         int32_t pixels_per_inch) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || width <= 0 || height <= 0 || ![NSThread isMainThread]) return SK_VZ_FAILED;
    @autoreleasepool {
        if (kind == SK_VZ_GRAPHICS_VIRTIO) {
            VZVirtioGraphicsDeviceConfiguration *device = [[VZVirtioGraphicsDeviceConfiguration alloc] init];
            device.scanouts = @[[[VZVirtioGraphicsScanoutConfiguration alloc] initWithWidthInPixels:width heightInPixels:height]];
            [object.graphics addObject:device];
            return SK_VZ_OK;
        }
        if (kind == SK_VZ_GRAPHICS_MAC && pixels_per_inch > 0) {
            VZMacGraphicsDeviceConfiguration *device = [[VZMacGraphicsDeviceConfiguration alloc] init];
            device.displays = @[[[VZMacGraphicsDisplayConfiguration alloc] initWithWidthInPixels:width heightInPixels:height
                                                                                  pixelsPerInch:pixels_per_inch]];
            [object.graphics addObject:device];
            return SK_VZ_OK;
        }
        return SK_VZ_FAILED;
    }
}
int32_t sk_vz_configuration_add_input(void *configuration, int32_t kind) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return SK_VZ_FAILED;
    @autoreleasepool {
        if (kind == SK_VZ_INPUT_USB) {
            [object.keyboards addObject:[[VZUSBKeyboardConfiguration alloc] init]];
            [object.pointing addObject:[[VZUSBScreenCoordinatePointingDeviceConfiguration alloc] init]];
            return SK_VZ_OK;
        }
        if (kind == SK_VZ_INPUT_MAC) {
            [object.keyboards addObject:[[VZMacKeyboardConfiguration alloc] init]];
            [object.pointing addObject:[[VZMacTrackpadConfiguration alloc] init]];
            return SK_VZ_OK;
        }
        return SK_VZ_FAILED;
    }
}
int32_t sk_vz_configuration_validate(void *configuration, int32_t save_restore, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) return fail(error, capacity, @"invalid configuration");
    @autoreleasepool {
        @try {
            VZVirtualMachineConfiguration *c = object.configuration;
            c.storageDevices = object.storage;
            c.serialPorts = object.serial;
            if (object.ports.count) {
                VZVirtioConsoleDeviceConfiguration *console = [[VZVirtioConsoleDeviceConfiguration alloc] init];
                for (NSUInteger index = 0; index < object.ports.count; ++index) console.ports[index] = object.ports[index];
                c.consoleDevices = @[console];
            } else {
                c.consoleDevices = @[];
            }
            c.networkDevices = object.network;
            c.directorySharingDevices = object.shares;
            c.graphicsDevices = object.graphics;
            c.keyboards = object.keyboards;
            c.pointingDevices = object.pointing;
            c.entropyDevices = object.entropy;
            // USB mass storage needs an xHCI controller in the configuration.
            if (@available(macOS 15.0, *)) {
                if (object.usb) {
                    VZXHCIControllerConfiguration *controller = [[VZXHCIControllerConfiguration alloc] init];
                    if (object.optical) controller.usbDevices = @[object.optical];
                    c.usbControllers = @[controller];
                } else c.usbControllers = @[];
            }
            NSError *failure = nil;
            if (![c validateWithError:&failure]) return fail(error, capacity, describe(failure));
            if (save_restore && ![c validateSaveRestoreSupportWithError:&failure]) return fail(error, capacity, describe(failure));
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
static int32_t copy_data(NSData *data, uint8_t *output, int32_t capacity) {
    if (!data || !output || capacity < 0 || data.length > (NSUInteger)capacity) return SK_VZ_FAILED;
    memcpy(output, data.bytes, data.length);
    return (int32_t)data.length;
}
int32_t sk_vz_generic_identifier_create(uint8_t *identifier, int32_t capacity) {
    if (![NSThread isMainThread]) return SK_VZ_FAILED;
    @autoreleasepool {
        return copy_data([[VZGenericMachineIdentifier alloc] init].dataRepresentation, identifier, capacity);
    }
}
int32_t sk_vz_mac_machine_identifier_create(uint8_t *identifier, int32_t capacity) {
    if (![NSThread isMainThread]) return SK_VZ_FAILED;
    @autoreleasepool {
        return copy_data([[VZMacMachineIdentifier alloc] init].dataRepresentation, identifier, capacity);
    }
}
int32_t sk_vz_efi_variable_store_create(const char *path, char *error, int32_t capacity) {
    if (!path || ![NSThread isMainThread]) return fail(error, capacity, @"invalid EFI variable store path");
    @autoreleasepool {
        @try {
            NSError *failure = nil;
            // No AllowOverwrite option: an existing file is an error.
            VZEFIVariableStore *store = [[VZEFIVariableStore alloc] initCreatingVariableStoreAtURL:file_url(path)
                                                                                          options:0 error:&failure];
            return store ? SK_VZ_OK : fail(error, capacity, describe(failure));
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}

@class SKVZWindow;
@interface SKVZWindow : NSObject <NSWindowDelegate, NSApplicationDelegate, NSMenuItemValidation>
- (void)guestResized:(CGSize)pixels;
@end

static uint32_t next_instance = 1;
@interface SKVZMachine : NSObject <VZVirtualMachineDelegate, VZNetworkBlockDeviceStorageDeviceAttachmentDelegate,
                                   VZGraphicsDisplayObserver>
@property(nonatomic, strong) VZVirtualMachine *machine;
@property(nonatomic) uint32_t instance;
@property(nonatomic, strong) NSArray<VZNetworkBlockDeviceStorageDeviceAttachment *> *nbd;
@property(nonatomic, strong) NSArray<NSNumber *> *nbdDevices;
@property(nonatomic, strong) VZGraphicsDisplay *display;
@property(nonatomic, weak) SKVZWindow *window;
@end
@implementation SKVZMachine
- (void)guestDidStopVirtualMachine:(VZVirtualMachine *)virtualMachine {
    (void)virtualMachine;
    post(SK_VZ_EVENT_GUEST_STOPPED, self.instance, 0, 0, 0, @"guest stopped the virtual machine");
}
- (void)virtualMachine:(VZVirtualMachine *)virtualMachine didStopWithError:(NSError *)error {
    (void)virtualMachine;
    post(SK_VZ_EVENT_STOPPED_WITH_ERROR, self.instance, 0, 0, 0, describe(error));
}
- (void)virtualMachine:(VZVirtualMachine *)virtualMachine networkDevice:(VZNetworkDevice *)networkDevice
    attachmentWasDisconnectedWithError:(NSError *)error {
    // The adapter's position in -[VZVirtualMachine networkDevices], which
    // lists the devices in configuration order (VZVirtualMachineConfiguration
    // networkDevices); -1 if VZ reports a device it did not list.
    NSUInteger index = [virtualMachine.networkDevices indexOfObjectIdenticalTo:networkDevice];
    int32_t device = index == NSNotFound ? -1 : (int32_t)index;
    post(SK_VZ_EVENT_NETWORK_DISCONNECTED, self.instance, device, 0, 0, describe(error));
}
- (int32_t)deviceFor:(VZNetworkBlockDeviceStorageDeviceAttachment *)attachment {
    NSUInteger index = [self.nbd indexOfObjectIdenticalTo:attachment];
    return index == NSNotFound ? -1 : self.nbdDevices[index].intValue;
}
- (void)attachmentWasConnected:(VZNetworkBlockDeviceStorageDeviceAttachment *)attachment {
    post(SK_VZ_EVENT_DISK_CONNECTED, self.instance, [self deviceFor:attachment], 0, 0, @"NBD client connected");
}
- (void)attachment:(VZNetworkBlockDeviceStorageDeviceAttachment *)attachment didEncounterError:(NSError *)error {
    post(SK_VZ_EVENT_DISK_FAILED, self.instance, [self deviceFor:attachment], 0, 0, describe(error));
}
- (void)displayDidBeginReconfiguration:(VZGraphicsDisplay *)display {
    (void)display;
}
- (void)displayDidEndReconfiguration:(VZGraphicsDisplay *)display {
    CGSize pixels = display.sizeInPixels;
    post(SK_VZ_EVENT_DISPLAY_RESIZED, self.instance, 0, (int64_t)pixels.width, (int64_t)pixels.height, @"");
    [self.window guestResized:pixels];
}
@end
static SKVZMachine *machine_object(void *machine) {
    return machine ? (__bridge SKVZMachine *)machine : nil;
}
void *sk_vz_machine_create(void *configuration, char *error, int32_t capacity) {
    SKVZConfiguration *object = configuration_object(configuration);
    if (!object || ![NSThread isMainThread]) {
        fail(error, capacity, @"invalid machine arguments");
        return NULL;
    }
    @autoreleasepool {
        @try {
            SKVZMachine *machine = [SKVZMachine new];
            // initWithConfiguration: uses the main queue. Every VZ call and
            // callback is then serialized with this thread's sk_vz_pump.
            machine.machine = [[VZVirtualMachine alloc] initWithConfiguration:object.configuration];
            machine.instance = next_instance++;
            machine.machine.delegate = machine;
            machine.nbd = [object.nbd copy];
            machine.nbdDevices = [object.nbdDevices copy];
            for (VZNetworkBlockDeviceStorageDeviceAttachment *attachment in machine.nbd) attachment.delegate = machine;
            VZGraphicsDevice *graphics = machine.machine.graphicsDevices.firstObject;
            machine.display = graphics.displays.firstObject;
            [machine.display addObserver:machine];
            return (__bridge_retained void *)machine;
        } @catch (NSException *exception) {
            fail(error, capacity, exception_text(exception));
            return NULL;
        }
    }
}
void sk_vz_machine_release(void *machine) {
    if (!machine) return;
    @autoreleasepool {
        SKVZMachine *object = (__bridge_transfer SKVZMachine *)machine;
        [object.display removeObserver:object];
        for (VZNetworkBlockDeviceStorageDeviceAttachment *attachment in object.nbd) attachment.delegate = nil;
        object.machine.delegate = nil;
    }
}
uint32_t sk_vz_machine_instance(void *machine) {
    SKVZMachine *object = machine_object(machine);
    return object ? object.instance : 0;
}
// Completion handlers capture the instance number, not the machine owner, so
// a released machine never outlives Yugolang's handle through a block.
typedef void (^completion_block)(NSError *);
static completion_block completion(uint32_t instance, int32_t success, int32_t failure) {
    return ^(NSError *error) {
        if (error) post(failure, instance, 0, 0, 0, describe(error));
        else post(success, instance, 0, 0, 0, @"");
    };
}
int32_t sk_vz_machine_change_optical(void *machine, const char *path, char *error, int32_t capacity) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread] || object.machine.state != VZVirtualMachineStateRunning)
        return fail(error, capacity, @"the VM is not running");
    if (@available(macOS 15.0, *)) {
        @try {
            VZUSBController *controller = object.machine.usbControllers.firstObject;
            if (!controller) return fail(error, capacity, @"the VM has no configured installer slot");
            VZUSBMassStorageDevice *current = nil;
            for (id<VZUSBDevice> device in controller.usbDevices) {
                if ([device isKindOfClass:VZUSBMassStorageDevice.class]) { current = (VZUSBMassStorageDevice *)device; break; }
            }
            completion_block callback = completion(object.instance, SK_VZ_EVENT_OPTICAL_CHANGED, SK_VZ_EVENT_OPTICAL_FAILED);
            if (!path) {
                if (!current) return fail(error, capacity, @"the installer slot is empty");
                [controller detachDevice:current completionHandler:callback];
                return SK_VZ_OK;
            }
            if (current) return fail(error, capacity, @"eject the current installer image first");
            NSError *failure = nil;
            VZDiskImageStorageDeviceAttachment *attachment = [[VZDiskImageStorageDeviceAttachment alloc]
                initWithURL:file_url(path) readOnly:YES error:&failure];
            if (!attachment) return fail(error, capacity, describe(failure));
            VZUSBMassStorageDeviceConfiguration *configuration = [[VZUSBMassStorageDeviceConfiguration alloc] initWithAttachment:attachment];
            VZUSBMassStorageDevice *device = [[VZUSBMassStorageDevice alloc] initWithConfiguration:configuration];
            [controller attachDevice:device completionHandler:callback];
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
    return fail(error, capacity, @"live installer media requires macOS 15 or later");
}
int32_t sk_vz_machine_start(void *machine) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread] || !object.machine.canStart) return SK_VZ_FAILED;
    [object.machine startWithCompletionHandler:completion(object.instance, SK_VZ_EVENT_STARTED, SK_VZ_EVENT_START_FAILED)];
    return SK_VZ_OK;
}
int32_t sk_vz_machine_pause(void *machine) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread] || !object.machine.canPause) return SK_VZ_FAILED;
    [object.machine pauseWithCompletionHandler:completion(object.instance, SK_VZ_EVENT_PAUSED, SK_VZ_EVENT_PAUSE_FAILED)];
    return SK_VZ_OK;
}
int32_t sk_vz_machine_resume(void *machine) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread] || !object.machine.canResume) return SK_VZ_FAILED;
    [object.machine resumeWithCompletionHandler:completion(object.instance, SK_VZ_EVENT_RESUMED, SK_VZ_EVENT_RESUME_FAILED)];
    return SK_VZ_OK;
}
int32_t sk_vz_machine_stop(void *machine) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread] || !object.machine.canStop) return SK_VZ_FAILED;
    [object.machine stopWithCompletionHandler:completion(object.instance, SK_VZ_EVENT_STOPPED, SK_VZ_EVENT_STOP_FAILED)];
    return SK_VZ_OK;
}
int32_t sk_vz_machine_save(void *machine, const char *path) {
    SKVZMachine *object = machine_object(machine);
    if (!object || !path || ![NSThread isMainThread] || object.machine.state != VZVirtualMachineStatePaused) return SK_VZ_FAILED;
    @try {
        [object.machine saveMachineStateToURL:file_url(path)
                            completionHandler:completion(object.instance, SK_VZ_EVENT_SAVED, SK_VZ_EVENT_SAVE_FAILED)];
        return SK_VZ_OK;
    } @catch (NSException *exception) {
        post(SK_VZ_EVENT_SAVE_FAILED, object.instance, 0, 0, 0, exception_text(exception));
        return SK_VZ_OK;
    }
}
int32_t sk_vz_machine_restore(void *machine, const char *path) {
    SKVZMachine *object = machine_object(machine);
    if (!object || !path || ![NSThread isMainThread] || object.machine.state != VZVirtualMachineStateStopped) return SK_VZ_FAILED;
    @try {
        [object.machine restoreMachineStateFromURL:file_url(path)
                                 completionHandler:completion(object.instance, SK_VZ_EVENT_RESTORED, SK_VZ_EVENT_RESTORE_FAILED)];
        return SK_VZ_OK;
    } @catch (NSException *exception) {
        post(SK_VZ_EVENT_RESTORE_FAILED, object.instance, 0, 0, 0, exception_text(exception));
        return SK_VZ_OK;
    }
}
int32_t sk_vz_machine_request_stop(void *machine, char *error, int32_t capacity) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread]) return fail(error, capacity, @"invalid machine");
    NSError *failure = nil;
    if (![object.machine requestStopWithError:&failure]) return fail(error, capacity, describe(failure));
    return SK_VZ_OK;
}
int32_t sk_vz_machine_state(void *machine) {
    SKVZMachine *object = machine_object(machine);
    if (!object || ![NSThread isMainThread]) return SK_VZ_STATE_ERROR;
    return (int32_t)object.machine.state;
}

// Keep the title bar reachable when placing a large pinned window.
static const CGFloat windowScreenMarginPoints = 8;
static NSRect visiblePinnedWindowFrame(NSWindow *window, NSRect frame) {
    NSScreen *screen = window.screen ?: NSScreen.mainScreen;
    if (!screen) return frame;
    NSRect available = NSInsetRect(screen.visibleFrame, windowScreenMarginPoints, windowScreenMarginPoints);
    // Translate, never shrink: overflow is preferable to implicit scaling.
    frame.origin.x = fmax(NSMinX(available), fmin(frame.origin.x, NSMaxX(available) - frame.size.width));
    frame.origin.y = fmin(NSMaxY(available) - frame.size.height, fmax(frame.origin.y, NSMinY(available)));
    return frame;
}
@interface SKVZPinnedWindow : NSWindow
@property(nonatomic) BOOL scalingAllowed;
@end
@implementation SKVZPinnedWindow
- (NSRect)constrainFrameRect:(NSRect)frame toScreen:(NSScreen *)screen {
    NSRect constrained = [super constrainFrameRect:frame toScreen:screen];
    if (!self.scalingAllowed) {
        // NSWindow shrinks oversized frames to the screen; keep every guest
        // pixel instead and anchor the top edge so the title bar stays visible.
        constrained.origin.y = NSMaxY(constrained) - frame.size.height;
        constrained.size = frame.size;
    }
    return constrained;
}
@end
// Black container. In pinned mode the VZ view inside it has exactly the guest
// extent in backing pixels and stays anchored to the top-left corner; the
// container's whole-point rounding adds at most one backing pixel of black.
@interface SKVZContainer : NSView
@end
@implementation SKVZContainer
- (BOOL)isFlipped {
    return YES;
}
@end
static BOOL application_started;
@interface SKVZWindow ()
@property(nonatomic, strong) SKVZPinnedWindow *window;
@property(nonatomic, strong) SKVZContainer *container;
@property(nonatomic, strong) VZVirtualMachineView *view;
@property(nonatomic, strong) SKWindowControls *controls;
@property(nonatomic) int32_t scaling;
@property(nonatomic) CGSize guestPixels;
@property(nonatomic) BOOL copyEnabled;
@property(nonatomic) BOOL pasteEnabled;
@property(nonatomic) BOOL applyingPinnedSize;
@end
@implementation SKVZWindow
- (void)layoutView {
    if (self.controls.serialActive) return;
    if (self.scaling != SK_VZ_SCALING_NONE) {
        self.view.frame = self.container.bounds;
        return;
    }
    // convertSizeFromBacking: backing pixels to points for this window's scale.
    NSSize points = [self.container convertSizeFromBacking:self.guestPixels];
    self.view.frame = NSMakeRect(0, 0, points.width, points.height);
}
- (void)pinWindowToGuest {
    if (self.scaling != SK_VZ_SCALING_NONE || self.applyingPinnedSize || self.controls.serialActive) return;
    self.applyingPinnedSize = YES;
    NSSize contentSize = [self.container convertSizeFromBacking:self.guestPixels];
    // AppKit sizes top-level windows in whole points. Round outward so an odd
    // guest extent on a 2x display keeps every pixel; never stretch the image.
    contentSize.width = ceil(contentSize.width);
    contentSize.height = ceil(contentSize.height);
    self.window.contentMinSize = contentSize;
    self.window.contentMaxSize = contentSize;
    NSRect previous = self.window.frame;
    NSRect frame = [self.window frameRectForContentRect:(NSRect){NSZeroPoint, contentSize}];
    frame.origin = NSMakePoint(previous.origin.x, NSMaxY(previous) - frame.size.height);
    frame = visiblePinnedWindowFrame(self.window, frame);
    if (!NSEqualRects(previous, frame)) [self.window setFrame:frame display:YES];
    [self layoutView];
    self.applyingPinnedSize = NO;
}
- (void)guestResized:(CGSize)pixels {
    if (pixels.width <= 0 || pixels.height <= 0) return;
    self.guestPixels = pixels;
    [self pinWindowToGuest];
    [self layoutView];
}
- (void)windowDidResize:(NSNotification *)notification {
    (void)notification;
    if (self.scaling == SK_VZ_SCALING_NONE) [self pinWindowToGuest];
    else [self layoutView];
}
- (void)windowDidChangeBackingProperties:(NSNotification *)notification {
    (void)notification;
    [self pinWindowToGuest];
}
- (void)windowDidChangeScreen:(NSNotification *)notification {
    (void)notification;
    [self pinWindowToGuest];
}
- (BOOL)windowShouldClose:(NSWindow *)sender {
    (void)sender;
    // Yugolang stops the VM before it releases this window.
    post(SK_VZ_EVENT_WINDOW_CLOSE, 0, 0, 0, 0, @"window close requested");
    return NO;
}
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    (void)sender;
    post(SK_VZ_EVENT_WINDOW_CLOSE, 0, 0, 0, 0, @"quit requested");
    return NSTerminateCancel;
}
- (BOOL)validateMenuItem:(NSMenuItem *)item {
    if (item.action == @selector(copyFromGuest:)) return self.copyEnabled;
    if (item.action == @selector(pasteToGuest:)) return self.pasteEnabled;
    return YES;
}
- (void)copyFromGuest:(id)sender {
    (void)sender;
    if (self.copyEnabled) post(SK_VZ_EVENT_CLIPBOARD_COPY, 0, 0, 0, 0, @"");
}
- (void)pasteToGuest:(id)sender {
    (void)sender;
    if (self.pasteEnabled) post(SK_VZ_EVENT_CLIPBOARD_PASTE, 0, 0, 0, 0, @"");
}
@end
static SKVZWindow *window_object(void *window) {
    return window ? (__bridge SKVZWindow *)window : nil;
}
void *sk_vz_window_open(int32_t scaling, int32_t width, int32_t height, const char *title, char *error, int32_t capacity) {
    if (![NSThread isMainThread] || width <= 0 || height <= 0 ||
        (scaling != SK_VZ_SCALING_NONE && scaling != SK_VZ_SCALING_FIT)) {
        fail(error, capacity, @"invalid window arguments");
        return NULL;
    }
    @autoreleasepool {
        NSApplication *application = [NSApplication sharedApplication];
        [application setActivationPolicy:NSApplicationActivationPolicyRegular];
        SKVZWindow *owner = [SKVZWindow new];
        owner.scaling = scaling;
        owner.guestPixels = CGSizeMake(width, height);
        BOOL scalingAllowed = scaling != SK_VZ_SCALING_NONE;
        NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable;
        if (scalingAllowed) style |= NSWindowStyleMaskResizable;
        // Fit mode starts at one guest pixel per logical point, a host-geometry
        // choice that the user may resize; pinned mode resizes in pinWindowToGuest.
        owner.window = [[SKVZPinnedWindow alloc] initWithContentRect:NSMakeRect(0, 0, width, height)
            styleMask:style backing:NSBackingStoreBuffered defer:NO];
        if (!owner.window) {
            fail(error, capacity, @"could not create the guest window");
            return NULL;
        }
        owner.window.scalingAllowed = scalingAllowed;
        owner.window.releasedWhenClosed = NO;
        owner.window.title = title ? @(title) : @"Skopjemu — Apple Virtualization";
        owner.window.collectionBehavior = scalingAllowed ? NSWindowCollectionBehaviorFullScreenPrimary :
            NSWindowCollectionBehaviorFullScreenNone;
        if (!scalingAllowed) [owner.window standardWindowButton:NSWindowZoomButton].enabled = NO;
        owner.window.delegate = owner;
        owner.container = [[SKVZContainer alloc] initWithFrame:owner.window.contentView.bounds];
        owner.container.wantsLayer = YES;
        owner.container.layer.backgroundColor = NSColor.blackColor.CGColor;
        owner.container.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        owner.window.contentView = owner.container;
        owner.view = [[VZVirtualMachineView alloc] initWithFrame:owner.container.bounds];
        // Host shortcuts (Command-Q, Command-Tab) stay with the host.
        owner.view.capturesSystemKeys = NO;
        // Host window geometry must not change the guest display mode.
        owner.view.automaticallyReconfiguresDisplay = NO;
        [owner.container addSubview:owner.view];
        application.delegate = owner;
        NSMenu *menu = [NSMenu new];
        NSMenuItem *applicationItem = [NSMenuItem new];
        [menu addItem:applicationItem];
        NSMenu *commands = [NSMenu new];
        [commands addItemWithTitle:@"Quit Skopjemu" action:@selector(terminate:) keyEquivalent:@"q"];
        applicationItem.submenu = commands;
        NSMenuItem *editItem = [[NSMenuItem alloc] initWithTitle:@"Edit" action:NULL keyEquivalent:@""];
        NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
        // No shortcuts: ordinary Copy/Paste keys still belong to the guest.
        NSMenuItem *copy = [editMenu addItemWithTitle:@"Copy from Guest" action:@selector(copyFromGuest:) keyEquivalent:@""];
        copy.target = owner;
        NSMenuItem *paste = [editMenu addItemWithTitle:@"Paste to Guest" action:@selector(pasteToGuest:) keyEquivalent:@""];
        paste.target = owner;
        editItem.submenu = editMenu;
        [menu addItem:editItem];
        __weak SKVZWindow *weakOwner = owner;
        owner.controls = [[SKWindowControls alloc] initWithWindow:owner.window graphics:owner.container
            focus:owner.view menu:menu before:^{
                [weakOwner.window makeFirstResponder:nil];
            } after:^{
                [weakOwner pinWindowToGuest];
                [weakOwner layoutView];
            }];
        application.mainMenu = menu;
        // AppKit may ignore window controls until finishLaunching completes.
        if (!application_started) [application finishLaunching];
        application_started = YES;
        [owner.window center];
        [owner pinWindowToGuest];
        [owner layoutView];
        [owner.window makeKeyAndOrderFront:nil];
        [owner.window makeFirstResponder:owner.view];
        [application activateIgnoringOtherApps:YES];
        return (__bridge_retained void *)owner;
    }
}
void *sk_vz_window_controls(void *window) {
    return (__bridge void *)window_object(window).controls;
}
void sk_vz_window_close(void *window) {
    if (!window) return;
    @autoreleasepool {
        SKVZWindow *owner = (__bridge_transfer SKVZWindow *)window;
        owner.view.virtualMachine = nil;
        owner.window.delegate = nil;
        if (NSApp.delegate == owner) NSApp.delegate = nil;
        [owner.window orderOut:nil];
        [owner.window close];
    }
}
void sk_vz_window_attach(void *window, void *machine) {
    SKVZWindow *owner = window_object(window);
    if (!owner || ![NSThread isMainThread]) return;
    SKVZMachine *object = machine_object(machine);
    object.window = owner;
    owner.view.virtualMachine = object.machine;
    if (object.display) [owner guestResized:object.display.sizeInPixels];
}
void sk_vz_window_clipboard_state(void *window, int32_t copy, int32_t paste) {
    SKVZWindow *owner = window_object(window);
    if (!owner || ![NSThread isMainThread]) return;
    owner.copyEnabled = copy != 0;
    owner.pasteEnabled = paste != 0;
}

void sk_vz_pump(void) {
    if (![NSThread isMainThread]) return;
    @autoreleasepool {
        // Bound the work per call; the caller's loop polls again within 10 ms.
        const unsigned budget = 64;
        if (application_started) {
            for (unsigned index = 0; index < budget; ++index) {
                NSEvent *event = [NSApp nextEventMatchingMask:NSEventMaskAny untilDate:[NSDate distantPast]
                                                       inMode:NSDefaultRunLoopMode dequeue:YES];
                if (!event) break;
                [NSApp sendEvent:event];
            }
            [NSApp updateWindows];
        }
        // Main-queue blocks (VZ completions and delegates) run as run-loop
        // sources; a zero timeout returns once nothing more is ready.
        for (unsigned index = 0; index < budget; ++index) {
            if (CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0, true) != kCFRunLoopRunHandledSource) break;
        }
    }
}

static VZMacOSRestoreImage *restore_image;
static VZMacOSInstaller *installer;
int32_t sk_vz_restore_image_load(const char *path, char *error, int32_t capacity) {
    if (!path || ![NSThread isMainThread]) return fail(error, capacity, @"invalid restore image path");
    @autoreleasepool {
        restore_image = nil;
        // The completion handler runs on an arbitrary queue; hop to main so
        // the event queue stays single-threaded.
        [VZMacOSRestoreImage loadFileURL:file_url(path) completionHandler:^(VZMacOSRestoreImage *image, NSError *failure) {
            dispatch_async(dispatch_get_main_queue(), ^{
                restore_image = image;
                if (image) post(SK_VZ_EVENT_RESTORE_IMAGE_LOADED, 0, 0, 0, 0, image.buildVersion);
                else post(SK_VZ_EVENT_RESTORE_IMAGE_FAILED, 0, 0, 0, 0, describe(failure));
            });
        }];
        return SK_VZ_OK;
    }
}
int32_t sk_vz_restore_image_requirements(sk_vz_macos_requirements *requirements, uint8_t *hardware_model,
                                         int32_t capacity, char *error, int32_t capacity_error) {
    if (!requirements || ![NSThread isMainThread]) return fail(error, capacity_error, @"invalid requirements arguments");
    @autoreleasepool {
        if (!restore_image) return fail(error, capacity_error, @"no restore image is loaded");
        VZMacOSConfigurationRequirements *configuration = restore_image.mostFeaturefulSupportedConfiguration;
        if (!configuration) return fail(error, capacity_error, @"this host cannot run any configuration from the restore image");
        requirements->minimum_cpus = (uint32_t)configuration.minimumSupportedCPUCount;
        requirements->minimum_memory_bytes = configuration.minimumSupportedMemorySize;
        requirements->supported = configuration.hardwareModel.isSupported ? 1 : 0;
        int32_t count = copy_data(configuration.hardwareModel.dataRepresentation, hardware_model, capacity);
        if (count < 0) return fail(error, capacity_error, @"hardware model data exceeds the caller's buffer");
        return count;
    }
}
int32_t sk_vz_mac_auxiliary_storage_create(const char *path, const uint8_t *hardware_model, int32_t model_bytes,
                                           char *error, int32_t capacity) {
    if (!path || !hardware_model || model_bytes <= 0 || ![NSThread isMainThread])
        return fail(error, capacity, @"invalid auxiliary storage arguments");
    @autoreleasepool {
        @try {
            VZMacHardwareModel *model = [[VZMacHardwareModel alloc] initWithDataRepresentation:
                [NSData dataWithBytes:hardware_model length:(NSUInteger)model_bytes]];
            if (!model) return fail(error, capacity, @"hardware model data is not valid");
            NSError *failure = nil;
            // No AllowOverwrite option: an existing file is an error.
            VZMacAuxiliaryStorage *storage = [[VZMacAuxiliaryStorage alloc] initCreatingStorageAtURL:file_url(path)
                hardwareModel:model options:0 error:&failure];
            return storage ? SK_VZ_OK : fail(error, capacity, describe(failure));
        } @catch (NSException *exception) {
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_macos_install(void *machine, const char *ipsw, char *error, int32_t capacity) {
    SKVZMachine *object = machine_object(machine);
    if (!object || !ipsw || ![NSThread isMainThread]) return fail(error, capacity, @"invalid installer arguments");
    @autoreleasepool {
        @try {
            installer = [[VZMacOSInstaller alloc] initWithVirtualMachine:object.machine restoreImageURL:file_url(ipsw)];
            uint32_t instance = object.instance;
            [installer installWithCompletionHandler:^(NSError *failure) {
                if (failure) post(SK_VZ_EVENT_INSTALL_FAILED, instance, 0, 0, 0, describe(failure));
                else post(SK_VZ_EVENT_INSTALLED, instance, 0, 0, 0, @"");
            }];
            return SK_VZ_OK;
        } @catch (NSException *exception) {
            installer = nil;
            return fail(error, capacity, exception_text(exception));
        }
    }
}
int32_t sk_vz_macos_install_progress(void) {
    if (!installer || ![NSThread isMainThread]) return SK_VZ_FAILED;
    // Parts per million keep the value integral across the C boundary.
    const double parts_per_million = 1000000.0;
    return (int32_t)fmin(parts_per_million, fmax(0, floor(installer.progress.fractionCompleted * parts_per_million)));
}
