"""The rest of this machine bypassing a full-tunnel VPN: the root helper, the code that runs it
through sudo, the watcher that puts the bypass back, and the web and command-line switches.

Nothing here runs sudo or changes a real route: the helper is given a fake /proc and /sys and a
fake ``ip``, and the sshfleet side is given a helper of the test's own, run without sudo.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sshfleet import network, vpn_bypass
from sshfleet import vpn_bypass_helper as helper
from sshfleet.config import Config, EnvironmentCfg, HostOverride, ProjectCfg
from sshfleet.inventory import build_inventory
from sshfleet.netpin import Net

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the bypass is Linux only")

HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"
DEFAULT_WLAN = "wlan0\t00000000\t0164A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0"  # default via 192.168.100.1
DOCKER = "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0"
HALF_LOW = "tun0\t00000000\t0100080A\t0003\t0\t0\t0\t00000080\t0\t0\t0"  # 0.0.0.0/1 via 10.8.0.1
HALF_HIGH = "tun0\t00000080\t0100080A\t0003\t0\t0\t0\t00000080\t0\t0\t0"  # 128.0.0.0/1 via 10.8.0.1
VPN_NET = "tun0\t107100CB\t0100080A\t0003\t0\t0\t200\tF0FFFFFF\t0\t0\t0"  # 203.0.113.16/28 via 10.8.0.1


def _machine(tmp_path: Path, *, routes: list[str], vpn: bool = True) -> tuple[Path, Path]:
    """A fake /proc and /sys/class/net: a wireless card, a docker bridge, and tun0 when ``vpn``."""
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
    (proc / "net").mkdir(parents=True, exist_ok=True)
    (proc / "net" / "route").write_text("\n".join([HEADER, *routes]) + "\n")
    return proc, sysnet


def _net(tmp_path: Path, *, full_tunnel: bool = True, vpn: bool = True) -> Net:
    routes = [DEFAULT_WLAN, DOCKER]
    if vpn:
        routes.append(VPN_NET)
        if full_tunnel:
            routes += [HALF_LOW, HALF_HIGH]
    proc, sysnet = _machine(tmp_path, routes=routes, vpn=vpn)
    return Net(proc=proc, sys_net=sysnet)


class FakeIp:
    """``ip route`` that records what it was asked and changes the fake routing table to match."""

    def __init__(self, proc_route: Path, fail: str | None = None) -> None:
        self.proc_route = proc_route
        self.calls: list[list[str]] = []
        self.fail = fail

    def __call__(self, args: list[str]) -> tuple[bool, str]:
        self.calls.append(args)
        if self.fail and self.fail in args:
            return False, "RTNETLINK answers: Operation not permitted"
        lines = self.proc_route.read_text().splitlines()
        target = {"0.0.0.0/1": HALF_LOW, "128.0.0.0/1": HALF_HIGH}[args[1]]
        if args[0] == "del":
            lines = [line for line in lines if line != target]
        else:
            lines.append(target)
        self.proc_route.write_text("\n".join(lines) + "\n")
        return True, ""


# ------------------------------------------------------------------------------ the helper


def test_the_helper_takes_the_catch_all_routes_away_and_puts_them_back(tmp_path: Path):
    proc, sysnet = _machine(tmp_path, routes=[DEFAULT_WLAN, DOCKER, VPN_NET, HALF_LOW, HALF_HIGH])
    state = tmp_path / "run" / "bypass.json"
    state.parent.mkdir()
    ip = FakeIp(proc / "net/route")
    where = {"proc_route": proc / "net/route", "sys_net": sysnet, "state": state, "run": ip}

    result = helper.turn_on(**where)
    assert result == {"ok": True, "removed": ["0.0.0.0/1 on tun0", "128.0.0.0/1 on tun0"]}
    assert ip.calls == [["del", "0.0.0.0/1", "via", "10.8.0.1", "dev", "tun0"], ["del", "128.0.0.0/1", "via", "10.8.0.1", "dev", "tun0"]]
    assert VPN_NET in (proc / "net/route").read_text()  # the VPN's own network stays
    assert len(json.loads(state.read_text())) == 2

    assert helper.turn_on(**where)["removed"] == []  # nothing left to take: done already

    ip.calls.clear()
    result = helper.turn_off(**where)
    assert result == {"ok": True, "restored": ["0.0.0.0/1 on tun0", "128.0.0.0/1 on tun0"]}
    assert [call[0] for call in ip.calls] == ["add", "add"]
    assert not state.exists()


def test_the_helper_refuses_when_nothing_else_would_carry_the_traffic(tmp_path: Path):
    proc, sysnet = _machine(tmp_path, routes=[DOCKER, HALF_LOW, HALF_HIGH])
    ip = FakeIp(proc / "net/route")
    result = helper.turn_on(proc_route=proc / "net/route", sys_net=sysnet, state=tmp_path / "s.json", run=ip)
    assert result["ok"] is False and "no default route outside the VPN" in result["error"]
    assert ip.calls == []


def test_turning_off_leaves_routes_the_vpn_put_back_itself(tmp_path: Path):
    proc, sysnet = _machine(tmp_path, routes=[DEFAULT_WLAN, HALF_LOW, HALF_HIGH])
    state = tmp_path / "s.json"
    ip = FakeIp(proc / "net/route")
    helper.turn_on(proc_route=proc / "net/route", sys_net=sysnet, state=state, run=ip)
    (proc / "net/route").write_text("\n".join([HEADER, DEFAULT_WLAN, HALF_LOW, HALF_HIGH]) + "\n")  # the VPN reconnected
    ip.calls.clear()
    result = helper.turn_off(proc_route=proc / "net/route", sys_net=sysnet, state=state, run=ip)
    assert result == {"ok": True, "restored": []} and ip.calls == []


def test_a_remembered_route_is_replayed_only_when_it_is_well_formed(tmp_path: Path):
    proc, sysnet = _machine(tmp_path, routes=[DEFAULT_WLAN])
    state = tmp_path / "s.json"
    state.write_text(json.dumps([
        {"dev": "tun0; reboot", "dest": "0.0.0.0", "prefix": 1, "via": None, "metric": 0},
        {"dev": "tun0", "dest": "0.0.0.0", "prefix": 24, "via": None, "metric": 0},
        {"dev": "tun0", "dest": "0.0.0.0", "prefix": 1, "via": "10.8.0.1", "metric": 0},
    ]))
    ip = FakeIp(proc / "net/route")
    result = helper.turn_off(proc_route=proc / "net/route", sys_net=sysnet, state=state, run=ip)
    assert ip.calls == [["add", "0.0.0.0/1", "via", "10.8.0.1", "dev", "tun0"]]
    assert result["restored"] == ["0.0.0.0/1 on tun0"]


def test_a_route_that_cannot_be_removed_is_reported(tmp_path: Path):
    proc, sysnet = _machine(tmp_path, routes=[DEFAULT_WLAN, HALF_LOW, HALF_HIGH])
    ip = FakeIp(proc / "net/route", fail="128.0.0.0/1")
    result = helper.turn_on(proc_route=proc / "net/route", sys_net=sysnet, state=tmp_path / "s.json", run=ip)
    assert result["ok"] is False and result["removed"] == ["0.0.0.0/1 on tun0"]
    assert "128.0.0.0/1 on tun0: RTNETLINK" in result["error"]


def test_the_helper_takes_one_word_and_only_as_root(capsys, monkeypatch):
    assert helper.main(["sshfleet-vpn-bypass"]) == 2
    assert helper.main(["sshfleet-vpn-bypass", "on", "--extra"]) == 2
    assert helper.main(["sshfleet-vpn-bypass", "flush"]) == 2
    monkeypatch.setattr(helper.os, "geteuid", lambda: 1000)
    assert helper.main(["sshfleet-vpn-bypass", "on"]) == 1
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last) == {"ok": False, "error": "this has to run as root, through sudo"}


def test_the_helper_starts_isolated_and_imports_nothing_of_sshfleet():
    text = Path(helper.__file__).read_text()
    assert text.startswith("#!/usr/bin/python3 -IS\n")
    imports = [line for line in text.splitlines() if line.startswith(("import ", "from "))]
    assert all("sshfleet" not in line and not line.startswith("from .") for line in imports)


# -------------------------------------------------------------------- running it through sudo


def _fake_helper(tmp_path: Path, script: str) -> vpn_bypass.Bypass:
    folder = tmp_path / "libexec"
    folder.mkdir(mode=0o755, parents=True)
    path = folder / "sshfleet-vpn-bypass"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    return vpn_bypass.Bypass(helper=path, source=path, sudo=(), owner=os.getuid())


@linux_only
def test_the_helper_state_says_whether_it_can_be_run(tmp_path: Path):
    tool = _fake_helper(tmp_path, "exit 0\n")
    assert tool.state() == "installed"
    tool.helper.chmod(0o777)
    assert tool.state() == "unsafe"  # anyone could change what runs as root
    tool.helper.chmod(0o755)
    other = tmp_path / "other"
    other.write_text("newer\n")
    assert vpn_bypass.Bypass(helper=tool.helper, source=other, owner=os.getuid()).state() == "outdated"
    assert vpn_bypass.Bypass(helper=tmp_path / "nope", owner=os.getuid()).state() == "missing"
    assert vpn_bypass.Bypass(helper=tool.helper, source=tool.helper, owner=0).state() in ("unsafe", "installed")


@linux_only
async def test_running_the_helper_returns_its_answer_or_says_why_not(tmp_path: Path):
    tool = _fake_helper(tmp_path, 'echo \'{"ok": true, "removed": ["0.0.0.0/1 on tun0"]}\'\n')
    assert (await tool.run("on"))["removed"] == ["0.0.0.0/1 on tun0"]
    with pytest.raises(ValueError):
        await tool.run("flush")

    refusing = _fake_helper(tmp_path / "b", 'echo \'{"ok": false, "error": "this machine has no default route"}\'; exit 1\n')
    with pytest.raises(vpn_bypass.BypassError, match="no default route"):
        await refusing.run("on")

    asking = vpn_bypass.Bypass(
        helper=tool.helper, source=tool.helper, owner=os.getuid(), sudo=("sh", "-c", 'echo "sudo: a password is required" >&2; exit 1', "sudo")
    )
    with pytest.raises(vpn_bypass.BypassError, match="network bypass install"):
        await asking.run("on")


async def test_a_missing_helper_is_never_run(tmp_path: Path):
    tool = vpn_bypass.Bypass(helper=tmp_path / "missing", sudo=("false",))
    with pytest.raises(vpn_bypass.BypassError):
        await tool.run("on")


def test_the_sudoers_rule_allows_on_and_off_and_nothing_else():
    rule = vpn_bypass.sudoers_rule("alice")
    assert rule == f"alice ALL=(root) NOPASSWD: {vpn_bypass.HELPER} on, {vpn_bypass.HELPER} off\n"
    for bad in ("root ALL=(ALL) ALL", "a,b", "Bob", ""):
        with pytest.raises(vpn_bypass.BypassError):
            vpn_bypass.sudoers_rule(bad)
    steps = vpn_bypass.install_steps(Path("/tmp/rule"))
    assert [step[1][:2] for step in steps] == [["sudo", "install"], ["sudo", "visudo"], ["sudo", "install"]]
    assert steps[0][1][-1] == str(vpn_bypass.HELPER) and steps[2][1][-1] == str(vpn_bypass.SUDOERS)
    assert "-o" in steps[0][1] and "root" in steps[0][1]


# ----------------------------------------------------------------------- what moves, and status


@pytest.fixture
def fleet(configured) -> tuple[Config, object]:
    from sshfleet.config import loader as config_loader
    from sshfleet.paths import Paths

    config = config_loader.load(Paths.detect().config_file)
    return config, build_inventory(config)


@linux_only
def test_the_vpn_networks_and_catch_all_routes_are_read_from_the_routing_table(tmp_path: Path):
    net = _net(tmp_path)
    assert net.catch_all_routes() == ["0.0.0.0/1 on tun0", "128.0.0.0/1 on tun0"]
    assert net.vpn_networks() == ["203.0.113.16/28"]
    assert _net(tmp_path / "split", full_tunnel=False).catch_all_routes() == []


@linux_only
def test_only_first_hops_outside_the_vpn_networks_move(tmp_path: Path, fleet):
    config, inventory = fleet
    net = _net(tmp_path)
    # tst-kong-mobile (203.0.113.20) is inside the VPN's own 203.0.113.16/28 and stays with it.
    assert network.bypass_moves(config, inventory, net=net) == ["tst-bastion", "tst-jenkins-proxy"]
    config.hosts.setdefault("tst-bastion", HostOverride()).network = "vpn"  # pinned: tied to tun0 either way
    assert network.bypass_moves(config, inventory, net=net) == ["tst-jenkins-proxy"]
    assert "tst-order" in network.hosts_behind(config, inventory, ["tst-bastion"])


@linux_only
def test_status_says_what_the_vpn_carries_now(tmp_path: Path):
    config = Config()
    missing = vpn_bypass.Bypass(helper=tmp_path / "none")
    state = vpn_bypass.status(config, net=_net(tmp_path), bypass=missing)
    assert state["full_tunnel"] and state["vpn"] == "tun0" and not state["active"]
    assert state["helper"] == "missing" and "network bypass install" in state["helper_problem"]
    config.ssh.vpn_bypass = True
    split = vpn_bypass.status(config, net=_net(tmp_path / "split", full_tunnel=False), bypass=missing)
    assert split["active"] and split["vpn_networks"] == ["203.0.113.16/28"]
    off = vpn_bypass.status(config, net=_net(tmp_path / "off", vpn=False), bypass=missing)
    assert off["vpn"] is None and not off["active"]


@linux_only
def test_doctor_says_when_the_bypass_is_on_but_cannot_work(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vpn_bypass, "tool", lambda: vpn_bypass.Bypass(helper=tmp_path / "none"))
    config = Config(projects=[ProjectCfg(name="p")], environments=[EnvironmentCfg(name="e", ssh_config_path=str(tmp_path / "x"), project="p")])
    config.ssh.vpn_bypass = True
    found = network._bypass_problems(config, _net(tmp_path))
    assert found[0][0] == "fail" and found[0][2] == vpn_bypass.INSTALL_COMMAND
    config.ssh.vpn_bypass = False
    assert network._bypass_problems(config, _net(tmp_path)) == []


# ------------------------------------------------------------------------------- watcher


class FakeTool:
    def __init__(self, answer: dict | None = None, error: str | None = None, state: str = "installed") -> None:
        self.answer = answer if answer is not None else {"ok": True, "removed": ["0.0.0.0/1 on tun0", "128.0.0.0/1 on tun0"]}
        self.error = error
        self._state = state
        self.calls: list[str] = []

    def state(self) -> str:
        return self._state

    async def run(self, action: str) -> dict:
        self.calls.append(action)
        if self.error:
            raise vpn_bypass.BypassError(self.error)
        return self.answer


@linux_only
async def test_the_watcher_takes_the_routes_away_again_when_the_vpn_puts_them_back(tmp_path: Path):
    config = Config()
    events, audits = [], []
    tool = FakeTool()
    net = _net(tmp_path)
    watcher = vpn_bypass.BypassWatcher(
        config=lambda: config, audit=lambda *a, **k: audits.append(k), publish=events.append, net=lambda: net, bypass=lambda: tool
    )
    await watcher.tick()
    assert tool.calls == []  # the setting is off: the VPN's routes are left alone
    config.ssh.vpn_bypass = True
    await watcher.tick()
    assert tool.calls == ["on"] and events == [{"type": "network", "bypass": "reapplied"}]
    assert "taken away again" in audits[-1]["note"]

    quiet = _net(tmp_path / "split", full_tunnel=False)
    watcher.net = lambda: quiet
    await watcher.tick()
    assert tool.calls == ["on"]  # nothing came back: nothing to do


@linux_only
async def test_a_failing_watcher_says_so_once_and_waits_before_trying_again(tmp_path: Path):
    config = Config()
    config.ssh.vpn_bypass = True
    events, audits = [], []
    tool = FakeTool(error="sudo asks for a password")
    net = _net(tmp_path)
    watcher = vpn_bypass.BypassWatcher(
        config=lambda: config, audit=lambda *a, **k: audits.append(k), publish=events.append, net=lambda: net, bypass=lambda: tool
    )
    await watcher.tick()
    await watcher.tick()
    assert tool.calls == ["on"]  # the second tick is inside the wait
    assert watcher.problem == "sudo asks for a password"
    assert len(events) == 1 and events[0]["type"] == "error"
    assert audits[0]["status"] == "failed"


# --------------------------------------------------------------------------- web and CLI


@pytest.fixture
def machine(tmp_path: Path, monkeypatch) -> FakeTool:
    """A full-tunnel VPN on a fake machine, and a helper that answers without sudo."""
    net = _net(tmp_path / "machine")
    tool = FakeTool()
    monkeypatch.setattr(vpn_bypass, "Net", lambda: net)
    monkeypatch.setattr(network, "Net", lambda: net)
    monkeypatch.setattr(vpn_bypass, "tool", lambda: tool)
    return tool


@linux_only
async def test_the_web_switch_shows_what_happens_then_applies_and_saves(web, machine, fake_ssh):
    client, state = web
    # The watcher runs alongside every few seconds; it gets a helper of its own, so what this
    # test counts is only what the switch did.
    state.bypass_watch.bypass = lambda: FakeTool()

    status = (await client.get("/api/settings/network")).json()["bypass"]
    assert status["enabled"] is False and status["full_tunnel"] and status["helper"] == "installed"

    impact = (await client.post("/api/settings/network/bypass/impact", json={"enabled": True})).json()
    assert impact["changes_now"] and impact["vpn_networks"] == ["203.0.113.16/28"]
    assert machine.calls == []  # looking changes nothing

    done = (await client.put("/api/settings/network/bypass", json={"enabled": True})).json()
    assert done["ok"] and machine.calls == ["on"]
    assert state.context.config.ssh.vpn_bypass is True
    from sshfleet.config import loader as config_loader

    assert config_loader.load(state.context.paths.config_file).ssh.vpn_bypass is True
    notes = [line for line in state.context.paths.audit_file.read_text().splitlines() if "VPN bypass on" in line]
    assert notes and "removed 0.0.0.0/1 on tun0" in notes[-1]

    machine.answer = {"ok": True, "restored": ["0.0.0.0/1 on tun0"]}
    off = (await client.put("/api/settings/network/bypass", json={"enabled": False})).json()
    assert off["ok"] and machine.calls == ["on", "off"] and state.context.config.ssh.vpn_bypass is False


@linux_only
async def test_the_web_switch_refuses_without_the_helper(web, machine):
    client, state = web
    machine.error = vpn_bypass.HELPER_PROBLEM["missing"]
    response = await client.put("/api/settings/network/bypass", json={"enabled": True})
    assert response.status_code == 400 and "network bypass install" in response.json()["detail"]
    assert state.context.config.ssh.vpn_bypass is False


@linux_only
def test_the_cli_asks_first_then_turns_it_on(configured, fake_ssh, machine):
    from sshfleet.cli.main import app
    from sshfleet.config import loader as config_loader
    from sshfleet.paths import Paths

    runner = CliRunner()
    shown = runner.invoke(app, ["network", "bypass"])
    assert shown.exit_code == 0 and "carries all of this machine's traffic" in shown.output

    declined = runner.invoke(app, ["network", "bypass", "on"], input="n\n")
    assert declined.exit_code != 0 and "Go ahead?" in declined.output and "203.0.113.16/28" in declined.output
    assert machine.calls == []

    done = runner.invoke(app, ["network", "bypass", "on", "--yes"])
    assert done.exit_code == 0, done.output
    assert machine.calls == ["on"] and config_loader.load(Paths.detect().config_file).ssh.vpn_bypass is True

    still_on = runner.invoke(app, ["network", "bypass", "uninstall", "--yes"])
    assert still_on.exit_code == 2 and "turn it off first" in still_on.output


@linux_only
def test_install_shows_exactly_what_it_would_run(configured):
    from sshfleet.cli.main import app

    result = CliRunner().invoke(app, ["network", "bypass", "install", "--dry-run"])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "NOPASSWD:" in text and f"{vpn_bypass.HELPER} on" in text and "visudo" in text


@linux_only
def test_install_refuses_to_run_as_root(configured, monkeypatch):
    from sshfleet.cli import network_cmds
    from sshfleet.cli.main import app

    ran: list[list[str]] = []
    monkeypatch.setattr(network_cmds.os, "geteuid", lambda: 0)
    monkeypatch.setattr(network_cmds.subprocess, "run", lambda command, **_: ran.append(command))
    result = CliRunner().invoke(app, ["network", "bypass", "install", "--yes"])
    assert result.exit_code == 2 and "without sudo" in " ".join(result.output.split())
    assert "NOPASSWD:" not in result.output and ran == []
