// Use CHECK instead of assert: Release defines NDEBUG.
#include "usernet.h"
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "usernet settings check failed at line %d: %s (errno %d)\n", \
            __LINE__, #condition, errno); \
    exit(1); } } while (0)

enum {
    mtu = 1500, frame_capacity = 1514,
    ethernet_bytes = 14, ipv4_header_bytes = 20, udp_header_bytes = 8,
    ipv6_header_bytes = 40,
    // libslirp requires a complete BOOTP struct, including its 312-byte option area.
    bootp_fixed_bytes = 236, dhcp_options_bytes = 312,
    bootp_client_port = 68, bootp_server_port = 67,
    ethertype_ipv4 = 0x0800, ethertype_ipv6 = 0x86dd,
    protocol_udp = 17, protocol_icmpv6 = 58,
    icmpv6_router_solicitation = 133, icmpv6_router_advertisement = 134,
    router_advertisement_bytes = 16, ndp_source_link_address = 1, ndp_prefix_information = 3,
    prefix_on_link = 0x80, prefix_autonomous = 0x40,
    option_subnet_mask = 1, option_router = 3, option_dns = 6, option_hostname = 12,
    option_domain = 15, option_message_type = 53, option_server_id = 54,
    option_domain_search = 119, option_end = 255,
    dhcp_message_discover = 1, dhcp_message_offer = 2, bootp_request = 1, bootp_reply = 2,
    // Polling budget for frames libslirp may emit from a later checkpoint.
    poll_attempts = 200, poll_interval_us = 1000,
};
static const uint8_t guest_mac[6] = {0x02, 0x53, 0x4b, 0x00, 0x00, 0x01};

static uint32_t ipv4(unsigned a, unsigned b, unsigned c, unsigned d) {
    return (a << 24) | (b << 16) | (c << 8) | d; // host-order octets
}
static void put16(uint8_t *bytes, unsigned value) {
    bytes[0] = (uint8_t)(value >> 8);
    bytes[1] = (uint8_t)value;
}
static unsigned get16(const uint8_t *bytes) { return ((unsigned)bytes[0] << 8) | bytes[1]; }
static uint32_t get32(const uint8_t *bytes) {
    return ((uint32_t)bytes[0] << 24) | ((uint32_t)bytes[1] << 16) | ((uint32_t)bytes[2] << 8) | bytes[3];
}
static uint32_t sum_words(uint32_t sum, const uint8_t *bytes, size_t length) {
    for (size_t index = 0; index + 1 < length; index += 2) sum += get16(bytes + index);
    if (length % 2) sum += (uint32_t)bytes[length - 1] << 8;
    return sum;
}
static unsigned fold(uint32_t sum) {
    while (sum >> 16) sum = (sum & 0xffff) + (sum >> 16);
    return ~sum & 0xffff;
}

static void *configured(uint32_t network, uint32_t netmask, uint32_t host, uint32_t dhcp, uint32_t dns) {
    void *net = sk_usernet_create(mtu);
    CHECK(net != NULL);
    CHECK(sk_usernet_set_ipv4(net, network, netmask, host, dhcp, dns) == 0);
    return net;
}
static int receive_matching(void *net, uint8_t *frame, int (*matches)(const uint8_t *, int)) {
    for (int attempt = 0; attempt < poll_attempts; attempt++) {
        int length;
        while ((length = sk_usernet_receive(net, frame, frame_capacity)) > 0) {
            if (matches(frame, length)) return length;
        }
        CHECK(length == 0);
        CHECK(sk_usernet_poll(net) == 0);
        usleep(poll_interval_us);
    }
    return 0;
}

static size_t dhcp_discover(uint8_t *frame) {
    const size_t bootp_bytes = bootp_fixed_bytes + dhcp_options_bytes;
    const size_t ip_bytes = ipv4_header_bytes + udp_header_bytes + bootp_bytes;
    memset(frame, 0, ethernet_bytes + ip_bytes);
    memset(frame, 0xff, 6);
    memcpy(frame + 6, guest_mac, 6);
    put16(frame + 12, ethertype_ipv4);
    uint8_t *ip = frame + ethernet_bytes;
    ip[0] = 0x45; // version 4, five 32-bit header words
    put16(ip + 2, (unsigned)ip_bytes);
    ip[8] = 64; // TTL
    ip[9] = protocol_udp;
    memset(ip + 16, 0xff, 4); // destination 255.255.255.255
    put16(ip + 10, fold(sum_words(0, ip, ipv4_header_bytes)));
    uint8_t *udp = ip + ipv4_header_bytes;
    put16(udp, bootp_client_port);
    put16(udp + 2, bootp_server_port);
    put16(udp + 4, (unsigned)(udp_header_bytes + bootp_bytes));
    uint8_t *bootp = udp + udp_header_bytes;
    bootp[0] = bootp_request;
    bootp[1] = 1; // htype: Ethernet
    bootp[2] = 6; // hlen: MAC bytes
    bootp[4] = 0x5b; // xid, any value
    memcpy(bootp + 28, guest_mac, 6); // chaddr
    uint8_t *options = bootp + bootp_fixed_bytes;
    const uint8_t magic_cookie[] = {99, 130, 83, 99};
    memcpy(options, magic_cookie, sizeof(magic_cookie));
    options[4] = option_message_type;
    options[5] = 1;
    options[6] = dhcp_message_discover;
    options[7] = option_end;
    return ethernet_bytes + ip_bytes;
}
static const uint8_t *bootp_of(const uint8_t *frame, int length) {
    if (length < ethernet_bytes + ipv4_header_bytes + udp_header_bytes + bootp_fixed_bytes + 4) return NULL;
    if (get16(frame + 12) != ethertype_ipv4) return NULL;
    const uint8_t *ip = frame + ethernet_bytes;
    const int ip_header = (ip[0] & 0x0f) * 4;
    if (ip[9] != protocol_udp) return NULL;
    const uint8_t *udp = ip + ip_header;
    if (get16(udp + 2) != bootp_client_port) return NULL;
    return udp + udp_header_bytes;
}
static int is_dhcp_reply(const uint8_t *frame, int length) {
    const uint8_t *bootp = bootp_of(frame, length);
    return bootp && bootp[0] == bootp_reply;
}
// The option with `code`, or NULL. Sets *option_length.
static const uint8_t *dhcp_option(const uint8_t *frame, int length, int code, int *option_length) {
    const uint8_t *bootp = bootp_of(frame, length);
    const uint8_t *end = frame + length;
    const uint8_t *cursor = bootp + bootp_fixed_bytes + 4; // after the magic cookie
    while (cursor < end && *cursor != option_end) {
        if (*cursor == 0) { cursor++; continue; } // pad option
        if (cursor + 2 > end || cursor + 2 + cursor[1] > end) return NULL;
        if (*cursor == code) {
            *option_length = cursor[1];
            return cursor + 2;
        }
        cursor += 2 + cursor[1];
    }
    return NULL;
}
static int offer(void *net, uint8_t *reply) {
    uint8_t request[frame_capacity];
    const size_t length = dhcp_discover(request);
    CHECK(sk_usernet_send(net, request, (int32_t)length) == 0);
    return receive_matching(net, reply, is_dhcp_reply);
}
static void check_address_option(const uint8_t *frame, int length, int code, uint32_t expected) {
    int option_length = 0;
    const uint8_t *data = dhcp_option(frame, length, code, &option_length);
    CHECK(data != NULL && option_length == 4 && get32(data) == expected);
}

static void check_dhcp_settings(void) {
    // 192.168.76.0/24 with host .1, DNS .53 and leases from .100.
    void *net = configured(ipv4(192, 168, 76, 0), ipv4(255, 255, 255, 0), ipv4(192, 168, 76, 1),
                           ipv4(192, 168, 76, 100), ipv4(192, 168, 76, 53));
    const char hostname[] = "guest-1", domain[] = "example.test";
    CHECK(sk_usernet_set_hostname(net, (const uint8_t *)hostname, (int32_t)strlen(hostname)) == 0);
    CHECK(sk_usernet_set_domain(net, (const uint8_t *)domain, (int32_t)strlen(domain)) == 0);
    // Distinct suffixes prevent libslirp from compressing these names.
    const char first[] = "alpha.test", second[] = "beta.invalid";
    CHECK(sk_usernet_add_dns_search(net, (const uint8_t *)first, (int32_t)strlen(first)) == 0);
    CHECK(sk_usernet_add_dns_search(net, (const uint8_t *)second, (int32_t)strlen(second)) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    uint8_t reply[frame_capacity];
    int length = offer(net, reply);
    CHECK(length > 0);
    const uint8_t *bootp = bootp_of(reply, length);
    CHECK(get32(bootp + 16) == ipv4(192, 168, 76, 100)); // yiaddr: the first lease
    int option_length = 0;
    const uint8_t *type = dhcp_option(reply, length, option_message_type, &option_length);
    CHECK(type != NULL && option_length == 1 && type[0] == dhcp_message_offer);
    check_address_option(reply, length, option_subnet_mask, ipv4(255, 255, 255, 0));
    check_address_option(reply, length, option_router, ipv4(192, 168, 76, 1));
    check_address_option(reply, length, option_dns, ipv4(192, 168, 76, 53));
    check_address_option(reply, length, option_server_id, ipv4(192, 168, 76, 1));
    const uint8_t *name = dhcp_option(reply, length, option_hostname, &option_length);
    CHECK(name != NULL && option_length == (int)strlen(hostname) && memcmp(name, hostname, strlen(hostname)) == 0);
    name = dhcp_option(reply, length, option_domain, &option_length);
    CHECK(name != NULL && option_length == (int)strlen(domain) && memcmp(name, domain, strlen(domain)) == 0);
    const uint8_t search[] = {5, 'a','l','p','h','a', 4, 't','e','s','t', 0,
                              4, 'b','e','t','a', 7, 'i','n','v','a','l','i','d', 0};
    name = dhcp_option(reply, length, option_domain_search, &option_length);
    CHECK(name != NULL && option_length == (int)sizeof(search) && memcmp(name, search, sizeof(search)) == 0);
    sk_usernet_close(net);
}
static void check_dhcp_policy(void) {
    // Restricted mode omits the router and DNS options (bootp.c bootp_reply).
    void *restricted = configured(ipv4(10, 0, 2, 0), ipv4(255, 255, 255, 0), ipv4(10, 0, 2, 2),
                                  ipv4(10, 0, 2, 15), ipv4(10, 0, 2, 3));
    CHECK(sk_usernet_set_restricted(restricted, 1) == 0);
    CHECK(sk_usernet_reset(restricted) == 0);
    uint8_t reply[frame_capacity];
    int length = offer(restricted, reply);
    CHECK(length > 0);
    int option_length = 0;
    CHECK(dhcp_option(reply, length, option_router, &option_length) == NULL);
    CHECK(dhcp_option(reply, length, option_dns, &option_length) == NULL);
    check_address_option(reply, length, option_subnet_mask, ipv4(255, 255, 255, 0));
    sk_usernet_close(restricted);
    // disable_dhcp: no reply at all.
    void *silent = configured(ipv4(10, 0, 2, 0), ipv4(255, 255, 255, 0), ipv4(10, 0, 2, 2),
                              ipv4(10, 0, 2, 15), ipv4(10, 0, 2, 3));
    CHECK(sk_usernet_set_dhcp(silent, 0) == 0);
    CHECK(sk_usernet_reset(silent) == 0);
    CHECK(offer(silent, reply) == 0);
    sk_usernet_close(silent);
}

// Router solicitations require hop limit 255.
static size_t router_solicitation(uint8_t *frame) {
    const size_t icmp_bytes = 8 + 8; // RS header and one 8-byte option
    memset(frame, 0, ethernet_bytes + ipv6_header_bytes + icmp_bytes);
    // IPv6 multicast maps to 33:33 followed by the address's last 32 bits.
    const uint8_t all_routers_mac[6] = {0x33, 0x33, 0, 0, 0, 2};
    memcpy(frame, all_routers_mac, 6);
    memcpy(frame + 6, guest_mac, 6);
    put16(frame + 12, ethertype_ipv6);
    uint8_t *ip = frame + ethernet_bytes;
    ip[0] = 0x60; // version 6
    put16(ip + 4, (unsigned)icmp_bytes);
    ip[6] = protocol_icmpv6;
    ip[7] = 255;
    const uint8_t source[16] = {0xfe, 0x80, 0, 0, 0, 0, 0, 0, 0x00, 0x53, 0x4b, 0xff, 0xfe, 0x00, 0x00, 0x01};
    const uint8_t all_routers[16] = {0xff, 0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2};
    memcpy(ip + 8, source, 16);
    memcpy(ip + 24, all_routers, 16);
    uint8_t *icmp = ip + ipv6_header_bytes;
    icmp[0] = icmpv6_router_solicitation;
    icmp[8] = ndp_source_link_address;
    icmp[9] = 1; // length in 8-byte units
    memcpy(icmp + 10, guest_mac, 6);
    uint32_t sum = sum_words(0, ip + 8, 32);
    sum += (uint32_t)icmp_bytes;
    sum += protocol_icmpv6;
    put16(icmp + 2, fold(sum_words(sum, icmp, icmp_bytes)));
    return ethernet_bytes + ipv6_header_bytes + icmp_bytes;
}
static const uint8_t *router_advertisement(const uint8_t *frame, int length) {
    if (length < ethernet_bytes + ipv6_header_bytes + router_advertisement_bytes) return NULL;
    if (get16(frame + 12) != ethertype_ipv6) return NULL;
    const uint8_t *ip = frame + ethernet_bytes;
    if (ip[6] != protocol_icmpv6 || ip[40] != icmpv6_router_advertisement) return NULL;
    return ip + ipv6_header_bytes;
}
static int is_router_advertisement(const uint8_t *frame, int length) {
    return router_advertisement(frame, length) != NULL;
}
static void check_router_advertisement(void) {
    void *net = configured(ipv4(10, 0, 2, 0), ipv4(255, 255, 255, 0), ipv4(10, 0, 2, 2),
                           ipv4(10, 0, 2, 15), ipv4(10, 0, 2, 3));
    const uint8_t prefix[16] = {0xfd, 0x00, 0, 1, 0, 2, 0, 3}; // fd00:1:2:3::/64
    uint8_t host[16], dns[16];
    memcpy(host, prefix, 16);
    memcpy(dns, prefix, 16);
    host[15] = 2;
    dns[15] = 3;
    CHECK(sk_usernet_set_ipv6(net, prefix, 129, host, dns) == -1);
    CHECK(sk_usernet_set_ipv6(net, prefix, 64, host, dns) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    uint8_t request[frame_capacity], reply[frame_capacity];
    const size_t request_length = router_solicitation(request);
    CHECK(sk_usernet_send(net, request, (int32_t)request_length) == 0);
    int length = receive_matching(net, reply, is_router_advertisement);
    CHECK(length > 0);
    const uint8_t *icmp = router_advertisement(reply, length);
    const uint8_t *end = reply + length;
    const uint8_t *option = icmp + router_advertisement_bytes;
    int found = 0;
    while (option + 2 <= end && option[1] != 0 && option + option[1] * 8 <= end) {
        if (option[0] == ndp_prefix_information) {
            CHECK(option[2] == 64);
            CHECK((option[3] & (prefix_on_link | prefix_autonomous)) == (prefix_on_link | prefix_autonomous));
            CHECK(memcmp(option + 16, prefix, 16) == 0);
            found = 1;
        }
        option += option[1] * 8;
    }
    CHECK(found);
    sk_usernet_close(net);
}

static void check_setter_bounds(void) {
    void *net = sk_usernet_create(mtu);
    CHECK(net != NULL);
    uint8_t name[300];
    memset(name, 'a', sizeof(name));
    CHECK(sk_usernet_set_hostname(net, name, 32) == 0);
    CHECK(sk_usernet_set_hostname(net, name, 33) == -1); // client_hostname[33]
    CHECK(sk_usernet_set_domain(net, name, 253) == 0);
    CHECK(sk_usernet_set_domain(net, name, 254) == -1);
    CHECK(sk_usernet_set_domain(net, name, 0) == -1);
    name[3] = 0;
    CHECK(sk_usernet_set_hostname(net, name, 8) == -1); // embedded NUL
    name[3] = 'a';
    for (int index = 0; index < 8; index++) CHECK(sk_usernet_add_dns_search(net, name, 10) == 0);
    CHECK(sk_usernet_add_dns_search(net, name, 10) == -1);
    CHECK(sk_usernet_set_restricted(net, 2) == -1);
    CHECK(sk_usernet_forward6(net, 0, name, 1, name, 1) == SK_USERNET_FORWARD_BROKEN); // no context yet
    sk_usernet_close(net);
}

// A free loopback port of `kind` for `family`, released before return.
static uint16_t free_port(int family, int kind) {
    struct sockaddr_storage storage = {0};
    socklen_t length;
    if (family == AF_INET6) {
        struct sockaddr_in6 *address = (struct sockaddr_in6 *)&storage;
        address->sin6_family = AF_INET6;
        address->sin6_addr = in6addr_loopback;
        length = sizeof(*address);
    } else {
        struct sockaddr_in *address = (struct sockaddr_in *)&storage;
        address->sin_family = AF_INET;
        address->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        length = sizeof(*address);
    }
    int fd = socket(family, kind, 0);
    CHECK(fd >= 0);
    CHECK(bind(fd, (struct sockaddr *)&storage, length) == 0);
    CHECK(getsockname(fd, (struct sockaddr *)&storage, &length) == 0);
    CHECK(close(fd) == 0);
    return family == AF_INET6 ? ntohs(((struct sockaddr_in6 *)&storage)->sin6_port)
                              : ntohs(((struct sockaddr_in *)&storage)->sin_port);
}
static int connect_ipv6_loopback(uint16_t port) {
    struct sockaddr_in6 address = {.sin6_family = AF_INET6, .sin6_port = htons(port), .sin6_addr = in6addr_loopback};
    int fd = socket(AF_INET6, SOCK_STREAM, 0);
    CHECK(fd >= 0);
    int result = connect(fd, (struct sockaddr *)&address, sizeof(address));
    CHECK(close(fd) == 0);
    return result;
}
static void check_ipv6_forwarding(void) {
    void *net = configured(ipv4(10, 0, 2, 0), ipv4(255, 255, 255, 0), ipv4(10, 0, 2, 2),
                           ipv4(10, 0, 2, 15), ipv4(10, 0, 2, 3));
    const uint8_t prefix[16] = {0xfd, 0x00};
    uint8_t host[16] = {0xfd, 0x00}, dns[16] = {0xfd, 0x00}, guest[16] = {0xfd, 0x00};
    host[15] = 2;
    dns[15] = 3;
    guest[15] = 0x15;
    CHECK(sk_usernet_set_ipv6(net, prefix, 64, host, dns) == 0);
    CHECK(sk_usernet_reset(net) == 0);
    const uint8_t loopback[16] = {[15] = 1}, any[16] = {0};
    // Retry if another process takes the port between reservation and bind.
    const int bind_attempts = 8;
    uint16_t port = 0;
    int result = SK_USERNET_FORWARD_IN_USE;
    for (int attempt = 0; attempt < bind_attempts && result == SK_USERNET_FORWARD_IN_USE; attempt++) {
        port = free_port(AF_INET6, SOCK_STREAM);
        result = sk_usernet_forward6(net, 0, loopback, port, guest, 22);
    }
    CHECK(result == SK_USERNET_FORWARD_OK);
    CHECK(connect_ipv6_loopback(port) == 0); // the listener accepts
    CHECK(sk_usernet_forward6(net, 0, loopback, port, guest, 22) == SK_USERNET_FORWARD_IN_USE);
    CHECK(sk_usernet_forward6(net, 1, loopback, port, guest, 22) == SK_USERNET_FORWARD_OK); // UDP port space
    CHECK(sk_usernet_unforward6(net, 0, any, port) == SK_USERNET_FORWARD_FAILED); // exact address only
    CHECK(sk_usernet_unforward6(net, 0, loopback, port) == SK_USERNET_FORWARD_OK);
    CHECK(connect_ipv6_loopback(port) == -1 && errno == ECONNREFUSED);
    CHECK(sk_usernet_unforward6(net, 1, loopback, port) == SK_USERNET_FORWARD_OK);
    // IPV6_V6ONLY: IPv4 and IPv6 wildcard listeners share one port number.
    uint16_t shared = 0;
    result = SK_USERNET_FORWARD_IN_USE;
    for (int attempt = 0; attempt < bind_attempts && result == SK_USERNET_FORWARD_IN_USE; attempt++) {
        shared = free_port(AF_INET, SOCK_STREAM);
        result = sk_usernet_forward(net, 0, 0, shared, ipv4(10, 0, 2, 15), 22);
    }
    CHECK(result == SK_USERNET_FORWARD_OK);
    CHECK(sk_usernet_forward6(net, 0, any, shared, guest, 22) == SK_USERNET_FORWARD_OK);
    sk_usernet_close(net);
}

int main(void) {
    check_setter_bounds();
    check_dhcp_settings();
    check_dhcp_policy();
    check_router_advertisement();
    check_ipv6_forwarding();
    puts("usernet settings: DHCP addresses and names, restricted and disabled DHCP, RA prefix, IPv6 forwarding");
    return 0;
}
