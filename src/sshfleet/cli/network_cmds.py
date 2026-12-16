"""``sshfleet network …`` — which network path each host's connection takes.

A path is ``system`` (as the routing table decides), ``vpn`` (through the VPN interface) or
``direct`` (through the physical interface, as if the VPN were off). It is set on the fleet, a
project, an environment or a host, the nearest winning; a host behind a jump host goes the way
its jump host goes.
"""

from __future__ import annotations

import asyncio
import os
import pwd
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any

import typer

from .. import network, vpn_bypass
from ..config import NETWORK_MODES, Config, ConfigError
from ..config import loader as config_loader
from ..config.schema import HostOverride
from ..context import build_context
from ..ssh.mux import MuxManager
from ..tunnels import TunnelManager
from .output import Exit, console, emit_json, fail, info, table, warn

app = typer.Typer(
    help="Choose per host whether SSH goes through the VPN or directly.",
    invoke_without_command=True,
)

_COLOR = {"system": "dim", "vpn": "cyan", "direct": "green"}


def _machine_line(machine: dict[str, Any]) -> str:
    if not machine["linux"]:
        return "choosing a network path per host needs Linux; every host goes as the system routes it"
    vpn, direct = machine["vpn"], machine["direct"]
    vpn_text = f"[cyan]{vpn['interface']}[/cyan]" if vpn["interface"] else f"[yellow]off[/yellow] ({vpn['problem']})"
    direct_text = f"[green]{direct['interface']}[/green]" if direct["interface"] else f"[yellow]none[/yellow] ({direct['problem']})"
    return f"VPN: {vpn_text} (setting {vpn['setting']}) · direct: {direct_text} (setting {direct['setting']})"


@app.callback()
def show(
    ctx: typer.Context,
    env: Annotated[str | None, typer.Option("--env", "-e", help="Only this environment's hosts.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show each host's network path, where it comes from, and this machine's interfaces."""
    if ctx.invoked_subcommand is not None:
        return
    context = build_context(write_ssh_config=False)
    routes = network.routes(context.config, context.inventory)
    hosts = context.inventory.hosts(env) if env else context.inventory.hosts()
    status = network.status(context.config, context.inventory)
    if as_json:
        emit_json({"network": status, "hosts": [routes[h.alias].to_dict() | {"env": h.env} for h in hosts]})
        return
    console.print(_machine_line(status["machine"]))
    console.print(f"Fleet default: [bold]{context.config.ssh.network}[/bold]")
    rows = []
    for host in hosts:
        route = routes[host.alias]
        color = _COLOR.get(route.mode, "")
        rows.append([host.alias, host.env, f"[{color}]{route.mode}[/{color}]", route.describe()])
    console.print(table("Network paths", ["Host", "Environment", "Path", "Why"], rows, wrap={"Why"}))


def _target(config: Config, *, default: bool, project: str | None, env: str | None, host: str | None) -> tuple[str, str]:
    chosen = [(scope, name) for scope, name in (("project", project), ("environment", env), ("host", host)) if name]
    if default:
        chosen.append(("default", ""))
    if len(chosen) != 1:
        raise typer.BadParameter("say where, with exactly one of --default, --project, --env or --host")
    scope, name = chosen[0]
    if scope == "environment":
        name = config.environment(name).id
    elif scope == "project" and config.project(name) is None:
        raise ConfigError(f"unknown project {name!r}")
    return scope, name


def _apply(config: Config, scope: str, name: str, value: str | None) -> None:
    if scope == "default":
        config.ssh.network = value or "system"
    elif scope == "project":
        project = config.project(name)
        assert project is not None
        project.network = value
    elif scope == "environment":
        config.environment(name).network = value
    else:
        override = config.hosts.get(name) or HostOverride()
        override.network = value
        config.hosts[name] = override


def _print_impact(result: network.Impact) -> None:
    if not result.changes:
        info("no host changes path")
        return
    console.print(f"[bold]{len(result.changes)}[/bold] host(s) change path:")
    for change in result.changes[:30]:
        console.print(f"  {change['alias']:<32} {change['from']} → [bold]{change['to']}[/bold]")
    if len(result.changes) > 30:
        console.print(f"  … and {len(result.changes) - 30} more")
    if result.reconnect:
        console.print(
            f"[yellow]Open connections to {len(result.reconnect)} host(s) will be closed[/yellow] so the next one takes "
            "the new path: shells and file transfers on them stop"
            + (f", and the {len(result.behind)} host(s) behind them reconnect too." if result.behind else ".")
        )
        console.print("  " + ", ".join(result.reconnect))
    if result.tunnels:
        console.print(f"Tunnels over them drop and are opened again by the web server's watcher: {', '.join(result.tunnels)}")
    for item in result.unreachable:
        console.print(f"[red]{item['alias']} cannot connect now:[/red] {item['why']} (it is set to {item['mode']})")


@app.command("set")
def set_path(
    mode: Annotated[str, typer.Argument(help="system, vpn, direct, or inherit (remove this level's own setting).")],
    default: Annotated[bool, typer.Option("--default", help="The fleet-wide default.")] = False,
    project: Annotated[str | None, typer.Option("--project", "-p", help="A project.")] = None,
    env: Annotated[str | None, typer.Option("--env", "-e", help="An environment (id, name, or project/name).")] = None,
    host: Annotated[str | None, typer.Option("--host", "-H", help="A host sshfleet connects to first.")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask, even when open connections will be closed.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Set the network path of the fleet, a project, an environment or a host.

    Hosts whose path changes are reconnected: their open connections are closed so the next one
    takes the new path. You are asked first when that closes anything, or when a host could not
    connect now (the VPN is off).
    """
    word = mode.strip().lower()
    if word not in (*NETWORK_MODES, "inherit"):
        fail(f"mode must be one of {', '.join(NETWORK_MODES)} or inherit, not {mode!r}")
        raise typer.Exit(Exit.USAGE)
    value = None if word == "inherit" else word
    context = build_context(write_ssh_config=False)
    config = context.config
    try:
        scope, name = _target(config, default=default, project=project, env=env, host=host)
    except ConfigError as exc:
        fail(str(exc))
        raise typer.Exit(Exit.USAGE) from exc
    if scope == "default" and value is None:
        fail("the fleet default cannot inherit: choose system, vpn or direct")
        raise typer.Exit(Exit.USAGE)
    if scope == "host":
        if name not in context.inventory.by_alias:
            fail(f"unknown host {name!r}")
            raise typer.Exit(Exit.USAGE)
        route = network.routes(config, context.inventory)[name]
        if value is not None and not route.settable:
            why = f"it is reached via {route.detail}: set the path there" if route.origin == "bastion" else f"its SSH config decides ({route.detail})"
            fail(f"{name} cannot have a path of its own: {why}")
            raise typer.Exit(Exit.USAGE)

    after = network.with_change(config, lambda c: _apply(c, scope, name, value))
    moved = network.reconnect_needed(network.path_keys(config, context.inventory), network.path_keys(after, context.inventory))
    open_now = asyncio.run(context.mux.status(moved)) if moved else {}
    tunnels = TunnelManager(config, context.mux, context.paths.tunnels_file)
    result = network.impact(
        config,
        after,
        context.inventory,
        alive=[a for a, ok in open_now.items() if ok],
        tunnels=[(t.name, t.via) for t in tunnels.status() if t.up],
    )
    if not as_json:
        _print_impact(result)
    if result.sensitive and not yes:
        if as_json:
            emit_json(result.to_dict(), ok=False, errors=["confirmation needed: run again with --yes"])
            raise typer.Exit(Exit.USAGE)
        typer.confirm("Go ahead?", abort=True)

    _apply(config, scope, name, value)
    config_loader.save(config, context.paths.config_file)
    where = "fleet default" if scope == "default" else f"{scope} {name}"
    context.remember(f"network {value or 'inherited'} for {where}")
    context.mux.config = config
    context.mux.write_ssh_config()
    stop_masters(context.mux, moved)
    context.audit.append(
        "settings.network",
        target=name or None,
        status="ok",
        note=f"{where}: {value or 'inherited'}" + (f"; {len(moved)} reconnected" if moved else ""),
    )
    if as_json:
        emit_json(result.to_dict() | {"reconnected": moved})
        return
    console.print(f"[green]set[/green] {where}: {value or 'inherited'}" + (f" · {len(moved)} host(s) take the new path from their next connection" if moved else ""))


@app.command("interfaces")
def interfaces(
    vpn: Annotated[str | None, typer.Option("--vpn", help="The VPN interface: auto, or a name such as tun0.")] = None,
    direct: Annotated[str | None, typer.Option("--direct", help="The interface that leads out directly: auto, or a name.")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask, even when open connections will be closed.")] = False,
) -> None:
    """Show which interfaces the paths use, or set them (they stay on this machine; a bundle does not carry them)."""
    context = build_context(write_ssh_config=False)
    config = context.config
    if vpn is None and direct is None:
        console.print(_machine_line(network.interface_status(config)))
        return
    try:
        after = network.with_change(config, lambda c: _set_interfaces(c, vpn, direct))
    except ConfigError as exc:
        fail(str(exc))
        raise typer.Exit(Exit.USAGE) from exc
    moved = network.reconnect_needed(network.path_keys(config, context.inventory), network.path_keys(after, context.inventory))
    open_now = asyncio.run(context.mux.status(moved)) if moved else {}
    result = network.impact(config, after, context.inventory, alive=[a for a, ok in open_now.items() if ok])
    _print_impact(result)
    if result.sensitive and not yes:
        typer.confirm("Go ahead?", abort=True)
    _set_interfaces(config, vpn, direct)
    config_loader.save(config, context.paths.config_file)
    context.remember("network interfaces changed")
    context.mux.config = config
    context.mux.write_ssh_config()
    stop_masters(context.mux, moved)
    context.audit.append("settings.network", status="ok", note=f"vpn {config.ssh.vpn_interface}; direct {config.ssh.direct_interface}")
    console.print(_machine_line(network.interface_status(config)))


def stop_masters(mux: MuxManager, aliases: list[str]) -> None:
    """Close these hosts' shared connections, so the next connection takes the path the
    ssh_config now gives them."""
    if not aliases:
        return

    async def close() -> None:
        await asyncio.gather(*(mux.stop(alias) for alias in aliases), return_exceptions=True)

    asyncio.run(close())


def reconnect_after(paths_before: dict[str, tuple[str, ...]]) -> list[str]:
    """After this process rewrote config.yaml or an SSH file (a restore, an import): write the
    ssh_config for the new state and close the connections whose path changed. A web server that
    is running does the same when it notices; closing twice does no harm."""
    try:
        fresh = build_context()
    except ConfigError:
        return []
    moved = network.reconnect_needed(paths_before, network.path_keys(fresh.config, fresh.inventory))
    stop_masters(fresh.mux, moved)
    return moved


def _set_interfaces(config: Config, vpn: str | None, direct: str | None) -> None:
    if vpn is not None:
        config.ssh.vpn_interface = config_loader.interface_setting(vpn, "--vpn")
    if direct is not None:
        config.ssh.direct_interface = config_loader.interface_setting(direct, "--direct")


# ------------------------------------------------------------------------------ VPN bypass

bypass_app = typer.Typer(
    help="Let the rest of this machine leave directly while a full-tunnel VPN is up (Linux).",
    invoke_without_command=True,
)
app.add_typer(bypass_app, name="bypass")


def _print_bypass(state: dict[str, Any]) -> None:
    console.print(f"Bypass: {'[bold]on[/bold]' if state['enabled'] else 'off'}")
    if state["vpn"] is None:
        now = "the VPN is off"
    elif state["full_tunnel"]:
        now = f"the VPN ({state['vpn']}) carries all of this machine's traffic ({', '.join(state['catch_all'])})"
    else:
        now = f"the VPN ({state['vpn']}) carries only its own networks: {', '.join(state['vpn_networks']) or 'none'}"
    console.print(f"Now: {now}")
    if state["helper"] != "installed":
        console.print(f"[yellow]{state['helper_problem']}[/yellow]")


@bypass_app.callback()
def bypass_show(ctx: typer.Context, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Whether the rest of this machine bypasses the VPN, and what the VPN carries now."""
    if ctx.invoked_subcommand is not None:
        return
    context = build_context(write_ssh_config=False)
    state = vpn_bypass.status(context.config)
    if as_json:
        emit_json(state)
        return
    _print_bypass(state)


@bypass_app.command("on")
def bypass_on(yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask first.")] = False) -> None:
    """Everything this machine sends leaves directly, except the VPN's own networks and the hosts
    set to vpn. Asks first: it changes the whole machine's routes, the browser's included."""
    _switch_bypass(True, yes)


@bypass_app.command("off")
def bypass_off(yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask first.")] = False) -> None:
    """Everything goes through the VPN again, as the VPN set itself up."""
    _switch_bypass(False, yes)


def _switch_bypass(enabled: bool, yes: bool) -> None:
    context = build_context(write_ssh_config=False)
    config = context.config
    tool = vpn_bypass.tool()
    now = vpn_bypass.status(config)
    if enabled and now["helper"] != "installed":
        fail(now["helper_problem"])
        raise typer.Exit(Exit.FAILED)
    routes_change = now["full_tunnel"] if enabled else now["active"]
    moving = network.bypass_moves(config, context.inventory) if routes_change else []
    open_now = asyncio.run(context.mux.status(moving)) if moving else {}
    reconnect = sorted(alias for alias, ok in open_now.items() if ok)

    if enabled:
        vpn_hosts = sum(1 for route in network.routes(config, context.inventory).values() if route.mode == "vpn")
        console.print("Everything this machine sends leaves directly, the browser included, except:")
        console.print(f"  the VPN's own networks: {', '.join(now['vpn_networks']) or 'none'}")
        if vpn_hosts:
            console.print(f"  the {vpn_hosts} host(s) set to vpn")
        console.print("[yellow]Sites and consoles that let only the VPN's address in stop working until this is off.[/yellow]")
    else:
        console.print("Everything goes through the VPN again, as it set itself up.")
    if not routes_change:
        info("nothing changes right now: " + ("the VPN is off" if now["vpn"] is None else "the routes are already that way"))
    if reconnect:
        behind = network.hosts_behind(config, context.inventory, reconnect)
        console.print(
            f"[yellow]Open connections to {len(reconnect)} host(s) are closed[/yellow] so they reconnect by the other route"
            + (f", with the {len(behind)} host(s) behind them" if behind else "")
            + ": "
            + ", ".join(reconnect)
        )
    if routes_change and not yes:
        typer.confirm("Go ahead?", abort=True)

    note, done, changed = "", "", False
    try:
        if enabled:
            answer = asyncio.run(tool.run("on"))
            changed, done, note = bool(answer.get("removed")), ", ".join(answer.get("removed") or []), answer.get("note", "")
        elif tool.state() == "installed":
            answer = asyncio.run(tool.run("off"))
            changed, done, note = bool(answer.get("restored")), ", ".join(answer.get("restored") or []), answer.get("note", "")
        elif config.ssh.vpn_bypass:
            note = "reconnect the VPN to get the routes it sets back"
    except vpn_bypass.BypassError as exc:
        if enabled:
            fail(str(exc))
            raise typer.Exit(Exit.FAILED) from exc
        note = f"{exc}; reconnect the VPN to get the routes it sets back"
    if config.ssh.vpn_bypass != enabled:
        config.ssh.vpn_bypass = enabled
        config_loader.save(config, context.paths.config_file)
        context.remember(f"VPN bypass turned {'on' if enabled else 'off'}")
    reconnected = reconnect if changed else []
    stop_masters(context.mux, reconnected)
    context.audit.append(
        "settings.network",
        status="ok",
        note=f"VPN bypass {'on' if enabled else 'off'}"
        + (f": {'removed' if enabled else 'restored'} {done}" if done else "")
        + (f"; {len(reconnected)} reconnected" if reconnected else "")
        + (f"; {note}" if note else ""),
    )
    console.print(f"[green]bypass {'on' if enabled else 'off'}[/green]" + (f" · {'removed' if enabled else 'restored'} {done}" if done else ""))
    if note:
        info(note)
    if enabled:
        info("While sshfleet web runs, it takes the VPN's routes away again each time the VPN reconnects.")


@bypass_app.command("install")
def bypass_install(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before running sudo.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be installed and run, and stop.")] = False,
) -> None:
    """Install the helper that changes this machine's routes, and the sudoers rule that lets you
    run it with on or off and nothing else. Runs sudo, which asks for your password once."""
    if not sys.platform.startswith("linux"):
        fail(vpn_bypass.HELPER_PROBLEM["unsupported"])
        raise typer.Exit(Exit.FAILED)
    if os.geteuid() == 0:
        # Under sudo the rule would be written for root, and the bypass would still ask you for a password.
        fail("run it as yourself, without sudo: it runs sudo itself, and the rule it installs is for the user who runs it")
        raise typer.Exit(Exit.USAGE)
    problem = vpn_bypass.interpreter_problem()
    if problem:
        fail(problem)
        raise typer.Exit(Exit.FAILED)
    try:
        rule = vpn_bypass.sudoers_rule(pwd.getpwuid(os.getuid()).pw_name)
    except vpn_bypass.BypassError as exc:
        fail(str(exc))
        raise typer.Exit(Exit.FAILED) from exc
    with tempfile.TemporaryDirectory(prefix="sshfleet-") as tmp:
        rule_file = Path(tmp) / "sshfleet-vpn-bypass"
        rule_file.write_text(rule)
        rule_file.chmod(0o644)
        steps = vpn_bypass.install_steps(rule_file)
        console.print("This installs, owned by root:")
        console.print(f"  {vpn_bypass.HELPER}  a copy of {vpn_bypass.SOURCE}: it takes the VPN's catch-all routes away (on) or puts them back (off), and does nothing else")
        console.print(f"  {vpn_bypass.SUDOERS}  {rule.strip()}")
        console.print("by running:")
        for what, command in steps:
            console.print(f"  [dim]# {what}[/dim]")
            console.print(f"  {shlex.join(command)}")
        if dry_run:
            return
        if not yes:
            typer.confirm("Run them now? sudo asks for your password", abort=True)
        for what, command in steps:
            done = subprocess.run(command, check=False)
            if done.returncode != 0:
                fail(f"stopped: could not {what} (exit {done.returncode}); nothing after it was run")
                raise typer.Exit(Exit.FAILED)

    context = build_context(write_ssh_config=False)
    tool = vpn_bypass.tool()
    state = tool.state()
    if state != "installed":
        fail(vpn_bypass.HELPER_PROBLEM.get(state, state))
        raise typer.Exit(Exit.FAILED)
    # Run it once, the way the setting says, to prove sudo lets it run without a password.
    try:
        asyncio.run(tool.run("on" if context.config.ssh.vpn_bypass else "off"))
    except vpn_bypass.BypassError as exc:
        warn(f"installed, but it could not be run: {exc}. Does /etc/sudoers read /etc/sudoers.d (@includedir /etc/sudoers.d)?")
        raise typer.Exit(Exit.FAILED) from exc
    context.audit.append("network.bypass", status="ok", note=f"helper installed at {vpn_bypass.HELPER}")
    console.print("[green]installed[/green]: turn the bypass on from the Network tab, or with sshfleet network bypass on")


@bypass_app.command("uninstall")
def bypass_uninstall(yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before running sudo.")] = False) -> None:
    """Remove the helper and its sudoers rule."""
    context = build_context(write_ssh_config=False)
    if context.config.ssh.vpn_bypass:
        fail("the bypass is on: turn it off first, with sshfleet network bypass off")
        raise typer.Exit(Exit.USAGE)
    steps = vpn_bypass.uninstall_steps()
    for what, command in steps:
        console.print(f"  [dim]# {what}[/dim]")
        console.print(f"  {shlex.join(command)}")
    if not yes:
        typer.confirm("Run it now? sudo asks for your password", abort=True)
    for what, command in steps:
        if subprocess.run(command, check=False).returncode != 0:
            fail(f"could not {what}")
            raise typer.Exit(Exit.FAILED)
    context.audit.append("network.bypass", status="ok", note="helper removed")
    console.print("[green]removed[/green]")
