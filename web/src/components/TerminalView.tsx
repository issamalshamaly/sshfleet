import { Button, Code, Group, Modal, Stack, Text, Textarea } from "@mantine/core";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import { useCallback, useEffect, useRef, useState } from "react";

import { terminalSocketUrl } from "../api/client";
import { COARSE, useIsPhone } from "../lib/responsive";
import { ctrlByte, TerminalKeys } from "./TerminalKeys";

/** Past this, a paste is worth a second look even on one line. */
const BIG_PASTE_BYTES = 1024;

/**
 * Alt+←/→ as xterm 5 sent them: a word move, ESC b / ESC f on macOS and Ctrl+arrow elsewhere.
 * xterm 6 sends ESC[1;3D and ESC[1;3C instead, which the shells on most servers leave unbound.
 */
const ALT_ARROW: Record<string, string> = navigator.platform.startsWith("Mac")
  ? { ArrowLeft: "\x1bb", ArrowRight: "\x1bf" }
  : { ArrowLeft: "\x1b[1;5D", ArrowRight: "\x1b[1;5C" };

interface PendingPaste {
  text: string;
  lines: number;
  paste: (text: string) => void;
}

/** The lines a paste would enter, ignoring a single trailing newline. */
function lineCount(text: string): number {
  return (text.endsWith("\n") ? text.slice(0, -1) : text).split("\n").length;
}

interface Props {
  alias: string;
  /** A quick action id from the server's catalogue; without one this is a plain host shell. */
  action?: string;
  container?: string;
  onExit?: () => void;
}

/**
 * A real shell on the host, inside the page. Keystrokes go to ssh over a WebSocket; ssh runs in
 * a pseudo-terminal on the tool's side and rides the connection that is already open.
 *
 * With a quick action, the same bridge runs one command on the far side instead of a login
 * shell — the command itself is built on the server, from its own catalogue.
 */
export function TerminalView({ alias, action, container: containerName, onExit }: Props) {
  const container = useRef<HTMLDivElement>(null);
  // A paste held back for confirmation. A terminal runs a line the moment its newline arrives,
  // so pasting several lines is pressing Enter several times without having read what is there
  // — which is why every desktop terminal asks first. This one used to paste it silently.
  const [pending, setPending] = useState<PendingPaste | null>(null);
  // The terminal outlives renders; the key bar and the font size reach it through these, never
  // through the effect that opened the socket, which must run once per session.
  const terminalRef = useRef<Terminal | null>(null);
  const fitRef = useRef<FitAddon | null>(null);
  // Smaller type on a phone, where 13px leaves a shell about 45 columns wide.
  const fontSize = useIsPhone() ? 12 : 13;
  const fontSizeRef = useRef(fontSize);
  fontSizeRef.current = fontSize;
  // Ctrl from the key bar applies to the next character typed, then lets go.
  const [ctrl, setCtrl] = useState(false);
  const ctrlRef = useRef(false);
  const armCtrl = (armed: boolean) => {
    ctrlRef.current = armed;
    setCtrl(armed);
  };
  // Where a paste goes when the clipboard cannot be read directly (no permission, or not offered).
  const [pasteBox, setPasteBox] = useState<string | null>(null);

  /** A paste from anywhere, held for a look when it is several lines or large. */
  const offerPaste = useCallback((text: string) => {
    const terminal = terminalRef.current;
    if (!terminal || !text) return;
    const lines = lineCount(text);
    if (lines <= 1 && text.length <= BIG_PASTE_BYTES) terminal.paste(text);
    else setPending({ text, lines, paste: (value) => terminal.paste(value) });
  }, []);

  useEffect(() => {
    const element = container.current;
    if (!element) return;

    const terminal = new Terminal({
      cursorBlink: true,
      fontFamily: '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: fontSizeRef.current,
      lineHeight: 1.2,
      scrollback: 5000,
      theme: {
        background: "#0b0f14",
        foreground: "#d6dde6",
        cursor: "#8ef0d0",
        selectionBackground: "#2d4f5f",
        black: "#0b0f14",
        brightBlack: "#5a6572",
      },
    });
    terminal.attachCustomKeyEventHandler((event) => {
      const word = event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey ? ALT_ARROW[event.key] : undefined;
      if (!word) return true;
      // Not the browser's Alt+← "back": that would leave the page and close the shell.
      event.preventDefault();
      if (event.type === "keydown") terminal.input(word);
      return false;
    });
    const fit = new FitAddon();
    terminal.loadAddon(fit);
    terminal.open(element);
    fit.fit();
    terminalRef.current = terminal;
    fitRef.current = fit;

    const socket = new WebSocket(terminalSocketUrl(alias, terminal.cols, terminal.rows, { action, container: containerName }));
    socket.binaryType = "arraybuffer";
    const encoder = new TextEncoder();
    const decoder = new TextDecoder();

    socket.onopen = () => {
      socket.send(JSON.stringify({ type: "resize", cols: terminal.cols, rows: terminal.rows }));
      // A phone would throw its keyboard over half the shell before anything is shown; there a
      // tap on the terminal brings it up instead.
      if (!window.matchMedia(COARSE).matches) terminal.focus();
    };
    socket.onmessage = (event) => {
      if (event.data instanceof ArrayBuffer) terminal.write(decoder.decode(event.data));
      else terminal.write(String(event.data));
    };
    socket.onclose = (event) => {
      const reason =
        event.code === 4401
          ? "session token rejected"
          : event.code === 4404
            ? "unknown host"
            : event.code === 4400
              ? event.reason || "this action is not available here"
              : event.code === 4502
                ? "could not connect"
                : "connection closed";
      terminal.write(`\r\n\x1b[90m[${reason}]\x1b[0m\r\n`);
      onExit?.();
    };

    const input = terminal.onData((data) => {
      if (ctrlRef.current) {
        // Ctrl from the key bar, then a letter from the phone's keyboard: send the control byte.
        const control = data.length === 1 ? ctrlByte(data) : null;
        if (control !== null) data = control;
        armCtrl(false);
      }
      if (socket.readyState === WebSocket.OPEN) socket.send(encoder.encode(data));
    });
    const resize = terminal.onResize(({ cols, rows }) => {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "resize", cols, rows }));
    });
    const observer = new ResizeObserver(() => {
      try {
        fit.fit();
      } catch {
        /* element hidden */
      }
    });
    observer.observe(element);

    const onPaste = (event: ClipboardEvent) => {
      const text = event.clipboardData?.getData("text") ?? "";
      const lines = lineCount(text);
      if (lines <= 1 && text.length <= BIG_PASTE_BYTES) return; // small and single-line: just go
      event.preventDefault();
      event.stopPropagation();
      setPending({ text, lines, paste: (value) => terminal.paste(value) });
    };
    // Capture, so this runs before xterm's own handler and can still call preventDefault.
    terminal.textarea?.addEventListener("paste", onPaste, true);

    return () => {
      terminalRef.current = null;
      fitRef.current = null;
      observer.disconnect();
      terminal.textarea?.removeEventListener("paste", onPaste, true);
      input.dispose();
      resize.dispose();
      socket.close();
      terminal.dispose();
    };
  }, [alias, action, containerName, onExit]);

  useEffect(() => {
    const terminal = terminalRef.current;
    if (!terminal || terminal.options.fontSize === fontSize) return;
    terminal.options.fontSize = fontSize;
    try {
      fitRef.current?.fit();
    } catch {
      /* element hidden */
    }
  }, [fontSize]);

  const send = (sequence: string) => terminalRef.current?.input(sequence, true);
  const pasteFromClipboard = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) offerPaste(text);
    } catch {
      setPasteBox("");
    }
  };

  return (
    <div className="terminal-view">
      <div ref={container} className="terminal-host" onClick={() => terminalRef.current?.focus()} />
      <TerminalKeys
        send={send}
        arrow={(direction) => send(`${terminalRef.current?.modes.applicationCursorKeysMode ? "\x1bO" : "\x1b["}${direction}`)}
        ctrl={ctrl}
        toggleCtrl={() => armCtrl(!ctrlRef.current)}
        toggleKeyboard={() => {
          const textarea = terminalRef.current?.textarea;
          if (textarea && document.activeElement === textarea) textarea.blur();
          else terminalRef.current?.focus();
        }}
        paste={() => void pasteFromClipboard()}
      />
      <Modal
        opened={pasteBox !== null}
        onClose={() => setPasteBox(null)}
        title="Paste into the shell"
        centered
        size="md"
        zIndex={400}
      >
        <Stack gap="sm">
          <Textarea
            label="Paste here"
            description="The clipboard could not be read directly. Long-press in the box and paste."
            autosize
            minRows={3}
            maxRows={10}
            value={pasteBox ?? ""}
            onChange={(event) => setPasteBox(event.currentTarget.value)}
            data-autofocus
            styles={{ input: { fontFamily: "var(--mantine-font-family-monospace)" } }}
          />
          <Group justify="flex-end" gap="sm">
            <Button variant="default" onClick={() => setPasteBox(null)}>
              Cancel
            </Button>
            <Button
              color="teal"
              disabled={!pasteBox}
              onClick={() => {
                const text = pasteBox ?? "";
                setPasteBox(null);
                offerPaste(text);
              }}
            >
              Send
            </Button>
          </Group>
        </Stack>
      </Modal>
      <Modal
        opened={pending !== null}
        onClose={() => setPending(null)}
        title={pending && pending.lines > 1 ? `Paste ${pending.lines} lines?` : "Paste this?"}
        centered
        size="md"
        // Above the terminal dock, which is fixed at 300: this asks about the terminal, so it
        // cannot open behind it. Mantine's own default would put it underneath.
        zIndex={400}
      >
        <Stack gap="sm">
          <Text size="sm">
            {pending?.lines === 1
              ? `${pending.text.length} characters into `
              : `${pending?.lines} lines into `}
            <Text span className="mono">
              {alias}
            </Text>
            . At a shell prompt each newline runs that line, so this would run{" "}
            {pending && pending.lines > 1 ? "all of them" : "it"} without you having read it
            here first. Inside an editor it is just text.
          </Text>
          <Code block style={{ maxHeight: 220, overflow: "auto", whiteSpace: "pre-wrap" }}>
            {pending?.text.slice(0, 2000)}
            {pending && pending.text.length > 2000 ? `\n… ${pending.text.length - 2000} more characters` : ""}
          </Code>
          <Group justify="flex-end" gap="sm">
            <Button variant="default" onClick={() => setPending(null)}>
              Cancel
            </Button>
            <Button
              color="teal"
              onClick={() => {
                pending?.paste(pending.text);
                setPending(null);
              }}
            >
              Paste
            </Button>
          </Group>
        </Stack>
      </Modal>
    </div>
  );
}
