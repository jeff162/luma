# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Advertising the server's name on the local network, so a device reaches `luma.local` without knowing
which machine the server is on.

A machine already answers for its own host name; this is a *second* name for it, which nothing publishes
unless a responder in the process does. It is server mode's alone (`backend/desktop.py`), and the name is
load-bearing rather than a convenience where a proxy is in front: a passkey needs a host that is a name,
and the proxy's certificate is issued for this one (`docs/security-model.md` -> "Transport security").

Three decisions:

- **A name somebody else answers for refuses the start.** Two servers sharing a name would have devices
  reaching whichever answered first, with a certificate for the other. The library registers a host name
  without asking whether it is taken, so the question is asked here first. An answer made only of this
  machine's own addresses is not somebody else: it is the operating system's responder, on a machine
  whose host name happens to be the configured one. A second installation on this same machine is the
  case that exemption cannot see, and the library does catch that one: the two would register the same
  service.
- **Each device is told the address it can reach: this machine's address on the asker's own subnet**,
  worked out from the adapters as they are when the question arrives. A device on no subnet this machine
  is on gets no answer. One address for everyone was wrong on a machine with more than one adapter (a
  VPN, a virtual machine's host-only network, container bridges), and every address for everyone hands
  devices ones they cannot route to and try anyway. Loopback and self-assigned (`169.254/16`) addresses
  are never given, since no other device reaches the server through them. IPv4 only.
- **What is registered is a web service**, because the library answers for a host name only as part of
  one. Behind a proxy it is HTTPS on the standard port — the proxy's, which this process does not
  configure and so takes on trust. Bound to the network directly it is plain HTTP on the process's own
  port. It is registered with no address, which leaves the library silent about the host name, so the
  address query is answered only by `_AddressResponder`, a second listener on the mDNS port: the library
  gives every asker the same records. The two share the port because both set the address- and
  port-reuse options; a query sent by unicast straight to port 5353 then reaches only one of them, and
  goes unanswered if it is the library's, which a querier survives by retrying.

The import is deferred so a desktop start neither pays for the responder nor depends on it.
"""

import errno
import ipaddress
import logging
import re
import select
import socket
import struct
import threading
import time

MDNS_DOMAIN = "local"
MDNS_PORT = 5353
MDNS_GROUP = ("224.0.0.251", MDNS_PORT)
HTTPS_SERVICE = "_https._tcp.local."
HTTP_SERVICE = "_http._tcp.local."
HTTPS_PORT = 443
# Long enough for a responder on the same network to answer; the wait is paid once per start.
PROBE_TIMEOUT_MS = 1500
# RFC 6762 §10: a host's address record lives two minutes in a cache.
ADDRESS_TTL = 120
# RFC 6762 §6.7: a querier that is not a full mDNS participant gets at most ten seconds.
LEGACY_UNICAST_TTL = 10
# How often the adapters are read for a new or lost address, which is also the longest a stop waits.
REFRESH_SECONDS = 1.0
# The most a query can occupy (RFC 6762 §17).
MAX_PACKET = 9000

_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_log = logging.getLogger(__name__)


class MdnsError(Exception):
    """The name cannot be advertised. The message is written for the person starting the server."""


def normalize_name(configured: str) -> str:
    """The single label to advertise under `.local`. A value typed with the suffix means the same thing;
    anything that is not one label is refused rather than repaired, since the proxy's certificate has to
    be issued for exactly the name that ends up on the network."""
    name = configured.strip().lower().rstrip(".")
    if name.endswith(f".{MDNS_DOMAIN}"):
        name = name[: -len(MDNS_DOMAIN) - 1]
    if not _LABEL.fullmatch(name):
        raise MdnsError(
            f"MDNS_NAME is {configured!r}, which is not a host name: use letters, digits and hyphens only."
        )
    return name


def answered_by_another_machine(answered: set[str], own: set[str]) -> bool:
    return bool(answered - own)


def _adapters() -> list:
    import ifaddr

    return ifaddr.get_adapters()


def _own_addresses() -> set[str]:
    return {ip.ip for adapter in _adapters() for ip in adapter.ips if isinstance(ip.ip, str)}


def usable_networks(adapters) -> list[ipaddress.IPv4Interface]:
    """This machine's IPv4 addresses another device could reach it at, each with its subnet."""
    usable = []
    for adapter in adapters:
        for ip in adapter.ips:
            if not isinstance(ip.ip, str):  # ifaddr gives an IPv6 address as a tuple
                continue
            interface = ipaddress.IPv4Interface(f"{ip.ip}/{ip.network_prefix}")
            if not (interface.ip.is_loopback or interface.ip.is_link_local):
                usable.append(interface)
    return usable


def address_for(asker: str, adapters) -> str | None:
    """The address to tell `asker`: this machine's on the asker's subnet, the narrowest if several
    contain it, or None when the asker shares no subnet with this machine."""
    try:
        asking = ipaddress.IPv4Address(asker)
    except ValueError:
        return None
    containing = [net for net in usable_networks(adapters) if asking in net.network]
    if not containing:
        return None
    return str(max(containing, key=lambda net: net.network.prefixlen).ip)


def _address_record(hostname: str, address: str, ttl: int):
    from zeroconf import DNSAddress
    from zeroconf.const import _CLASS_IN_UNIQUE, _TYPE_A

    return DNSAddress(hostname, _TYPE_A, _CLASS_IN_UNIQUE, ttl, socket.inet_aton(address))


def _response(record, legacy_query=None) -> bytes:
    """A response carrying `record`. To a legacy query it repeats the query's ID and questions, and the
    record loses its cache-flush bit, which only a full mDNS participant understands."""
    from zeroconf import DNSOutgoing
    from zeroconf.const import _FLAGS_AA, _FLAGS_QR_RESPONSE

    if legacy_query is None:
        out = DNSOutgoing(_FLAGS_QR_RESPONSE | _FLAGS_AA)
    else:
        query, questions = legacy_query
        out = DNSOutgoing(_FLAGS_QR_RESPONSE | _FLAGS_AA, multicast=False, id_=query.id)
        for question in questions:
            out.add_question(question)
    out.add_answer_at_time(record, 0)
    return out.packets()[0]


def reply_to(packet: bytes, source: tuple[str, int], hostname: str, adapters):
    """The reply to one received packet, as `(payload, destination, interface address)`, or None when it
    asks nothing this responder answers. RFC 6762 §6.7: a query from a port other than 5353 (Android's
    resolver, which Chrome uses) comes from a querier listening only there, so it is answered by unicast
    to that port, repeating its ID and question. Any other is answered to the group, out of the adapter
    whose address is given, unless the asker's cache already holds the record (§7.1)."""
    from zeroconf import DNSIncoming
    from zeroconf.const import _CLASS_IN, _CLASS_MASK, _TYPE_A, _TYPE_ANY

    query = DNSIncoming(packet, source)
    if not query.valid or not query.is_query():
        return None
    asked = [
        question for question in query.questions
        if question.name.lower() == hostname
        and question.type in (_TYPE_A, _TYPE_ANY)
        and question.class_ & _CLASS_MASK == _CLASS_IN
    ]
    if not asked:
        return None
    address = address_for(source[0], adapters)
    if address is None:
        return None
    if source[1] != MDNS_PORT:
        record = _address_record(hostname, address, LEGACY_UNICAST_TTL)
        return _response(record, (query, asked)), source, address
    record = _address_record(hostname, address, ADDRESS_TTL)
    if record.suppressed_by(query):
        return None
    return _response(record), MDNS_GROUP, address


class _AddressResponder:
    """Answers the address query for `hostname` on every adapter, until `close()`.

    - Multicast arrives only on an adapter whose group membership was taken, so the adapters are read
      again every `REFRESH_SECONDS` and a new address joins the group then. That, with the per-query
      choice of address, is what lets a server that moves from Wi-Fi to a cable be found without a
      restart.
    - A new address is announced (RFC 6762 §8.3: twice, a second apart), which also replaces a cached
      old address in devices on that subnet. Closing sends each address with a zero TTL (§10.1), so
      devices drop it at once instead of holding a dead address until it expires.
    """

    def __init__(self, hostname: str):
        self.hostname = hostname
        self._sock = self._listening_socket()
        self._joined: set[str] = set()
        self._announce_again: set[str] = set()
        self._stop = threading.Event()
        self._refresh()
        self._thread = threading.Thread(target=self._run, name="mdns-address", daemon=True)
        self._thread.start()

    @staticmethod
    def _listening_socket() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            # Packed as one byte, which every platform accepts for these two (OpenBSD accepts nothing else).
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("B", 255))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, struct.pack("B", 1))
            sock.bind(("", MDNS_PORT))
        except OSError:
            sock.close()
            raise
        return sock

    def _membership(self, option: int, address: str) -> None:
        self._sock.setsockopt(
            socket.IPPROTO_IP, option, socket.inet_aton(MDNS_GROUP[0]) + socket.inet_aton(address),
        )

    def _send(self, payload: bytes, destination: tuple[str, int], address: str) -> None:
        try:
            self._sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
            self._sock.sendto(payload, destination)
        except OSError:
            pass  # the adapter went away since it was read; the next refresh drops it

    def _announce(self, addresses, ttl: int) -> None:
        for address in addresses:
            self._send(_response(_address_record(self.hostname, address, ttl)), MDNS_GROUP, address)

    def _refresh(self) -> None:
        current = {str(net.ip) for net in usable_networks(_adapters())}
        self._announce(self._announce_again & current, ADDRESS_TTL)
        self._announce_again = set()
        for address in current - self._joined:
            try:
                self._membership(socket.IP_ADD_MEMBERSHIP, address)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:  # anything else is retried at the next refresh
                    continue
            self._joined.add(address)
            self._announce_again.add(address)
            self._announce([address], ADDRESS_TTL)
        for address in self._joined - current:
            try:
                self._membership(socket.IP_DROP_MEMBERSHIP, address)
            except OSError:
                pass  # the system dropped it with the address
            self._joined.discard(address)

    def _run(self) -> None:
        next_refresh = time.monotonic() + REFRESH_SECONDS
        while not self._stop.is_set():
            try:
                readable, _, _ = select.select([self._sock], [], [], REFRESH_SECONDS)
                if readable:
                    packet, source = self._sock.recvfrom(MAX_PACKET)
                    reply = reply_to(packet, source, self.hostname, _adapters())
                    if reply is not None:
                        self._send(*reply)
                if time.monotonic() >= next_refresh:
                    self._refresh()
                    next_refresh = time.monotonic() + REFRESH_SECONDS
            except Exception:
                # One bad packet or adapter read must not end the answering for the life of the server.
                _log.exception("Answering for %s", self.hostname)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._announce(self._joined, 0)
        self._sock.close()


class Advertisement:
    """A name being answered for, until `close()` withdraws it."""

    def __init__(self, hostname: str, responder, address_responder: _AddressResponder):
        self.hostname = hostname
        self._responder = responder
        self._address_responder = address_responder

    def close(self) -> None:
        self._responder.close()
        self._address_responder.close()


def advertise(configured_name: str, *, plain_http_port: int | None = None) -> Advertisement:
    """Start answering for `<name>.local`, or raise `MdnsError` saying why not. `plain_http_port` is the
    process's own port when it is on the network directly; without one a TLS proxy is what devices
    reach."""
    name = normalize_name(configured_name)
    hostname = f"{name}.{MDNS_DOMAIN}"

    from zeroconf import AddressResolver, IPVersion, NonUniqueNameException, ServiceInfo, Zeroconf

    def in_use(by: str) -> MdnsError:
        return MdnsError(
            f"The name {hostname} is already in use on this network (by {by}). "
            "Set MDNS_NAME to a different name for this installation."
        )

    def no_network(detail: str) -> MdnsError:
        return MdnsError(
            f"Could not advertise {hostname}: this machine has no local network to advertise it on ({detail})."
        )

    if not usable_networks(_adapters()):
        raise no_network("it has no address another device could reach")
    try:
        responder = Zeroconf(ip_version=IPVersion.V4Only)
    except OSError as exc:
        raise no_network(str(exc)) from exc

    address_responder = None

    def close_all() -> None:
        responder.close()
        if address_responder is not None:
            address_responder.close()

    try:
        resolver = AddressResolver(f"{hostname}.")
        if resolver.request(responder, PROBE_TIMEOUT_MS):
            answered = set(resolver.parsed_addresses(IPVersion.V4Only))
            if answered_by_another_machine(answered, _own_addresses()):
                raise in_use(", ".join(sorted(answered)))
        service = HTTPS_SERVICE if plain_http_port is None else HTTP_SERVICE
        responder.register_service(ServiceInfo(
            service,
            f"{name}.{service}",
            addresses=[],
            port=HTTPS_PORT if plain_http_port is None else plain_http_port,
            server=f"{hostname}.",
        ))
        # Started only once the name is known to be this installation's: closing it sends goodbyes for
        # the name, which would withdraw another installation's answer.
        address_responder = _AddressResponder(f"{hostname}.")
    except MdnsError:
        close_all()
        raise
    except NonUniqueNameException as exc:
        close_all()
        raise in_use("another installation on this machine") from exc
    except Exception as exc:
        close_all()
        raise MdnsError(f"Could not advertise {hostname}: {exc}") from exc
    return Advertisement(hostname, responder, address_responder)
