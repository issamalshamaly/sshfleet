#!/usr/bin/python3 -IS
"""sshfleet-vpn-bypass: let this machine's traffic leave directly while a full-tunnel VPN is up.

This file is installed as root by ``sshfleet network bypass install``, at
/usr/local/libexec/sshfleet-vpn-bypass, and sshfleet runs it with ``sudo -n`` and exactly one
argument; the sudoers rule installed with it allows nothing else:

``on``
    Take the VPN's catch-all routes out of the main routing table: every IPv4 route through a VPN
    interface (tun, tap, WireGuard) that is 0.0.0.0/0 or one half of it (OpenVPN's
    ``redirect-gateway def1`` adds 0.0.0.0/1 and 128.0.0.0/1). The machine's own default route
    then carries everything again. The VPN's narrower routes, its own networks, stay. What was
    taken is remembered in /run, so ``off`` can put it back; /run is emptied at boot, when the
    routes are gone anyway.
``off``
    Put back what ``on`` took, where its interface is still there and the route is not back
    already (a VPN that reconnected adds its routes itself).

It reads the kernel's routing table and /sys/class/net, writes one file of its own in /run, and
runs ``ip route`` with arguments built from what it read. It takes no other input: no options, no
environment, no file a user can write. It prints one JSON line and exits 0 when it did what was
asked, 1 when it could not.

It runs as root, so it is kept small, uses the standard library only, and is started with
``python3 -I -S``: no user site, no PYTHON* variables, no site-packages, nothing loaded from a
directory anyone but root can write.
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import subprocess
import sys
from pathlib import Path

PROC_ROUTE = Path("/proc/net/route")
SYS_NET = Path("/sys/class/net")
STATE = Path("/run/sshfleet-vpn-bypass.json")
IP_COMMANDS = ("/usr/bin/ip", "/usr/sbin/ip", "/sbin/ip", "/bin/ip")

_RTF_UP = 0x1
_RTF_GATEWAY = 0x2
_ARPHRD_NONE = 65534
_INTERFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,15}$")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def _ipv4(value: int) -> str:
    """/proc/net/route writes addresses as the host-order hex of the network-order bytes."""
    return socket.inet_ntoa(struct.pack("<I", value))


def is_vpn(name: str, sys_net: Path = SYS_NET) -> bool:
    """The same test as sshfleet's own (netpin.Net.is_vpn)."""
    if name == "lo":
        return False
    base = sys_net / name
    if (base / "tun_flags").exists():
        return True
    try:
        if "DEVTYPE=wireguard" in (base / "uevent").read_text():
            return True
    except OSError:
        pass
    try:
        if (base / "type").read_text().strip() == str(_ARPHRD_NONE):
            return True
    except OSError:
        pass
    return name.startswith(("tun", "tap", "wg"))


def routes(proc_route: Path = PROC_ROUTE) -> list[dict]:
    """Every IPv4 route of the main table that is up."""
    out = []
    for line in proc_route.read_text().splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            flags = int(fields[3], 16)
            dest, gateway, metric, mask = int(fields[1], 16), int(fields[2], 16), int(fields[6]), int(fields[7], 16)
        except ValueError:
            continue
        if not flags & _RTF_UP:
            continue
        out.append(
            {
                "dev": fields[0],
                "dest": _ipv4(dest),
                "prefix": bin(mask).count("1"),
                "via": _ipv4(gateway) if flags & _RTF_GATEWAY else None,
                "metric": metric,
            }
        )
    return out


def catch_all(found: list[dict], sys_net: Path = SYS_NET) -> list[dict]:
    """The routes that send everything through a VPN."""
    return [r for r in found if r["prefix"] <= 1 and is_vpn(r["dev"], sys_net)]


def way_out(found: list[dict], sys_net: Path = SYS_NET) -> bool:
    """Whether a default route that is not a VPN is there to carry everything instead."""
    return any(r["prefix"] == 0 and not is_vpn(r["dev"], sys_net) for r in found)


def valid(route: object) -> bool:
    """A remembered route is only replayed if every part of it is what ``routes`` produces."""
    if not isinstance(route, dict):
        return False
    via, metric = route.get("via"), route.get("metric")
    return (
        isinstance(route.get("dev"), str)
        and bool(_INTERFACE_RE.match(route["dev"]))
        and isinstance(route.get("dest"), str)
        and bool(_IPV4_RE.match(route["dest"]))
        and isinstance(route.get("prefix"), int)
        and 0 <= route["prefix"] <= 1
        and (via is None or (isinstance(via, str) and bool(_IPV4_RE.match(via))))
        and isinstance(metric, int)
        and 0 <= metric < 2**32
    )


def spec(route: dict) -> list[str]:
    """``ip route`` arguments naming exactly this route."""
    args = [f"{route['dest']}/{route['prefix']}"]
    if route["via"]:
        args += ["via", route["via"]]
    args += ["dev", route["dev"]]
    if route["metric"]:
        args += ["metric", str(route["metric"])]
    return args


def same(a: dict, b: dict) -> bool:
    return a["dest"] == b["dest"] and a["prefix"] == b["prefix"] and a["dev"] == b["dev"]


def describe(route: dict) -> str:
    return f"{route['dest']}/{route['prefix']} on {route['dev']}"


def _ip() -> str:
    for candidate in IP_COMMANDS:
        if os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("the ip command was not found")


def _run(args: list[str]) -> tuple[bool, str]:
    done = subprocess.run([_ip(), "route", *args], capture_output=True, text=True, timeout=10, check=False)
    return done.returncode == 0, done.stderr.strip()


def _load(state: Path) -> list[dict]:
    try:
        data = json.loads(state.read_text())
    except (OSError, ValueError):
        return []
    return [r for r in data if valid(r)] if isinstance(data, list) else []


def _save(state: Path, remembered: list[dict]) -> None:
    temporary = state.with_name(state.name + ".new")
    temporary.write_text(json.dumps(remembered))
    os.chmod(temporary, 0o644)
    os.replace(temporary, state)


def turn_on(*, proc_route: Path = PROC_ROUTE, sys_net: Path = SYS_NET, state: Path = STATE, run=_run) -> dict:
    found = routes(proc_route)
    taking = catch_all(found, sys_net)
    if not taking:
        return {"ok": True, "removed": [], "note": "no VPN carries all traffic now"}
    if not way_out(found, sys_net):
        return {"ok": False, "error": "this machine has no default route outside the VPN, so nothing would carry its traffic"}
    removed, failed = [], []
    for route in taking:
        ok, why = run(["del", *spec(route)])
        if ok:
            removed.append(route)
        else:
            failed.append(f"{describe(route)}: {why}")
    if removed:
        # The latest routes are the ones to restore: a VPN that reconnected may use another gateway.
        _save(state, removed)
    result: dict = {"ok": not failed, "removed": [describe(r) for r in removed]}
    if failed:
        result["error"] = "could not remove " + "; ".join(failed)
    return result


def turn_off(*, proc_route: Path = PROC_ROUTE, sys_net: Path = SYS_NET, state: Path = STATE, run=_run) -> dict:
    remembered = _load(state)
    present = routes(proc_route)
    restored, skipped = [], []
    for route in remembered:
        if any(same(route, p) for p in present):
            continue  # the VPN reconnected and put it back itself
        if not (sys_net / route["dev"]).exists():
            skipped.append(f"{describe(route)}: {route['dev']} is gone")
            continue
        ok, why = run(["add", *spec(route)])
        if ok:
            restored.append(describe(route))
        else:
            skipped.append(f"{describe(route)}: {why}")
    state.unlink(missing_ok=True)
    result: dict = {"ok": True, "restored": restored}
    if skipped:
        result["skipped"] = skipped
        result["note"] = "reconnect the VPN to get the routes it sets back"
    return result


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("on", "off"):
        print(json.dumps({"ok": False, "error": "usage: sshfleet-vpn-bypass on|off"}))
        return 2
    if os.geteuid() != 0:
        print(json.dumps({"ok": False, "error": "this has to run as root, through sudo"}))
        return 1
    try:
        result = turn_on() if argv[1] == "on" else turn_off()
    except Exception as exc:  # one line of JSON whatever happens
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
