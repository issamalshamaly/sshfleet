# How it works

```mermaid
flowchart LR
    browser["Your browser"] -- "127.0.0.1 only" --> app["sshfleet, on your computer"]
    app -- "your ssh, one shared connection per host" --> bastion["Bastion"]
    bastion --> api["prod-api<br/>collect.sh, one JSON back"]
    bastion --> db["prod-db<br/>collect.sh, one JSON back"]
    app -- "a host you reach directly" --> web["prod-web<br/>collect.sh, one JSON back"]
```

Nothing is installed on the servers. Each check streams a short shell script through the
connection that is already open; it prints one JSON document and exits. The SSH config files you
already keep are the inventory, and OpenSSH does every authentication: sshfleet records where a
key is and never reads it.

## How it stays fast

* One `ssh_config` of its own that `Include`s yours and turns on `ControlMaster`. OpenSSH passes
  it down to the `ProxyJump` hop, so the bastion connection is shared too and later commands skip
  the handshake entirely.
* One round-trip per host per refresh: a single script that prints one JSON document. It needs no
  `jq` and no interpreter on the server.
* Bastions are opened first, then the main services, then everything else. A host whose bastion is
  down is marked without being contacted, so one dead bastion costs one timeout instead of one per
  host behind it.
* Connections open on a short deadline separate from the command deadline, so an unresponsive host
  cannot set the pace for the whole refresh.
* Log filtering runs on the server; `--tail` always accompanies `--since` because the Docker log
  reader scans from the start of the file without it.

## Choosing the network path

A host set to `vpn` or `direct` gets two lines in sshfleet's own `ssh_config`, ahead of the
environments' files because OpenSSH keeps the first value it finds for a keyword:

```
Host acme-db
  ProxyCommand /usr/bin/python3 -I -m sshfleet.netpin --mode vpn --interface auto --timeout 10 --alias acme-db -- '%h' %p
  ProxyUseFdpass yes
```

The helper is part of sshfleet and uses only the standard library. It works out the interface
(`auto` is decided at that moment), resolves the name, and tries each address, IPv4 first, on a
socket tied to the interface with `SO_BINDTODEVICE`, all within the connection timeout. It hands
the connected socket back to `ssh` and exits (`ProxyUseFdpass`), so no process is left between
`ssh` and the server, and the key exchange and authentication are OpenSSH's as always. If the
interface is not there it prints one line and exits, and `ssh` fails without trying any other
path. A host behind a jump host needs nothing: its connection runs inside the jump host's.

The shared connection a host already has was opened on the old path, and OpenSSH does not
compare the `ProxyCommand` when it reuses one, so a change of path closes it (`ssh -O exit`).
This happens whatever made the change: the web interface, `network set`, putting back an earlier
configuration, an import, or, while the web interface is running, `config.yaml` edited by hand.

## Bypassing the VPN for the whole machine

`ssh.vpn_bypass` is carried out by `sshfleet-vpn-bypass`, a short Python script that runs as root
through `sudo -n` with one word, `on` or `off`. `on` reads `/proc/net/route`, finds the routes
through a VPN interface that are `0.0.0.0/0` or one half of it, checks that a default route
outside the VPN is there to take over, removes them with `ip route del`, and keeps what it removed
in `/run`. `off` adds back what is kept, where its interface is still there and the VPN has not
put it back already. A host set to `vpn` keeps working with the routes gone: its socket is tied
to the VPN interface, and Linux sends a socket tied to an interface out of it even when no route
leads there. The web server looks at `/proc/net/route` every three seconds while the setting is
on, and runs `on` again when the VPN has put its routes back.

## What a refresh costs the servers

One `ssh` round-trip per host, running a single shell script that reads `/proc`, `df`, the
container runtime's `ps` and `inspect`, the listening ports and one `curl` against the health
endpoint. Measured on a two-container host it is about 0.12 CPU-seconds per refresh; on a
17-container host about 0.4, roughly half of it inside `dockerd`. Two side effects are worth
knowing: every refresh runs a few `sudo` commands, which each add a line to the host's auth log,
and a health endpoint that logs every call will see one call per refresh — which is what
`hosts.<alias>.health.min_interval_s` is for.

## When the laptop sleeps

The shared connections die with the network, and OpenSSH notices within about 45 seconds
(`ServerAliveInterval` 15 × 3). Nothing is lost: the next check opens them again, the fleet
view fills back in as hosts answer, and a tunnel you had switched on is reopened by the web
server's watcher, quickly at first and then once a minute while the network stays away. A
tunnel you closed yourself is never reopened.
