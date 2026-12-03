import {
  Alert,
  Autocomplete,
  Badge,
  Button,
  Card,
  Code,
  CopyButton,
  Group,
  List,
  Modal,
  Select,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery } from "@tanstack/react-query";
import { IconAlertTriangle, IconPlugConnectedX, IconRoute, IconShieldLock } from "@tabler/icons-react";
import { useEffect, useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";

import { api } from "../../api/client";
import type {
  BypassImpact,
  BypassStatus,
  NetworkChange,
  NetworkImpact,
  NetworkInherited,
  NetworkMode,
  NetworkRoute,
  NetworkSide,
  NetworkStatus,
} from "../../api/types";
import { useInvalidateSettings } from "../../hooks/useSettings";

/** How each path is named in a list of choices. */
export const NETWORK_LABEL: Record<NetworkMode, string> = {
  system: "System routing",
  vpn: "Through the VPN",
  direct: "Directly, bypassing the VPN",
};

/** How each path is named in a sentence or a badge. */
export const NETWORK_SHORT: Record<NetworkMode, string> = { system: "system", vpn: "VPN", direct: "direct" };

export const NETWORK_COLOR: Record<NetworkMode, string> = { system: "gray", vpn: "cyan", direct: "green" };

function inheritedFrom(inherited: NetworkInherited): string {
  if (inherited.origin === "default") return "fleet default";
  return `from ${inherited.origin} ${inherited.name}`;
}

/** The choice of a network path, with "inherit" first when the level can inherit one. The empty
 *  value is "inherit". */
export function NetworkSelect({
  value,
  onChange,
  inherited,
  label = "Network path",
  description,
  disabled,
}: {
  value: string;
  onChange: (value: string) => void;
  inherited?: NetworkInherited | null;
  label?: string;
  description?: ReactNode;
  disabled?: boolean;
}) {
  const data = [
    ...(inherited ? [{ value: "", label: `Inherit — ${NETWORK_SHORT[inherited.mode]} (${inheritedFrom(inherited)})` }] : []),
    ...(["system", "vpn", "direct"] as NetworkMode[]).map((mode) => ({ value: mode, label: NETWORK_LABEL[mode] })),
  ];
  return (
    <Select
      label={label}
      description={description}
      data={data}
      value={value}
      onChange={(next) => onChange(next ?? "")}
      allowDeselect={false}
      disabled={disabled}
      leftSection={<IconRoute size={15} />}
      // Room for the long "Inherit — … (from …)" option; without it the field fits its column.
      miw={inherited ? 260 : undefined}
    />
  );
}

/** A host's path where it cannot be chosen on the host itself: behind a jump host, or decided by
 *  its SSH config. */
export function RouteNote({ route }: { route: NetworkRoute }) {
  if (route.origin === "bastion") {
    return (
      <Text size="sm" c="dimmed">
        Network path: via <b>{route.detail}</b>: {NETWORK_SHORT[route.mode]}. A host behind a jump host goes the way its jump host goes;
        set the path on {route.detail}.
      </Text>
    );
  }
  return (
    <Text size="sm" c="dimmed">
      Network path: set by SSH config ({route.detail}). sshfleet never overrides it.
    </Text>
  );
}

/** A small badge for a host's path, shown only when it is not the system's. */
export function RouteBadge({ route }: { route: NetworkRoute | null | undefined }) {
  if (!route || route.mode === "system") return null;
  return (
    <Tooltip label={route.description} withinPortal>
      <Badge size="xs" variant="light" color={NETWORK_COLOR[route.mode]} leftSection={<IconRoute size={10} />}>
        {NETWORK_SHORT[route.mode]}
      </Badge>
    </Tooltip>
  );
}

/** What a network change does, shown before it is made when it closes connections or leaves hosts
 *  unable to connect. */
export function NetworkImpactModal({
  impact,
  onCancel,
  onConfirm,
}: {
  impact: NetworkImpact | null;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const shown = impact?.changes.slice(0, 12) ?? [];
  return (
    <Modal opened={!!impact} onClose={onCancel} title="Change the network path?" centered size="lg" zIndex={400}>
      {impact && (
        <Stack gap="sm">
          <Text size="sm">
            {impact.changes.length === 1 ? "1 host changes path:" : `${impact.changes.length} hosts change path:`}
          </Text>
          <List size="sm" spacing={2}>
            {shown.map((change) => (
              <List.Item key={change.alias}>
                <Text span className="mono" size="sm">
                  {change.alias}
                </Text>{" "}
                <Text span c="dimmed" size="sm">
                  {NETWORK_SHORT[change.from]} → <b>{NETWORK_SHORT[change.to]}</b>
                </Text>
              </List.Item>
            ))}
          </List>
          {impact.changes.length > shown.length && (
            <Text size="xs" c="dimmed">
              … and {impact.changes.length - shown.length} more
            </Text>
          )}
          {impact.reconnect.length > 0 && (
            <Alert color="yellow" variant="light" icon={<IconPlugConnectedX size={16} />} title="Open connections will be closed">
              <Text size="sm">
                The connection{impact.reconnect.length === 1 ? "" : "s"} to {impact.reconnect.join(", ")}{" "}
                {impact.reconnect.length === 1 ? "is" : "are"} closed so the next one takes the new path. Shells and file transfers
                running on {impact.reconnect.length === 1 ? "it" : "them"} stop.
                {impact.behind.length > 0 &&
                  ` The ${impact.behind.length === 1 ? "host" : `${impact.behind.length} hosts`} behind ${
                    impact.reconnect.length === 1 ? "it" : "them"
                  } (${impact.behind.slice(0, 6).join(", ")}${impact.behind.length > 6 ? ", …" : ""}) reconnect too.`}
                {impact.tunnels.length > 0 && ` Tunnels ${impact.tunnels.join(", ")} drop and reopen by themselves.`}
              </Text>
            </Alert>
          )}
          {impact.unreachable.length > 0 && (
            <Alert color="red" variant="light" icon={<IconAlertTriangle size={16} />} title="Some hosts cannot connect now">
              <List size="sm" spacing={2}>
                {impact.unreachable.slice(0, 8).map((item) => (
                  <List.Item key={item.alias}>
                    <Text span className="mono" size="sm">
                      {item.alias}
                    </Text>
                    : {item.why}. It stays unreachable until that changes; sshfleet never falls back to another path.
                  </List.Item>
                ))}
              </List>
              {impact.unreachable.length > 8 && (
                <Text size="xs" c="dimmed" mt={4}>
                  … and {impact.unreachable.length - 8} more
                </Text>
              )}
            </Alert>
          )}
          <Group justify="flex-end" mt="xs">
            <Button variant="default" onClick={onCancel}>
              Cancel
            </Button>
            <Button color="orange" onClick={onConfirm}>
              {impact.reconnect.length ? "Change and reconnect" : "Change anyway"}
            </Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}

/** Ask before a network change that closes connections or leaves hosts unable to connect; go
 *  straight ahead otherwise. Render `modal` once in the component that uses it. */
export function useNetworkConfirm() {
  const [pending, setPending] = useState<{ impact: NetworkImpact; go: () => void } | null>(null);
  const [checking, setChecking] = useState(false);

  const confirm = async (change: NetworkChange | null, go: () => void) => {
    if (!change) {
      go();
      return;
    }
    setChecking(true);
    try {
      const impact = await api.settings.networkImpact(change);
      if (impact.sensitive) setPending({ impact, go });
      else go();
    } catch (error) {
      notifications.show({ title: "Could not check the change", message: String((error as Error).message), color: "red" });
    } finally {
      setChecking(false);
    }
  };

  const modal = (
    <NetworkImpactModal
      impact={pending?.impact ?? null}
      onCancel={() => setPending(null)}
      onConfirm={() => {
        const go = pending?.go;
        setPending(null);
        go?.();
      }}
    />
  );
  return { confirm, checking, modal };
}

/** The live network status: polled, because the VPN comes and goes without telling anyone. */
export function useNetworkStatus() {
  return useQuery<NetworkStatus>({
    queryKey: ["settings", "network"],
    queryFn: api.settings.network,
    refetchInterval: 15_000,
    staleTime: 10_000,
  });
}

function SideLine({ label, side, good }: { label: string; side: NetworkSide; good: string }) {
  return (
    <Group gap="xs" wrap="nowrap">
      <Text size="sm" w={70} c="dimmed">
        {label}
      </Text>
      {side.interface ? (
        <Badge variant="light" color={good} tt="none">
          {side.interface}
        </Badge>
      ) : (
        <Badge variant="light" color="gray">
          {label === "VPN" ? "off" : "none"}
        </Badge>
      )}
      <Text size="xs" c="dimmed" truncate>
        {side.interface ? `setting: ${side.setting}` : side.problem}
      </Text>
    </Group>
  );
}

/** The open connections a change closes, and why: shared by the bypass window. */
function ReconnectAlert({ reconnect, behind, why }: { reconnect: string[]; behind: string[]; why: string }) {
  if (!reconnect.length) return null;
  const one = reconnect.length === 1;
  return (
    <Alert color="yellow" variant="light" icon={<IconPlugConnectedX size={16} />} title="Open connections will be closed">
      <Text size="sm">
        The connection{one ? "" : "s"} to {reconnect.join(", ")} {one ? "is" : "are"} closed so {one ? "it reconnects" : "they reconnect"}{" "}
        {why}. Shells and file transfers running on {one ? "it" : "them"} stop.
        {behind.length > 0 &&
          ` The ${behind.length === 1 ? "host" : `${behind.length} hosts`} behind ${one ? "it" : "them"} (${behind.slice(0, 6).join(", ")}${
            behind.length > 6 ? ", …" : ""
          }) reconnect too.`}
      </Text>
    </Alert>
  );
}

function BypassModal({ impact, onCancel, onConfirm }: { impact: BypassImpact | null; onCancel: () => void; onConfirm: () => void }) {
  return (
    <Modal
      opened={!!impact}
      onClose={onCancel}
      title={impact?.enabled ? "Let the rest of this machine bypass the VPN?" : "Send everything through the VPN again?"}
      centered
      size="lg"
      zIndex={400}
    >
      {impact && (
        <Stack gap="sm">
          {impact.enabled ? (
            <>
              <Text size="sm">
                Everything this machine sends leaves through your own connection instead: the browser, every other program, and the hosts
                on system routing. Websites see your own address, not the VPN's.
              </Text>
              <div>
                <Text size="sm" fw={600}>
                  Still through the VPN
                </Text>
                <List size="sm" spacing={2} mt={4}>
                  <List.Item>
                    its own networks:{" "}
                    {impact.vpn_networks.length ? (
                      <Text span className="mono" size="sm">
                        {impact.vpn_networks.join(", ")}
                      </Text>
                    ) : (
                      "none it announces"
                    )}
                  </List.Item>
                  {impact.vpn_hosts > 0 && (
                    <List.Item>
                      the {impact.vpn_hosts === 1 ? "host" : `${impact.vpn_hosts} hosts`} set to go through the VPN
                    </List.Item>
                  )}
                </List>
              </div>
              <Alert color="yellow" variant="light" icon={<IconAlertTriangle size={16} />} title="What stops working">
                <Text size="sm">Sites, consoles and servers that let only the VPN's address in, until you turn this off.</Text>
              </Alert>
            </>
          ) : (
            <Text size="sm">
              Everything goes through the VPN again, as the VPN set itself up. Websites see the VPN's address again.
            </Text>
          )}
          <ReconnectAlert reconnect={impact.reconnect} behind={impact.behind} why="by the other route" />
          {!impact.changes_now && (
            <Text size="sm" c="dimmed">
              {impact.vpn === null
                ? "Nothing changes right now: the VPN is off." + (impact.enabled ? " This applies as soon as it connects." : "")
                : "Nothing changes right now: the routes are already that way."}
            </Text>
          )}
          {impact.enabled && (
            <Text size="xs" c="dimmed">
              The VPN puts its routes back each time it reconnects. While sshfleet web runs, it takes them away again within seconds.
            </Text>
          )}
          <Group justify="flex-end" mt="xs">
            <Button variant="default" onClick={onCancel}>
              Cancel
            </Button>
            <Button color="orange" onClick={onConfirm}>
              {impact.enabled ? "Bypass the VPN" : "Use the VPN for everything"}
            </Button>
          </Group>
        </Stack>
      )}
    </Modal>
  );
}

function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** What the VPN carries right now, in a badge and a line. */
function BypassNow({ bypass }: { bypass: BypassStatus }) {
  let badge: ReactNode;
  let detail: string;
  if (bypass.vpn === null) {
    badge = <Badge variant="light" color="gray">VPN off</Badge>;
    detail = bypass.enabled ? "applies as soon as the VPN connects" : "nothing to bypass";
  } else if (bypass.full_tunnel) {
    badge = (
      <Badge variant="light" color="cyan" tt="none">
        all traffic through {bypass.vpn}
      </Badge>
    );
    detail = bypass.catch_all.join(", ");
  } else {
    badge = (
      <Badge variant="light" color="green" tt="none">
        only the VPN's networks through {bypass.vpn}
      </Badge>
    );
    detail = bypass.vpn_networks.join(", ") || "it announces none";
  }
  return (
    <Group gap="xs" wrap="nowrap" mt="sm">
      <Text size="sm" w={70} c="dimmed">
        Now
      </Text>
      {badge}
      <Text size="xs" c="dimmed" className="mono" truncate>
        {detail}
      </Text>
    </Group>
  );
}

/** Settings › Network › the rest of this machine: the VPN bypass switch, what it does now, and
 *  the one-time setup it needs. Always asks before turning it on: it changes the whole machine. */
function BypassCard({ bypass }: { bypass: BypassStatus }) {
  const invalidate = useInvalidateSettings();
  const [pending, setPending] = useState<BypassImpact | null>(null);
  const [checking, setChecking] = useState(false);

  const change = useMutation({
    mutationFn: (enabled: boolean) => api.settings.setBypass(enabled),
    onSuccess: (result, enabled) => {
      invalidate();
      const moved = result.reconnected.length;
      notifications.show({
        title: enabled ? "The rest of this machine bypasses the VPN" : "Everything goes through the VPN again",
        message:
          [moved ? `${moved} connection${moved === 1 ? "" : "s"} reconnect by the new route.` : "", result.note].filter(Boolean).join(" ") ||
          "Done.",
        color: result.note ? "yellow" : "teal",
      });
    },
    onError: (error) => notifications.show({ title: "Could not change it", message: String((error as Error).message), color: "red" }),
  });

  const ask = async (enabled: boolean) => {
    setChecking(true);
    try {
      const impact = await api.settings.bypassImpact(enabled);
      if (enabled || impact.changes_now) setPending(impact);
      else change.mutate(enabled);
    } catch (error) {
      notifications.show({ title: "Could not check the change", message: String((error as Error).message), color: "red" });
    } finally {
      setChecking(false);
    }
  };

  const ready = bypass.helper === "installed";
  // A broken helper must not stop it being turned off; it only stops it being turned on.
  const disabled = bypass.helper === "unsupported" || (!ready && !bypass.enabled);
  return (
    <Card withBorder padding="md">
      <BypassModal
        impact={pending}
        onCancel={() => setPending(null)}
        onConfirm={() => {
          const enabled = pending?.enabled;
          setPending(null);
          if (enabled !== undefined) change.mutate(enabled);
        }}
      />
      <Group justify="space-between" align="flex-start" wrap="nowrap" gap="lg">
        <div>
          <Text fw={700}>The rest of this machine</Text>
          <Text size="sm" c="dimmed" mt={4} maw={680}>
            A full-tunnel VPN carries everything this machine sends, the browser included. With this on, only the VPN's own networks go
            through it and everything else leaves directly. Hosts set to go through the VPN still do.
          </Text>
        </div>
        <Switch
          checked={bypass.enabled}
          disabled={disabled || checking || change.isPending}
          onChange={(event) => void ask(event.currentTarget.checked)}
          label="Bypass the VPN"
          labelPosition="left"
          aria-label="Let the rest of this machine bypass the VPN"
        />
      </Group>
      <BypassNow bypass={bypass} />
      {!ready && bypass.helper !== "unsupported" && (
        <Alert
          mt="md"
          color="yellow"
          variant="light"
          icon={<IconShieldLock size={16} />}
          title={bypass.helper === "missing" ? "One-time setup" : "Set it up again"}
        >
          <Text size="sm">
            {bypass.helper === "missing"
              ? "Changing this machine's routes needs root. Run this once in a terminal:"
              : `${capitalize(bypass.helper_problem.split(":")[0])}. Run this in a terminal:`}
          </Text>
          <Group gap="xs" mt={6} wrap="nowrap">
            <Code>{bypass.install}</Code>
            <CopyButton value={bypass.install}>
              {({ copied, copy }) => (
                <Button size="compact-xs" variant="light" color={copied ? "teal" : "gray"} onClick={copy}>
                  {copied ? "Copied" : "Copy"}
                </Button>
              )}
            </CopyButton>
          </Group>
          <Text size="xs" c="dimmed" mt={6}>
            It shows what it installs first: a small helper owned by root, and a sudo rule that lets you run it with on or off and nothing
            else. It asks for your password once; after that this switch never does.
          </Text>
        </Alert>
      )}
      {bypass.problem && (
        <Alert mt="md" color="red" variant="light" icon={<IconAlertTriangle size={16} />} title="The VPN carries all traffic again">
          <Text size="sm">{bypass.problem}</Text>
        </Alert>
      )}
    </Card>
  );
}

/** Settings › Network: the fleet-wide path, which interface is which, and what this machine
 *  offers right now. Paths per project, environment and host are set in their own forms. */
export function NetworkTab() {
  const status = useNetworkStatus();
  const invalidate = useInvalidateSettings();
  const { confirm, checking, modal } = useNetworkConfirm();
  const [mode, setMode] = useState<string>("system");
  const [vpn, setVpn] = useState("auto");
  const [direct, setDirect] = useState("auto");

  const data = status.data;
  // Only when the saved values change, not on every poll: a poll must not undo what is being typed.
  const savedMode = data?.default;
  const savedVpn = data?.vpn_interface;
  const savedDirect = data?.direct_interface;
  useEffect(() => {
    if (savedMode === undefined || savedVpn === undefined || savedDirect === undefined) return;
    setMode(savedMode);
    setVpn(savedVpn);
    setDirect(savedDirect);
  }, [savedMode, savedVpn, savedDirect]);

  const save = useMutation({
    mutationFn: () => api.settings.setNetwork({ default: mode, vpn_interface: vpn.trim() || "auto", direct_interface: direct.trim() || "auto" }),
    onSuccess: (result) => {
      invalidate();
      const moved = result.reload.reconnected?.length ?? 0;
      notifications.show({
        title: "Saved",
        message: moved ? `${moved} host${moved === 1 ? "" : "s"} reconnect through the new path.` : "No host changes path.",
        color: "teal",
      });
    },
    onError: (error) => notifications.show({ title: "Could not save", message: String((error as Error).message), color: "red" }),
  });

  if (!data) return null;
  const machine = data.machine;
  const interfaces = ["auto", ...machine.interfaces];
  const dirty = mode !== data.default || vpn.trim() !== data.vpn_interface || direct.trim() !== data.direct_interface;
  const submit = () =>
    void confirm({ scope: "default", network: mode, vpn_interface: vpn.trim() || "auto", direct_interface: direct.trim() || "auto" }, () =>
      save.mutate(),
    );

  return (
    <Stack gap="md">
      {modal}
      <Card withBorder padding="md">
        <Text fw={700}>This machine, now</Text>
        <Text size="sm" c="dimmed" mt={4} maw={680}>
          Each host's connection can be pinned to an interface: through the VPN, or directly as if the VPN were off. Interfaces are looked
          up each time a connection is opened, so a VPN that comes and goes is followed.
        </Text>
        {machine.linux ? (
          <Stack gap={6} mt="md">
            <SideLine label="VPN" side={machine.vpn} good="cyan" />
            <SideLine label="Direct" side={machine.direct} good="green" />
          </Stack>
        ) : (
          <Alert mt="md" color="yellow" variant="light" icon={<IconAlertTriangle size={16} />}>
            Choosing a path per host needs Linux. Here every host goes as the system routes it.
          </Alert>
        )}
        <SimpleGrid cols={3} mt="md" maw={420}>
          {(["system", "vpn", "direct"] as NetworkMode[]).map((m) => (
            <div key={m}>
              <Text size="xl" fw={700}>
                {data.counts[m]}
              </Text>
              <Text size="xs" c="dimmed">
                {m === "system" ? "system routing" : m === "vpn" ? "through the VPN" : "direct"}
              </Text>
            </div>
          ))}
        </SimpleGrid>
      </Card>
      {machine.linux && <BypassCard bypass={data.bypass} />}

      <Card withBorder padding="md">
        <Text fw={700}>Fleet default</Text>
        <Text size="sm" c="dimmed" mt={4} maw={680}>
          The path of every host that has none of its own, nor its environment or project. A project, an environment or a host chooses its
          own in its form; a host behind a jump host goes the way its jump host goes.
        </Text>
        {/* One line of description each, and the fields lined up along their bottom edge, so the
            three boxes stay level even where a narrow screen wraps a description. */}
        <SimpleGrid mt="md" cols={{ base: 1, sm: 3 }} spacing="lg" maw={900} style={{ alignItems: "end" }}>
          <NetworkSelect value={mode} onChange={setMode} label="Default path" description="for hosts with no path of their own" />
          <Autocomplete
            label="VPN interface"
            description="auto: the tun, tap or wg that is up"
            data={interfaces}
            value={vpn}
            onChange={setVpn}
          />
          <Autocomplete
            label="Direct interface"
            description="auto: the default route outside the VPN"
            data={interfaces}
            value={direct}
            onChange={setDirect}
          />
        </SimpleGrid>
        <Text size="xs" c="dimmed" mt="xs" maw={680}>
          The interfaces describe this machine and are not carried in an export. A host set to a path this machine cannot use (the VPN is
          off) does not fall back to the other one: it shows as unreachable until the path is back.
        </Text>
        <Group justify="flex-end" mt="md">
          <Button onClick={submit} loading={checking || save.isPending} disabled={!dirty}>
            Save
          </Button>
        </Group>
      </Card>
    </Stack>
  );
}

/** The header's VPN light, shown once any host is set to vpn or direct, or a VPN is up. A host set
 *  to vpn cannot connect while it is off, and this says why before the fleet turns red. */
export function VpnIndicator() {
  const status = useNetworkStatus();
  const navigate = useNavigate();
  const data = status.data;
  if (!data || !data.machine.linux) return null;
  const up = data.machine.vpn.interface;
  if (!data.uses_vpn && !data.uses_direct && !up) return null;
  const vpnHosts = data.counts.vpn;
  const label = up
    ? `VPN is on (${up}). ${vpnHosts} host${vpnHosts === 1 ? "" : "s"} go through it, ${data.counts.direct} go directly.` +
      (data.bypass.active ? " The rest of this machine bypasses it, except its own networks." : "")
    : data.uses_vpn
      ? `VPN is off: the ${vpnHosts} host${vpnHosts === 1 ? "" : "s"} set to go through it cannot connect until it is back.`
      : "VPN is off.";
  return (
    <Tooltip label={label} multiline maw={300}>
      <Badge
        component="button"
        onClick={() => navigate("/settings?tab=network")}
        variant="light"
        color={up ? "cyan" : data.uses_vpn ? "red" : "gray"}
        leftSection={<IconShieldLock size={12} />}
        tt="none"
        style={{ cursor: "pointer" }}
        aria-label={up ? `VPN on, ${up}` : "VPN off"}
      >
        {up ? `VPN · ${up}` : "VPN off"}
      </Badge>
    </Tooltip>
  );
}
