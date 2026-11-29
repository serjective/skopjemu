#ifndef SK_WINDOW_CONTROLS_H
#define SK_WINDOW_CONTROLS_H
#include <stdint.h>

// Values index the configured and available action masks passed by the host.
enum {
    SK_WINDOW_DVD_INSERT = 1, SK_WINDOW_DVD_EJECT,
    SK_WINDOW_USB_READ_ONLY, SK_WINDOW_USB_TEMPORARY, SK_WINDOW_USB_WRITABLE, SK_WINDOW_USB_EJECT,
    SK_WINDOW_FILE_SEND, SK_WINDOW_FILE_PASTE, SK_WINDOW_FILE_SAVE, SK_WINDOW_FILE_CANCEL,
    SK_WINDOW_DVD_FOLDER, SK_WINDOW_DVD_REPLACE, SK_WINDOW_DVD_REPLACE_FOLDER, SK_WINDOW_DVD_CANCEL,
};

void sk_window_configure(void *controls, uint32_t visible, uint32_t enabled, uint64_t generation,
                         int32_t clipboard, int32_t installer);
int32_t sk_window_has_action(void *controls);
int32_t sk_window_action(void *controls, uint8_t *host, uint8_t *guest, int32_t capacity,
                         int32_t *host_count, int32_t *guest_count);
void sk_window_status(void *controls, int32_t action, const uint8_t *text, int32_t count, int32_t alert);
int32_t sk_window_serial_active(void *controls);
uint64_t sk_window_serial_revision(void *controls);
void sk_window_serial_render(void *controls, const uint8_t *bytes, int32_t count,
                             const uint8_t *colors, int32_t color_count);
int32_t sk_window_serial_input(void *controls, uint8_t *bytes, int32_t capacity);
// Main-thread preboot UI. Device kind is 0 (HDD) or 1 (CD); zero path length
// means cancelled. Progress owns no files and never calls into Yugolang.
int32_t sk_folder_choose(uint8_t *path, int32_t capacity, int32_t *device_kind);
void *sk_folder_progress_begin(void);
int32_t sk_folder_progress_poll(void *progress, const uint8_t *text, int32_t length,
                                uint64_t completed, uint64_t total);
void sk_folder_progress_end(void *progress);
#endif
