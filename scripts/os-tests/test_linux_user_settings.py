#!/usr/bin/env python3
"""--net user settings acceptance: addressing, DHCP names, restrict, host-loopback, dhcp=off.

Each profile boots the BusyBox shell guest. Expected values are written here
independently of the Yugo settings code. Host services bind loopback only; no
Internet access, host interface change or elevated privilege is required.
"""
import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
import subprocess
import threading

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_forwarding import available_port, released
from test_linux import Guest, PROMPT
from test_linux_forwarding import TCP_SERVICE, tcp_echo
from test_linux_network import DIGEST, HttpHandler, Traffic, command

# A udhcpc script that prints what DHCP delivered, then applies it with the
# fixture's own script. BusyBox udhcpc exports options as environment
# variables; $search holds option 119 (FEATURE_UDHCP_RFC3397).
SHOW_SCRIPT = ("printf '#!/bin/sh\\necho \"DHCP_$1 ip=$ip subnet=$subnet router=$router dns=$dns "
               "hostname=$hostname domain=$domain search=$search END\"\\nexec /etc/udhcpc.script \"$@\"\\n' "
               ">/tmp/show && /bin/busybox chmod +x /tmp/show && echo SCRIPT_OK")
DHCP = "/bin/busybox udhcpc -i eth0 -q -n -t 3 -T 1 -s /tmp/show"


def boot(args, net, forwards=()):
    options = ["--net", net]
    for rule in forwards:
        options += ["--hostfwd", rule]
    guest = Guest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                   "--initrd", str(args.initrd.resolve()), *options, "--timeout-ms", "90000"], tty=True)
    guest.expect(PROMPT)
    command(guest, SHOW_SCRIPT, b"\r\nSCRIPT_OK\r\n")
    return guest


def lease(guest, expected):
    report = command(guest, f"{DHCP} && echo DHCP_OK", b"\r\nDHCP_OK\r\n")
    assert expected.encode() in report, report
    return report


def guest_service(guest):
    command(guest, f"/bin/busybox nc -lk -p {TCP_SERVICE} -e /bin/cat >/tmp/tcp.log 2>&1 &", PROMPT)
    for _ in range(50):
        report = command(guest, "cat /proc/net/tcp; echo LISTENING", b"\r\nLISTENING\r\n")
        if f":{TCP_SERVICE:04X}".encode() in report:
            return
    raise AssertionError("guest TCP service did not start")


def blocked_download(guest, address, port):
    # wget fails quickly: restricted mode resets the SYN, and host-loopback=off
    # answers with ICMP unreachable.
    command(guest, f"/bin/busybox wget -q -T 5 -O /tmp/blocked http://{address}:{port}/data || echo BLOCKED",
            b"\r\nBLOCKED\r\n")


def shut_down(guest):
    guest.send(b"poweroff -f\n")
    guest.finish()


def custom_addresses_and_names(args, http_port):
    port = available_port()
    net = ("user,net=10.9.8.0/24,host=10.9.8.1,dns=10.9.8.53,dhcpstart=10.9.8.100,"
           "hostname=sk-guest,domainname=example.test,dnssearch=alpha.test,dnssearch=beta.invalid")
    guest = boot(args, net, [f"tcp::{port}-:{TCP_SERVICE}"])
    try:
        lease(guest, "DHCP_bound ip=10.9.8.100 subnet=255.255.255.0 router=10.9.8.1 dns=10.9.8.53 "
                     "hostname=sk-guest domain=example.test search=alpha.test beta.invalid END")
        report = command(guest, "cat /etc/resolv.conf; echo RESOLV", b"\r\nRESOLV\r\n")
        assert b"nameserver 10.9.8.53" in report, report
        command(guest, "/bin/busybox ping -c 2 -W 2 10.9.8.1", b"2 packets received")
        command(guest, f"/bin/busybox wget -q -O /tmp/packet http://10.9.8.1:{http_port}/data && "
                       "/bin/busybox sha256sum /tmp/packet", DIGEST)
        # The rule names no guest, so it targets the first lease, 10.9.8.100.
        guest_service(guest)
        tcp_echo(port)
        shut_down(guest)
    finally:
        guest.close()
    released(port)


def restricted(args, http_port):
    port = available_port()
    guest = boot(args, "user,restrict=on", [f"tcp::{port}-:{TCP_SERVICE}"])
    try:
        # libslirp's bootp.c omits the router and DNS options when restricted.
        lease(guest, "DHCP_bound ip=10.0.2.15 subnet=255.255.255.0 router= dns= ")
        # Echo to the host address is answered by libslirp itself (ip_icmp.c).
        command(guest, "/bin/busybox ping -c 2 -W 2 10.0.2.2", b"2 packets received")
        blocked_download(guest, "10.0.2.2", http_port)
        guest_service(guest)
        tcp_echo(port)
        shut_down(guest)
    finally:
        guest.close()
    released(port)


def without_host_loopback(args, http_port):
    port = available_port()
    guest = boot(args, "user,host-loopback=off", [f"tcp::{port}-:{TCP_SERVICE}"])
    try:
        lease(guest, "DHCP_bound ip=10.0.2.15 subnet=255.255.255.0 router=10.0.2.2 dns=10.0.2.3 ")
        blocked_download(guest, "10.0.2.2", http_port)
        # Inbound forwarding does not use the guest's view of the host address.
        guest_service(guest)
        tcp_echo(port)
        shut_down(guest)
    finally:
        guest.close()
    released(port)


def without_dhcp(args):
    guest = boot(args, "user,dhcp=off")
    try:
        report = command(guest, f"{DHCP} || echo NO_LEASE", b"\r\nNO_LEASE\r\n")
        assert b"DHCP_bound" not in report, report
        command(guest, "/bin/busybox ifconfig eth0 10.0.2.15 netmask 255.255.255.0 up && echo STATIC_OK",
                b"\r\nSTATIC_OK\r\n")
        command(guest, "/bin/busybox ping -c 2 -W 2 10.0.2.2", b"2 packets received")
        shut_down(guest)
    finally:
        guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--initrd", type=Path, required=True)
    args = parser.parse_args()
    # Settings that cannot work are refused before the guest starts.
    for net in ("user,net=10.0.2.0/28", "user,dhcp=off,hostname=guest", "user,ipv6-net=fd00::/64"):
        result = subprocess.run([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()), "--net", net],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        assert result.returncode == 2 and not result.stdout, result
    traffic = Traffic()
    with ThreadingHTTPServer(("127.0.0.1", 0), HttpHandler) as http:
        http.traffic = traffic
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            custom_addresses_and_names(args, http.server_port)
            restricted(args, http.server_port)
            without_host_loopback(args, http.server_port)
            without_dhcp(args)
        finally:
            http.shutdown()
            thread.join()
    assert not traffic.errors, traffic.errors
    print("linux user settings: custom subnet and DHCP names, restrict, host-loopback off, dhcp off")


if __name__ == "__main__":
    main()
