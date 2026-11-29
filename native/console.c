#include "terminal.h"
#include <poll.h>
#include <unistd.h>
#include <errno.h>
// Milliseconds; keep host input/shutdown responsive while avoiding busy polling.
// Keep this defensive ABI bound in sync with platform.maximum_poll_wait_ms.
static const int maximum_poll_wait_ms = 10;
int32_t sk_poll_stdin(int32_t eof, int32_t timeout_ms) {
    // poll(2) interprets negative timeouts as infinite waits. Reject them before
    // entering the OS so an invalid frontend delay cannot defeat cancellation.
    if (timeout_ms < 0 || timeout_ms > maximum_poll_wait_ms) return -1;
    struct pollfd descriptor={.fd=eof ? -1 : STDIN_FILENO,.events=POLLIN};
    int ready=poll(&descriptor,1,timeout_ms);
    if (ready<0) return errno==EINTR ? 0 : -1;
    if (descriptor.revents&POLLIN) return 1;
    if (descriptor.revents&(POLLHUP|POLLERR|POLLNVAL)) return 3;
    return 0;
}
