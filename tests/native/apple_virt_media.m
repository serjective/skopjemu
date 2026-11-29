#import <Foundation/Foundation.h>
#include "apple_virt.h"
#include <assert.h>
#include <stdio.h>

static void wait_event(void *machine, int32_t expected) {
    uint32_t instance = sk_vz_machine_instance(machine);
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:10];
    sk_vz_event event = {0};
    char error[SK_VZ_MESSAGE_CAPACITY];
    while (deadline.timeIntervalSinceNow > 0) {
        sk_vz_pump();
        while (sk_vz_next_event(&event, error, sizeof(error))) {
            if (event.instance != instance) continue;
            if (event.kind == expected) return;
            fprintf(stderr, "VZ instance %u event %d while waiting for %d (%s)\n", instance, event.kind, expected, error);
            assert(event.kind != SK_VZ_EVENT_START_FAILED && event.kind != SK_VZ_EVENT_OPTICAL_FAILED &&
                event.kind != SK_VZ_EVENT_STOP_FAILED && event.kind != SK_VZ_EVENT_STOPPED_WITH_ERROR);
        }
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.005]];
    }
    fprintf(stderr, "VZ timed out while waiting for event %d\n", expected);
    assert(0);
}

static void *start(const char *kernel, const char *iso, BOOL empty) {
    char error[SK_VZ_MESSAGE_CAPACITY];
    void *configuration = sk_vz_configuration_create();
    assert(configuration);
    // The idle fixture needs only enough RAM to satisfy VZ's Linux minimum.
    const uint64_t memoryBytes = UINT64_C(384) * 1024 * 1024;
    assert(sk_vz_configuration_set_resources(configuration, 2, memoryBytes) == SK_VZ_OK);
    assert(sk_vz_configuration_set_linux_boot(configuration, kernel, NULL, "", error, sizeof(error)) == SK_VZ_OK);
    if (empty) assert(sk_vz_configuration_empty_optical(configuration) == SK_VZ_OK);
    if (iso) assert(sk_vz_configuration_add_disk_image(configuration, iso, 1, SK_VZ_DISK_USB, error, sizeof(error)) == SK_VZ_OK);
    assert(sk_vz_configuration_validate(configuration, 0, error, sizeof(error)) == SK_VZ_OK);
    void *machine = sk_vz_machine_create(configuration, error, sizeof(error));
    sk_vz_configuration_release(configuration);
    assert(machine && sk_vz_machine_start(machine) == SK_VZ_OK);
    wait_event(machine, SK_VZ_EVENT_STARTED);
    return machine;
}
static void stop(void *machine) {
    assert(sk_vz_machine_stop(machine) == SK_VZ_OK);
    wait_event(machine, SK_VZ_EVENT_STOPPED);
    sk_vz_machine_release(machine);
}
static void swap(void *machine, const char *iso) {
    char error[SK_VZ_MESSAGE_CAPACITY];
    int32_t code = sk_vz_machine_change_optical(machine, iso, error, sizeof(error));
    if (code != SK_VZ_OK) fprintf(stderr, "VZ rejected ISO change (%s)\n", error);
    assert(code == SK_VZ_OK);
    wait_event(machine, SK_VZ_EVENT_OPTICAL_CHANGED);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    @autoreleasepool {
        sk_vz_host_limits limits = {0};
        sk_vz_host_limits_get(&limits);
        if (!limits.supported || !sk_vz_live_optical_supported()) return 77;
        NSString *directory = [NSTemporaryDirectory() stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
        NSFileManager *files = NSFileManager.defaultManager;
        assert([files createDirectoryAtPath:directory withIntermediateDirectories:NO attributes:nil error:NULL]);
        NSString *first = [directory stringByAppendingPathComponent:@"first.iso"];
        NSString *second = [directory stringByAppendingPathComponent:@"second.iso"];
        // Distinct read-only raw images on a complete optical block boundary.
        NSMutableData *data = [NSMutableData dataWithLength:2048];
        assert([data writeToFile:first atomically:NO]);
        memset(data.mutableBytes, 0xa5, data.length);
        assert([data writeToFile:second atomically:NO]);
        char error[SK_VZ_MESSAGE_CAPACITY];

        void *machine = start(argv[1], NULL, NO);
        assert(sk_vz_machine_change_optical(machine, first.fileSystemRepresentation, error, sizeof(error)) == SK_VZ_FAILED);
        stop(machine);

        machine = start(argv[1], first.fileSystemRepresentation, NO);
        assert(sk_vz_machine_change_optical(machine, second.fileSystemRepresentation, error, sizeof(error)) == SK_VZ_FAILED);
        swap(machine, NULL);
        swap(machine, second.fileSystemRepresentation);
        stop(machine);

        machine = start(argv[1], NULL, YES);
        assert(sk_vz_machine_change_optical(machine, NULL, error, sizeof(error)) == SK_VZ_FAILED);
        swap(machine, first.fileSystemRepresentation);
        swap(machine, NULL);
        stop(machine);
        assert([files removeItemAtPath:directory error:NULL]);
    }
    return 0;
}
