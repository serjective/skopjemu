// Real libslirp socket regression. Each child restores SIGPIPE's default action
// so a test runner's inherited SIG_IGN cannot conceal process termination.
// No guest kernel, external server, or private adapter test API is needed.
#include "usernet.h"
#include <arpa/inet.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "usernet SIGPIPE check failed at line %d: %s (errno %d)\n", \
            __LINE__, #condition, errno); \
    exit(1); } } while (0)

// Bound descriptor discovery in these isolated children. The test opens only a
// handful of sockets; lowering their soft limit never changes the parent/VM.
enum { test_descriptor_limit = 128, ethernet_bytes = 14, ipv4_bytes = 20,
       tcp_bytes = 20, tcp_protocol = 6 };
enum { tcp_syn = 1 << 1, tcp_ack = 1 << 4, initial_sequence = 42 };

static uint32_t ipv4(unsigned a, unsigned b, unsigned c, unsigned d) {
    return (a << 24) | (b << 16) | (c << 8) | d; // host-order octets
}

static void *open_backend(void) {
    void *net = sk_usernet_create(1500);
    CHECK(net != NULL);
    CHECK(sk_usernet_set_ipv4(net, ipv4(10, 0, 2, 0), ipv4(255, 255, 255, 0),
        ipv4(10, 0, 2, 2), ipv4(10, 0, 2, 15), ipv4(10, 0, 2, 3)) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    return net;
}

static int bound_socket(struct sockaddr_in *endpoint) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(fd >= 0);
    *endpoint = (struct sockaddr_in){.sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK)}; // port zero requests a free port
    CHECK(bind(fd, (struct sockaddr *)endpoint, sizeof(*endpoint)) == 0);
    socklen_t length = sizeof(*endpoint);
    CHECK(getsockname(fd, (struct sockaddr *)endpoint, &length) == 0);
    return fd;
}

static int socket_with_peer(const struct sockaddr_in *endpoint) {
    for (int fd = 0; fd < test_descriptor_limit; ++fd) {
        struct sockaddr_in peer = {0};
        socklen_t length = sizeof(peer);
        if (getpeername(fd, (struct sockaddr *)&peer, &length) == 0 &&
            peer.sin_family == AF_INET && peer.sin_port == endpoint->sin_port &&
            peer.sin_addr.s_addr == endpoint->sin_addr.s_addr) return fd;
    }
    return -1;
}

static void check_signal_disposition(void) {
    struct sigaction disposition;
    CHECK(sigaction(SIGPIPE, NULL, &disposition) == 0);
    CHECK(disposition.sa_handler == SIG_DFL);
    sigset_t mask;
    CHECK(sigprocmask(SIG_SETMASK, NULL, &mask) == 0);
    CHECK(sigismember(&mask, SIGPIPE) == 0);
}

static void check_socket_protection(int fd) {
    int enabled = 0;
    socklen_t length = sizeof(enabled);
    CHECK(getsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, &length) == 0);
    CHECK(enabled == 1);
    check_signal_disposition(); // socket policy must not change process policy
}

static void put_u16(uint8_t *bytes, uint16_t value) {
    bytes[0] = value >> 8;
    bytes[1] = value & 255;
}

static void put_u32(uint8_t *bytes, uint32_t value) {
    put_u16(bytes, value >> 16);
    put_u16(bytes + 2, value & 65535);
}

static uint32_t read_u32(const uint8_t *bytes) {
    return ((uint32_t)bytes[0] << 24) | ((uint32_t)bytes[1] << 16) |
           ((uint32_t)bytes[2] << 8) | bytes[3];
}

static uint32_t checksum_words(const uint8_t *bytes, size_t length) {
    uint32_t sum = 0;
    for (size_t i = 0; i + 1 < length; i += 2) sum += (bytes[i] << 8) | bytes[i + 1];
    if (length % 2) sum += bytes[length - 1] << 8; // zero-pad odd byte on the right
    return sum;
}

static uint16_t checksum_finish(uint32_t sum) {
    // Internet checksum: fold carry into the low 16 bits, then complement.
    while (sum >> 16) sum = (sum & 65535) + (sum >> 16);
    return (uint16_t)~sum;
}

static void send_guest_segment(void *net, uint16_t host_port, uint8_t flags,
                               uint32_t sequence, uint32_t acknowledgment, int payload_bytes) {
    uint8_t frame[ethernet_bytes + ipv4_bytes + tcp_bytes + 1] = {
        0x52,0x55,10,0,2,2, 2,83,75,0,0,1, 0x08,0x00,
        0x45,0, 0,40, 0,0, 0,0, 64,tcp_protocol, 0,0,
        10,0,2,15, 10,0,2,2,
        0x9c,0x40, 0,0, 0,0,0,42, 0,0,0,0, 0x50,0x02, 255,255, 0,0, 0,0,
    };
    uint8_t *ip = frame + ethernet_bytes;
    uint8_t *tcp = ip + ipv4_bytes;
    CHECK(payload_bytes == 0 || payload_bytes == 1);
    if (payload_bytes) tcp[tcp_bytes] = 'x';
    // The TCP pseudo-header includes both IPv4 addresses, protocol and segment length.
    put_u16(ip + 2, ipv4_bytes + tcp_bytes + payload_bytes); // IP total length
    put_u16(ip + 10, checksum_finish(checksum_words(ip, ipv4_bytes)));
    put_u16(tcp + 2, host_port);
    put_u32(tcp + 4, sequence); // TCP sequence number, bytes 4–7
    put_u32(tcp + 8, acknowledgment); // acknowledgment number, bytes 8–11
    tcp[13] = flags; // control flags follow the data-offset/reserved byte
    uint32_t pseudo_sum = checksum_words(ip + 12, 8) + tcp_protocol + tcp_bytes + payload_bytes;
    put_u16(tcp + 16, checksum_finish(pseudo_sum + checksum_words(tcp, tcp_bytes + payload_bytes)));
    CHECK(sk_usernet_send(net, frame, ethernet_bytes + ipv4_bytes + tcp_bytes + payload_bytes) == 0);
}

static uint32_t complete_guest_handshake(void *net, uint16_t host_port) {
    const uint8_t arp[] = {
        255,255,255,255,255,255, 2,83,75,0,0,1, 0x08,0x06,
        0,1, 0x08,0x00, 6,4, 0,1,
        2,83,75,0,0,1, 10,0,2,15, 0,0,0,0,0,0, 10,0,2,2,
    };
    CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    // Bound connect completion to one second of nonblocking poll attempts.
    const int attempts = 1000, poll_interval_us = 1000;
    for (int attempt = 0; attempt < attempts; ++attempt) {
        CHECK(sk_usernet_poll(net) == 0);
        uint8_t frame[1514]; // Ethernet header plus 1500-byte MTU
        int length;
        while ((length = sk_usernet_receive(net, frame, sizeof(frame))) > 0) {
            if (length < ethernet_bytes + ipv4_bytes + tcp_bytes) continue;
            const uint8_t *ip = frame + ethernet_bytes;
            const uint8_t *tcp = ip + ipv4_bytes;
            // Fixed IPv4 header, TCP, matching host port, guest port 40000,
            // and SYN|ACK distinguish this reply from ARP or stale traffic.
            if (frame[12] != 0x08 || frame[13] != 0x00 || ip[0] != 0x45 ||
                ip[9] != tcp_protocol || ((tcp[0] << 8) | tcp[1]) != host_port ||
                tcp[2] != 0x9c || tcp[3] != 0x40 || tcp[13] != (tcp_syn | tcp_ack)) continue;
            uint32_t acknowledgment = read_u32(tcp + 4) + 1; // acknowledge peer SYN's sequence
            send_guest_segment(net, host_port, tcp_ack, initial_sequence + 1, acknowledgment, 0);
            return acknowledgment;
        }
        CHECK(length == 0);
        usleep(poll_interval_us);
    }
    CHECK(0 && "libslirp did not complete the guest TCP handshake");
    return 0;
}

static void check_outbound(void *net) {
    struct sockaddr_in endpoint;
    int listener = bound_socket(&endpoint);
    CHECK(listen(listener, 1) == 0);
    uint16_t host_port = ntohs(endpoint.sin_port);
    send_guest_segment(net, host_port, tcp_syn, initial_sequence, 0, 0);
    int peer = accept(listener, NULL, NULL);
    CHECK(peer >= 0);
    int outbound = socket_with_peer(&endpoint);
    CHECK(outbound >= 0);
    uint32_t acknowledgment = complete_guest_handshake(net, host_port);
    // A deterministic broken write without racing a remote reset. Submit actual
    // guest TCP payload after SHUT_WR so libslirp itself calls send on the broken
    // socket. Without protection, that call terminates the process with SIGPIPE.
    CHECK(shutdown(outbound, SHUT_WR) == 0);
    send_guest_segment(net, host_port, tcp_ack, initial_sequence + 1, acknowledgment, 1);
    CHECK(sk_usernet_poll(net) == 0);
    check_signal_disposition();
    CHECK(close(peer) == 0);
    CHECK(close(listener) == 0);

    // A separate connection verifies the option before any poll can close it.
    listener = bound_socket(&endpoint);
    CHECK(listen(listener, 1) == 0);
    send_guest_segment(net, ntohs(endpoint.sin_port), tcp_syn, initial_sequence, 0, 0);
    peer = accept(listener, NULL, NULL);
    CHECK(peer >= 0);
    outbound = socket_with_peer(&endpoint);
    CHECK(outbound >= 0);
    check_socket_protection(outbound);
    CHECK(close(peer) == 0);
    CHECK(close(listener) == 0);
}

static void check_forwarded(void *net) {
    struct sockaddr_in endpoint;
    // The public forwarding ABI takes an explicit nonzero port. Reserve one
    // briefly and retry if another process wins the close/rebind interval.
    const int bind_attempts = 8;
    int result = SK_USERNET_FORWARD_IN_USE;
    for (int attempt = 0; attempt < bind_attempts && result == SK_USERNET_FORWARD_IN_USE; ++attempt) {
        int reservation = bound_socket(&endpoint);
        CHECK(close(reservation) == 0);
        result = sk_usernet_forward(net, 0, INADDR_LOOPBACK, ntohs(endpoint.sin_port),
                                   ipv4(10, 0, 2, 15), 80); // guest HTTP port
    }
    CHECK(result == SK_USERNET_FORWARD_OK);
    int client = socket(AF_INET, SOCK_STREAM, 0);
    CHECK(client >= 0);
    CHECK(connect(client, (struct sockaddr *)&endpoint, sizeof(endpoint)) == 0);
    struct sockaddr_in client_endpoint;
    socklen_t length = sizeof(client_endpoint);
    CHECK(getsockname(client, (struct sockaddr *)&client_endpoint, &length) == 0);
    // Host readiness may appear on a later nonblocking checkpoint. Allow up to
    // one second for accept, which registers the new libslirp socket.
    const int accept_attempts = 1000, poll_interval_us = 1000;
    int accepted = -1;
    for (int attempt = 0; attempt < accept_attempts && accepted < 0; ++attempt) {
        CHECK(sk_usernet_poll(net) == 0);
        accepted = socket_with_peer(&client_endpoint);
        if (accepted < 0) usleep(poll_interval_us);
    }
    CHECK(accepted >= 0);
    CHECK(shutdown(accepted, SHUT_WR) == 0);
    errno = 0;
    CHECK(send(accepted, "x", 1, 0) == -1 && errno == EPIPE);
    check_socket_protection(accepted);
    CHECK(close(client) == 0);
}

static void run_child(void (*check)(void *)) {
    CHECK(signal(SIGPIPE, SIG_DFL) != SIG_ERR);
    sigset_t pipe_signal;
    CHECK(sigemptyset(&pipe_signal) == 0);
    CHECK(sigaddset(&pipe_signal, SIGPIPE) == 0);
    CHECK(sigprocmask(SIG_UNBLOCK, &pipe_signal, NULL) == 0);
    struct rlimit descriptors;
    CHECK(getrlimit(RLIMIT_NOFILE, &descriptors) == 0);
    if (descriptors.rlim_cur > test_descriptor_limit) {
        descriptors.rlim_cur = test_descriptor_limit;
        CHECK(setrlimit(RLIMIT_NOFILE, &descriptors) == 0);
    }
    void *net = open_backend();
    check(net);
    CHECK(sk_usernet_reset(net) == 0);
    check(net); // sockets recreated after reset need the same protection
    sk_usernet_close(net);
    check_signal_disposition();
    _exit(0);
}

static void check_child(const char *name, void (*check)(void *)) {
    CHECK(fflush(NULL) == 0); // a failing child must not flush prior parent output
    pid_t child = fork();
    CHECK(child >= 0);
    if (child == 0) run_child(check);
    int status;
    CHECK(waitpid(child, &status, 0) == child);
    if (WIFSIGNALED(status)) fprintf(stderr, "%s terminated with signal %d\n", name, WTERMSIG(status));
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0);
    printf("usernet SIGPIPE: %s, reset, unchanged signal policy\n", name);
}

int main(void) {
    check_child("outbound libslirp send", check_outbound);
    check_child("forwarded socket send", check_forwarded);
    return 0;
}
