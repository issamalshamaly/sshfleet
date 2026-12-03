"""Open an SSH connection on a chosen network interface, then hand it to ssh.

Run by ssh itself, as the ``ProxyCommand`` of a host whose network path is ``vpn`` or ``direct``
(with ``ProxyUseFdpass yes``)::

    python -I -m sshfleet.netpin --mode direct --interface auto --timeout 8 --alias web-1 -- HOST PORT

It finds the interface, opens TCP to the host with ``SO_BINDTODEVICE`` set on the socket, passes
the connected descriptor back to ssh over its stdout and exits. No process stays behind relaying
bytes, and the socket keeps its binding for as long as the master connection lives.

* ``direct`` binds to the interface of this machine's own default route (the lowest-metric
  ``0.0.0.0/0`` that is not a VPN). A VPN that redirects the gateway adds ``0.0.0.0/1`` and
  ``128.0.0.0/1`` through its tunnel but keeps that route, and a socket bound to the physical
  interface only considers routes through it, so the connection leaves as if the VPN were off.
* ``vpn`` binds to the VPN interface (tun, tap or WireGuard), which works for a full tunnel and
  for a split one alike.

It fails closed: when the requested path cannot be used it says so on one stderr line and exits,
and never falls back to the other path. Interfaces are looked up when the connection is made,
not when the config is written, because a VPN comes and goes.

Only the standard library is used, and nothing else of sshfleet is imported: this runs once per
connection and has to start fast.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import re
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path

MODES = ("system", "vpn", "direct")

#: What Linux takes as an interface name (IFNAMSIZ is 16 with the terminating NUL).
INTERFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,15}$")

#: Name prefixes that mean a VPN when the kernel does not say so itself.
_VPN_PREFIXES = ("tun", "tap", "wg")

#: ARPHRD_NONE: the device type of tun and WireGuard interfaces (a tap is plain Ethernet, 1).
_ARPHRD_NONE = 65534

_IFF_UP = 0x1
_RTF_UP = 0x1

#: Every failure line carries this, so the error classifier can tell a missing path from an
#: ordinary connection failure (ssh/errors.py, ROUTE_UNAVAILABLE).
SET_TO = {"vpn": "is set to go through the VPN", "direct": "is set to connect directly"}


class RouteUnavailable(Exception):
    """The path this host is set to take cannot be used right now."""


@dataclass(slots=True, frozen=True)
class DefaultRoute:
    interface: str
    metric: int


class Net:
    """What the kernel says about interfaces and routes. The roots are arguments so tests can
    hand it a fake ``/proc`` and ``/sys``."""

    def __init__(self, proc: Path = Path("/proc"), sys_net: Path = Path("/sys/class/net")) -> None:
        self.proc = proc
        self.sys_net = sys_net

    # ------------------------------------------------------------------ interfaces

    def interfaces(self) -> list[str]:
        with contextlib.suppress(OSError):
            return sorted(p.name for p in self.sys_net.iterdir())
        return []

    def exists(self, name: str) -> bool:
        return (self.sys_net / name).exists()

    def _read(self, name: str, item: str) -> str:
        try:
            return (self.sys_net / name / item).read_text().strip()
        except OSError:
            return ""

    def is_up(self, name: str) -> bool:
        """Administratively up, and not reported down. A tun device's operstate is ``unknown``
        while it is working, so only ``down`` and ``lowerlayerdown`` count against it."""
        flags = self._read(name, "flags")
        try:
            up = bool(int(flags, 16) & _IFF_UP)
        except ValueError:
            return False
        return up and self._read(name, "operstate") not in ("down", "lowerlayerdown", "notpresent")

    def is_vpn(self, name: str) -> bool:
        if name == "lo":
            return False
        if (self.sys_net / name / "tun_flags").exists():
            return True  # tun or tap
        if "DEVTYPE=wireguard" in self._read(name, "uevent"):
            return True
        if self._read(name, "type") == str(_ARPHRD_NONE):
            return True
        return name.startswith(_VPN_PREFIXES)

    def vpn_interfaces(self) -> list[str]:
        """Every VPN interface that is up."""
        return [name for name in self.interfaces() if self.is_vpn(name) and self.is_up(name)]

    def rp_filter(self, name: str) -> int | None:
        """The reverse-path filter in effect on ``name``: the larger of its own and ``all``."""
        values = []
        for which in ("all", name):
            with contextlib.suppress(OSError, ValueError):
                values.append(int((self.proc / "sys/net/ipv4/conf" / which / "rp_filter").read_text().strip()))
        return max(values) if values else None

    # ---------------------------------------------------------------------- routes

    def routes(self) -> list[tuple[str, int, int, int]]:
        """``(interface, destination, mask, metric)`` for each IPv4 route that is up."""
        out = []
        try:
            lines = (self.proc / "net/route").read_text().splitlines()[1:]
        except OSError:
            return []
        for line in lines:
            fields = line.split()
            if len(fields) < 8:
                continue
            try:
                flags = int(fields[3], 16)
                destination, metric, mask = int(fields[1], 16), int(fields[6]), int(fields[7], 16)
            except ValueError:
                continue
            if flags & _RTF_UP:
                out.append((fields[0], destination, mask, metric))
        return out

    def default_routes(self) -> list[DefaultRoute]:
        """Every ``0.0.0.0/0`` route, lowest metric first."""
        found = [DefaultRoute(iface, metric) for iface, dest, mask, metric in self.routes() if dest == 0 and mask == 0]
        return sorted(found, key=lambda r: r.metric)

    def direct_interface(self) -> str | None:
        """The interface of the lowest-metric default route that is not a VPN."""
        for route in self.default_routes():
            if not self.is_vpn(route.interface) and self.is_up(route.interface):
                return route.interface
        return None

    def has_default_route(self, name: str) -> bool:
        return any(route.interface == name for route in self.default_routes())

    def vpn_interface(self) -> str | None:
        """The VPN interface that is up. With several, the one that carries the widest route
        (a full tunnel's ``0.0.0.0/1``) and then the lowest metric; then by name."""
        candidates = self.vpn_interfaces()
        if not candidates:
            return None
        best: dict[str, tuple[int, int]] = {}
        for iface, _dest, mask, metric in self.routes():
            if iface in candidates:
                key = (bin(mask).count("1"), metric)  # fewer mask bits = wider
                if iface not in best or key < best[iface]:
                    best[iface] = key
        return min(candidates, key=lambda name: (best.get(name, (33, 0)), name))

    def vpn_routes(self) -> list[tuple[str, str, int]]:
        """``(interface, network, prefix length)`` for each IPv4 route through a VPN interface."""
        out = []
        for iface, destination, mask, _metric in self.routes():
            if self.is_vpn(iface):
                out.append((iface, socket.inet_ntoa(struct.pack("<I", destination)), bin(mask).count("1")))
        return out

    def catch_all_routes(self) -> list[str]:
        """The routes that send everything through a VPN: 0.0.0.0/0, or OpenVPN's two halves of
        it (``redirect-gateway def1``), through a VPN interface. Empty for a split tunnel."""
        return [f"{net}/{prefix} on {iface}" for iface, net, prefix in self.vpn_routes() if prefix <= 1]

    def vpn_networks(self) -> list[str]:
        """The VPN's own networks: its routes narrower than the catch-all ones, which stay with it
        whatever else leaves directly. The route to a single address counts too."""
        return sorted({f"{net}/{prefix}" for _iface, net, prefix in self.vpn_routes() if prefix > 1})

    # --------------------------------------------------------------------- choice

    def choose(self, mode: str, interface: str, alias: str) -> str:
        """The interface to bind to, or RouteUnavailable saying why there is none."""
        set_to = f"{alias} {SET_TO[mode]}"
        if not sys.platform.startswith("linux") or not hasattr(socket, "SO_BINDTODEVICE"):
            raise RouteUnavailable(f"choosing the network path needs Linux; {set_to}")
        if mode == "vpn":
            if interface == "auto":
                found = self.vpn_interface()
                if found is None:
                    raise RouteUnavailable(f"the VPN is not up; {set_to}")
                return found
            if not self.exists(interface):
                raise RouteUnavailable(f"the VPN is not up (there is no {interface}); {set_to}")
            if not self.is_up(interface):
                raise RouteUnavailable(f"the VPN is not up ({interface} is down); {set_to}")
            return interface
        if interface == "auto":
            found = self.direct_interface()
            if found is None:
                raise RouteUnavailable(f"this machine has no default route outside the VPN; {set_to}")
            return found
        if not self.exists(interface):
            raise RouteUnavailable(f"there is no interface {interface}; {set_to}")
        if not self.is_up(interface):
            raise RouteUnavailable(f"{interface} is down; {set_to}")
        if not self.has_default_route(interface):
            raise RouteUnavailable(f"{interface} has no default route; {set_to}")
        return interface


# ------------------------------------------------------------------------- dialing


def addresses(host: str, port: int) -> list[tuple[int, tuple]]:
    """Every address of ``host``, IPv4 first, each once."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: set[tuple] = set()
    out: list[tuple[int, tuple]] = []
    for family, _type, _proto, _name, address in sorted(infos, key=lambda i: 0 if i[0] == socket.AF_INET else 1):
        if (family, address) not in seen:
            seen.add((family, address))
            out.append((family, address))
    return out


def dial(host: str, port: int, interface: str, timeout: float) -> socket.socket:
    """A TCP connection to ``host:port`` bound to ``interface``, trying each address in turn
    within one overall ``timeout``. The error says what ssh would have said, so it is
    classified the same way (refused, timed out, unreachable)."""
    deadline = time.monotonic() + timeout
    try:
        candidates = addresses(host, port)
    except socket.gaierror as exc:
        raise OSError(f"Could not resolve hostname {host}: {exc.strerror}") from None
    last: OSError | None = None
    for family, address in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode())
            sock.settimeout(remaining)
            sock.connect(address)
        except TimeoutError:
            sock.close()
            last = OSError(errno.ETIMEDOUT, "Connection timed out")
            continue
        except OSError as exc:
            sock.close()
            last = exc
            continue
        sock.settimeout(None)
        return sock
    reason = (last.strerror if last is not None and last.strerror else str(last)) if last else "Connection timed out"
    raise OSError(f"connect to host {host} port {port} via {interface}: {reason}")


def pass_fd(connection: socket.socket, out_fd: int = 1) -> None:
    """Hand the connected descriptor to ssh: one byte with the descriptor attached, which is what
    OpenSSH's ``mm_receive_fd`` reads."""
    channel = socket.socket(fileno=os.dup(out_fd))
    try:
        socket.send_fds(channel, [b"\0"], [connection.fileno()])
    finally:
        channel.close()


def main(argv: list[str] | None = None, *, net: Net | None = None, out_fd: int = 1) -> int:
    parser = argparse.ArgumentParser(prog="sshfleet.netpin", description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("vpn", "direct"), required=True)
    parser.add_argument("--interface", default="auto")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--alias", default="")
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    args = parser.parse_args(argv)
    alias = args.alias or args.host

    if args.interface != "auto" and not INTERFACE_RE.match(args.interface):
        print(f"sshfleet: {args.interface!r} is not an interface name; {alias} {SET_TO[args.mode]}", file=sys.stderr)
        return 1
    try:
        interface = (net or Net()).choose(args.mode, args.interface, alias)
    except RouteUnavailable as exc:
        print(f"sshfleet: {exc}", file=sys.stderr)
        return 1
    try:
        connection = dial(args.host, args.port, interface, max(args.timeout, 1.0))
    except OSError as exc:
        print(f"sshfleet: {exc}", file=sys.stderr)
        return 1
    try:
        pass_fd(connection, out_fd)
    except OSError as exc:
        print(f"sshfleet: could not hand the connection to ssh: {exc}", file=sys.stderr)
        return 1
    finally:
        connection.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - run by ssh
    sys.exit(main())
