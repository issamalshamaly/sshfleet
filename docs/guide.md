# Using sshfleet

Everything the interface and the commands do. The [README](../README.md) is the short version;
[configuration.md](configuration.md) covers `config.yaml`, and [how-it-works.md](how-it-works.md) what a
refresh costs and why it is fast.

## First run

To see it before pointing it at anything of yours, `sshfleet demo` runs the real interface on a
made-up fleet of twelve hosts: alerts, a container to restart, logs to search, files to browse.
Nothing leaves your machine and nothing of yours is read; `--scenario bastion_down` shows what a
dead bastion looks like, and `--story` walks through healthy, degraded and a bastion down on a
loop.

For your own fleet, start the interface and open **Settings**:

```bash
sshfleet web
```

Create a **project** first. A project is the outermost thing sshfleet knows about — typically one
per system you run, with its staging and production inside it — and every environment belongs to
exactly one. It carries no behaviour: nothing about how a host is reached or what is watched on it
comes from a project, it only says what belongs with what.

Then add an environment to it. Two ways:

* **Use an existing SSH config file.** Point at the file that already lists the servers, say
  `~/.ssh/config.d/production`. The page parses it straight away — how many hosts, the alias
  prefix, the bastions it found in `ProxyJump`, which hosts have no `IdentityFile` — and suggests a
  name and colour.
* **Start empty.** Give it a name and sshfleet creates a private, empty file for it at
  `~/.ssh/config.d/<project>_<short label>` (say `acme_prod`), in plain OpenSSH syntax. Then add
  servers one by one on the **Hosts** tab (each alias starts with `<project>_<short label>_`, so
  `acme_prod_web` never collides with another project's `web`):
  alias, address, user, the jump host it sits behind. Every server is written into that file, so
  it stays yours and works with plain `ssh` too.

Either way, record the identity file the environment uses. Its path is stored and its permissions
are checked with `stat`; the key itself is never read. sshfleet offers it to every host of the
environment that names no `IdentityFile` of its own; a host that names one is offered just the
keys it names, plus your agent's, as with plain `ssh`. **Test** opens the bastion connection and
one host behind it so you know it works before you leave the page.

Plain `ssh <alias>` in a terminal only reads files under `~/.ssh/config.d/` through an `Include`
line in your own `~/.ssh/config`. sshfleet does not need that line (it drives ssh with its own
generated config), but the Environments tab notices when it is missing and offers a button that
adds it — with a backup of the file first, and never on its own.

The same can be done from the command line:

```bash
sshfleet project add acme
sshfleet env add --name production --ssh-config ~/.ssh/config.d/production \
    --key ~/.ssh/production.pem --project acme
sshfleet doctor
```

## What sshfleet knows about a host

Out of the box it knows nothing about your fleet, and it does not need to. Every host is shown
with its load, memory, disks and whatever its container runtime reports — `docker ps -a` or
`podman ps -a`, discovered per host. There is no catalogue to keep in step with reality.

What you may add, per host, is what you want watched:

```yaml
# ~/.config/sshfleet/config.yaml

hosts:
  prod-api:
    role: service          # service | gateway | frontend | data | ops
    main: true             # its running workloads are what the Logs page searches by default
    label: api             # short tag in merged log output
    workloads: "api-*"     # only look at these; empty means everything the host reports
    health: {port: 3000, path: /health, min_interval_s: 0}
    log_format: pino_pretty          # auto-detected when absent
    log_sources:                     # extra files, on the host or inside a workload
      - {path: /var/log/api/worker.log, format: plain, rotated_glob: "worker.log.*"}
    expected_count: 3      # alert when fewer are present; without it there is no count rule
    ignored_containers: [old-worker, "destination-*"]  # never alert on these; globs allowed
    runtime: podman        # probed on the host when absent
    sudo: false
    web_root: /var/www/html          # frontends only
```

All of it is editable on the Settings page and in the host panel, so the file is where it lands,
not where you work.

Five rules are worth knowing, because everything else follows from them:

* **`workloads` is a visibility filter and nothing else.** It scopes what is listed, counted,
  probed and searched, all alike. Leave it out and the host is watched whole.
* **`expected_count` is the only count rule.** Set it and sshfleet alerts when fewer workloads are
  present; leave it out and it never invents a number. Counting is about existence, not health:
  `ps -a` lists a stopped workload, so it still counts, and being stopped is its own alert.
* **A workload that settles in and then leaves `ps -a` is reported as gone.** Settling in means
  being seen running on two sweeps in a row: anything that comes and goes inside one refresh
  interval was a job, and a job that ends is not a loss. One that was already stopped when it went
  is housekeeping, not news. The report lasts `thresholds.vanished_memory_s` (six hours by
  default) — long enough to see it, short enough that a finished job does not become a permanent
  alarm. `expected_count` is the durable contract; this is the heuristic that notices a change.
* **`ignored_containers` silences, it does not hide.** Each entry is a name glob; a workload that
  matches one raises no alert of any kind and is left out of the count, while staying listed and
  searchable with an "ignored" mark beside it. This is what a job runner needs: Airbyte and its
  like start a container per task and give each one a fresh name
  (`destination-postgres-write-43138-0-nxulk`), so the run outlives a refresh, settles in and is
  reported as gone when it finishes — every time. Ignore `destination-*`, not the one name you
  can see. In the host panel, the Ignore button on a workload that left offers exactly that.
* **The star means stdout.** It puts a host's running workload logs into the default search;
  its files, nginx logs and journal stay a click away under "Pick hosts & containers".

The interface reads the same way round. The sidebar picks the project first, then all of its
environments or one of them, and every page — fleet, logs, files, tunnels — is scoped to that
choice, Settings included — which is why choosing one never navigates away from where you are. In
Settings, a project opens a panel holding its environments: that is where one is added,
tested, edited or removed, because a project is the only place they are looked at as a set.

## The web interface

`sshfleet web` starts a local server on `127.0.0.1:8765` and opens the interface in your browser.
`sshfleet desktop` shows the same pages in a window of their own: pywebview when it has a GUI
backend (on Linux that means GTK or Qt Python bindings, e.g. `pip install pywebview[qt]`),
otherwise a Chromium-family browser in app mode, otherwise any browser. If `sshfleet web` is
already running, the window opens onto it. Nothing listens on the network: the server binds to
localhost only.

The page is only served to a browser you have let in. `sshfleet web` opens it through a link that
works once, within ten minutes, and the browser keeps a cookie from it; another user or program
on the same computer that asks for the page gets a note saying how to get in. Every request from
the page carries a token in a header, so a page from any other origin cannot talk to the server
either. A bookmark keeps working, across restarts too. To let in another browser, run
`sshfleet web` again, or `sshfleet web --no-open` for a link to paste. Deleting
`~/.local/state/sshfleet/web-session.json` signs every browser out at the next start.

Pages:

* **Fleet** — every host with load, memory, disk, containers and health, updating row by row as
  the refresh sweeps the fleet. Filter by environment, role or text; sort alerts first; ⌘K jumps
  to a host. Click a row for the host panel: metrics, facts, containers with **Logs** and
  **Restart** actions, and the host's alerts.
* **Logs** — pick an environment and either the starred hosts (click one to leave it out) or any
  hosts and containers, type a pattern, choose lines of context and a time window, and search all
  of them at once. Results stream in as one merged timeline with per-service counters; **Follow**
  tails live; **Download bundle** saves per-service files, a merged log and a manifest. **Max
  lines** and **Max size** cap what each service may return, newest first, so an hour of a busy
  service stays fast; a service that hit the cap is marked so you know the window was not fully
  covered.
* **Files** — browse a host, preview or download a file, drag a file in to upload it. Secret files
  are shown but marked protected and cannot be fetched.
* **Sites** — the domains a host serves, read out of nginx, Apache, Caddy, Traefik or HAProxy's
  own configuration rather than declared anywhere. A globe beside the host's row lists them and
  opens one in a new tab. Only `server_name` and its port are read; a catch-all, a bare IP, a
  localhost or a name with a variable in it is not an address and is left out, and the port-80
  block that only redirects to https is not a second site. It costs about 15ms on the host, so it
  runs when a host is first seen and whenever you ask for a check by hand — never on the timer.
* **Terminal** — a real shell in the browser over the shared connection, from the host panel or at
  `/terminal/<alias>`. Minimise it and the shell keeps running while you go elsewhere: the host's
  terminal icon turns green to say one is open there, and a counter in the header lists every open
  shell from any page. Either brings it back where you left it. Closing is a separate button, and
  the only thing that ends the shell.
* **Tunnels** — define a port forward (Kibana, Elasticsearch, Seq, Grafana and Postgres are one
  click) and switch it on and off. It rides the connection that is already open, so opening one
  costs nothing.
* **Audit** — everything the tool changed, newest first, in plain words.
* **Settings** — environments, servers, health checks, how often everything is checked, and
  which sounds to play.

A restart on an environment whose name contains "prod" asks you to type the container name. A
container that is **already stopped** can be removed: you type its name on every environment,
and its last log lines are saved to the downloads folder first, because the log goes with it.
The state is checked on the host right before the command, so a container that has started in
the meantime is left alone. The interface never offers stop, kill or prune — there are no such
routes on the server either.

### On a phone or a tablet

Every page works on a phone and a tablet as well as on a desktop. A phone gets a tab bar along
the bottom (Fleet, Logs, Files, Alerts, More) and a button in the header for the project and
environment in view; hosts, containers, tunnels and audit entries are cards; Logs shows the query
or the results and switches between them; forms and panels take the whole screen. A tablet held
upright opens the sidebar from a menu button, and from 992px wide the layout is the desktop's.
On a touch screen a shell has a key bar for what a phone keyboard lacks (Esc, Tab, Ctrl, the
arrows, PgUp/PgDn, paste), anything a tooltip says opens with a tap, and the exact command
behind a quick action is shown above its Run button.

The server still listens on `127.0.0.1` only. To reach it from a phone or tablet, forward the
port over SSH from the device, for example with Termux on Android or Blink on iOS, to the
computer running sshfleet:

```bash
ssh -L 8765:127.0.0.1:8765 you@your-computer
```

then, in that same SSH session, run `sshfleet web --no-open`: it prints a link that lets one
browser in. Open it in the device's browser, which stays in afterwards. Nothing on the computer
has to listen beyond localhost.

## Fleet, containers and logs in more detail

**Fleet view.** Every host with load, memory, disk, containers running versus expected, a health
probe and any alerts. A refresh of 48 hosts takes about a second once connections are warm; the
first one after a start also opens those connections, so it takes a few seconds more.

```
env    host           reach                load   mem%   disk%   ctrs   health   up       age   alerts
prod   prod-api       ●                    0.21   61     71      1/1    200      7d3h     6s
prod   prod-metrics   ●                    0.00   87     42      1      —        116d1h   6s    MEM, RESTARTS
prod   prod-portal    ○ timeout connect    —      —      —       —      —        —        6s    UNREACH
```

Containers are discovered with `ps -a`, so stopped ones are listed too, drawn faded with their
exit code. A crashed container is an alert; a clean exit of something that was running a moment
ago is a warning; an init or migration job that finished before the tool first saw the host is
merely noted.

**Containers.** Per host: image, state, ports, restart count. Restart happens in place and is
not reported as done until the container is running again and, when the host has a health
endpoint, has answered it on two checks in a row. Without one, the evidence is that it stayed up
for five seconds, and the result says exactly that ("verified: running for 5s"). A stopped container can be started again or removed, with its log saved first.

**Logs.** Search one container, one host, or every main service at once. Filtering happens on the
server, so only matches and their context cross the network. Results from several services are
merged into one timeline by timestamp, each line tagged with its service.

```bash
sshfleet logs search --env production --main --since 1h --pattern 'error|timeout' -B 60 --download
```

`--download` writes a folder with one file per service, a merged `merged.log`, and a
`manifest.json` recording the window, the pattern, the exact commands and per-service counts.

**Files.** Browse, download and upload. Anything matching `*.env*`, `*.pem`, `*.key`, `id_rsa*`
and friends is refused — those are the deploy secrets that live next to the application.

**Tunnels.** Port forwards for Kibana, Seq, Elasticsearch, Grafana or a database, opened on the
connection that is already there. Define them on the Tunnels page or under `tunnels:` in the
config.

**Shell.** A real shell on any host from the host panel; because the connection is already open
the prompt appears immediately.

## Settings

**Environments.** Register a file or start empty, as above. Removing an environment only makes
sshfleet forget it; the SSH config file is not touched.

**Hosts.** The Hosts tab lists every stanza in your SSH config files and lets you add, edit,
rename or remove one, including which host it connects through — pick a jump host, or none.
What you are about to write is shown as the exact stanza before you save.

Edits are surgical: only the lines of that one stanza are rewritten, so comments, ordering and
everything else in the file survive byte for byte, and the files stay plain OpenSSH that
`ssh <alias>` uses without the tool. Before each write a copy of the whole file is saved under
`~/.local/state/sshfleet/ssh-backups/` — never beside the original, because
`Include ~/.ssh/config.d/*` would read a stray `.bak` as real configuration. Removing a host
asks you to type its alias. Display name, label, tags and the health check are kept in
sshfleet's own config instead, so the SSH file stays clean.

The same form sets the health check for that one host: which port and path to call, and how often
it may be called at all. Between checks the last answer is kept and shown with its age, and an
alert raised from an old reading says how old it is.

**Editing the files by hand still works.** The registered files (and anything they `Include`)
are watched, so a host you add in an editor appears a couple of seconds after you save, without
restarting anything: the inventory is rebuilt, the new host is checked immediately, and the page
says what moved. There is a **Reload now** button on the Files tab for when you want it at once.

**Network.** With a full-tunnel VPN on, choose per project, environment or host whether its SSH
connection goes through the VPN or straight out of your own network, and let the rest of this
machine bypass the VPN too. The Network tab shows which interfaces are in use and how many hosts
take each path; a change that would close open connections, or leave a host unable to connect,
asks first. [Behind a full-tunnel VPN](#behind-a-full-tunnel-vpn) below has every step.

**Checks.** How often the fleet is polled, from 5 seconds to an hour, or off for manual refreshes
only. The default is every two minutes. It applies the moment you save — the loop is woken rather
than left sleeping on the old interval. The same tab holds the connection and status-script
timeouts, and the disk, memory and load levels that turn a host yellow or red.

**Sounds.** A short sound for a critical alert, a warning, or a finished job, each chosen from a
few built-in patterns (synthesised in the browser; no audio files), with a mute button in the
header and an optional desktop notification for critical alerts while the tab is in the
background. Browsers only allow sound after the page has been clicked once. The choice is saved
in the config, so it follows you between browsers.

## Behind a full-tunnel VPN

A full-tunnel VPN (OpenVPN's `redirect-gateway def1`, a WireGuard `0.0.0.0/0`) sends everything
this machine does through it. When some servers answer only through the VPN and others only from
your own address, two settings help, and they work together. Both need Linux.

### Choosing the path per host

1. Open **Settings › Network**. *This machine, now* shows which interface is the VPN (`tun0`) and
   which leads out directly (`wlp8s0`, `eth0`). Leave both on `auto`: it finds them each time a
   connection opens, so a VPN that reconnects under another name is followed. Type a name only if
   `auto` picks the wrong one.
2. Choose the path where it covers the most hosts at once: the fleet default on the Network tab,
   a project or an environment in its own form, a single host in the Hosts tab. Each is
   **System routing**, **Through the VPN** or **Directly, bypassing the VPN**, and the nearest
   wins: the host, then its environment, then its project, then the fleet. **Inherit** shows
   what a level would take, and from where.
3. Save. When the change would close open connections, or a host could not connect right now
   (it is set to the VPN and the VPN is off), a window lists them first.
4. Check it: the header shows **VPN · tun0** or **VPN off**, the Hosts tab shows each host's path,
   and `sshfleet network` prints every host's path and why it has it.

A host reached through a jump host goes whichever way its jump host goes: set the jump host. The
same from a terminal:

```bash
sshfleet network set direct --project acme      # every host of the project leaves directly
sshfleet network set vpn --host db-internal     # one host through the VPN
sshfleet network set inherit --env staging      # drop the environment's own setting
sshfleet network                                # every host's path, and why
```

A path that cannot be used is never swapped for another: a host set to the VPN while the VPN is
off shows **VPN off** and does not connect until it is back.

### Letting the rest of the machine bypass the VPN

To take the browser and every other program out of the VPN as well, keeping only the VPN's own
networks in it:

1. Once, in a terminal:

   ```bash
   sshfleet network bypass install
   ```

   It shows what it is about to install and the exact commands, asks, and then `sudo` asks for
   your password: a small helper owned by root, and a sudoers rule that lets you run it with `on`
   or `off` and nothing else ([SECURITY.md](../SECURITY.md#what-runs-as-root-on-this-machine)).
   It ends with `installed` once sudo runs the helper without asking for a password. Run it as
   yourself, without `sudo` in front: it runs sudo itself, and the rule is for the user who runs
   it. `--dry-run` shows the same and stops before installing anything.
2. Turn on **Bypass the VPN** in *The rest of this machine* on the Network tab, or run
   `sshfleet network bypass on`. A window says what still goes through the VPN (its own networks,
   and the hosts set to go through it), what stops working (sites and servers that let only the
   VPN's address in) and which open connections reconnect.
3. Check it: a what-is-my-IP page shows your own address instead of the VPN's, the card says
   **only the VPN's networks through tun0**, and this prints nothing:

   ```bash
   ip route | grep -E '^(0|128)\.0\.0\.0/1'
   ```

4. Keep `sshfleet web` running, ideally [as a background service](#running-it-as-a-background-service).
   The VPN puts its routes back each time it reconnects, and the web server takes them away again
   within seconds. Without it they stay until the next `sshfleet network bypass on`.

With the bypass on, **System routing** already sends each host the right way, public addresses
directly and the VPN's own networks through it, so the per-host paths are only needed for the
exceptions: a server that lets only the VPN's address in, set to **Through the VPN**.

To undo it, turn the switch off or run `sshfleet network bypass off`: everything goes through the
VPN again. `sshfleet network bypass uninstall` removes the helper and the sudoers rule.

From a clone of the repository, put `uv run` before each command
(`uv run sshfleet network bypass install`), or install it once with
`uv tool install --editable .` so that `sshfleet` works from any folder and follows the code.

## History, export and import

**Every state is kept.** Whenever `config.yaml` or one of your SSH config files changes, the
change is recorded under `~/.local/state/sshfleet/history/`. That includes edits made on the
page, from a command, or in an editor. Settings › **History** lists each state, says who made
it and what it changed, and shows the diff. Any earlier state can be put back. The state you
leave is recorded first, so a restore can itself be undone. A restore checks first that the
result loads, writes only the files that differ, and never deletes anything. A broken hand edit
is kept too, marked as not loading, so you can see what it was. Unchanged content is stored
only once, files are private (0600), and a file that looks like a key is never copied.

```
sshfleet config history                 # newest first, each with a six-character code
sshfleet config show <code> --diff      # what that state changed
sshfleet config restore <code>          # put it back (asks for the code; --dry-run to look)
```

**A whole setup in one file.** Settings › **Export & import**, or `sshfleet config export`,
writes a bundle of the fleet. It carries the projects, environments, hosts and what is watched
on them, tunnels, thresholds, and each environment's SSH file. Nothing that belongs to this
machine goes with it: key paths, `IdentityFile` lines, file paths, interface preferences and
pauses all stay behind. Settings that look like credentials go out as `<redacted>`. If the
finished file would still contain a private key, a cloud or chat token, or a value from
`secrets.env`, nothing is exported and you are told where it is. `--with-local` adds this
machine's paths, for moving your own setup to another computer.

**Import shows you everything first.** By default it merges: it adds and updates and never
removes. Where both sides differ it keeps yours unless you choose otherwise, and your keys,
paths and pauses are left alone. SSH hosts are merged one stanza at a time, so your comments and
local-only hosts survive. A bundle whose SSH text would run something on your machine
(`ProxyCommand`, `Include`, `Match … exec`) is refused unless you allow it. An import is undone
from History like any other change.

**Sharing through git.** A folder form keeps the bundle readable in a diff:

```
sshfleet config export --out ops/sshfleet/       # manifest.json, fleet.yaml, ssh/<file>
git add ops/sshfleet && git commit -m "fleet: add the payments hosts"
# a teammate:

sshfleet config import ops/sshfleet/ --dry-run   # look first
sshfleet config import ops/sshfleet/             # then set the key path once, in Settings
sshfleet config diff ops/sshfleet/               # exit 0 nothing to import, 1 changes, 2 refused
```

Importing the same bundle again changes nothing, so `config diff` works as a pre-commit check.

**The audit trail** can be filtered and exported from the Audit page, or with
`sshfleet audit export --since 7d --action 'container.*' [--jsonl]`. In a CSV, a cell that starts
like a spreadsheet formula is written with a leading quote, so it shows as text.

Each line carries the hash of the one before it, and `sshfleet audit verify` walks the chain: a
line changed, removed or slipped in is named by file and line. That is evidence rather than
protection, since whoever can write the file could write a whole new chain; the last link it
prints, noted somewhere else, shows that too. Past 10 MB the file is set aside as
`audit.1.jsonl` and a new one started, five of them kept, and the chain carries on across them.

## Starting and stopping

`sshfleet web` runs in the foreground and prints the address it is serving. **Ctrl+C** in that
terminal stops it; shutdown takes about two seconds. Nothing on the servers is affected — the
fleet view simply stops updating. If you started it detached and have no terminal to interrupt,
stop it by name or by port:

```bash
pkill -f "sshfleet web"      # or, on Linux: fuser -k 8765/tcp
```

Two things deliberately outlive the app. The SSH master connections stay open for ten minutes
(`ssh.control_persist`) so the next start is instant, and a tunnel you switched on keeps
forwarding for as long as its connection lives. To end both at once:

```bash
sshfleet mux stop            # closes the connections and every forward riding on them
```

Restarting is cheap: the last snapshot of every host is cached on disk, so the table is filled in
before the first sweep finishes, and with warm connections that sweep takes about a second.

### Running it as a background service

It is not a service by default — you start it when you need it. If you would rather have it always
running and just open the browser, let the operating system keep it up:

```bash
sshfleet service install          # starts now and at every login; --port to choose the port
sshfleet service status           # installed? running? where, since when
sshfleet service logs -f          # its output: the journal on Linux, a log file on macOS
sshfleet service stop             # also: start, restart
sshfleet service uninstall        # stop it and remove the definition
```

On Linux this writes a systemd **user** unit, `~/.config/systemd/user/sshfleet.service`; on macOS
a launch agent, `~/Library/LaunchAgents/io.github.issamalshamaly.sshfleet.plist`. Both are plain
files you can read and edit, both run as you — nothing is installed system-wide — and it binds to
`127.0.0.1` as always. The definition names the exact Python environment that ran `install`, so
install from the copy you mean to keep (`uv tool install sshfleet`, not `uvx`) and run `install`
again if you move it. `--dry-run` prints the definition without writing it; `sshfleet doctor`
reports the service once there is one.

Three things to know:

* **The port.** If `sshfleet web` is still running in a terminal when you install, the service is
  registered but not started — two servers cannot share the port. Stop the foreground one and run
  `sshfleet service start`.
* **Keys.** A service has no terminal to ask for a passphrase. On Linux it inherits the ssh agent
  socket only when that agent outlives the login — the desktop keyrings under `$XDG_RUNTIME_DIR`
  do, a plain `ssh-agent` in `/tmp` does not — and `install` says so when it cannot. Launch agents
  on macOS get the session's agent.
* **Logged out.** A user service runs while you are logged in. `sshfleet service install --at-boot`
  (Linux) turns on lingering so it keeps going; it then polls every host on the configured interval
  around the clock, so set that interval on the Checks tab with that in mind.

## Commands

| Command | What it does |
|---|---|
| `sshfleet demo [--scenario] [--story]` | the web interface on a made-up fleet, with no servers |
| `sshfleet web [--port] [--no-open]` | the web interface |
| `sshfleet desktop [--port]` | the web interface in its own window |
| `service install · uninstall · status · start · stop · restart · logs` | the web interface as a background service |
| `sshfleet` (no subcommand), `sshfleet --version` | help, and the version |
| `project add · list · rename · remove` | group environments under a project |
| `env add · list · test · remove · preview` | register and check environments |
| `fleet [--env] [--main] [--alerts] [--json]` | fleet status as a table |
| `host <alias>` | one host in detail |
| `containers <alias>` | containers on a host |
| `restart <alias> <container>` | restart in place, then verify |
| `logs search · tail · sources` | search and follow logs |
| `files ls · get · put · cat` | browse and transfer |
| `tunnel up · down · status` | port forwards |
| `ssh <alias> [--tab] [--print]` | open a shell |
| `mux warm · status · reset · stop` | manage the shared connections |
| `network [set · interfaces]` | each host's path through the VPN or directly, and changing it |
| `network bypass [on · off · install · uninstall]` | let the rest of this machine leave directly while a full-tunnel VPN is up |
| `config history · show · restore` | every earlier state of the configuration, and putting one back |
| `config export · import · diff` | the setup as a bundle: move it, share it, check it |
| `audit [export\|verify]` | the audit trail, its export as CSV or JSON Lines, and a check of its chain |
| `hosts · doctor · version` | inventory, self-check, version |

Every command takes `--json` for scripting. Exit codes: `0` results, `1` nothing found,
`2` usage, `3` partial failure, `4` total failure, `6` results truncated (with `--strict`).
