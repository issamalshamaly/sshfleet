"""Network paths: which way each host's connection leaves this machine, and the dialer that pins it."""

from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

import pytest

from sshfleet import network
from sshfleet.config import Config, EnvironmentCfg, HostOverride, ProjectCfg
from sshfleet.inventory import build_inventory
from sshfleet.netpin import Net, RouteUnavailable, dial, main, pass_fd
from sshfleet.ssh.errors import ErrorKind, classify, first_line

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="SO_BINDTODEVICE is Linux only")

FLEET = """\
Host acme-bastion
    HostName 203.0.113.10
Host acme-web
    HostName 10.99.0.5
    ProxyJump acme-bastion
Host acme-db
    HostName 198.51.100.7
Host acme-cmd
    HostName 198.51.100.8
    ProxyCommand nc %h %p
"""


def _fleet(tmp_path: Path, text: str = FLEET, **levels) -> tuple[Config, object]:
    env_file = tmp_path / "acme"
    env_file.write_text(text)
    config = Config(
        projects=[ProjectCfg(name="acme", network=levels.get("project"))],
        environments=[EnvironmentCfg(name="prod", ssh_config_path=env_file, project="acme", network=levels.get("env"))],
        hosts={alias: HostOverride(network=mode) for alias, mode in (levels.get("hosts") or {}).items()},
    )
    if levels.get("default"):
        config.ssh.network = levels["default"]
    return config, build_inventory(config)


# ----------------------------------------------------------------------------- inheritance


def test_the_nearest_level_wins_host_then_environment_then_project_then_default(tmp_path: Path):
    config, inventory = _fleet(tmp_path, default="direct")
    assert network.routes(config, inventory)["acme-db"].mode == "direct"
    assert network.routes(config, inventory)["acme-db"].origin == "default"

    config.project("acme").network = "vpn"
    route = network.routes(config, inventory)["acme-db"]
    assert (route.mode, route.origin, route.detail) == ("vpn", "project", "acme")

    config.environment("prod").network = "system"
    route = network.routes(config, inventory)["acme-db"]
    assert (route.mode, route.origin, route.pinned) == ("system", "environment", False)

    config.hosts["acme-db"] = HostOverride(network="direct")
    route = network.routes(config, inventory)["acme-db"]
    assert (route.mode, route.origin, route.pinned, route.settable) == ("direct", "host", True, True)


def test_a_host_behind_a_jump_host_goes_the_way_its_jump_host_goes(tmp_path: Path):
    config, inventory = _fleet(tmp_path, project="vpn", hosts={"acme-bastion": "direct"})
    web = network.routes(config, inventory)["acme-web"]
    assert (web.mode, web.origin, web.detail, web.first_hop, web.pinned, web.settable) == (
        "direct", "bastion", "acme-bastion", "acme-bastion", False, False,
    )
    assert web.describe() == "via acme-bastion: direct"


@linux_only
def test_a_host_whose_ssh_file_has_a_proxycommand_keeps_it(tmp_path: Path):
    config, inventory = _fleet(tmp_path, default="vpn", hosts={"acme-cmd": "direct"})
    route = network.routes(config, inventory)["acme-cmd"]
    assert (route.origin, route.pinned, route.settable, route.own) == ("ssh_config", False, False, "direct")
    assert route.describe().startswith("set by SSH config (ProxyCommand in")
    problems = network.problems(config, inventory, net=_net(tmp_path))
    assert any("hosts.acme-cmd.network is direct but has no effect" in text for _level, text, _fix in problems)


def test_a_proxyjump_from_a_wildcard_block_is_seen_and_kept(tmp_path: Path):
    """Read one concrete block at a time, a host jumped through ``Host acme-* !acme-bastion`` would
    look like one sshfleet connects to first, and pinning it would override the jump."""
    text = (
        "Host acme-* !acme-bastion\n    ProxyJump acme-bastion\n"
        "Host acme-bastion\n    HostName 203.0.113.10\n"
        "Host acme-api\n    HostName 10.99.0.6\n"
    )
    config, inventory = _fleet(tmp_path, text, default="direct")
    routes = network.routes(config, inventory)
    assert routes["acme-bastion"].pinned and routes["acme-bastion"].mode == "direct"
    assert (routes["acme-api"].origin, routes["acme-api"].pinned, routes["acme-api"].detail) == ("bastion", False, "acme-bastion")


def test_a_proxycommand_at_the_top_of_a_file_covers_every_host(tmp_path: Path):
    config, inventory = _fleet(tmp_path, "ProxyCommand nc %h %p\nHost acme-db\n    HostName 198.51.100.7\n", default="vpn")
    route = network.routes(config, inventory)["acme-db"]
    assert route.origin == "ssh_config" and not route.pinned


@linux_only
def test_a_proxy_in_a_match_block_pins_nothing_and_says_why(tmp_path: Path):
    text = FLEET + "Match host 10.*\n    ProxyJump acme-bastion\n"
    config, inventory = _fleet(tmp_path, text, default="direct")
    routes = network.routes(config, inventory)
    assert not any(route.pinned for route in routes.values())
    assert routes["acme-db"].origin == "match"
    assert "Match block" in routes["acme-db"].detail
    problems = network.problems(config, inventory, net=_net(tmp_path))
    assert any("cannot tell which hosts it covers" in text for _level, text, _fix in problems)


def test_proxyjump_none_is_no_jump_at_all(tmp_path: Path):
    config, inventory = _fleet(tmp_path, "Host acme-db\n    HostName 198.51.100.7\n    ProxyJump none\n", default="vpn")
    assert inventory.host("acme-db").proxy_jump is None
    assert network.routes(config, inventory)["acme-db"].pinned


def test_a_host_name_that_is_not_a_plain_address_is_never_put_in_a_command(tmp_path: Path):
    config, inventory = _fleet(tmp_path, "Host acme-db\n    HostName db$(touch x).example\n", default="vpn")
    route = network.routes(config, inventory)["acme-db"]
    assert not route.pinned and "not a plain address" in route.detail


# ----------------------------------------------------------------------------- what changes


def test_path_keys_change_with_the_mode_and_with_the_interface_of_that_mode(tmp_path: Path):
    config, inventory = _fleet(tmp_path, project="vpn")
    before = network.path_keys(config, inventory)
    assert set(before) == {"acme-bastion", "acme-db", "acme-cmd"}  # acme-web rides on acme-bastion

    vpn_named = network.with_change(config, lambda c: setattr(c.ssh, "vpn_interface", "tun1"))
    assert network.reconnect_needed(before, network.path_keys(vpn_named, inventory)) == ["acme-bastion", "acme-db"]

    direct_named = network.with_change(config, lambda c: setattr(c.ssh, "direct_interface", "eth0"))
    assert network.reconnect_needed(before, network.path_keys(direct_named, inventory)) == []
    assert config.ssh.vpn_interface == "auto"  # with_change leaves the original alone


@linux_only
def test_impact_lists_changes_open_connections_tunnels_and_hosts_that_cannot_connect_now(tmp_path: Path):
    config, inventory = _fleet(tmp_path)
    after = network.with_change(config, lambda c: setattr(c.project("acme"), "network", "vpn"))
    result = network.impact(
        config, after, inventory, alive=["acme-bastion"], tunnels=[("kibana", "acme-web"), ("other", "acme-cmd")], net=_net(tmp_path)
    )
    assert {c["alias"] for c in result.changes} == {"acme-bastion", "acme-web", "acme-db"}
    assert result.reconnect == ["acme-bastion"]
    assert result.behind == ["acme-web"]
    assert result.tunnels == ["kibana"]
    assert {u["alias"] for u in result.unreachable} == {"acme-bastion", "acme-db"}  # no VPN in the fake machine
    assert result.sensitive


@linux_only
def test_impact_of_a_change_that_closes_nothing_is_not_sensitive(tmp_path: Path):
    config, inventory = _fleet(tmp_path)
    after = network.with_change(config, lambda c: setattr(c.ssh, "network", "direct"))
    result = network.impact(config, after, inventory, alive=[], net=_net(tmp_path))
    assert result.changes and not result.reconnect and not result.unreachable
    assert not result.sensitive


# ----------------------------------------------------------------------------- this machine


def _net(tmp_path: Path, *, vpn: bool = False, default: str | None = "wlan0", rp_filter: int = 2) -> Net:
    """A fake /proc and /sys: a wireless card with the default route, a docker bridge, and a
    full-tunnel VPN when ``vpn`` is set (0.0.0.0/1 and 128.0.0.0/1 through tun0)."""
    proc, sysnet = tmp_path / "proc", tmp_path / "sys"
    devices = {"lo": ("0x9", "unknown", "772"), "wlan0": ("0x1003", "up", "1"), "docker0": ("0x1003", "up", "1")}
    if vpn:
        devices["tun0"] = ("0x1091", "unknown", "65534")
    for name, (flags, operstate, kind) in devices.items():
        device = sysnet / name
        device.mkdir(parents=True, exist_ok=True)
        (device / "flags").write_text(flags + "\n")
        (device / "operstate").write_text(operstate + "\n")
        (device / "type").write_text(kind + "\n")
        (device / "uevent").write_text(f"INTERFACE={name}\n")
    if vpn:
        (sysnet / "tun0" / "tun_flags").write_text("0x1001\n")
    routes = ["Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"]
    if default:
        routes.append(f"{default}\t00000000\t0164A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0")
    routes.append("docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0")
    if vpn:
        routes.append("tun0\t00000000\t0100080A\t0003\t0\t0\t0\t00000080\t0\t0\t0")
        routes.append("tun0\t00000080\t0100080A\t0003\t0\t0\t0\t00000080\t0\t0\t0")
    (proc / "net").mkdir(parents=True, exist_ok=True)
    (proc / "net" / "route").write_text("\n".join(routes) + "\n")
    for which in ("all", "wlan0", "tun0"):
        conf = proc / "sys/net/ipv4/conf" / which
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "rp_filter").write_text(f"{0 if which == 'all' else rp_filter}\n")
    return Net(proc=proc, sys_net=sysnet)



@linux_only
def test_the_direct_interface_is_the_default_route_that_is_not_a_vpn(tmp_path: Path):
    net = _net(tmp_path, vpn=True)
    assert net.direct_interface() == "wlan0"
    assert net.choose("direct", "auto", "web-1") == "wlan0"


@linux_only
def test_the_vpn_interface_is_found_by_what_the_kernel_says_not_its_name(tmp_path: Path):
    net = _net(tmp_path, vpn=True)
    assert net.vpn_interfaces() == ["tun0"]
    assert net.choose("vpn", "auto", "web-1") == "tun0"
    assert not net.is_vpn("docker0") and not net.is_vpn("wlan0")


@linux_only
@pytest.mark.parametrize(
    "kwargs, mode, interface, message",
    [
        ({"vpn": False}, "vpn", "auto", "the VPN is not up; web-1 is set to go through the VPN"),
        ({"vpn": False}, "vpn", "tun0", "the VPN is not up (there is no tun0); web-1 is set to go through the VPN"),
        ({"vpn": True, "default": None}, "direct", "auto", "this machine has no default route outside the VPN; web-1 is set to connect directly"),
        ({"vpn": True}, "direct", "docker0", "docker0 has no default route; web-1 is set to connect directly"),
        ({"vpn": True}, "direct", "eth9", "there is no interface eth9; web-1 is set to connect directly"),
    ],
)
def test_a_path_that_cannot_be_used_fails_closed_and_says_why(tmp_path: Path, kwargs, mode, interface, message):
    with pytest.raises(RouteUnavailable) as caught:
        _net(tmp_path, **kwargs).choose(mode, interface, "web-1")
    assert str(caught.value) == message


def test_the_failure_line_is_classified_as_route_unavailable_whatever_ssh_adds():
    stderr = (
        "sshfleet: the VPN is not up; web-1 is set to go through the VPN\n"
        "mm_receive_fd: recvmsg: expected received 1 got 0\n"
        "proxy dialer did not pass back a connection\n"
    )
    assert classify(255, stderr) == ErrorKind.ROUTE_UNAVAILABLE
    assert first_line(stderr) == "sshfleet: the VPN is not up; web-1 is set to go through the VPN"
    # A host behind it sees the same line first, then whatever the jump says.
    assert classify(255, stderr + "kex_exchange_identification: Connection closed by remote host\n") == ErrorKind.ROUTE_UNAVAILABLE


@linux_only
def test_strict_reverse_path_filtering_is_reported_with_the_fix(tmp_path: Path):
    config, inventory = _fleet(tmp_path, default="direct")
    problems = network.problems(config, inventory, net=_net(tmp_path, rp_filter=1))
    assert any("strict reverse-path filtering on wlan0" in text and "rp_filter=2" in fix for _l, text, fix in problems)


@linux_only
def test_hosts_set_to_vpn_while_it_is_off_are_reported(tmp_path: Path):
    config, inventory = _fleet(tmp_path, project="vpn")
    problems = network.problems(config, inventory, net=_net(tmp_path, vpn=False))
    assert any(level == "warn" and "set to vpn and cannot connect now" in text for level, text, _fix in problems)
    assert not network.problems(config, inventory, net=_net(tmp_path / "on", vpn=True))


# ----------------------------------------------------------------------------- the dialer


def _server() -> tuple[socket.socket, int]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def answer() -> None:
        conn, _ = listener.accept()
        conn.sendall(b"SSH-2.0-test\r\n")
        conn.close()

    threading.Thread(target=answer, daemon=True).start()
    return listener, listener.getsockname()[1]


@linux_only
def test_the_connection_is_bound_and_handed_over_as_a_descriptor():
    """What ssh does with ``ProxyUseFdpass``: read one byte with a descriptor attached, and talk
    over that descriptor. The dialer has exited by then; nothing relays."""
    listener, port = _server()
    ours, theirs = socket.socketpair()
    try:
        connection = dial("127.0.0.1", port, "lo", 5)
        assert connection.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 16).rstrip(b"\0") == b"lo"
        pass_fd(connection, theirs.fileno())
        connection.close()
        _data, fds, _flags, _addr = socket.recv_fds(ours, 1, 1)
        assert len(fds) == 1
        with socket.socket(fileno=fds[0]) as received:
            assert received.recv(64).startswith(b"SSH-2.0-test")
    finally:
        listener.close()
        ours.close()
        theirs.close()


@linux_only
def test_main_dials_on_the_interface_it_chose_and_reports_failures_on_one_line(tmp_path: Path, capsys):
    listener, port = _server()
    ours, theirs = socket.socketpair()
    net = _net(tmp_path, default="lo")
    net.is_up = lambda name: True  # type: ignore[method-assign]  # the fake lo is up; the real one is used to dial
    try:
        code = main(["--mode", "direct", "--interface", "auto", "--timeout", "5", "--alias", "web-1", "--", "127.0.0.1", str(port)], net=net, out_fd=theirs.fileno())
        assert code == 0
        _data, fds, _flags, _addr = socket.recv_fds(ours, 1, 1)
        with socket.socket(fileno=fds[0]) as received:
            assert received.recv(64).startswith(b"SSH-2.0-test")
    finally:
        listener.close()
        ours.close()
        theirs.close()

    code = main(["--mode", "vpn", "--alias", "web-1", "--", "127.0.0.1", "22"], net=_net(tmp_path / "off"))
    assert code == 1
    assert capsys.readouterr().err == "sshfleet: the VPN is not up; web-1 is set to go through the VPN\n"


@linux_only
def test_a_refused_connection_reads_like_sshs_own_message():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # bound, never listening: refused
        with pytest.raises(OSError) as caught:
            dial("127.0.0.1", port, "lo", 3)
    assert str(caught.value) == f"connect to host 127.0.0.1 port {port} via lo: Connection refused"
    assert classify(255, f"sshfleet: {caught.value}") == ErrorKind.REFUSED
