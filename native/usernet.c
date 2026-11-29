#include "usernet.h"
#include <libslirp.h>
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>

// libslirp 4.9 introduced socket callbacks and slirp_pollfds_fill_socket.
// Its slirp_register_poll_socket dispatches to the new callbacks only with
// SlirpConfig version 6; version 4 retains the disable_dhcp API on 4.7/4.8.
// This Darwin adapter uses POSIX int descriptors in either API: libslirp.h
// defines slirp_os_socket as int on Unix hosts.
#if SLIRP_CHECK_VERSION(4, 9, 0)
enum { slirp_config_version = 6 };
#else
enum { slirp_config_version = 4 };
#endif

// Local resource bounds, not wire encodings. Overflowing the receive FIFO drops
// frames (normal Ethernet congestion); descriptor exhaustion fails the backend.
// receive_slots holds what one poll can release: libslirp 4.7 reads a host TCP
// socket into the free part of that connection's 128 KiB buffer toward the
// guest (TCP_SNDSPACE, tcp.h; tcp_input.c tcp_mss), about 90 full segments,
// plus ACKs and other connections' frames.
enum { receive_slots = 256, ethernet_header_bytes = 14,
       maximum_frame_bytes = 1514, maximum_poll_fds = 1024,
       maximum_timers = 16, timer_dispatch_budget = 32,
       maximum_wait_extras = 8 };
enum { hostname_capacity = 33, dns_name_capacity = 254, dns_search_capacity = 8,
       ipv6_address_bytes = 16 };
struct frame { int length; uint8_t bytes[maximum_frame_bytes]; };
struct timer {
    SlirpTimerCb callback;
    void *opaque;
    int64_t deadline_ms;
    int allocated, armed;
};
struct usernet {
    Slirp *slirp;
    // Rebuilt from the settings below before each slirp_new. libslirp copies
    // the names it keeps (slirp.c slirp_new), and this owner never moves, so
    // the pointers in it stay valid for the call.
    SlirpConfig config;
    uint32_t mtu;
    struct in_addr network, netmask, host, dhcp_start, dns;
    int ipv6_enabled;
    struct in6_addr prefix6, host6, dns6;
    uint8_t prefix6_length;
    int restricted, host_loopback, dhcp;
    char hostname[hostname_capacity];
    char domain[dns_name_capacity];
    char search_names[dns_search_capacity][dns_name_capacity];
    const char *search[dns_search_capacity + 1]; // NULL-terminated vdnssearch
    int search_count;
    struct pollfd descriptors[maximum_poll_fds];
    int descriptor_count;
    struct timer timers[maximum_timers];
    struct frame frames[receive_slots];
    int first_frame, frame_count, failed;
    int repoll;
};
static int64_t clock_ns(void *opaque) {
    struct usernet *net = opaque;
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) { net->failed = 1; return 0; }
    const int64_t nanoseconds_per_second = 1000000000;
    return (int64_t)now.tv_sec * nanoseconds_per_second + now.tv_nsec;
}
static ssize_t send_packet(const void *bytes, size_t length, void *opaque) {
    struct usernet *net = opaque;
    if (length > maximum_frame_bytes || net->frame_count == receive_slots)
        return (ssize_t)length; // libslirp explicitly permits dropping a frame
    int tail = (net->first_frame + net->frame_count) % receive_slots;
    net->frames[tail].length = (int)length;
    memcpy(net->frames[tail].bytes, bytes, length);
    net->frame_count++;
    return (ssize_t)length;
}
static void guest_error(const char *message, void *opaque) {
    // Malformed Ethernet/IP traffic is a dropped packet, not a host failure.
    // In particular, never print arbitrary guest-controlled data to serial.
    (void)message;
    (void)opaque;
}
static void *timer_new(SlirpTimerCb callback, void *callback_opaque, void *opaque) {
    struct usernet *net = opaque;
    for (int i = 0; i < maximum_timers; i++) {
        if (!net->timers[i].allocated) {
            net->timers[i] = (struct timer){.callback = callback,
                .opaque = callback_opaque, .allocated = 1};
            return &net->timers[i];
        }
    }
    net->failed = 1;
    return NULL;
}
static void timer_free(void *timer, void *opaque) {
    (void)opaque;
    if (timer) memset(timer, 0, sizeof(struct timer));
}
static void timer_mod(void *timer, int64_t deadline_ms, void *opaque) {
    if (!timer) { ((struct usernet *)opaque)->failed = 1; return; }
    struct timer *entry = timer;
    entry->deadline_ms = deadline_ms;
    entry->armed = 1;
}
static void register_fd(int fd, void *opaque) {
    struct usernet *net = opaque;
    // Darwin setsockopt(2): SO_NOSIGPIPE makes broken socket writes return
    // EPIPE instead of terminating the entire VM. libslirp 4.7's slirp_send
    // uses plain send; both tcp_fconnect and tcp_connect register their sockets
    // before sending, covering outbound connections and accepted host forwards.
    // Keep this per socket: the adapter must not alter process signal policy.
    const int enabled = 1;
    int result;
    do {
        result = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled));
    } while (result < 0 && errno == EINTR);
    // Registration has no return value. Latch failure for the enclosing native
    // operation to report through the existing backend-error path.
    if (result < 0) net->failed = 1;
}
static void unregister_fd(int fd, void *opaque) {
    // We rebuild the complete poll set on each nonblocking checkpoint.
    (void)fd;
    (void)opaque;
}
static void notify(void *opaque) {
    // libslirp stops reading a host TCP socket while that connection's buffer
    // toward the guest is at least half full (slirp.c slirp_pollfds_fill), and
    // calls notify from sbdrop when guest ACKs free it (socket.c sodrop). The
    // socket must then be polled again at once, not after a wait: during a
    // download every ACK can release more host data.
    struct usernet *net = opaque;
    net->repoll = 1;
}
static const SlirpCb callbacks = {
    .send_packet = send_packet, .guest_error = guest_error,
    .clock_get_ns = clock_ns, .timer_new = timer_new,
    .timer_free = timer_free, .timer_mod = timer_mod,
#if SLIRP_CHECK_VERSION(4, 9, 0)
    .register_poll_socket = register_fd,
    .unregister_poll_socket = unregister_fd,
#else
    .register_poll_fd = register_fd,
    .unregister_poll_fd = unregister_fd,
#endif
    .notify = notify,
};
void sk_usernet_close(void *context) {
    struct usernet *net = context;
    if (!net) return;
    sk_usernet_stop(net);
    free(net);
}
void sk_usernet_stop(void *context) {
    struct usernet *net = context;
    if (net->slirp) slirp_cleanup(net->slirp);
    net->slirp = NULL;
    net->first_frame = net->frame_count = net->descriptor_count = 0;
    net->repoll = 0;
    net->failed = 1;
    memset(net->timers, 0, sizeof(net->timers));
}
// libslirp.h SlirpConfig: select the version matching our callbacks. Fields
// left zero keep the version-5 NC-SI identifiers at their pre-version-5 defaults
// (slirp.c slirp_new). They also keep TFTP, executable forwarding,
// outbound-address binding and libslirp's unsafe protocol emulation disabled.
// disable_dns stays false: in libslirp 4.7 it
// does not remove the DNS server from DHCP and passes queries for the DNS
// address to the host network unchanged (socket.c sotranslate_out4).
static void build_config(struct usernet *net) {
    net->config = (SlirpConfig){.version = slirp_config_version, .in_enabled = true,
        .vnetwork = net->network, .vnetmask = net->netmask, .vhost = net->host,
        .vdhcp_start = net->dhcp_start, .vnameserver = net->dns,
        .in6_enabled = net->ipv6_enabled != 0, .vprefix_addr6 = net->prefix6,
        .vprefix_len = net->prefix6_length, .vhost6 = net->host6, .vnameserver6 = net->dns6,
        .vhostname = net->hostname[0] ? net->hostname : NULL,
        .vdomainname = net->domain[0] ? net->domain : NULL,
        .vdnssearch = net->search_count ? net->search : NULL,
        .restricted = net->restricted, .disable_host_loopback = !net->host_loopback,
        .disable_dhcp = !net->dhcp, .if_mtu = net->mtu, .if_mru = net->mtu};
}
int32_t sk_usernet_reset(void *context) {
    struct usernet *net = context;
    sk_usernet_stop(net);
    net->failed = 0;
    build_config(net);
    net->slirp = slirp_new(&net->config, &callbacks, net);
    if (!net->slirp) net->failed = 1;
    if (net->failed) sk_usernet_stop(net);
    return net->failed ? -1 : 0;
}
// libslirp reports listener failures through errno (socket.c tcpx_listen and
// udpx_listen restore it after cleanup).
static int32_t forward_result(int result) {
    if (result == 0) return SK_USERNET_FORWARD_OK;
    switch (errno) {
    case EADDRINUSE: return SK_USERNET_FORWARD_IN_USE;
    case EADDRNOTAVAIL: return SK_USERNET_FORWARD_UNAVAILABLE;
    case EACCES: case EPERM: return SK_USERNET_FORWARD_DENIED;
    default: return SK_USERNET_FORWARD_FAILED;
    }
}
int32_t sk_usernet_forward(void *context, int32_t is_udp, uint32_t host,
                          uint16_t host_port, uint32_t guest, uint16_t guest_port) {
    struct usernet *net = context;
    if (net->failed || !net->slirp) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    if ((is_udp != 0 && is_udp != 1) ||
        !host_port || !guest_port) return SK_USERNET_FORWARD_FAILED;
    // libslirp.h slirp_add_hostfwd takes host-order port numbers and in_addr
    // network-order addresses. Rule validation/ownership/replay lives in Yugo.
    errno = 0;
    int result = slirp_add_hostfwd(net->slirp, is_udp,
        (struct in_addr){.s_addr = htonl(host)}, host_port,
        (struct in_addr){.s_addr = htonl(guest)}, guest_port);
    if (net->failed) {
        // A callback can fail after libslirp created a listener. Close the
        // context rather than leave an unreported live forwarding rule.
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    return forward_result(result);
}
int32_t sk_usernet_unforward(void *context, int32_t is_udp, uint32_t host,
                            uint16_t host_port) {
    struct usernet *net = context;
    if (net->failed || !net->slirp) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    if ((is_udp != 0 && is_udp != 1) || !host_port) return SK_USERNET_FORWARD_FAILED;
    // libslirp.h: removal matches the exact host endpoint. Existing accepted
    // TCP sockets are independently owned; this API removes only the listener.
    int result = slirp_remove_hostfwd(net->slirp, is_udp,
        (struct in_addr){.s_addr = htonl(host)}, host_port);
    if (net->failed) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    return result == 0 ? SK_USERNET_FORWARD_OK : SK_USERNET_FORWARD_FAILED;
}
static struct sockaddr_in6 ipv6_endpoint(const uint8_t address[16], uint16_t port) {
    struct sockaddr_in6 endpoint = {.sin6_family = AF_INET6, .sin6_port = htons(port)};
#ifdef SIN6_LEN
    endpoint.sin6_len = sizeof(endpoint); // BSD sockaddr length field
#endif
    memcpy(endpoint.sin6_addr.s6_addr, address, ipv6_address_bytes);
    return endpoint;
}
// libslirp.h slirp_add_hostxfwd flags. SLIRP_HOSTFWD_V6ONLY sets IPV6_V6ONLY,
// so a [::] listener never also owns the IPv4 port (macOS defaults to
// dual-stack sockets), matching per-family overlap checks in Yugo.
static int ipv6_forward_flags(int32_t is_udp) {
    return SLIRP_HOSTFWD_V6ONLY | (is_udp ? SLIRP_HOSTFWD_UDP : 0);
}
int32_t sk_usernet_forward6(void *context, int32_t is_udp, const uint8_t host[16],
                           uint16_t host_port, const uint8_t guest[16], uint16_t guest_port) {
    struct usernet *net = context;
    if (net->failed || !net->slirp) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    if ((is_udp != 0 && is_udp != 1) || !host || !guest || !host_port || !guest_port)
        return SK_USERNET_FORWARD_FAILED;
    const struct sockaddr_in6 listener = ipv6_endpoint(host, host_port);
    // An explicit guest address: libslirp would map :: to the first address
    // it learned through NDP (slirp.c slirp_add_hostxfwd), which may be a
    // link-local or temporary address.
    const struct sockaddr_in6 target = ipv6_endpoint(guest, guest_port);
    errno = 0;
    int result = slirp_add_hostxfwd(net->slirp, (const struct sockaddr *)&listener, sizeof(listener),
        (const struct sockaddr *)&target, sizeof(target), ipv6_forward_flags(is_udp));
    if (net->failed) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    return forward_result(result);
}
int32_t sk_usernet_unforward6(void *context, int32_t is_udp, const uint8_t host[16],
                             uint16_t host_port) {
    struct usernet *net = context;
    if (net->failed || !net->slirp) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    if ((is_udp != 0 && is_udp != 1) || !host || !host_port) return SK_USERNET_FORWARD_FAILED;
    // socket.h sockaddr_equal: removal matches family, exact address and port.
    const struct sockaddr_in6 listener = ipv6_endpoint(host, host_port);
    int result = slirp_remove_hostxfwd(net->slirp, (const struct sockaddr *)&listener,
        sizeof(listener), ipv6_forward_flags(is_udp));
    if (net->failed) {
        sk_usernet_stop(net);
        return SK_USERNET_FORWARD_BROKEN;
    }
    return result == 0 ? SK_USERNET_FORWARD_OK : SK_USERNET_FORWARD_FAILED;
}
void sk_usernet_discard_receive(void *context) {
    struct usernet *net = context;
    net->first_frame = 0;
    net->frame_count = 0;
}
void *sk_usernet_create(uint32_t mtu) {
    // The configured MTU and fixed packet storage must agree. The current
    // backend does not carry VLAN tags, jumbo frames, or Ethernet FCS bytes.
    if (mtu != maximum_frame_bytes - ethernet_header_bytes) return NULL;
    struct usernet *net = calloc(1, sizeof(*net));
    if (!net) return NULL;
    net->mtu = mtu;
    net->host_loopback = 1;
    net->dhcp = 1;
    net->failed = 1; // no libslirp context until the first reset
    return net;
}
int32_t sk_usernet_set_ipv4(void *context, uint32_t network, uint32_t netmask,
                            uint32_t host, uint32_t dhcp_start, uint32_t dns) {
    struct usernet *net = context;
    if (!net) return -1;
    // libslirp.h takes struct in_addr values in network byte order.
    net->network.s_addr = htonl(network);
    net->netmask.s_addr = htonl(netmask);
    net->host.s_addr = htonl(host);
    net->dhcp_start.s_addr = htonl(dhcp_start);
    net->dns.s_addr = htonl(dns);
    return 0;
}
int32_t sk_usernet_set_ipv6(void *context, const uint8_t prefix[16], uint8_t prefix_length,
                            const uint8_t host[16], const uint8_t dns[16]) {
    struct usernet *net = context;
    const uint8_t ipv6_bits = 128;
    if (!net || !prefix || !host || !dns || prefix_length > ipv6_bits) return -1;
    memcpy(net->prefix6.s6_addr, prefix, ipv6_address_bytes);
    memcpy(net->host6.s6_addr, host, ipv6_address_bytes);
    memcpy(net->dns6.s6_addr, dns, ipv6_address_bytes);
    net->prefix6_length = prefix_length;
    net->ipv6_enabled = 1;
    return 0;
}
static int32_t copy_name(char *storage, size_t capacity, const uint8_t *name, int32_t length) {
    if (!name || length <= 0 || (size_t)length >= capacity || memchr(name, 0, (size_t)length)) return -1;
    memcpy(storage, name, (size_t)length);
    storage[length] = 0;
    return 0;
}
int32_t sk_usernet_set_hostname(void *context, const uint8_t *name, int32_t length) {
    struct usernet *net = context;
    return net ? copy_name(net->hostname, sizeof(net->hostname), name, length) : -1;
}
int32_t sk_usernet_set_domain(void *context, const uint8_t *name, int32_t length) {
    struct usernet *net = context;
    return net ? copy_name(net->domain, sizeof(net->domain), name, length) : -1;
}
int32_t sk_usernet_add_dns_search(void *context, const uint8_t *name, int32_t length) {
    struct usernet *net = context;
    if (!net || net->search_count == dns_search_capacity) return -1;
    char *storage = net->search_names[net->search_count];
    if (copy_name(storage, dns_name_capacity, name, length) != 0) return -1;
    net->search[net->search_count++] = storage;
    net->search[net->search_count] = NULL;
    return 0;
}
static int32_t set_flag(void *context, int *flag, int32_t enabled) {
    if (!context || (enabled != 0 && enabled != 1)) return -1;
    *flag = enabled;
    return 0;
}
int32_t sk_usernet_set_restricted(void *context, int32_t enabled) {
    struct usernet *net = context;
    return set_flag(net, net ? &net->restricted : NULL, enabled);
}
int32_t sk_usernet_set_host_loopback(void *context, int32_t enabled) {
    struct usernet *net = context;
    return set_flag(net, net ? &net->host_loopback : NULL, enabled);
}
int32_t sk_usernet_set_dhcp(void *context, int32_t enabled) {
    struct usernet *net = context;
    return set_flag(net, net ? &net->dhcp : NULL, enabled);
}
static short poll_events(int events) {
    short result = 0;
    if (events & SLIRP_POLL_IN) result |= POLLIN;
    if (events & SLIRP_POLL_OUT) result |= POLLOUT;
    if (events & SLIRP_POLL_PRI) result |= POLLPRI;
    return result;
}
static int add_poll(int fd, int events, void *opaque) {
    struct usernet *net = opaque;
    if (net->descriptor_count == maximum_poll_fds) { net->failed = 1; return -1; }
    int index = net->descriptor_count++;
    net->descriptors[index] = (struct pollfd){.fd = fd, .events = poll_events(events)};
    return index;
}
static int get_revents(int index, void *opaque) {
    struct usernet *net = opaque;
    if (index < 0 || index >= net->descriptor_count) return SLIRP_POLL_ERR;
    short events = net->descriptors[index].revents;
    int result = 0;
    if (events & POLLIN) result |= SLIRP_POLL_IN;
    if (events & POLLOUT) result |= SLIRP_POLL_OUT;
    if (events & POLLPRI) result |= SLIRP_POLL_PRI;
    if (events & (POLLERR | POLLNVAL)) result |= SLIRP_POLL_ERR;
    if (events & POLLHUP) result |= SLIRP_POLL_HUP;
    return result;
}
static const int64_t nanoseconds_per_millisecond = 1000000;
static int64_t now_ms(struct usernet *net) { return clock_ns(net) / nanoseconds_per_millisecond; }
static void dispatch_timers(struct usernet *net) {
    int64_t now = now_ms(net);
    for (int count = 0; count < timer_dispatch_budget; count++) {
        struct timer *due = NULL;
        for (int i = 0; i < maximum_timers; i++) {
            if (net->timers[i].allocated && net->timers[i].armed && net->timers[i].deadline_ms <= now) {
                due = &net->timers[i];
                break;
            }
        }
        if (!due) break;
        due->armed = 0; // callback may free/rearm any timer, including itself
        due->callback(due->opaque);
    }
}
// Milliseconds until the earliest armed timer, at most `limit_ms`.
static uint32_t timer_timeout(struct usernet *net, uint32_t limit_ms) {
    int64_t now = now_ms(net);
    uint32_t timeout_ms = limit_ms;
    for (int i = 0; i < maximum_timers; i++) {
        if (!net->timers[i].allocated || !net->timers[i].armed) continue;
        int64_t remaining = net->timers[i].deadline_ms - now;
        if (remaining <= 0) return 0;
        if (remaining < (int64_t)timeout_ms) timeout_ms = (uint32_t)remaining;
    }
    return timeout_ms;
}
int32_t sk_usernet_wait(void *context, const int32_t *extra, int32_t extra_count, int32_t timeout_ms, uint64_t *ready) {
    struct usernet *net = context;
    if (!net || !ready || extra_count < 0 || extra_count > maximum_wait_extras || (extra_count && !extra) || timeout_ms < 0) return -1;
    *ready = 0;
    if (net->failed || !net->slirp) return -1;
    dispatch_timers(net);
    // The caller's descriptors take the first poll indices, so their revents
    // map straight to *ready bits; libslirp's follow.
    net->descriptor_count = 0;
    for (int32_t i = 0; i < extra_count; i++) {
        net->descriptors[net->descriptor_count++] = (struct pollfd){.fd = extra[i], .events = POLLIN};
    }
    // libslirp lowers the timeout for its own TCP timers; ours bound it too.
    uint32_t wait_ms = timer_timeout(net, (uint32_t)timeout_ms);
#if SLIRP_CHECK_VERSION(4, 9, 0)
    slirp_pollfds_fill_socket(net->slirp, &wait_ms, add_poll, net);
#else
    slirp_pollfds_fill(net->slirp, &wait_ms, add_poll, net);
#endif
    if (net->failed) return -1;
    if (net->repoll) wait_ms = 0;
    net->repoll = 0;
    int result = poll(net->descriptors, (nfds_t)net->descriptor_count, (int)wait_ms);
    if (result < 0 && errno == EINTR) return 0;
    if (result < 0) { net->failed = 1; return -1; }
    for (int32_t i = 0; i < extra_count; i++) {
        if (net->descriptors[i].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL)) *ready |= (uint64_t)1 << i;
    }
    slirp_pollfds_poll(net->slirp, 0, get_revents, net);
    // A wait that ended at a timer deadline runs that timer now, not on the
    // next call.
    dispatch_timers(net);
    return net->failed ? -1 : 0;
}
int32_t sk_usernet_poll(void *context) {
    uint64_t ready = 0;
    return sk_usernet_wait(context, NULL, 0, 0, &ready);
}
int32_t sk_usernet_send(void *context, const uint8_t *frame, int32_t length) {
    struct usernet *net = context;
    if (net->failed || !net->slirp || !frame || length < ethernet_header_bytes || length > maximum_frame_bytes) return -1;
    slirp_input(net->slirp, frame, length);
    return net->failed ? -1 : 0;
}
int32_t sk_usernet_receive(void *context, uint8_t *frame, int32_t capacity) {
    struct usernet *net = context;
    if (net->failed || !frame) return -1;
    if (!net->frame_count) return 0;
    struct frame *next = &net->frames[net->first_frame];
    if (capacity < next->length) return -1;
    memcpy(frame, next->bytes, (size_t)next->length);
    int length = next->length;
    net->first_frame = (net->first_frame + 1) % receive_slots;
    net->frame_count--;
    return length;
}
