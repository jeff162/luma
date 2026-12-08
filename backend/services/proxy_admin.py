# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Reaching the reverse proxy's admin API, which is how the server reads the proxy's root certificate and
how it stops a proxy it started.

**Whoever reaches that API controls the proxy.** It accepts a new configuration from anyone who can
connect, and a configuration can have the proxy issue a certificate for any name from the authority
every device has been told to trust. Caddy's default address, `localhost:2019`, is open to every program
and account on the machine, so where the address is this installation's to choose it is not that one:

- **A proxy the server starts itself** (`backend/managed_proxy.py`) answers on a socket in the data
  directory that only the server's account can open, or on Windows, whose Python cannot open such a
  socket, has no admin API at all.
- **A proxy installed separately** is configured by whoever installed it, so its address is a setting,
  `PROXY_ADMIN_ADDRESS`, which defaults to Caddy's. `--caddyfile` prints the setting into the proxy's
  global options, so the two agree, and Settings -> Security checklist reports which kind of address it
  is (`docs/security-model.md` -> *Best practices*).

An address is written the way Caddy writes it: `host:port`, or `unix/` and a path, optionally followed by
`|` and the socket's permissions.
"""

import http.client
import socket
import sys

from backend import app_config

CADDY_DEFAULT_ADDRESS = "localhost:2019"
UNIX_PREFIX = "unix/"
# For a proxy running as its own account, as a packaged one does: its group is how the server's account
# is let in.
INSTALLED_SOCKET_MODE = "0660"


class ProxyAdminUnavailable(Exception):
    """Nothing answered at the admin address, or what answered refused the request."""


def configured_address() -> str:
    """Where a proxy installed separately answers."""
    return app_config.value_of("proxy_admin_address").strip() or CADDY_DEFAULT_ADDRESS


def is_socket(address: str) -> bool:
    return address.startswith(UNIX_PREFIX)


def _socket_path(address: str) -> str:
    return address[len(UNIX_PREFIX):].split("|", 1)[0]


def caddyfile_directive(address: str, *, socket_mode: str) -> str:
    """The `admin` global option that puts the proxy's API at `address`. A socket is given `socket_mode`
    unless the address names its own; the value is quoted because a path may hold a space."""
    if is_socket(address) and "|" not in address:
        address = f"{address}|{socket_mode}"
    return f'admin "{address}"'


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        # The Host header Caddy expects from a client on a socket.
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def request(address: str, path: str, *, timeout: float, post: bool = False) -> bytes:
    """The body of a successful answer to `path`, or `ProxyAdminUnavailable`. Unlike `urllib`, this never
    consults an `http_proxy` from the environment, which would carry a call to this machine off it."""
    if is_socket(address):
        if not hasattr(socket, "AF_UNIX"):
            raise ProxyAdminUnavailable(f"{address} is a socket, which Python on {sys.platform} cannot open.")
        connection = _UnixConnection(_socket_path(address), timeout)
    else:
        host, _, port = address.rpartition(":")
        try:
            connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
        except ValueError as exc:
            raise ProxyAdminUnavailable(f"{address} is not an address: {exc}") from exc
    try:
        connection.request("POST" if post else "GET", path, body=b"" if post else None)
        response = connection.getresponse()
        body = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise ProxyAdminUnavailable(f"{address}: {exc}") from exc
    finally:
        connection.close()
    if response.status != 200:
        raise ProxyAdminUnavailable(f"{address} answered {response.status} to {path}")
    return body


def answers(address: str, *, timeout: float) -> bool:
    try:
        request(address, "/config/", timeout=timeout)
    except ProxyAdminUnavailable:
        return False
    return True
