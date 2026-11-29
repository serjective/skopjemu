#pragma once
#include <stdint.h>

// Calls are synchronous on one owner thread; buffers are copied, never retained.
// IPv4 uses host byte order; IPv6 uses network-order octets.

// Configure, then create the libslirp context with sk_usernet_reset. Settings
// apply at each later reset as well; the Yugo owner sets them once.
// Returns NULL for an unsupported MTU or an allocation failure.
void *sk_usernet_create(uint32_t mtu);
// Setters return zero on success and -1 for an invalid argument.
int32_t sk_usernet_set_ipv4(void *context, uint32_t network, uint32_t netmask,
                            uint32_t host, uint32_t dhcp_start, uint32_t dns);
// Enables IPv6 with a prefix of `prefix_length` bits.
int32_t sk_usernet_set_ipv6(void *context, const uint8_t prefix[16], uint8_t prefix_length,
                            const uint8_t host[16], const uint8_t dns[16]);
// DHCP names are copied without a terminator; NUL bytes are rejected.
int32_t sk_usernet_set_hostname(void *context, const uint8_t *name, int32_t length);
int32_t sk_usernet_set_domain(void *context, const uint8_t *name, int32_t length);
int32_t sk_usernet_add_dns_search(void *context, const uint8_t *name, int32_t length);
// Booleans are 0 or 1.
int32_t sk_usernet_set_restricted(void *context, int32_t enabled);
int32_t sk_usernet_set_host_loopback(void *context, int32_t enabled);
int32_t sk_usernet_set_dhcp(void *context, int32_t enabled);
void sk_usernet_close(void *context);
// Zero is success; -1 is a host failure. reset closes all old sockets/packets
// and creates a new libslirp context from the configured settings.
int32_t sk_usernet_reset(void *context);
// Close sockets/packets without freeing the owner. Used to roll back a partly
// installed forwarding configuration; reset can subsequently recreate it.
void sk_usernet_stop(void *context);
// Typed ABI outcomes, independent of the host's errno numbering.
enum sk_usernet_forward_result {
    SK_USERNET_FORWARD_OK = 0,
    SK_USERNET_FORWARD_FAILED = -1,
    SK_USERNET_FORWARD_IN_USE = -2,
    SK_USERNET_FORWARD_UNAVAILABLE = -3,
    SK_USERNET_FORWARD_DENIED = -4,
    SK_USERNET_FORWARD_BROKEN = -5, // context failed; all sockets have been closed
};
int32_t sk_usernet_forward(void *context, int32_t is_udp, uint32_t host,
                          uint16_t host_port, uint32_t guest, uint16_t guest_port);
int32_t sk_usernet_unforward(void *context, int32_t is_udp, uint32_t host,
                            uint16_t host_port);
// IPv6 listener to an IPv6 guest address. The listener is IPv6-only, so it
// never accepts IPv4 connections that an IPv4 rule on the same port owns.
int32_t sk_usernet_forward6(void *context, int32_t is_udp, const uint8_t host[16],
                           uint16_t host_port, const uint8_t guest[16], uint16_t guest_port);
int32_t sk_usernet_unforward6(void *context, int32_t is_udp, const uint8_t host[16],
                             uint16_t host_port);
// Drop queued host-to-guest Ethernet frames without changing socket ownership.
void sk_usernet_discard_receive(void *context);
// Service due timers and ready host sockets without waiting.
int32_t sk_usernet_poll(void *context);
// The same, but first wait up to timeout_ms for a libslirp socket, a timer or
// one of `extra_count` (at most 8) caller descriptors to become readable. Bit
// i of *ready reports extra[i]. For a thread that owns the context.
int32_t sk_usernet_wait(void *context, const int32_t *extra, int32_t extra_count, int32_t timeout_ms, uint64_t *ready);
int32_t sk_usernet_send(void *context, const uint8_t *frame, int32_t length);
// Returns copied frame length, zero if empty, -1 for an invalid buffer/failure.
int32_t sk_usernet_receive(void *context, uint8_t *frame, int32_t capacity);
