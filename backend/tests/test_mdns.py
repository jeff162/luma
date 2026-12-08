"""Answering for the server's `.local` name with the address each asking device can reach.

What only a device on a real network can otherwise show: which address a device on a given subnet is
told when the server has several adapters, and the two reply forms (to the group, and by unicast to a
querier that is not a full mDNS participant).
"""

import ifaddr
from zeroconf import DNSIncoming, DNSOutgoing, DNSQuestion
from zeroconf.const import _CLASS_IN, _FLAGS_QR_QUERY, _TYPE_A

from backend import mdns

HOSTNAME = "ledger.local."


def _adapter(name: str, address: str, prefix: int) -> ifaddr.Adapter:
    return ifaddr.Adapter(name, name, [ifaddr.IP(address, prefix, name)])


# Listed in the order that broke the single address: a VPN holding only a self-assigned address first, a
# virtual machine's host-only network next, the LAN last.
ADAPTERS = [
    _adapter("vpn", "169.254.12.7", 16),
    _adapter("host-only", "192.168.56.1", 24),
    _adapter("lan", "192.0.2.10", 24),
    _adapter("loopback", "127.0.0.1", 8),
]


def test_each_device_is_given_the_address_on_its_own_subnet():
    assert mdns.address_for("192.0.2.77", ADAPTERS) == "192.0.2.10"
    assert mdns.address_for("192.168.56.20", ADAPTERS) == "192.168.56.1"


def test_a_device_on_no_subnet_of_this_machine_gets_no_address():
    assert mdns.address_for("198.51.100.4", ADAPTERS) is None
    # A self-assigned address reaches nothing beyond its own link, so it is never given out.
    assert mdns.address_for("169.254.40.1", ADAPTERS) is None


def _query(name: str = HOSTNAME, id_: int = 0) -> bytes:
    out = DNSOutgoing(_FLAGS_QR_QUERY, multicast=not id_, id_=id_)
    out.add_question(DNSQuestion(name, _TYPE_A, _CLASS_IN))
    return out.packets()[0]


def test_a_full_participant_is_answered_to_the_group_out_of_its_subnets_adapter():
    payload, destination, interface = mdns.reply_to(_query(), ("192.0.2.77", 5353), HOSTNAME, ADAPTERS)
    [record] = DNSIncoming(payload).answers()
    assert destination == mdns.MDNS_GROUP and interface == "192.0.2.10"
    assert record.address == bytes([192, 0, 2, 10]) and record.ttl == mdns.ADDRESS_TTL


def test_a_legacy_querier_is_answered_at_its_own_port_with_its_id_and_question():
    """Android's resolver, which Chrome uses, asks from another port and listens only there (RFC 6762 §6.7)."""
    source = ("192.0.2.77", 40123)
    payload, destination, _ = mdns.reply_to(_query(id_=4242), source, HOSTNAME, ADAPTERS)
    reply = DNSIncoming(payload)
    [record] = reply.answers()
    assert destination == source and reply.id == 4242
    assert [question.name for question in reply.questions] == [HOSTNAME]
    assert record.ttl <= mdns.LEGACY_UNICAST_TTL


def test_only_the_advertised_name_from_a_reachable_subnet_is_answered():
    assert mdns.reply_to(_query("other.local."), ("192.0.2.77", 5353), HOSTNAME, ADAPTERS) is None
    assert mdns.reply_to(_query(), ("198.51.100.4", 5353), HOSTNAME, ADAPTERS) is None
