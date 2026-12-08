# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The reverse proxy run as a child of the server, for an installation that keeps one beside the executable.

A server behind a proxy is otherwise two programs to install, configure, start and stop, and the second
one's site file has to agree with this installation's name and port. Where a `caddy` executable sits in
the same folder as the application, the server does all of that itself: it starts the proxy on the site
file it would have printed (`backend/server_setup.py`), and stops it on the way out.

**Placing the executable there is what asks for this.** A proxy installed for the whole machine is never
looked for, so an installation whose proxy belongs to a supervisor keeps working exactly as it did.

**Its admin API is open to this installation alone** (`services/proxy_admin.py` has why). On Linux and
macOS it is a socket in the data directory that only the server's account can open. Windows' Python cannot
open one, so there the proxy has none: its root certificate is read from the proxy's own data folder, and
it is stopped by ending its process, which loses nothing, since Caddy writes a certificate as it issues
it. Everywhere it counts as up once it answers on the HTTPS port.

**A proxy left running by a server that was killed is this installation's, and is replaced.** It would
otherwise go on serving the name and port it was started with after either had changed. On Linux and macOS
it is the one answering on this installation's socket, and is asked to stop. On Windows there is none to
find: the proxy is tied to the server's process, so it ends when the server does, however the server ends.

**A proxy that is someone else's is left alone.** Something already answering on the HTTPS port once ours
is out of the way is not this installation's to stop, and a second proxy would only fail on the port.

The proxy's own output goes to a file beside the data, rewritten at each start: it is how a proxy that
would not start (a port already taken, most often) gets explained.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from backend import runtime_config, server_setup
from backend.services import proxy_admin

EXECUTABLE_NAME = "caddy.exe" if sys.platform == "win32" else "caddy"
LOG_FILENAME = "proxy.log"
ADMIN_SOCKET_FILENAME = "proxy-admin.sock"
# Only the account that started the proxy can open its socket.
ADMIN_SOCKET_MODE = "0600"
# The longest socket path the operating system accepts, less its terminating NUL: macOS's limit, which
# is the lower of the two this applies to.
SOCKET_PATH_LIMIT = 103
HTTPS_PORT = 443
ADMIN_TIMEOUT_SECONDS = 1.0
STARTUP_TIMEOUT_SECONDS = 15.0
STOP_TIMEOUT_SECONDS = 10.0


class ManagedProxyError(Exception):
    """The proxy beside the application could not be started. The message is for the person at the
    console."""


def executable() -> Path | None:
    """The proxy this installation runs itself, or None where there is none beside the application."""
    candidate = runtime_config.install_root() / EXECUTABLE_NAME
    return candidate if candidate.is_file() else None


def admin_address() -> str | None:
    """Where the proxy this installation runs answers its admin API, or None on Windows, where it has
    none."""
    if sys.platform == "win32":
        return None
    return f"{proxy_admin.UNIX_PREFIX}{runtime_config.data_dir().resolve() / ADMIN_SOCKET_FILENAME}"


def authority_root_file() -> Path:
    """The root certificate of the proxy's authority, in the data folder Caddy uses when none is
    configured: `XDG_DATA_HOME` if set, otherwise the user's application data. Read only where the proxy
    has no admin API to ask (Windows); left where Caddy keeps it, since moving it would mint a new
    authority and every device would need the new certificate."""
    base = os.environ.get("XDG_DATA_HOME")
    folder = Path(base) / "caddy" if base else Path(os.environ.get("APPDATA", "")) / "Caddy"
    return folder / "pki" / "authorities" / "local" / "root.crt"


def https_port_answers() -> bool:
    """Whether anything on this machine accepts a connection on the HTTPS port."""
    try:
        with socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=ADMIN_TIMEOUT_SECONDS):
            return True
    except OSError:
        return False


def is_running() -> bool:
    address = admin_address()
    if address is None:
        return https_port_answers()
    return proxy_admin.answers(address, timeout=ADMIN_TIMEOUT_SECONDS)


def stop_left_over() -> None:
    """Stop a proxy a killed run of this installation left answering on its socket. Nothing to do on
    Windows, where the proxy ends with the server."""
    address = admin_address()
    if address is None:
        return
    try:
        proxy_admin.request(address, "/stop", post=True, timeout=ADMIN_TIMEOUT_SECONDS)
    except proxy_admin.ProxyAdminUnavailable:
        return
    # The socket closes before the ports are let go, so the port is what says it has gone.
    deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
    while https_port_answers() and time.monotonic() < deadline:
        time.sleep(0.1)


def _end_with_this_process(process: subprocess.Popen) -> None:
    """Put the proxy in a Windows job that is closed, and its processes ended, when this process ends, by
    whatever means: closing the console window is not a graceful stop, and nothing would stop the proxy
    otherwise. The job's handle is deliberately never closed, since closing it is what ends the proxy. A
    job that cannot be made leaves the proxy as it was before there was one."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_extended_limit_information = 9
    job_object_limit_kill_on_job_close = 0x2000
    process_set_quota, process_terminate = 0x0100, 0x0001

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = job_object_limit_kill_on_job_close
    kernel32.SetInformationJobObject(
        wintypes.HANDLE(job), job_object_extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits),
    )
    # The pid cannot be reused while `process` holds its handle open, which it does until it is reaped.
    handle = kernel32.OpenProcess(process_set_quota | process_terminate, False, process.pid)
    if handle:
        kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(handle))
        kernel32.CloseHandle(wintypes.HANDLE(handle))


class ManagedProxy:
    """A running proxy, until `stop()`."""

    def __init__(self, process: subprocess.Popen, log):
        self._process = process
        self._log = log

    def stop(self) -> None:
        """Ask the proxy to stop through its admin API, which is a graceful stop on every platform that has
        one — terminating the process is one only where there are signals — and insist if it does not."""
        try:
            if self._process.poll() is None:
                address = admin_address()
                if address is not None:
                    try:
                        proxy_admin.request(address, "/stop", post=True, timeout=ADMIN_TIMEOUT_SECONDS)
                        self._process.wait(STOP_TIMEOUT_SECONDS)
                    except (proxy_admin.ProxyAdminUnavailable, subprocess.TimeoutExpired):
                        pass
                if self._process.poll() is None:
                    self._process.kill()
                    self._process.wait()
        finally:
            self._log.close()


def start() -> ManagedProxy:
    """Start the proxy beside the application and return once it is answering, or raise
    `ManagedProxyError` saying why it is not. The caller has already made sure nothing holds the HTTPS
    port (`stop_left_over`, `https_port_answers`), so an answer there is this proxy's."""
    program = executable()
    address = admin_address()
    if address is not None and len(address) - len(proxy_admin.UNIX_PREFIX) > SOCKET_PATH_LIMIT:
        raise ManagedProxyError(
            f"The reverse proxy's admin socket would be {address[len(proxy_admin.UNIX_PREFIX):]}, which is "
            f"longer than this system allows ({SOCKET_PATH_LIMIT} characters). Move the data directory to a "
            "shorter path."
        )
    directive = (
        "admin off" if address is None
        else proxy_admin.caddyfile_directive(address, socket_mode=ADMIN_SOCKET_MODE)
    )
    try:
        site = server_setup.caddyfile(managed_admin=directive)
    except server_setup.ServerSetupError as exc:
        raise ManagedProxyError(str(exc)) from exc

    log_path = runtime_config.data_dir() / LOG_FILENAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "wb")
    try:
        process = subprocess.Popen(
            # The site file arrives on stdin, so there is no second copy on disk to drift from the
            # configuration it was written from.
            [str(program), "run", "--config", "-", "--adapter", "caddyfile"],
            stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            # Out of this terminal's reach: Ctrl+C is delivered to everything attached to it, and the
            # proxy has to outlive that keypress long enough to be stopped in order.
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32"
               else {"start_new_session": True}),
        )
        if sys.platform == "win32":
            _end_with_this_process(process)
        process.stdin.write(site.encode("utf-8"))
        process.stdin.close()
    except OSError as exc:
        log.close()
        raise ManagedProxyError(f"Could not start the reverse proxy at {program}: {exc}") from exc

    proxy = ManagedProxy(process, log)
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        # The port rather than the admin API: Caddy answers on its API before it binds its ports, and
        # exits if it cannot.
        if https_port_answers():
            return proxy
        time.sleep(0.1)
    if process.poll() is None:
        process.kill()
    proxy.stop()
    raise ManagedProxyError(
        f"The reverse proxy at {program} did not start. What it reported is in {log_path}. It needs "
        "ports 80 and 443, free and open to this user."
    )
