#!/usr/bin/env python3
"""CalcIA bridge: Casio Graph 35+E II <--USB--> this PC <--> Claude Code.

The calculator runs the CalcIA add-in (C, gint, fxlink protocol). It has no
network: this script is its only way to reach an AI, so the AI only works
while the calculator is plugged into this PC.

What it does
  * finds the calculator on USB (VID 07cf, PID 6101, interface class ff/77),
  * answers its questions with `claude -p` (your Claude Code login, no API
    key), streaming the answer back to the calculator screen as it is written,
  * shows the calculator screen live in a window (fxlink "video" frames),
  * writes the conversation to a journal file (partage/claude.jsonl) and, with
    --peer, follows another PC's journal read only, so that F4 on the
    calculator shows the other calculator's conversation.

Usage
  python calcia_server.py               USB + live screen window
  python calcia_server.py --console     no calculator: chat in the terminal
                                        (tests the Claude side and shows the
                                        21-column calculator rendering)
  python calcia_server.py --no-viewer   USB without the window
  python calcia_server.py --model haiku faster answers (default: sonnet)
  python calcia_server.py --peer \\\\HIS-PC\\calcia\\codex.jsonl
                                        also follow the other calculator
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = "calcia"
CASIO_VID = 0x07CF
GINT_PID = 0x6101          # gint add-in with the fxlink interface
MASS_STORAGE_PID = 0x6102  # calculator in "USB Flash" (key) mode
FXLINK_VERSION = 0x00000100
HEADER = struct.Struct("<III16s16s")   # version, size, transfer_size, app, type
COLS = 21

SYSTEM_PROMPT = """\
Tu es un assistant generaliste. On peut te poser des questions sur n'importe \
quel sujet (informatique, reseau, machine learning, culture generale, maths...), \
pas seulement sur les calculatrices.

Tes reponses s'affichent sur l'ecran d'une calculatrice Casio: 21 colonnes, \
environ 6 lignes visibles, texte ASCII uniquement, l'utilisateur fait defiler \
avec les fleches. Donc:
- Reponds dans la langue de l'utilisateur, court et direct: 1 a 4 phrases, \
400 caracteres maximum. Jamais de pave. Va a l'essentiel; si le sujet est \
vaste, donne l'idee principale (l'utilisateur demandera la suite).
- Aucun Markdown: pas de **, de #, de tableaux, de LaTeX, de blocs de code. \
Une liste courte avec des "- " est permise.
- Maths en ASCII: x^2, sqrt(x), pi, *, /, <=, >=, !=, ->.
- L'utilisateur tape sur un clavier de calculatrice: messages courts, sans \
accents, sans ponctuation, parfois avec des fautes. Devine l'intention.
"""
DEFAULT_MODEL = "sonnet"

# ---------------------------------------------------------------------------
# Text: Claude's Unicode/Markdown -> plain ASCII for the calculator font
# ---------------------------------------------------------------------------

REPLACEMENTS = {
    "\u00b2": "^2", "\u00b3": "^3", "\u00b9": "^1", "\u2070": "^0",
    "\u2074": "^4", "\u2075": "^5", "\u2076": "^6", "\u2077": "^7",
    "\u2078": "^8", "\u2079": "^9", "\u207f": "^n", "\u00bd": "1/2",
    "\u00bc": "1/4", "\u00be": "3/4", "\u00d7": "*", "\u22c5": "*",
    "\u00b7": "*", "\u00f7": "/", "\u2212": "-", "\u2013": "-", "\u2014": "-",
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00ab": '"',
    "\u00bb": '"', "\u2026": "...", "\u2248": "~", "\u2264": "<=",
    "\u2265": ">=", "\u2260": "!=", "\u00b1": "+/-", "\u221a": "sqrt",
    "\u221e": "inf", "\u03c0": "pi", "\u03b8": "theta", "\u0394": "Delta",
    "\u03b4": "delta", "\u03b1": "alpha", "\u03b2": "beta", "\u03b3": "gamma",
    "\u03bb": "lambda", "\u03bc": "mu", "\u03c3": "sigma", "\u03a3": "Sum",
    "\u03c9": "omega", "\u03a9": "Ohm", "\u03c6": "phi", "\u03c1": "rho",
    "\u2192": "->", "\u2190": "<-", "\u21d2": "=>", "\u21d4": "<=>",
    "\u2208": " in ", "\u2200": "pour tout ", "\u2203": "il existe ",
    "\u222b": "integrale ", "\u2202": "d", "\u2211": "Sum", "\u00b0": " deg",
    "\u20ac": " EUR", "\u0153": "oe", "\u0152": "OE", "\u00e6": "ae",
    "\u00c6": "AE", "\u00df": "ss", "\u2022": "-", "\u25aa": "-",
    "\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u2032": "'",
}


def to_ascii(text: str) -> str:
    """Transliterate to printable ASCII (the calculator font has nothing else)."""
    out = []
    for ch in text:
        if ch in REPLACEMENTS:
            out.append(REPLACEMENTS[ch])
            continue
        if ch == "\n" or 32 <= ord(ch) < 127:
            out.append(ch)
            continue
        decomposed = unicodedata.normalize("NFKD", ch)
        base = "".join(c for c in decomposed if not unicodedata.combining(c))
        if base and all(32 <= ord(c) < 127 for c in base):
            out.append(base)
        elif ch == "\t":
            out.append(" ")
        else:
            out.append("?")
    return "".join(out)


class CalcText:
    """Turns streamed Claude text into calculator text, a word at a time.

    Holding back the last partial word lets Markdown markers that span two
    deltas ("*" + "*bold**") be removed before they reach the calculator."""

    def __init__(self) -> None:
        self.pending = ""
        self.line_start = True

    def feed(self, delta: str) -> str:
        self.pending += delta
        cut = max(self.pending.rfind(" "), self.pending.rfind("\n"))
        if cut < 0:
            return ""
        ready, self.pending = self.pending[: cut + 1], self.pending[cut + 1:]
        return self._clean(ready)

    def flush(self) -> str:
        ready, self.pending = self.pending, ""
        return self._clean(ready).rstrip()

    def _clean(self, text: str) -> str:
        text = text.replace("**", "").replace("__", "").replace("`", "")
        text = re.sub(r"\\[()\[\]]", "", text)          # LaTeX \( \) \[ \]
        text = re.sub(r"(^|\n)[ \t]*#{1,6}[ \t]+", r"\1", text)
        if self.line_start:
            text = re.sub(r"^[ \t]*#{1,6}[ \t]+", "", text)
        text = re.sub(r"(^|\n)[ \t]*[*+][ \t]+", r"\1- ", text)
        text = to_ascii(text)
        if text:
            self.line_start = text.endswith("\n")
        return text


def wrap_like_calc(text: str, cols: int = COLS) -> list[str]:
    """Same word wrapping as the add-in (rewrap() in calc/src/main.c)."""
    lines: list[str] = []
    i, n = 0, len(text)
    while i < n:
        start, length, last_space = i, 0, -1
        while i < n and text[i] != "\n" and length < cols:
            if text[i] == " ":
                last_space = length
            i += 1
            length += 1
        if i < n and text[i] == "\n":
            i += 1
        elif length == cols and i < n and text[i] == " ":
            i += 1
        elif length == cols and i < n and last_space > 0:
            i = start + last_space + 1
            length = last_space
        lines.append(text[start:start + length])
    return lines


# ---------------------------------------------------------------------------
# Claude Code (headless): `claude -p`, streamed, with your own login
# ---------------------------------------------------------------------------

def find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / "claude.exe",
                      Path.home() / ".local" / "bin" / "claude"):
        if candidate.exists():
            return str(candidate)
    sys.exit("Claude Code (claude) introuvable. Installe-le ou passe --claude <chemin>.")


class ClaudeChat:
    """One conversation with Claude Code, continued with --resume."""

    def __init__(self, claude: str, model: str | None, effort: str | None) -> None:
        self.claude = claude
        self.model = model
        self.effort = effort
        self.session_id: str | None = None
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self.workdir = HERE / "claude_workdir"
        self.workdir.mkdir(exist_ok=True)
        self.prompt_file = self.workdir / "system_prompt.txt"
        self.prompt_file.write_text(SYSTEM_PROMPT, encoding="utf-8")

    def reset(self) -> None:
        self.cancel()
        self.session_id = None

    def cancel(self) -> None:
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            proc.kill()

    def ask(self, question: str, on_text) -> str:
        """Ask a question; on_text(delta) gets the answer while it is written.
        Returns the whole answer. Raises RuntimeError on failure."""
        cmd = [self.claude, "-p",
               "--output-format", "stream-json", "--verbose",
               "--include-partial-messages",
               "--tools", "",                 # no tools: text answers only
               "--strict-mcp-config",         # no MCP servers either
               "--system-prompt-file", str(self.prompt_file)]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        if self.session_id:
            cmd += ["--resume", self.session_id]

        env = dict(os.environ)
        for var in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
            env.pop(var, None)

        self.cancelled = False
        self.proc = subprocess.Popen(
            cmd, cwd=self.workdir, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert self.proc.stdin and self.proc.stdout and self.proc.stderr
        self.proc.stdin.write(question.encode("utf-8"))
        self.proc.stdin.close()

        stderr_lines: list[str] = []
        threading.Thread(target=lambda: stderr_lines.extend(
            self.proc.stderr.read().decode("utf-8", "replace").splitlines()),
            daemon=True).start()

        streamed: list[str] = []
        final_text = None
        error = None
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            kind = msg.get("type")
            if msg.get("session_id"):
                self.session_id = msg["session_id"]
            if kind == "stream_event":
                event = msg.get("event", {})
                delta = event.get("delta", {})
                if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                    streamed.append(delta["text"])
                    on_text(delta["text"])
            elif kind == "assistant" and not streamed:
                # No partial messages: send the whole text block at once
                for block in msg.get("message", {}).get("content", []):
                    if block.get("type") == "text":
                        streamed.append(block["text"])
                        on_text(block["text"])
            elif kind == "result":
                final_text = msg.get("result")
                if msg.get("is_error"):
                    error = final_text or msg.get("subtype") or "erreur inconnue"
        self.proc.wait()

        if self.cancelled:
            raise RuntimeError("annule")
        if error:
            raise RuntimeError(error)
        if self.proc.returncode != 0 and not streamed:
            tail = " ".join(stderr_lines[-3:]) or f"code {self.proc.returncode}"
            raise RuntimeError(f"claude a echoue: {tail}")
        return "".join(streamed) or (final_text or "")


# ---------------------------------------------------------------------------
# Journals: two calculators watching each other
#
# Each PC appends its own conversation to <share>/<me>.jsonl and only ever
# reads the other PC's journal (for example over a read-only Windows share).
# One JSON object per line, UTF-8:
#   {"v": 1, "from": "claude", "kind": "q", "text": "...", "ts": "..."}
# kind: q (question), a (answer), err (error), new (new chat).
#
# Next to it, <share>/<me>.alive is the heartbeat: rewritten every
# HEARTBEAT_EVERY seconds while the server runs,
#   {"v": 1, "from": "claude", "seq": 42, "calc": true, "stopped": false, "ts": "..."}
# calc: this PC's calculator is connected; stopped: the server was closed.
# The reader only trusts a heartbeat that it saw change recently (by its own
# clock), so the two PCs' clocks do not need to agree.
# ---------------------------------------------------------------------------

JOURNAL_VERSION = 1
PEER_KEEP = 2800        # characters of the other chat sent to the calculator
HEARTBEAT_EVERY = 5     # seconds between two heartbeats
HEARTBEAT_LOST = 20     # no change for this long: the other side is gone
NO_PEER_TEXT = ("Pas d'autre calculatrice: lance le serveur du PC avec "
                "--peer <journal de l'autre>.\n\n")
WAITING_TEXT = "En attente de l'autre calculatrice...\n\n"

# State of the other side, as sent to the calculator (calcia/pinfo)
PEER_STATES = {
    "wait": "en attente (jamais vue)",
    "pc": "serveur allume, calculatrice pas branchee",
    "ok": "en ligne",
    "off": "deconnectee",
}


class Journal:
    """This PC's conversation, append only. Nobody else writes to it."""

    def __init__(self, path: Path, me: str) -> None:
        self.path = path
        self.me = me
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, text: str = "") -> None:
        entry = {"v": JOURNAL_VERSION, "from": self.me, "kind": kind,
                 "text": text, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self.lock:
            try:
                with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(line)
            except OSError as exc:
                print(f"[journal] ecriture impossible: {exc}", file=sys.stderr)


class Heartbeat:
    """Rewrites <share>/<me>.alive every few seconds, so that the other side
    knows this server runs and whether its calculator is connected."""

    def __init__(self, path: Path, me: str) -> None:
        self.path = path
        self.me = me
        self.calc_connected = lambda: False
        self.seq = 0
        self.running = True
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, stopped: bool = False) -> None:
        self.seq += 1
        beat = {"v": JOURNAL_VERSION, "from": self.me, "seq": self.seq,
                "calc": bool(self.calc_connected()), "stopped": stopped,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        try:
            with open(self.path, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(beat) + "\n")
        except OSError:
            pass                    # the next beat will try again

    def run(self) -> None:
        while self.running:
            self.write()
            time.sleep(HEARTBEAT_EVERY)

    def stop(self) -> None:
        """Tell the other side right away that this server is closing."""
        self.running = False
        self.write(stopped=True)


def format_entry(entry: dict) -> str:
    """A journal entry as calculator text (same look as the add-in's chat)."""
    kind = entry.get("kind")
    text = str(entry.get("text", ""))
    if kind == "q":
        return "> " + to_ascii(text).replace("\n", " ").strip() + "\n"
    if kind == "a":
        cleaner = CalcText()
        return (cleaner.feed(text) + cleaner.flush()).strip() + "\n\n"
    if kind == "err":
        return "[Erreur] " + to_ascii(text).strip() + "\n\n"
    if kind == "new":
        return "[Nouvelle discussion]\n\n"
    return ""


def keep_tail(text: str, limit: int) -> str:
    """The last `limit` characters of text, starting at a line if possible."""
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    cut = tail.find("\n")
    return tail[cut + 1:] if 0 <= cut < len(tail) - 1 else tail


class PeerWatcher:
    """Follows the other PC's journal and heartbeat, read only: both files
    are opened in read mode and never written to.

    on_new(entries, calc_text, initial) is called, with the lock held, for
    each batch of new entries (initial: what the journal held when first
    read); on_state(state) when the other side changes state (PEER_STATES)."""

    def __init__(self, path: str, name: str, on_new, on_state) -> None:
        self.path = path
        self.alive_path = str(Path(path).with_suffix(".alive"))
        self.name = name
        self.on_new = on_new
        self.on_state = on_state
        self.lock = threading.Lock()
        self.text = ""              # Last PEER_KEEP characters, calculator text
        self.state = "wait"
        self.seen_alive = False     # It was online at least once
        self.last_beat: bytes | None = None
        self.beat_at = 0.0          # When the heartbeat last changed (our clock)
        self.beat: dict = {}
        self.offset = 0
        self.partial = b""
        self.initial = True
        self.journal_missing = False

    def run(self) -> None:
        while True:
            try:
                self.poll()
            except Exception as exc:        # never let the thread die
                print(f"[{self.name}] {exc}", file=sys.stderr)
            time.sleep(1)

    def poll(self) -> None:
        self.poll_heartbeat()
        self.poll_journal()

    def poll_heartbeat(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        try:
            with open(self.alive_path, "rb") as f:
                raw = f.read()
        except OSError:
            raw = None
        if raw is not None and raw != self.last_beat:
            try:
                beat = json.loads(raw.decode("utf-8"))
            except ValueError:
                beat = None                 # caught mid-write: next time
            if isinstance(beat, dict):
                # The first read is only a reference: an old file left by a
                # server that died must not look alive
                if self.last_beat is not None:
                    self.beat_at = now
                self.last_beat, self.beat = raw, beat

        fresh = (self.beat_at > 0 and now - self.beat_at < HEARTBEAT_LOST
                 and not self.beat.get("stopped"))
        if fresh:
            state = "ok" if self.beat.get("calc") else "pc"
            self.seen_alive = True
        else:
            state = "off" if self.seen_alive else "wait"
        if state != self.state:
            with self.lock:
                self.state = state
                self.on_state(state)

    def poll_journal(self) -> None:
        try:
            size = os.path.getsize(self.path)
            data = b""
            if size < self.offset:          # file replaced: start over
                self.offset, self.partial = 0, b""
                with self.lock:
                    self.text = ""
            if size > self.offset:
                with open(self.path, "rb") as f:
                    f.seek(self.offset)
                    data = f.read(size - self.offset)
                self.offset += len(data)
        except OSError as exc:
            # No journal yet, or unreachable: say it once, it may be a typo
            if not self.journal_missing:
                self.journal_missing = True
                print(f"[{self.name.upper()}] journal introuvable pour l'instant: "
                      f"{self.path} ({exc.strerror or exc})", file=sys.stderr)
            return
        if self.journal_missing:
            self.journal_missing = False
            print(f"[{self.name.upper()}] journal trouve: {self.path}", file=sys.stderr)
        initial, self.initial = self.initial, False
        if not data:
            return

        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()          # an incomplete last line waits
        entries = []
        for raw in lines:
            try:
                entry = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        if not entries:
            return
        added = keep_tail("".join(format_entry(e) for e in entries), PEER_KEEP)
        with self.lock:
            self.text = keep_tail(self.text + added, PEER_KEEP)
            self.on_new(entries, added, initial)


# ---------------------------------------------------------------------------
# USB: the fxlink protocol over gint's bulk interface
# ---------------------------------------------------------------------------

def pack_header(app: str, typ: str, size: int) -> bytes:
    return HEADER.pack(FXLINK_VERSION, size, 0, app.encode()[:16], typ.encode()[:16])


def field(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("ascii", "replace")


class FxlinkParser:
    """Reassembles fxlink messages from the bulk IN byte stream."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, data: bytes):
        self.buf += data
        while len(self.buf) >= HEADER.size:
            version, size, _ts, app, typ = HEADER.unpack_from(self.buf)
            if version != FXLINK_VERSION or size > 1 << 20 or not all(
                    c == 0 or 32 <= c < 127 for c in app + typ):
                self.buf.clear()        # lost sync: drop, like fxlink does
                return
            if len(self.buf) < HEADER.size + size:
                return
            body = bytes(self.buf[HEADER.size:HEADER.size + size])
            del self.buf[:HEADER.size + size]
            yield field(app), field(typ), body


class CalcLink:
    """USB connection to the CalcIA add-in."""

    def __init__(self, log) -> None:
        import usb.core   # pyusb
        import usb.util
        try:
            import libusb_package
            self.backend = libusb_package.get_libusb1_backend()
        except ImportError:
            self.backend = None
        self.usb = usb
        self.log = log
        self.dev = None
        self.ep_in = None
        self.ep_out = None
        self.intf_number = None
        self.write_lock = threading.Lock()

    def scan(self) -> str:
        """Return 'gint', 'storage' or 'none'."""
        find = self.usb.core.find
        if find(idVendor=CASIO_VID, idProduct=GINT_PID, backend=self.backend):
            return "gint"
        if find(idVendor=CASIO_VID, idProduct=MASS_STORAGE_PID, backend=self.backend):
            return "storage"
        return "none"

    def open(self) -> None:
        dev = self.usb.core.find(idVendor=CASIO_VID, idProduct=GINT_PID, backend=self.backend)
        if dev is None:
            raise IOError("calculatrice absente")
        try:
            cfg = dev.get_active_configuration()
        except self.usb.core.USBError:
            dev.set_configuration()
            cfg = dev.get_active_configuration()
        intf = None
        for candidate in cfg:
            if candidate.bInterfaceClass == 0xFF and candidate.bInterfaceSubClass == 0x77:
                intf = candidate
                break
        if intf is None:
            raise IOError("pas d'interface fxlink (l'add-in CalcIA tourne-t-il ?)")
        self.usb.util.claim_interface(dev, intf.bInterfaceNumber)
        find_ep = self.usb.util.find_descriptor
        direction = self.usb.util.endpoint_direction
        self.ep_in = find_ep(intf, custom_match=lambda e: direction(e.bEndpointAddress) == self.usb.util.ENDPOINT_IN)
        self.ep_out = find_ep(intf, custom_match=lambda e: direction(e.bEndpointAddress) == self.usb.util.ENDPOINT_OUT)
        if self.ep_in is None or self.ep_out is None:
            raise IOError("endpoints fxlink introuvables")
        self.dev = dev
        self.intf_number = intf.bInterfaceNumber

    def close(self) -> None:
        if self.dev is not None:
            try:
                self.usb.util.release_interface(self.dev, self.intf_number)
            except Exception:
                pass
            self.usb.util.dispose_resources(self.dev)
        self.dev = None

    def send(self, typ: str, data: bytes = b"", app: str = APP) -> None:
        if self.dev is None:
            raise IOError("pas connecte")
        with self.write_lock:
            # Header and data are two transfers, exactly like fxlink does
            self.ep_out.write(pack_header(app, typ, len(data)), timeout=3000)
            if data:
                self.ep_out.write(data, timeout=5000)
                if len(data) % self.ep_out.wMaxPacketSize == 0:
                    self.ep_out.write(b"", timeout=3000)   # zero-length packet ends it

    def read(self) -> bytes:
        try:
            return bytes(self.ep_in.read(16384, timeout=1000))
        except self.usb.core.USBTimeoutError:
            return b""


# ---------------------------------------------------------------------------
# Live screen: 128x64 monochrome frames from the dupdate() hook
# ---------------------------------------------------------------------------

INK = (0x1E, 0x22, 0x26)
PAPER = (0xC4, 0xCF, 0xB6)


def frame_to_rgb(width: int, height: int, bits: bytes) -> bytes:
    stride = (width + 7) // 8
    ink, paper = bytes(INK), bytes(PAPER)
    out = bytearray()
    for y in range(height):
        row = bits[y * stride:(y + 1) * stride]
        for x in range(width):
            out += ink if row[x >> 3] & (0x80 >> (x & 7)) else paper
    return bytes(out)


def write_png(path: Path, width: int, height: int, rgb: bytes, scale: int = 4) -> None:
    rows = []
    for y in range(height):
        line = bytearray()
        for x in range(width):
            line += rgb[(y * width + x) * 3:(y * width + x) * 3 + 3] * scale
        rows.extend([b"\0" + bytes(line)] * scale)
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", width * scale, height * scale, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"".join(rows)))
                     + chunk(b"IEND", b""))


class Viewer:
    """Tk window: live calculator screen + transcript. Runs on the main thread."""

    SCALE = 4

    def __init__(self, events: queue.Queue) -> None:
        import tkinter as tk
        from tkinter import scrolledtext
        self.tk = tk
        self.events = events
        self.root = tk.Tk()
        self.root.title("CalcIA - ecran en direct")
        self.root.configure(bg="#202326")
        self.status = tk.Label(self.root, text="En attente de la calculatrice...",
                               fg="#e8e8e8", bg="#202326", font=("Segoe UI", 11))
        self.status.pack(fill="x", padx=10, pady=(8, 4))
        w, h = 128 * self.SCALE, 64 * self.SCALE
        self.canvas = tk.Canvas(self.root, width=w, height=h, bg="#%02x%02x%02x" % PAPER,
                                highlightthickness=6, highlightbackground="#3a3f44")
        self.canvas.pack(padx=10, pady=4)
        self.canvas.create_text(w // 2, h // 2, text="Pas encore d'image",
                                fill="#%02x%02x%02x" % INK, font=("Consolas", 14), tags="placeholder")
        self.image = None
        self.last_frame: tuple[int, int, bytes] | None = None
        buttons = tk.Frame(self.root, bg="#202326")
        buttons.pack(fill="x", padx=10)
        tk.Button(buttons, text="Capture PNG", command=self.capture).pack(side="left")
        self.fps_label = tk.Label(buttons, text="", fg="#9aa0a6", bg="#202326")
        self.fps_label.pack(side="right")
        self.text = scrolledtext.ScrolledText(self.root, width=64, height=12, wrap="word",
                                              bg="#2b2f33", fg="#e8e8e8", insertbackground="#e8e8e8",
                                              font=("Consolas", 10), relief="flat")
        self.text.pack(fill="both", expand=True, padx=10, pady=(6, 10))
        self.text.tag_configure("q", foreground="#8ab4f8")
        self.text.tag_configure("info", foreground="#9aa0a6")
        self.text.tag_configure("err", foreground="#f28b82")
        self.text.tag_configure("peer", foreground="#c58af9")
        self.frames = 0
        self.fps_time = time.time()
        self.root.after(30, self.poll)

    def capture(self) -> None:
        if not self.last_frame:
            return
        w, h, rgb = self.last_frame
        out = HERE / "captures"
        out.mkdir(exist_ok=True)
        path = out / time.strftime("calcia-%Y%m%d-%H%M%S.png")
        write_png(path, w, h, rgb)
        self.add_text(f"[capture: {path}]\n", "info")

    def add_text(self, text: str, tag: str | None = None) -> None:
        self.text.insert("end", text, tag)
        self.text.see("end")

    def show_frame(self, width: int, height: int, bits: bytes) -> None:
        rgb = frame_to_rgb(width, height, bits)
        self.last_frame = (width, height, rgb)
        ppm = b"P6 %d %d 255\n" % (width, height) + rgb
        img = self.tk.PhotoImage(data=ppm, format="PPM").zoom(self.SCALE, self.SCALE)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=img, anchor="nw")
        self.image = img
        self.frames += 1

    def poll(self) -> None:
        latest_frame = None
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "frame":
                    latest_frame = payload          # only draw the newest one
                elif kind == "status":
                    self.status.configure(text=payload)
                elif kind in ("q", "info", "err", "peer"):
                    self.add_text(payload, kind)
                elif kind == "a":
                    self.add_text(payload)
        except queue.Empty:
            pass
        if latest_frame:
            self.show_frame(*latest_frame)
        now = time.time()
        if now - self.fps_time >= 1:
            self.fps_label.configure(text=f"{self.frames / (now - self.fps_time):.0f} img/s")
            self.frames, self.fps_time = 0, now
        self.root.after(30, self.poll)

    def run(self) -> None:
        self.root.mainloop()


# ---------------------------------------------------------------------------
# Bridge: USB messages <-> Claude
# ---------------------------------------------------------------------------

def describe_entry(name: str, entry: dict) -> str:
    """A journal entry for the PC window and the terminal (accents kept)."""
    kind, text = entry.get("kind"), str(entry.get("text", "")).strip()
    if kind == "q":
        return f"\n[{name}] > {text}\n"
    if kind == "a":
        return f"[{name}] {text}\n"
    if kind == "err":
        return f"[{name}] [erreur] {text}\n"
    if kind == "new":
        return f"\n[{name}] nouvelle discussion\n"
    return ""


class Bridge:
    def __init__(self, chat: ClaudeChat, events: queue.Queue | None,
                 journal: Journal | None = None, peer: PeerWatcher | None = None) -> None:
        self.chat = chat
        self.events = events
        self.journal = journal
        self.peer = peer
        self.link: CalcLink | None = None
        self.worker: threading.Thread | None = None
        self.calc_said_hello = False
        self.peer_synced = False    # The calculator has the other chat
        if peer:
            peer.on_new = self.on_peer_new
            peer.on_state = self.on_peer_state

    def note(self, kind: str, text: str = "") -> None:
        if self.journal:
            self.journal.write(kind, text)

    # --- The other calculator ---------------------------------------------

    def send_peer_all(self) -> None:
        """Give the calculator the other chat from the start. Runs in its own
        thread so that the USB reading loop never waits on it."""
        link = self.link
        try:
            if self.peer is None:
                link.send("pclear", b"")
                link.send("pchunk", NO_PEER_TEXT.encode("ascii"))
                link.send("pinfo", b"none")
                return
            with self.peer.lock:
                name = self.peer.name.upper()[:10].encode("ascii", "replace")
                link.send("pclear", name)
                data = self.peer.text.encode("ascii", "replace")
                if not data:
                    data = (WAITING_TEXT if self.peer.state == "wait"
                            else "Pas encore de message.\n\n").encode("ascii")
                for i in range(0, len(data), 400):
                    link.send("pchunk", data[i:i + 400])
                link.send("pinfo", self.peer.state.encode("ascii"))
                self.peer_synced = True
        except Exception as exc:
            self.log(f"[USB] envoi de l'autre discussion impossible: {exc}")

    def on_peer_new(self, entries: list, calc_text: str, initial: bool) -> None:
        name = self.peer.name.upper()
        # What the journal held when first read is history, unless the
        # calculator was already connected: then it is news for it too
        if initial and not self.peer_synced:
            self.log(f"[{name}] {len(entries)} message(s) deja dans son journal")
            return
        for entry in entries:
            text = describe_entry(name, entry)
            if text:
                self.emit("peer", text)
        if not self.peer_synced or not calc_text:
            return
        try:
            data = calc_text.encode("ascii", "replace")
            for i in range(0, len(data), 400):
                self.link.send("pnew", data[i:i + 400])
        except Exception as exc:
            self.log(f"[USB] message de {name} non transmis: {exc}")

    def on_peer_state(self, state: str) -> None:
        """Called with the peer lock held."""
        self.log(f"[{self.peer.name.upper()}] {PEER_STATES[state]}")
        if self.peer_synced:
            try:
                self.link.send("pinfo", state.encode("ascii"))
            except Exception:
                pass

    def emit(self, kind: str, payload) -> None:
        if self.events is not None:
            self.events.put((kind, payload))
        if kind == "status":
            print(f"* {payload}")
        elif kind in ("info", "peer"):
            print(payload.rstrip())
        elif kind == "err":
            print(payload.rstrip(), file=sys.stderr)

    def log(self, text: str) -> None:
        self.emit("info", text + "\n")

    # --- USB thread -------------------------------------------------------

    def usb_loop(self) -> None:
        try:
            self.link = CalcLink(self.log)
        except ImportError:
            self.emit("err", "pyusb manquant: pip install -r requirements.txt\n")
            return
        last_state = None
        while True:
            try:
                state = self.link.scan()
            except Exception as exc:          # no libusb backend, etc.
                self.emit("err", f"USB indisponible: {exc}\n")
                return
            if state != last_state:
                last_state = state
                self.emit("status", {
                    "gint": "Calculatrice detectee, connexion...",
                    "storage": "Calculatrice en mode cle USB: lance l'add-in CalcIA (ou choisis autre chose que F1)",
                    "none": "Branche la calculatrice et lance l'add-in CalcIA",
                }[state])
            if state != "gint":
                time.sleep(1)
                continue
            try:
                self.link.open()
            except Exception as exc:
                text = str(exc)
                if "not supported" in text.lower() or "access" in text.lower() or "entity" in text.lower():
                    text += "  -> installe le pilote WinUSB avec Zadig (voir README)"
                self.emit("status", f"Ouverture USB impossible: {text}")
                time.sleep(2)
                continue
            self.emit("status", "USB ouvert, en attente de l'add-in...")
            try:
                self.session()
            except Exception as exc:
                self.log(f"[USB] lien perdu: {exc}")
            finally:
                self.chat.cancel()
                self.peer_synced = False
                self.link.close()
                last_state = None
                self.calc_said_hello = False
            time.sleep(0.5)

    def session(self) -> None:
        parser = FxlinkParser()
        self.calc_said_hello = False
        self.link.send("hello", b"CalcIA server")
        last_hello = time.time()
        while True:
            data = self.link.read()
            if data:
                for app, typ, body in parser.feed(data):
                    self.on_message(app, typ, body)
            elif not self.calc_said_hello and time.time() - last_hello > 2:
                self.link.send("hello", b"CalcIA server")
                last_hello = time.time()

    def on_message(self, app: str, typ: str, body: bytes) -> None:
        if app == "fxlink" and typ in ("video", "image") and len(body) >= 12:
            width, height, fmt = struct.unpack_from("<III", body)
            if fmt == 1 and len(body) >= 12 + ((width + 7) // 8) * height:
                self.emit("frame", (width, height, body[12:]))
            return
        if app == "fxlink" and typ == "text":
            self.log("[calc] " + body.decode("ascii", "replace"))
            return
        if app != APP:
            return
        text = body.decode("ascii", "replace")
        if typ == "hello":
            if not self.calc_said_hello:
                self.emit("status", f"Connecte: {text}")
                self.log(f"[USB] calculatrice connectee ({text})")
                # The other chat, for F4 (an older add-in ignores it)
                self.peer_synced = False
                threading.Thread(target=self.send_peer_all, daemon=True).start()
            self.calc_said_hello = True
        elif typ == "ask":
            self.start_answer(text)
        elif typ == "reset":
            self.chat.reset()
            self.note("new")
            self.log("[nouvelle discussion]")
        elif typ == "cancel":
            self.chat.cancel()
            self.log("[annule par la calculatrice]")

    # --- Answer thread ----------------------------------------------------

    def start_answer(self, question: str) -> None:
        if self.worker and self.worker.is_alive():
            self.chat.cancel()
            self.worker.join(timeout=5)
        self.emit("q", f"\n> {question}\n")
        self.note("q", question)
        self.worker = threading.Thread(target=self.answer, args=(question,), daemon=True)
        self.worker.start()

    def answer(self, question: str) -> None:
        link = self.link
        cleaner = CalcText()
        pending = []
        written = []                    # the whole answer, for the journal
        last_send = time.time()

        def push(text: str, force: bool = False) -> None:
            nonlocal last_send
            if text:
                pending.append(text)
            payload = "".join(pending)
            if payload and (force or len(payload) >= 120 or time.time() - last_send > 0.15):
                data = payload.encode("ascii", "replace")
                for i in range(0, len(data), 400):
                    link.send("chunk", data[i:i + 400])
                pending.clear()
                last_send = time.time()

        def on_text(delta: str) -> None:
            written.append(delta)
            self.emit("a", delta)
            push(cleaner.feed(delta))

        answered = False
        try:
            self.chat.ask(question, on_text)
            self.note("a", "".join(written))
            answered = True
            push(cleaner.flush(), force=True)
            link.send("done")
            self.emit("a", "\n")
        except Exception as exc:
            if str(exc) == "annule":
                if not answered:
                    self.note("a", ("".join(written) + " [annule]").strip())
                return
            if not answered:
                if written:
                    self.note("a", "".join(written))
                self.note("err", str(exc))
            self.emit("err", f"[erreur] {exc}\n")
            try:
                link.send("error", to_ascii(str(exc))[:300].encode("ascii", "replace"))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Console mode: no calculator, same pipeline
# ---------------------------------------------------------------------------

def console(chat: ClaudeChat, journal: Journal | None, peer: PeerWatcher | None) -> None:
    def note(kind: str, text: str = "") -> None:
        if journal:
            journal.write(kind, text)

    if peer:
        name = peer.name.upper()

        def on_new(entries, _calc_text, initial):
            if initial:
                print(f"[{name}] {len(entries)} message(s) deja dans son journal")
                return
            for entry in entries:
                text = describe_entry(name, entry)
                if text:
                    print(text.rstrip("\n"), flush=True)

        peer.on_new = on_new
        peer.on_state = lambda state: print(f"[{name}] {PEER_STATES[state]}")
        threading.Thread(target=peer.run, daemon=True).start()

    print("Mode console: tape une question comme sur la calculatrice "
          "(vide = quitter, /new = nouvelle discussion).")
    while True:
        try:
            question = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not question:
            break
        if question == "/new":
            chat.reset()
            note("new")
            print("[nouvelle discussion]")
            continue
        note("q", question)
        cleaner = CalcText()
        calc_text = []
        t0 = time.time()
        first = [None]

        def on_text(delta: str) -> None:
            if first[0] is None:
                first[0] = time.time() - t0
            print(delta, end="", flush=True)
            calc_text.append(cleaner.feed(delta))

        try:
            answer = chat.ask(question, on_text)
        except RuntimeError as exc:
            note("err", str(exc))
            print(f"\n[erreur] {exc}")
            continue
        note("a", answer)
        calc_text.append(cleaner.flush())
        total = time.time() - t0
        rendered = wrap_like_calc("".join(calc_text))
        print(f"\n\n--- sur la calculatrice ({len(rendered)} lignes, "
              f"1er mot {first[0] or 0:.1f}s, total {total:.1f}s) ---")
        print("+" + "-" * COLS + "+")
        for line in rendered:
            print("|" + line.ljust(COLS) + "|")
        print("+" + "-" * COLS + "+")


def main() -> None:
    ap = argparse.ArgumentParser(description="Pont USB Casio Graph 35+E II <-> Claude Code")
    ap.add_argument("--console", action="store_true", help="sans calculatrice: discuter dans le terminal")
    ap.add_argument("--no-viewer", action="store_true", help="pas de fenetre d'ecran en direct")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    help=f"modele Claude (defaut: {DEFAULT_MODEL}; ex: haiku, opus)")
    ap.add_argument("--effort", help="niveau d'effort (low, medium, high)")
    ap.add_argument("--claude", help="chemin vers l'executable claude")
    ap.add_argument("--me", default="claude",
                    help="ton nom, et celui de ton journal <nom>.jsonl (defaut: claude)")
    ap.add_argument("--share", default=str(HERE.parent / "partage"),
                    help="dossier ou ecrire ton journal (defaut: casio_poc/partage)")
    ap.add_argument("--no-journal", action="store_true", help="n'ecrire aucun journal")
    ap.add_argument("--peer", metavar="FICHIER",
                    help="journal de l'autre calculatrice, lu sans jamais y ecrire "
                         r"(ex: \\PC-DE-L-AUTRE\calcia_partage\codex.jsonl)")
    ap.add_argument("--peer-name", help="nom affiche pour l'autre (defaut: nom du fichier)")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    journal = heartbeat = None
    if not args.no_journal:
        journal = Journal(Path(args.share) / f"{args.me}.jsonl", args.me)
        heartbeat = Heartbeat(Path(args.share) / f"{args.me}.alive", args.me)
        print(f"Journal: {journal.path}")
    peer = None
    if args.peer:
        if journal and Path(args.peer).resolve() == journal.path.resolve():
            sys.exit("--peer est ton propre journal: donne celui de l'autre calculatrice.")
        peer = PeerWatcher(args.peer, args.peer_name or Path(args.peer).stem,
                           on_new=lambda *a: None, on_state=lambda *a: None)

    chat = ClaudeChat(args.claude or find_claude(), args.model, args.effort)
    if heartbeat:
        threading.Thread(target=heartbeat.run, daemon=True).start()
    if args.console:
        try:
            console(chat, journal, peer)
        finally:
            if heartbeat:
                heartbeat.stop()
        return

    events: queue.Queue | None = None if args.no_viewer else queue.Queue()
    bridge = Bridge(chat, events, journal, peer)
    if heartbeat:
        heartbeat.calc_connected = lambda: bridge.calc_said_hello
    if peer:
        threading.Thread(target=peer.run, daemon=True).start()
    threading.Thread(target=bridge.usb_loop, daemon=True).start()
    print("CalcIA: pont USB demarre (Ctrl+C pour quitter).")
    try:
        if events is not None:
            Viewer(events).run()
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        chat.cancel()
        if heartbeat:
            heartbeat.stop()


if __name__ == "__main__":
    main()
