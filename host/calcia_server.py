#!/usr/bin/env python3
"""CalcIA bridge: Casio Graph 35+E II <--USB--> this PC <--> Claude Code.

The calculator runs the CalcIA add-in (C, gint, fxlink protocol). It has no
network: this script is its only way to reach an AI, so the AI only works
while the calculator is plugged into this PC.

What it does
  * finds the calculator on USB (VID 07cf, PID 6101, interface class ff/77),
  * answers its questions with `claude -p` (your Claude Code login, no API
    key), streaming the answer back to the calculator screen as it is written,
  * shows the calculator screen live in a window (fxlink "video" frames).

Usage
  python calcia_server.py               USB + live screen window
  python calcia_server.py --console     no calculator: chat in the terminal
                                        (tests the Claude side and shows the
                                        21-column calculator rendering)
  python calcia_server.py --no-viewer   USB without the window
  python calcia_server.py --model haiku faster answers (default: sonnet)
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
                elif kind in ("q", "info", "err"):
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

class Bridge:
    def __init__(self, chat: ClaudeChat, events: queue.Queue | None) -> None:
        self.chat = chat
        self.events = events
        self.link: CalcLink | None = None
        self.worker: threading.Thread | None = None
        self.calc_said_hello = False

    def emit(self, kind: str, payload) -> None:
        if self.events is not None:
            self.events.put((kind, payload))
        if kind == "status":
            print(f"* {payload}")
        elif kind == "info":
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
            self.calc_said_hello = True
        elif typ == "ask":
            self.start_answer(text)
        elif typ == "reset":
            self.chat.reset()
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
        self.worker = threading.Thread(target=self.answer, args=(question,), daemon=True)
        self.worker.start()

    def answer(self, question: str) -> None:
        link = self.link
        cleaner = CalcText()
        pending = []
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
            self.emit("a", delta)
            push(cleaner.feed(delta))

        try:
            self.chat.ask(question, on_text)
            push(cleaner.flush(), force=True)
            link.send("done")
            self.emit("a", "\n")
        except Exception as exc:
            if str(exc) == "annule":
                return
            self.emit("err", f"[erreur] {exc}\n")
            try:
                link.send("error", to_ascii(str(exc))[:300].encode("ascii", "replace"))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Console mode: no calculator, same pipeline
# ---------------------------------------------------------------------------

def console(chat: ClaudeChat) -> None:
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
            print("[nouvelle discussion]")
            continue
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
            chat.ask(question, on_text)
        except RuntimeError as exc:
            print(f"\n[erreur] {exc}")
            continue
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
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    chat = ClaudeChat(args.claude or find_claude(), args.model, args.effort)
    if args.console:
        console(chat)
        return

    events: queue.Queue | None = None if args.no_viewer else queue.Queue()
    bridge = Bridge(chat, events)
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


if __name__ == "__main__":
    main()
