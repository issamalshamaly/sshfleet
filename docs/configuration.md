# Configuration

`~/.config/sshfleet/config.yaml`, written by the Settings page (or `env add`). Besides the
per-host records above, the useful keys:

```yaml
projects:
  - {name: acme, color: violet, description: Customer platform, network: vpn}
  - {name: beta, color: teal}
environments:
  - {name: production, ssh_config_path: ~/.ssh/config.d/production, project: acme, short: prod, production: true}
  - {name: main, id: beta-main, ssh_config_path: ~/.ssh/config.d/beta_main, project: beta, short: main, production: true}
refresh:     {fast_s: 120, connect_timeout_s: 10, collector_timeout_s: 25}
concurrency: {global: 16, per_bastion: 8}
thresholds:  {disk_warn_pct: 80, disk_crit_pct: 90, mem_warn_pct: 85, vanished_memory_s: 21600}
logs:        {default_before: 60, tail_lines: 50000, display_tz: local, allowed_paths: []}
tunnels:
  kibana-prod: {env: production, via: prod-kibana, remote: 127.0.0.1:5601, local: 15601,
                open: "http://127.0.0.1:15601"}
files:       {download_dir: auto, deny_extra: []}
ssh:         {strict_host_key_checking: accept-new, control_persist: 10m, include_user_config: false,
              network: system, vpn_interface: auto, direct_interface: auto, vpn_bypass: false}
hosts:
  prod-worker: {display: "worker (rootless)", health: {min_interval_s: 900}, workloads: "worker-*"}
  slow-box:    {connect_timeout_s: 45}   # a host whose login is slow, not a host that is down
  ci-runner:   {network: direct}         # this one only lets your own address in
```

A project is a name, a colour and a note; an environment names the one it belongs to. A file
written before projects existed, or edited by hand so that an environment names none, is repaired
when it loads rather than refused: its environments join the first project there is, or a new one
called `default` that you rename afterwards — renaming carries every environment with it. A
project has to be empty before it can be removed, so an environment is never left belonging to
nothing.

An environment's name has to be unique only inside its project, so two projects can each have a
`staging` and a `production`. Everything else — its hosts, tunnels, the audit trail, the web
interface's links and `--env` — refers to it by its `id`, which is unique across every project.
The id is the name unless another environment already had that id when this one was registered;
then it is `<project>-<name>` (`beta-main` above, had another project's `main` come first). It is written to the file only when it
differs from the name, and it never changes, not even when the project is renamed. On the command
line an environment can also be named as `project/name`; a name or short label that two projects
share is refused as ambiguous rather than guessed.

`production: true` marks an environment as production: a container restart there needs the
container's name typed first, in the web interface and on the command line, and its actions are
shown in red with a `prod` mark beside it in the sidebar. It is yours to say, and the Settings
form asks every time an environment is added; the name only suggests the answer (`prod`
anywhere, or `prd` or `live` as a word, but not `preprod` or `non-prod`), so an environment called
`main` is production only once you mark it. An environment registered before the setting has no
`production` key, and its name decides as it always did: `prod` anywhere, and now `prd` and
`live` as well. Saving it from the form, or `env add --production` / `--not-production` with
`--replace`, records the answer.

`hosts.<alias>.connect_timeout_s` overrides the fleet-wide `refresh.connect_timeout_s` for one
host. A host can answer perfectly and still take half a minute to let you in — a wedged
`systemd-logind` makes `pam_systemd` wait out a 25-second D-Bus timeout on every new login — and
that is not the same thing as being down. When it times out the message says how long it waited,
so the two are told apart.

A value of the wrong kind (`fast_s: abc`, `compression: sometimes`) is refused when the file is
read, with the key it was found under. `ssh.strict_host_key_checking` is `accept-new` (a host's
key is trusted the first time it is seen) or `yes` (only keys already in `known_hosts`);
[SECURITY.md](../SECURITY.md) explains what sshfleet sets for every connection and what it leaves to your SSH files.

`display_tz` is an IANA name or `local`. `logs.allowed_paths` extends the directories a log
source may read from (`/var/log`, `/home`, `/opt`, `/srv`, `/usr/src`, `/app`, `/data` by
default). Everything lives under `~/.config/sshfleet`, `~/.cache/sshfleet` and
`~/.local/state/sshfleet`; set `SSHFLEET_HOME` to keep it all somewhere else.

The per-host records (`hosts:`) and the rules they follow are described in
[guide.md](guide.md#what-sshfleet-knows-about-a-host).

## Network paths: through the VPN or directly

A full-tunnel VPN (`redirect-gateway def1` in OpenVPN, `0.0.0.0/0` in WireGuard) sends every
connection through it. When some servers can only be reached through the VPN and others only
from your own address, each host can say which way its SSH connection goes:

* `system`: as the routing table decides. Nothing is changed; this is the default.
* `vpn`: out through the VPN's interface (`tun0`, `wg0`, …).
* `direct`: out through the interface your default route uses when the VPN is not counted
  (`wlp8s0`, `eth0`, …), as if the VPN were off.

It is set at four levels and the nearest one wins: the host (`hosts.<alias>.network`), its
environment (`environments[].network`), the environment's project (`projects[].network`), and
the whole fleet (`ssh.network`). A level with no setting of its own inherits, and the file only
holds the levels that have one. In the web interface, the project, environment and host forms
each have a **Network path** field that shows what would be inherited, and the **Network** tab
under Settings holds the fleet default and the interfaces. The header shows whether the VPN is up.
On the command line:

```sh
sshfleet network                              # every host's path, and why
sshfleet network set vpn --project acme
sshfleet network set direct --host ci-runner
sshfleet network set inherit --env staging    # drop the environment's own setting
sshfleet network interfaces --vpn tun0        # or auto
```

`ssh.vpn_interface` and `ssh.direct_interface` are `auto` or an interface name. `auto` is worked
out when each connection opens: the VPN is the interface that is up and is a tun, tap or WireGuard
device, and the direct one is the interface of the lowest-metric default route that is not a VPN.
These two settings describe this computer only, so an exported bundle carries each host's path
but not your interface names.

**Only the first connection is chosen.** A host reached through a jump host goes whichever way its
jump host goes, and is shown as `via acme-bastion: vpn`; to change it, set the jump host. A host
whose SSH config already gives it a `ProxyCommand` or `ProxyJump`, in its own `Host` block, a
wildcard `Host` block or at the top of a file, keeps it: sshfleet never overrides it, shows
**set by SSH config**, and `sshfleet doctor` names the file and line if a path was set for it
anyway. A `Match` block that sets either keyword cannot be read without running it, so while one
is there no host is pinned at all, and doctor says so. Only the TCP connection is pinned: names
are still resolved by the system, through the VPN's DNS server when it has one.

**A path that cannot be used is never swapped for another.** With a host set to `vpn` and the VPN
off, or set to `direct` with no route out except the VPN, its connection fails at once with one
line that says why (`sshfleet: the VPN is not up; acme-db is set to go through the VPN`). The
fleet shows it as **VPN off** or **no route** with a `NO_PATH` alert, and the hosts behind it the
same way.

**A change applies at once.** sshfleet rewrites its `ssh_config` and closes the open shared
connections of the hosts whose path changed, and of the hosts behind them, so the next connection
takes the new path. That stops any shell, file transfer or tunnel running over them, so the web
interface and `network set` list what will be closed and ask first; they also ask when a host would
be set to a path this computer cannot use right now. `--yes` skips the question.

Choosing a path needs Linux (it uses `SO_BINDTODEVICE`, which needs no privileges since Linux
5.7). Elsewhere a host set to `vpn` or `direct` cannot connect, and doctor says so. If doctor
reports strict reverse-path filtering (`rp_filter=1`) on the direct interface, replies to a direct
connection can be dropped while the VPN is up; the fix it prints switches that interface to loose
filtering (`2`).

### The rest of this machine

The paths above only steer sshfleet's own SSH connections. To take everything else on this
machine out of the VPN as well (the browser, every other program, and the hosts on `system`),
turn on **Bypass the VPN** on the Network tab, or run `sshfleet network bypass on`. It sets
`ssh.vpn_bypass: true`, and:

* the VPN's catch-all routes (`0.0.0.0/1` and `128.0.0.0/1` from OpenVPN's
  `redirect-gateway def1`, or a `0.0.0.0/0` through the VPN) are taken out of the routing table,
  so your own default route carries everything again;
* the VPN's own networks, the narrower routes it adds (`10.99.0.0/16`, say), still go through it,
  and so do the hosts set to `vpn`;
* sites and servers that let only the VPN's address in stop working until it is off again;
* the open SSH connections that change interface are closed so they reconnect at once.

Both ways it asks first and says all of that. The VPN puts its routes back each time it
reconnects; while `sshfleet web` runs it notices within seconds and takes them away again, and
the change is in the audit trail. With no server running they stay until the next
`sshfleet network bypass on`. `sshfleet network bypass off` puts them back. The guide walks
through it step by step: [Behind a full-tunnel VPN](guide.md#behind-a-full-tunnel-vpn).

Changing routes needs root, and sshfleet never runs as root. `sshfleet network bypass install`
(once) shows what it installs and then runs `sudo`, which asks for your password: a small helper
at `/usr/local/libexec/sshfleet-vpn-bypass`, owned by root, and a rule in
`/etc/sudoers.d/sshfleet-vpn-bypass` that lets you run it with `on` or `off` and nothing else.
After that the switch never asks for a password. [SECURITY.md](../SECURITY.md) says exactly what
the helper does; `sshfleet network bypass uninstall` removes both. A new version of sshfleet whose
helper differs asks for the install to be run again rather than run the old one. The setting is
this machine's own, so a bundle does not carry it. Linux only, IPv4 routes in the main table:
a WireGuard full tunnel set up by `wg-quick`, which uses routing rules of its own, is not changed.

## Extending

* **A different stack** needs nothing: its workloads are discovered. Name them with `label`,
  narrow them with `workloads`, and point `health` at whatever answers.
* **A file only one host has** goes under `hosts.<alias>.log_sources`.
* **A new log format** is a parser in `src/sshfleet/logs/parsers.py` plus a `LogFormat` value; a
  host names it under `log_format`.
* **Other search backends** (Seq, Elasticsearch) have their `SourceKind` reserved and are the
  obvious next modules.
