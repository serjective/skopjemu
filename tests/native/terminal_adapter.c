// Readiness must not consume serial bytes or turn a bad deadline into an
// indefinite poll(2) wait. CTest supplies the outer timeout for that regression.
#include "terminal.h"
#include <assert.h>
#include <unistd.h>
int main(void) {
    int descriptors[2];
    assert(pipe(descriptors) == 0);
    assert(dup2(descriptors[0], STDIN_FILENO) == STDIN_FILENO);
    close(descriptors[0]);
    assert(sk_poll_stdin(0, -1) == -1);
    assert(sk_poll_stdin(0, 11) == -1); // Exceeds the 10 ms ABI bound.
    assert(sk_poll_stdin(0, 0) == 0);
    const unsigned char serial[] = {0, 255}; // preserve NUL and all eight data bits
    assert(write(descriptors[1], serial, sizeof(serial)) == sizeof(serial));
    assert(sk_poll_stdin(0, 10) == 1);
    unsigned char received[2];
    assert(read(STDIN_FILENO, received, sizeof(received)) == sizeof(received));
    assert(received[0] == serial[0] && received[1] == serial[1]);
    close(descriptors[1]);
    // Darwin may mark EOF readable as well as hung up. Readability takes
    // precedence so pending serial bytes can drain before a disconnect.
    int closed_event = sk_poll_stdin(0, 0);
    assert(closed_event == 1 || closed_event == 3);
    assert(read(STDIN_FILENO, received, sizeof(received)) == 0);
    assert(sk_poll_stdin(1, 0) == 0); // disconnected input can poll without waiting
    assert(sk_poll_stdin(1, 1) == 0); // and can still use a finite idle wait
    return 0;
}
