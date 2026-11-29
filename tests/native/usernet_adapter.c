// Host ABI regression: deterministic ARP requires no socket or guest kernel.
// Wire values are independent of src/devices/virtio and exercise actual libslirp copies,
// FIFO overflow, size checks and reset. Never use assert: Release defines NDEBUG.
#include "usernet.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "usernet check failed at line %d: %s\n", __LINE__, #condition); \
    exit(1); } } while (0)

static uint32_t ipv4(unsigned a, unsigned b, unsigned c, unsigned d) {
    return (a << 24) | (b << 16) | (c << 8) | d; // host-order octets
}
static double elapsed_ms(struct timespec since) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (double)(now.tv_sec - since.tv_sec) * 1000.0 + (double)(now.tv_nsec - since.tv_nsec) / 1e6;
}
// sk_usernet_wait: a caller descriptor ends the wait at once and is reported by
// index; with nothing ready, the wait lasts about its timeout. Bounds are loose
// (the host may be busy); the point is "returns early" versus "waits".
static void check_wait(void *net) {
    int quiet[2], busy[2];
    CHECK(pipe(quiet) == 0 && pipe(busy) == 0);
    int32_t extra[2] = {quiet[0], busy[0]};
    uint64_t ready = 99;
    const int32_t short_ms = 20, long_ms = 5000;
    struct timespec started;
    clock_gettime(CLOCK_MONOTONIC, &started);
    CHECK(sk_usernet_wait(net, extra, 2, short_ms, &ready) == 0);
    CHECK(ready == 0 && elapsed_ms(started) >= short_ms / 2);
    CHECK(write(busy[1], "x", 1) == 1);
    clock_gettime(CLOCK_MONOTONIC, &started);
    CHECK(sk_usernet_wait(net, extra, 2, long_ms, &ready) == 0);
    CHECK(ready == 2 && elapsed_ms(started) < long_ms / 2); // bit 1: extra[1] only
    CHECK(sk_usernet_wait(net, extra, 9, 0, &ready) == -1);  // more than eight extras
    CHECK(sk_usernet_wait(net, extra, 1, -1, &ready) == -1);
    for (int i = 0; i < 2; i++) { close(quiet[i]); close(busy[i]); }
}
int main(void) {
    const uint32_t subnet = ipv4(10, 0, 2, 0), mask = ipv4(255, 255, 255, 0);
    const uint32_t gateway = ipv4(10, 0, 2, 2), lease = ipv4(10, 0, 2, 15), dns = ipv4(10, 0, 2, 3);
    const int mtu = 1500, ethernet_header_bytes = 14, receive_slots = 256;
    CHECK(sk_usernet_create(mtu + 1) == NULL);
    void *net = sk_usernet_create(mtu);
    CHECK(net != NULL);
    CHECK(sk_usernet_set_ipv4(net, subnet, mask, gateway, lease, dns) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    const uint8_t arp[] = {
        255,255,255,255,255,255, 2,83,75,0,0,1, 0x08,0x06,
        0,1, 0x08,0x00, 6,4, 0,1,
        2,83,75,0,0,1, 10,0,2,15,
        0,0,0,0,0,0, 10,0,2,2,
    };
    uint8_t received[1514]; // MTU plus Ethernet header; no FCS or virtio header
    CHECK(sk_usernet_send(net, arp, ethernet_header_bytes - 1) == -1);
    CHECK(sk_usernet_send(net, arp, mtu + ethernet_header_bytes + 1) == -1);
    CHECK(sk_usernet_receive(net, received, sizeof(received)) == 0);
    for (int i = 0; i < receive_slots + 7; i++) {
        CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    }
    CHECK(sk_usernet_receive(net, received, 1) == -1); // preserves queued frame
    for (int i = 0; i < receive_slots; i++) {
        int count = sk_usernet_receive(net, received, sizeof(received));
        CHECK(count >= (int)sizeof(arp));
        CHECK(memcmp(received, arp + 6, 6) == 0); // Ethernet destination = sender MAC
        CHECK(received[20] == 0 && received[21] == 2); // ARP reply opcode
        CHECK(memcmp(received + 28, arp + 38, 4) == 0); // reply sender IP = gateway
    }
    CHECK(sk_usernet_receive(net, received, sizeof(received)) == 0);
    CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    sk_usernet_discard_receive(net); // cable transitions must discard queued RX
    CHECK(sk_usernet_receive(net, received, sizeof(received)) == 0);
    CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    CHECK(sk_usernet_receive(net, received, sizeof(received)) == 0);
    CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    CHECK(sk_usernet_receive(net, received, sizeof(received)) > 0);
    CHECK(sk_usernet_poll(net) == 0);
    check_wait(net);
    sk_usernet_stop(net);
    // A stopped context cannot accept edits or silently retain a listener.
    const uint32_t loopback = ipv4(127, 0, 0, 1);
    const uint16_t test_port = 2222; // no bind occurs on the stopped context
    CHECK(sk_usernet_forward(net, 0, loopback, test_port, lease, test_port) == SK_USERNET_FORWARD_BROKEN);
    CHECK(sk_usernet_unforward(net, 0, loopback, test_port) == SK_USERNET_FORWARD_BROKEN);
    CHECK(sk_usernet_reset(net) == 0);
    CHECK(sk_usernet_send(net, arp, sizeof(arp)) == 0);
    CHECK(sk_usernet_receive(net, received, sizeof(received)) > 0);
    sk_usernet_close(net);
    puts("usernet adapter: ARP, copied frames, bounded FIFO, size checks, RX discard, wait, stopped edits, reset");
    return 0;
}
