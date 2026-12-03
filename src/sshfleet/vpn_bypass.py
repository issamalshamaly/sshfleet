"""Let the rest of this machine leave directly while a full-tunnel VPN is up (``ssh.vpn_bypass``).

A full-tunnel VPN, OpenVPN's ``redirect-gateway def1`` for one, adds ``0.0.0.0/1`` and
``128.0.0.0/1`` through its interface, so everything this machine sends goes through it. With the
bypass on, those catch-all routes are taken away and the machine's own default route carries
everything again. The VPN's own networks (the narrower routes it adds) still go through it, and so
does a host set to ``vpn``, whose socket is tied to the VPN interface (netpin.py): the kernel sends
a socket tied to an interface out of that interface even when no route leads there.

Changing routes needs root, and sshfleet never runs as root. A small helper
(vpn_bypass_helper.py) does it: ``sshfleet network bypass install`` copies it to a root-owned file
and adds a sudoers rule that lets this user run it, without a password, with ``on`` or ``off`` and
nothing else. sshfleet runs it through ``sudo -n``, so it never waits for a password.

The VPN puts its routes back each time it reconnects. While the setting is on, the web server's
watcher notices within seconds and takes them away again; without a server running they stay
until the next ``sshfleet network bypass on``.
"""

from __future__ import annotations

import asyncio
import json
import re
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .netpin import Net
from .ssh import proc

HELPER = Path("/usr/local/libexec/sshfleet-vpn-bypass")
SUDOERS = Path("/etc/sudoers.d/sshfleet-vpn-bypass")
SOURCE = Path(__file__).with_name("vpn_bypass_helper.py")
#: The helper's interpreter, named in its first line. It runs as root, so it must be root's own
#: Python, never one in a virtualenv or a home directory.
PYTHON = Path("/usr/bin/python3")
INSTALL_COMMAND = "sshfleet network bypass install"

#: A user name sudoers takes as it is (no quoting needed).
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

#: How often the watcher looks for the VPN's routes coming back, and how long it waits after the
#: helper failed before trying again.
WATCH_INTERVAL_S = 3.0
RETRY_AFTER_S = 60.0

HELPER_PROBLEM = {
    "missing": f"the helper that changes this machine's routes is not installed: run {INSTALL_COMMAND}",
    "outdated": f"the installed helper is from another version of sshfleet: run {INSTALL_COMMAND} again",
    "unsafe": f"the installed helper, or its folder, can be changed by someone other than root, so it is not run: run {INSTALL_COMMAND} again",
    "unsupported": "letting the machine bypass the VPN needs Linux",
}


class BypassError(Exception):
    """The helper could not be run, or could not do what it was asked."""


def _root_only(path: Path, owner: int) -> bool:
    """Owned by ``owner`` and writable by nobody else."""
    try:
        info = path.stat()
    except OSError:
        return False
    return info.st_uid == owner and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


@dataclass(slots=True)
class Bypass:
    """Where the helper is and how it is run. The defaults are the real ones; tests hand it a
    helper of their own, owned by them, run without sudo."""

    helper: Path = HELPER
    source: Path = SOURCE
    sudo: tuple[str, ...] = ("sudo", "-n")
    owner: int = 0
    timeout: float = 15.0

    def state(self) -> str:
        """missing | unsafe | outdated | installed."""
        if not sys.platform.startswith("linux"):
            return "unsupported"
        if not self.helper.exists():
            return "missing"
        if not (_root_only(self.helper, self.owner) and _root_only(self.helper.parent, self.owner)):
            return "unsafe"
        try:
            same = self.helper.read_bytes() == self.source.read_bytes()
        except OSError:
            return "outdated"
        return "installed" if same else "outdated"

    async def run(self, action: str) -> dict:
        """``on`` or ``off``, through sudo; the helper's answer, or BypassError saying why not."""
        if action not in ("on", "off"):
            raise ValueError(action)
        state = self.state()
        if state != "installed":
            raise BypassError(HELPER_PROBLEM[state])
        result = await proc.run([*self.sudo, str(self.helper), action], timeout=self.timeout)
        if result.timed_out:
            raise BypassError(f"the helper did not answer within {self.timeout:.0f} seconds")
        answer: dict[str, Any] = {}
        for line in reversed(result.stdout.decode(errors="replace").splitlines()):
            try:
                answer = json.loads(line)
                break
            except ValueError:
                continue
        if result.returncode == 0 and answer.get("ok"):
            return answer
        if answer.get("error"):
            raise BypassError(str(answer["error"]))
        stderr = result.stderr.decode(errors="replace").strip()
        if "password is required" in stderr or "a terminal is required" in stderr:
            raise BypassError(f"sudo asks for a password to run the helper: run {INSTALL_COMMAND} again")
        raise BypassError(stderr.splitlines()[-1] if stderr else f"the helper exited {result.returncode}")


def tool() -> Bypass:
    """The helper as installed on this machine. Tests replace this."""
    return Bypass()


# ------------------------------------------------------------------------------ installing


def sudoers_rule(user: str, helper: Path = HELPER) -> str:
    if not USER_RE.match(user):
        raise BypassError(f"the user name {user!r} cannot go into a sudoers rule as it is")
    return f"{user} ALL=(root) NOPASSWD: {helper} on, {helper} off\n"


def interpreter_problem(python: Path = PYTHON) -> str | None:
    """Why ``python`` cannot run the helper as root, or None."""
    if not python.exists():
        return f"there is no {python}, which the helper runs with"
    real = python.resolve()
    for path in (real, real.parent):
        if not _root_only(path, 0):
            return f"{path} can be changed by someone other than root, so it must not run anything as root"
    return None


def install_steps(rule_file: Path) -> list[tuple[str, list[str]]]:
    """``(what it does, command)`` for each step, in order; each runs with sudo."""
    return [
        ("copy the helper, owned by root", ["sudo", "install", "-D", "-o", "root", "-g", "root", "-m", "0755", str(SOURCE), str(HELPER)]),
        ("check the sudoers rule", ["sudo", "visudo", "-c", "-q", "-f", str(rule_file)]),
        ("let you run the helper with on or off, without a password", ["sudo", "install", "-o", "root", "-g", "root", "-m", "0440", str(rule_file), str(SUDOERS)]),
    ]


def uninstall_steps() -> list[tuple[str, list[str]]]:
    return [("remove the helper and its sudoers rule", ["sudo", "rm", "-f", str(HELPER), str(SUDOERS)])]


# ------------------------------------------------------------------------------- status


def status(config, *, net: Net | None = None, bypass: Bypass | None = None) -> dict:
    """Whether the bypass is set, whether it can work, and what the VPN carries now. Read from
    /proc and /sys and one stat of the helper, so it is cheap enough to ask often."""
    net = net or Net()
    bypass = bypass or tool()
    linux = sys.platform.startswith("linux")
    catch_all = net.catch_all_routes() if linux else []
    vpn = net.vpn_interface() if linux else None
    enabled = bool(config.ssh.vpn_bypass)
    helper = bypass.state()
    return {
        "enabled": enabled,
        "helper": helper,
        "helper_problem": HELPER_PROBLEM.get(helper, ""),
        "install": INSTALL_COMMAND,
        "vpn": vpn,
        #: The VPN carries everything this machine sends, right now.
        "full_tunnel": bool(catch_all),
        "catch_all": catch_all,
        "vpn_networks": net.vpn_networks() if linux and vpn else [],
        #: Set, and the routes are away: everything but the VPN's own networks leaves directly.
        "active": enabled and vpn is not None and not catch_all,
    }


# ------------------------------------------------------------------------------- watcher


@dataclass(slots=True)
class BypassWatcher:
    """Takes the VPN's catch-all routes away again whenever the VPN puts them back, while
    ``ssh.vpn_bypass`` is on. One stat of /proc/net/route every few seconds when nothing is to be
    done; the helper runs only when the routes are back."""

    config: Callable[[], Any]
    audit: Callable[..., Any]
    publish: Callable[[dict[str, Any]], None]
    net: Callable[[], Net] = Net
    bypass: Callable[[], Bypass] = tool
    interval: float = WATCH_INTERVAL_S
    retry_after: float = RETRY_AFTER_S
    #: Why the last attempt failed, shown on the Network tab until one works.
    problem: str | None = None
    _quiet_until: float = field(default=0.0)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - never let the watcher die
                self.publish({"type": "error", "message": f"VPN bypass watch failed: {exc}"})
            await asyncio.sleep(self.interval)

    async def tick(self) -> None:
        if not self.config().ssh.vpn_bypass or not sys.platform.startswith("linux"):
            self.problem = None
            return
        if time.monotonic() < self._quiet_until:
            return
        back = self.net().catch_all_routes()
        if not back:
            return
        try:
            answer = await self.bypass().run("on")
        except BypassError as exc:
            self._quiet_until = time.monotonic() + self.retry_after
            if str(exc) != self.problem:
                self.problem = str(exc)
                self.audit("network.bypass", status="failed", note=f"the VPN carries everything again and could not be bypassed: {exc}")
                self.publish({"type": "error", "message": f"The VPN carries all traffic again: {exc}"})
            return
        self.problem = None
        removed = ", ".join(answer.get("removed") or back)
        self.audit("network.bypass", status="ok", note=f"the VPN put its routes back; taken away again ({removed})")
        self.publish({"type": "network", "bypass": "reapplied"})
