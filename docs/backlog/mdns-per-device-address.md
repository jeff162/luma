# Answering each device with an address it can reach

## What it is

A server answers for `<MDNS_NAME>.local` with a single address: the one it reaches the network from,
chosen once at startup. A machine with more than one network adapter (a VPN, a virtual machine's
host-only network, container bridges) can end up advertising an address the other devices cannot
reach. The name then resolves on every device and nothing connects, and nothing on the server says why.
A laptop server that moves between Wi-Fi and a cable keeps advertising its old address until it is
restarted.

The fix is to answer each query with the server's address on the asking device's own subnet, worked out
when the query arrives, and to give no answer to a device on a subnet the server is not on.

## Where it stands

Not started. One design decision is owed (*The decision owed* below).

**Why it is wanted, from what has been seen:** on a Windows server, a VPN adapter holding only a
self-assigned `169.254.x.x` address had the lowest interface metric, and a virtual machine's host-only
adapter had the same metric as the LAN adapter. The route to the mDNS group picked the LAN address, but
the host-only adapter only lost a tie. A responder that instead took the first address the system
listed answered with the VPN adapter's, and no phone could reach the server.

## Done when

- A query from a device is answered with the server's address on that device's subnet. A query from a
  subnet the server has no address on gets no answer. A unit test with made-up adapter lists covers
  both, with a self-assigned adapter listed first.
- An Android phone and an iPhone both resolve the name on a server whose VPN adapter is listed before
  its LAN adapter.
- A server that moves from Wi-Fi to a cable is resolved at its new address without a restart.
- The name-conflict refusal at startup still works.
- `docs/operations.md` → *LAN server* no longer says the address is read once, at startup.

## How it works today

`backend/mdns.py` reads one address at startup (`_lan_address()`: the address the routing table uses to
reach the mDNS group) and registers a web service with python-zeroconf under that address. zeroconf
then answers the host name's address query with that same address on every adapter.

**Already handled, so not part of this work:** Android's resolver, which Chrome uses, asks from a port
other than 5353 and listens only there. RFC 6762 §6.7 says to answer such a query by unicast to that
port, repeating its ID and question. zeroconf 0.154 does that (`_handlers/query_handler.py`, the
`ucast_source` path). It does not cap that reply's TTL at 10 seconds, which the RFC says it SHOULD; no
problem from that has been seen.

## The decision owed

zeroconf gives every asker the same records, so choosing the address per asker means answering the host
name's address query outside it. The options:

1. **A small responder of Luma's own for the address query only**, while zeroconf keeps the service
   registration and the startup conflict probe. The service would be registered with no addresses of
   its own, so the host name's address comes only from the new responder. It needs a second listener on
   UDP 5353 in the same process, which works only if both sockets allow sharing the port
   (`SO_REUSEPORT` on Linux and macOS, `SO_REUSEADDR` on Windows). Check what zeroconf sets before
   relying on it. **Recommended**, because it replaces only the part that is wrong.
2. **Replace zeroconf entirely.** That is one listener and no port sharing, but the conflict probe, the
   service record, the goodbye packets when the server stops, and announcing on startup would all have
   to be written again.
3. **Register every usable address with zeroconf.** Rejected: devices are then given addresses they
   cannot reach and try them anyway, which is what the single address was chosen to avoid.

**Choosing the address:** take the adapter address whose subnet contains the asker's address. Skip
loopback and self-assigned (`169.254.0.0/16`) addresses, since no other device reaches the server
through them. Read the adapters at each query (`ifaddr`, already a dependency), so a changed address is
used the next time a device asks. IPv4 only, as now.
