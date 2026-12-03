"""Which network path each host's connection takes: as the system routes it, through the VPN, or
directly as if the VPN were off.

A path is chosen at four levels, the nearest winning: the host, its environment, its project, and
the fleet-wide default (``ssh.network``). Only the connection that leaves this machine is pinned
(see netpin.py), so the choice belongs to the hosts sshfleet connects to first. A host behind a
jump host goes the way its jump host goes, and a host whose SSH file already says how to reach it
(its own ProxyCommand, or a ProxyJump from a wildcard block) keeps that: sshfleet never overrides
it.
"""

from __future__ import annotations

import copy
import ipaddress
import shlex
import sys
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from . import vpn_bypass
from .config import Config
from .config.schema import NETWORK_MODES
from .inventory import Host, Inventory
from .inventory.sshedit import ADDRESS_RE
from .netpin import Net

#: How a path is named to a person.
MODE_LABEL = {"system": "as the system routes it", "vpn": "through the VPN", "direct": "directly"}


@dataclass(slots=True, frozen=True)
class Route:
    """The network path of one host's connection, and why it is that one."""

    alias: str
    #: system | vpn | direct: the path of the connection that leaves this machine for it.
    mode: str
    #: Where that came from: host, environment, project, default (chosen in sshfleet), bastion
    #: (it goes the way its jump host goes), ssh_config (its SSH file decides) or match (a Match
    #: block may decide, and sshfleet cannot tell).
    origin: str
    #: The name behind ``origin`` (the environment, project or jump host), or what the SSH file
    #: says and where.
    detail: str = ""
    #: sshfleet writes a ProxyCommand for this host.
    pinned: bool = False
    #: The host whose connection leaves this machine: itself, or the first jump host on the way.
    first_hop: str = ""
    #: The host's own setting, whether or not it can apply.
    own: str | None = None
    #: A setting on this host would apply: sshfleet connects to it first and nothing else decides.
    settable: bool = False

    @property
    def chosen(self) -> bool:
        return self.origin in ("host", "environment", "project", "default")

    def describe(self) -> str:
        if self.origin == "bastion":
            return f"via {self.detail}: {self.mode}"
        if self.origin in ("ssh_config", "match"):
            return f"set by SSH config ({self.detail})"
        where = {"host": "set on this host", "default": "fleet default"}.get(self.origin, f"from {self.origin} {self.detail}")
        return f"{self.mode} ({where})"

    def to_dict(self) -> dict:
        return asdict(self) | {"description": self.describe()}


def _shown(path: Path) -> str:
    """A path as a person reads it: under the home directory with ``~``."""
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def chosen_mode(config: Config, host: Host) -> tuple[str, str, str]:
    """``(mode, origin, name)`` as sshfleet's settings give it, nearest level first."""
    override = config.hosts.get(host.alias)
    if override is not None and override.network:
        return override.network, "host", host.alias
    env_cfg = next((e for e in config.environments if e.id == host.env), None)
    if env_cfg is not None:
        if env_cfg.network:
            return env_cfg.network, "environment", env_cfg.name
        project = config.project(env_cfg.project)
        if project is not None and project.network:
            return project.network, "project", project.name
    return config.ssh.network, "default", ""


def _own_route(config: Config, inventory: Inventory, host: Host) -> Route | str:
    """The host's route when it is decided at the host itself, or the alias of the jump host
    whose route it follows."""
    own = override.network if (override := config.hosts.get(host.alias)) is not None else None
    if host.proxy_jump:
        return host.proxy_jump
    if host.proxy_command:
        where = _shown(host.source) if host.source else "its SSH file"
        return Route(host.alias, "system", "ssh_config", f"ProxyCommand in {where}", first_hop=host.alias, own=own)
    rules = inventory.proxy_rules()
    covering = next((rule for rule in rules if rule.covers(host.alias)), None)
    if covering is not None:
        if covering.proxy_jump:
            return covering.proxy_jump
        return Route(host.alias, "system", "ssh_config", f"ProxyCommand at {covering.where}", first_hop=host.alias, own=own)
    unclear = next((rule for rule in rules if rule.in_match), None)
    if unclear is not None:
        return Route(
            host.alias,
            "system",
            "match",
            f"a Match block at {unclear.where} sets {unclear.keyword}",
            first_hop=host.alias,
            own=own,
        )
    address = host.hostname or host.alias
    if not ADDRESS_RE.match(address):
        return Route(host.alias, "system", "ssh_config", f"HostName {address!r} is not a plain address", first_hop=host.alias, own=own)
    mode, origin, name = chosen_mode(config, host)
    return Route(
        host.alias,
        mode,
        origin,
        name,
        pinned=mode != "system",
        first_hop=host.alias,
        own=own,
        settable=True,
    )


def routes(config: Config, inventory: Inventory) -> dict[str, Route]:
    """Every host's route."""
    own: dict[str, Route | str] = {h.alias: _own_route(config, inventory, h) for h in inventory.hosts()}
    out: dict[str, Route] = {}

    def resolve(alias: str, seen: tuple[str, ...]) -> Route:
        if alias in out:
            return out[alias]
        entry = own[alias]
        if isinstance(entry, Route):
            out[alias] = entry
            return entry
        jump = entry
        override = config.hosts.get(alias)
        mine = override.network if override is not None else None
        if jump in own and jump not in seen:
            through = resolve(jump, (*seen, alias))
            route = Route(alias, through.mode, "bastion", jump, first_hop=through.first_hop, own=mine)
        else:
            # A jump host sshfleet does not know (or a loop): nothing pins it.
            route = Route(alias, "system", "bastion", jump, first_hop=jump, own=mine)
        out[alias] = route
        return route

    for alias in own:
        resolve(alias, ())
    return out


def pinned(config: Config, inventory: Inventory) -> list[Route]:
    return [route for route in routes(config, inventory).values() if route.pinned]


# ---------------------------------------------------------------------- the dialer


def dialer_command(route: Route, config: Config) -> str:
    """The ProxyCommand line of a pinned host. ssh runs it through the user's shell after
    expanding ``%`` tokens, so every literal part is shell-quoted with its ``%`` doubled; the
    host name it fills in is a plain address (checked when the route was worked out) and goes in
    single quotes all the same."""
    ssh = config.ssh
    interface = ssh.vpn_interface if route.mode == "vpn" else ssh.direct_interface

    def literal(value: object) -> str:
        return shlex.quote(str(value).replace("%", "%%"))

    python = sys.executable or "python3"
    parts = [
        literal(python),
        "-I",  # isolated: nothing from the current directory or PYTHON* variables is imported
        "-m",
        "sshfleet.netpin",
        "--mode",
        literal(route.mode),
        "--interface",
        literal(interface),
        "--timeout",
        literal(int(ssh.connect_timeout_s)),
        "--alias",
        literal(route.alias),
        "--",
        "'%h'",
        "%p",
    ]
    return " ".join(parts)


# ---------------------------------------------------------------------- what changes


def path_keys(config: Config, inventory: Inventory) -> dict[str, tuple]:
    """For each host whose connection leaves this machine, what decides the way it goes. Two
    configurations that give a host different keys need its connection opened again."""
    ssh = config.ssh
    keys: dict[str, tuple] = {}
    for alias, route in routes(config, inventory).items():
        if route.first_hop != alias:
            continue
        if not route.pinned:
            keys[alias] = ("system",)
        else:
            interface = ssh.vpn_interface if route.mode == "vpn" else ssh.direct_interface
            keys[alias] = (route.mode, interface)
    return keys


def reconnect_needed(before: dict[str, tuple], after: dict[str, tuple]) -> list[str]:
    """Hosts present before and after whose path changed."""
    return sorted(alias for alias in before.keys() & after.keys() if before[alias] != after[alias])


@dataclass(slots=True)
class Impact:
    """What a change of network settings does, worked out before it is made."""

    #: ``{alias, env, from, to}`` for each host whose path changes, the ones behind a jump host too.
    changes: list[dict]
    #: Connections that are open now and will be closed so the next one takes the new path.
    reconnect: list[str]
    #: Hosts behind those (through a jump host); their connections close with them.
    behind: list[str]
    #: Tunnels over those connections; they are opened again by themselves.
    tunnels: list[str]
    #: Hosts that will be set to a path this machine cannot use right now, so they will be
    #: unreachable until it can (the VPN is off, or there is no direct route).
    unreachable: list[dict]

    @property
    def sensitive(self) -> bool:
        return bool(self.reconnect or self.unreachable)

    def to_dict(self) -> dict:
        return asdict(self) | {"sensitive": self.sensitive}


def impact(
    before: Config,
    after: Config,
    inventory: Inventory,
    *,
    alive: Iterable[str] = (),
    tunnels: Iterable[tuple[str, str]] = (),
    net: Net | None = None,
) -> Impact:
    """What going from ``before`` to ``after`` does. ``alive`` is the hosts with an open
    connection, ``tunnels`` is ``(name, via)`` for each open tunnel."""
    old, new = routes(before, inventory), routes(after, inventory)
    changes = []
    for alias in sorted(old.keys() & new.keys()):
        if old[alias].mode != new[alias].mode:
            changes.append({"alias": alias, "env": inventory.host(alias).env, "from": old[alias].mode, "to": new[alias].mode})
    moved = set(reconnect_needed(path_keys(before, inventory), path_keys(after, inventory)))
    open_now = set(alive)
    reconnect = sorted(moved & open_now)
    behind = sorted(alias for alias, route in new.items() if route.first_hop in reconnect and alias != route.first_hop)
    # A tunnel rides on its "via" host's connection, and that on its first jump host's.
    affected_tunnels = sorted(name for name, via in tunnels if via in new and new[via].first_hop in moved)
    status = interface_status(after, net=net)
    unreachable = []
    for alias in sorted(moved):
        route = new[alias]
        if not route.pinned:
            continue
        side = status[route.mode]
        if not side["usable"]:
            unreachable.append({"alias": alias, "mode": route.mode, "why": side["problem"]})
    return Impact(changes, reconnect, behind, affected_tunnels, unreachable)


def bypass_moves(config: Config, inventory: Inventory, *, net: Net | None = None) -> list[str]:
    """The hosts whose connection leaves by another interface when the VPN's catch-all routes go
    (the bypass is turned on) or come back (turned off): every host sshfleet connects to first
    that is not pinned, except those whose address is inside one of the VPN's own networks, which
    stay with the VPN either way. A HostName that is a name rather than an address counts as
    moving: it is not looked up here."""
    net = net or Net()
    networks = []
    for text in net.vpn_networks():
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            continue
    moving = []
    for alias, route in routes(config, inventory).items():
        if route.first_hop != alias or route.pinned:
            continue
        host = inventory.by_alias.get(alias)
        address = (host.hostname if host else None) or alias
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            moving.append(alias)
            continue
        if not any(ip in network for network in networks):
            moving.append(alias)
    return sorted(moving)


def hosts_behind(config: Config, inventory: Inventory, first_hops: Iterable[str]) -> list[str]:
    """The hosts reached through these, whose connections close with theirs."""
    chosen = set(first_hops)
    return sorted(alias for alias, route in routes(config, inventory).items() if route.first_hop in chosen and alias != route.first_hop)


def with_change(config: Config, apply: Callable[[Config], None]) -> Config:
    """A copy of ``config`` with ``apply`` done to it; the original is left as it is."""
    changed = copy.deepcopy(config)
    apply(changed)
    return changed


# ---------------------------------------------------------------------- this machine


def interface_status(config: Config, *, net: Net | None = None) -> dict:
    """What this machine offers each path now: the interface a connection would use, or why
    there is none. Read from /proc and /sys, so it is cheap enough to ask often."""
    net = net or Net()
    ssh = config.ssh
    out: dict = {"linux": sys.platform.startswith("linux")}
    for mode, setting in (("vpn", ssh.vpn_interface), ("direct", ssh.direct_interface)):
        try:
            interface = net.choose(mode, setting, "a host")
            problem = ""
        except Exception as exc:  # RouteUnavailable, or anything odd about /proc
            interface, problem = None, str(exc).split(";")[0]
        out[mode] = {"setting": setting, "interface": interface, "usable": interface is not None, "problem": problem}
    out["vpn"]["available"] = net.vpn_interfaces() if out["linux"] else []
    out["direct"]["default_route"] = net.direct_interface() if out["linux"] else None
    out["interfaces"] = [name for name in net.interfaces() if name != "lo"]
    return out


def counts(all_routes: dict[str, Route]) -> dict[str, int]:
    out = dict.fromkeys(NETWORK_MODES, 0)
    for route in all_routes.values():
        out[route.mode] += 1
    return out


def status(config: Config, inventory: Inventory, *, net: Net | None = None) -> dict:
    """The network summary the web interface shows: this machine's interfaces and how many hosts
    take each path."""
    all_routes = routes(config, inventory)
    pinned_routes = [r for r in all_routes.values() if r.pinned]
    net = net or Net()
    return {
        "default": config.ssh.network,
        "vpn_interface": config.ssh.vpn_interface,
        "direct_interface": config.ssh.direct_interface,
        "machine": interface_status(config, net=net),
        "bypass": vpn_bypass.status(config, net=net),
        "counts": counts(all_routes),
        "pinned": len(pinned_routes),
        "uses_vpn": any(r.mode == "vpn" for r in pinned_routes),
        "uses_direct": any(r.mode == "direct" for r in pinned_routes),
    }


def problems(config: Config, inventory: Inventory, *, net: Net | None = None) -> list[tuple[str, str, str]]:
    """``(level, detail, fix)`` for each way the chosen paths cannot work, for doctor."""
    net = net or Net()
    all_routes = routes(config, inventory)
    out: list[tuple[str, str, str]] = []
    pinned_routes = [r for r in all_routes.values() if r.pinned]
    by_mode = {mode: [r.alias for r in pinned_routes if r.mode == mode] for mode in ("vpn", "direct")}
    machine = interface_status(config, net=net)

    if pinned_routes and not machine["linux"]:
        out.append(("fail", f"{len(pinned_routes)} hosts are set to vpn or direct, which needs Linux", "set their network back to system"))
        return out
    for mode, aliases in by_mode.items():
        if aliases and not machine[mode]["usable"]:
            out.append(
                (
                    "warn",
                    f"{len(aliases)} hosts are set to {mode} and cannot connect now: {machine[mode]['problem']}",
                    "connect the VPN" if mode == "vpn" else "check this machine's network, or set ssh.direct_interface",
                )
            )
        interface = machine[mode]["interface"]
        if aliases and interface:
            strict = net.rp_filter(interface)
            if strict == 1:
                out.append(
                    (
                        "warn",
                        f"strict reverse-path filtering on {interface}: replies to connections bound to it may be dropped",
                        f"sudo sysctl -w net.ipv4.conf.all.rp_filter=2 net.ipv4.conf.{interface}.rp_filter=2",
                    )
                )
    for route in all_routes.values():
        if route.own and not route.settable:
            why = f"it goes via {route.detail}" if route.origin == "bastion" else f"its SSH config decides ({route.detail})"
            out.append(("warn", f"hosts.{route.alias}.network is {route.own} but has no effect: {why}", f"remove hosts.{route.alias}.network"))
    chosen_elsewhere = [r for r in all_routes.values() if r.origin in ("ssh_config", "match") and r.first_hop == r.alias]
    unclear = [r for r in chosen_elsewhere if r.origin == "match"]
    chosen_somewhere = (
        config.ssh.network != "system"
        or any(e.network for e in config.environments)
        or any(p.network for p in config.projects)
        or any(h.network for h in config.hosts.values())
    )
    if unclear and chosen_somewhere:
        out.append(
            (
                "warn",
                f"no host is pinned to a network path: {unclear[0].detail}, and sshfleet cannot tell which hosts it covers",
                "move that ProxyJump/ProxyCommand into Host blocks",
            )
        )
    out.extend(_bypass_problems(config, net))
    return out


def _bypass_problems(config: Config, net: Net) -> list[tuple[str, str, str]]:
    if not config.ssh.vpn_bypass:
        return []
    state = vpn_bypass.status(config, net=net)
    if state["helper"] != "installed":
        return [("fail", f"ssh.vpn_bypass is on, but {state['helper_problem']}", vpn_bypass.INSTALL_COMMAND)]
    if state["full_tunnel"]:
        return [
            (
                "warn",
                "ssh.vpn_bypass is on, but the VPN carries all traffic again (it reconnected): "
                "sshfleet web takes its routes away again while it runs",
                "sshfleet network bypass on",
            )
        ]
    return []
