/* Host regression harness for extracted, patched OpenBIOS guest firmware C.
 * This is not emulator filesystem/device logic. The included open/close bodies
 * come from the checksum-pinned source archive, never a reimplementation here.
 */
#include <assert.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

enum { FILE = 0, DIR = 1, HFS_ISDIR = 1 };
/* Case order is the harness command-line protocol used by the Python runner. */
enum Scenario {
    missing_type, empty_directory, file_open_failure,
    blessed_type_success, relative_type_success, nested_type_success
};
enum CheckFailure {
    wrong_open_result = 10, bad_success_instance, stale_failed_instance,
    wrong_close_count, invalid_allocation_lifetime
};
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define RET(value) do { open_result = (value); return; } while (0)
typedef struct { int marker; } hfsvol;
typedef struct { int marker; } hfsfile;
typedef struct { int position; } hfsdir;
typedef struct { unsigned long blessed; } hfsvolent;
typedef struct {
    char name[32];
    int flags;
    union { struct { char type[5]; } file; } u;
} hfsdirent;
typedef struct {
    int type;
    union { hfsfile *file; hfsdir *dir; };
} hfscommon;
typedef struct { hfsvol *vol; hfscommon *common; } hfs_info_t;

static hfsvol volume;
static hfsfile opened_file;
static hfsdir directory;
static const char *arguments;
static enum Scenario scenario;
static int open_result = 123; /* Neither Open Firmware true (-1) nor false (0). */
static int closed_files;
static int closed_directories;
static void *allocations[4]; /* Argument string and instance record only. */
static int allocation_count;
static int live_allocations;
static bool invalid_free;

static void *tracked_allocate(size_t size)
{
    assert(allocation_count < 4);
    void *allocation = malloc(size);
    assert(allocation);
    /* Do not let a zero-filled host heap hide uninitialized instance state. */
    memset(allocation, 0xa5, size);
    allocations[allocation_count++] = allocation;
    ++live_allocations;
    return allocation;
}

static void tracked_free(void *allocation)
{
    if (!allocation)
        return;
    for (int index = 0; index < allocation_count; ++index) {
        if (allocations[index] == allocation) {
            allocations[index] = NULL;
            --live_allocations;
            free(allocation);
            return;
        }
    }
    /* Record interior-pointer/double frees without invoking host undefined behavior. */
    invalid_free = true;
}

static char *my_args_copy(void)
{
    size_t length = strlen(arguments) + 1;
    char *copy = tracked_allocate(length);
    memcpy(copy, arguments, length);
    return copy;
}
static int my_parent(void) { return 1; }
static int open_ih(int parent) { assert(parent == 1); return 2; }
static hfsvol *hfs_mount(int fd, int partition)
{
    assert(fd == 2 && partition == 0);
    return &volume;
}
static int hfs_vstat(hfsvol *vol, hfsvolent *entry)
{
    assert(vol == &volume);
    entry->blessed = 42; /* Arbitrary valid fixture catalog ID. */
    return 0;
}
static int hfs_setcwd(hfsvol *vol, unsigned long id)
{
    assert(vol == &volume && id == 42);
    return 0;
}
static int hfs_chdir(hfsvol *vol, const char *path)
{
    assert(vol == &volume && path);
    return 0;
}
static unsigned long hfs_getcwd(hfsvol *vol) { assert(vol == &volume); return 42; }
static int hfs_dirinfo(hfsvol *vol, unsigned long *id, char *name)
{
    assert(vol == &volume && *id == 42);
    strcpy(name, "System Folder");
    return 0;
}
static hfsdir *hfs_opendir(hfsvol *vol, const char *path)
{
    assert(vol == &volume && path);
    return &directory;
}
static int hfs_readdir(hfsdir *dir, hfsdirent *entry)
{
    assert(dir == &directory);
    int index = dir->position++;
    if (scenario == empty_directory || index > 1)
        return -1; /* Empty directory, or end after two entries. */
    memset(entry, 0, sizeof(*entry));
    strcpy(entry->name, "Mac OS ROM");
    strcpy(entry->u.file.type, "tbxi");
    if (index == 0)
        entry->flags = HFS_ISDIR; /* A directory with a matching type is ignored. */
    return 0;
}
static int hfs_closedir(hfsdir *dir)
{
    assert(dir == &directory);
    ++closed_directories;
    return 0;
}
static hfsfile *hfs_open(hfsvol *vol, const char *name)
{
    assert(vol == &volume && strcmp(name, "Mac OS ROM") == 0);
    return scenario == file_open_failure ? NULL : &opened_file;
}
static int hfs_close(hfsfile *file)
{
    assert(file == &opened_file);
    ++closed_files;
    return 0;
}

#define malloc tracked_allocate
#define free tracked_free
#include "hfs_files_open_close.c"
#undef malloc
#undef free

int main(int argc, char **argv)
{
    assert(argc == 2);
    scenario = (enum Scenario)atoi(argv[1]);
    assert(scenario >= missing_type && scenario <= nested_type_success);
    const char *paths[] = {"\\\\:bear", "\\\\:tbxi", "\\\\:tbxi",
                           "\\\\:tbxi", ":tbxi", "\\\\Extensions\\:tbxi"};
    arguments = paths[scenario];
    hfs_info_t instance = {0};
    hfs_files_open(&instance);
    bool success = scenario >= blessed_type_success;
    if (open_result != (success ? -1 : 0))
        return wrong_open_result;
    if (success) {
        if (!instance.common || instance.common->type != FILE || instance.common->file != &opened_file)
            return bad_success_instance;
        hfs_files_close(&instance);
    } else if (instance.common != NULL) {
        return stale_failed_instance;
    }
    if (closed_directories != 1 || closed_files != (success ? 1 : 0))
        return wrong_close_count;
    if (invalid_free || live_allocations != 0)
        return invalid_allocation_lifetime;
    return 0;
}
