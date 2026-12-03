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

# The AI's instructions live in host/system_prompt.md, read again before each
# question (edit it, the next question uses it). SYSTEM_PROMPT is only the
# fallback when that file is missing or empty.
SYSTEM_PROMPT_FILE = HERE / "system_prompt.md"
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


def load_system_prompt() -> str:
    try:
        text = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8-sig").strip()
    except OSError:
        text = ""
    return text or SYSTEM_PROMPT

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
        self.model_used: str | None = None
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        # Outside the repository on purpose: inside it, Claude Code would load
        # the project's memory and CLAUDE.md, and the calculator's AI would
        # know (and could repeat) things about this PC and project
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
        self.workdir = base / "CalcIA" / "claude_workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.prompt_file = self.workdir / "system_prompt.txt"
        self.write_prompt()
        # The calculator's own chat goes on across server restarts, until F5
        self.session_file = self.workdir / "session.txt"
        try:
            self.session_id = self.session_file.read_text(encoding="ascii").strip() or None
        except OSError:
            pass

    def write_prompt(self) -> None:
        """Copy host/system_prompt.md (or the fallback) for claude -p."""
        prompt = load_system_prompt()
        if prompt is SYSTEM_PROMPT:
            print(f"[IA] {SYSTEM_PROMPT_FILE.name} absent ou vide: consignes par defaut")
        self.prompt_file.write_text(prompt, encoding="utf-8")

    def save_session(self) -> None:
        try:
            if self.session_id:
                self.session_file.write_text(self.session_id, encoding="ascii")
            else:
                self.session_file.unlink(missing_ok=True)
        except OSError:
            pass

    def reset(self) -> None:
        self.cancel()
        self.session_id = None
        self.save_session()

    def cancel(self) -> None:
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            proc.kill()

    def ask(self, question: str, on_text) -> str:
        """Ask a question; on_text(delta) gets the answer while it is written.
        Returns the whole answer. Raises RuntimeError on failure."""
        resumed = self.session_id is not None
        got_text = []
        def on_text_seen(delta: str) -> None:
            got_text.append(delta)
            on_text(delta)
        try:
            answer = self._ask(question, on_text_seen)
        except RuntimeError as exc:
            # A saved session that cannot be resumed any more (deleted, too
            # old): start a fresh one instead of failing forever
            if str(exc) == "annule" or not resumed or got_text:
                raise
            self.session_id = None
            answer = self._ask(question, on_text)
        self.save_session()
        return answer

    def _ask(self, question: str, on_text) -> str:
        self.write_prompt()             # picks up edits of system_prompt.md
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
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"   # no memory of your projects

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
            if kind == "system" and msg.get("subtype") == "init" and msg.get("model"):
                if msg["model"] != self.model_used:
                    print(f"[IA] modele: {msg['model']}")
                self.model_used = msg["model"]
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
# kind: q (question), a (answer), err (error), new (new chat), msg (text
# injected with tools/inject.py: shown on screen and given to the AI).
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
HISTORY_KEEP = 3000     # characters of our own past chat shown at start
MSG_SHOWN = 1200        # an injected text longer than this is cut on screen
                        # (the AI still gets all of it)
WELCOME_TEXT = "CalcIA pret. F1 aide, F2 zoom, F4 l'autre calculatrice.\n\n"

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

    def write(self, kind: str, text: str = "", **extra) -> None:
        entry = {"v": JOURNAL_VERSION, "from": self.me, "kind": kind,
                 "text": text, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **extra}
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
    if kind == "msg":
        text = to_ascii(text).strip()
        if len(text) > MSG_SHOWN:
            text = f"{text[:MSG_SHOWN].rstrip()} [...] ({len(text)} car.)"
        return "[Texte] " + text + "\n\n"
    return ""


def read_journal(path: Path) -> list[dict]:
    """Every entry of a journal (an empty list if there is none yet)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    entries = []
    for line in raw.split(b"\n"):
        try:
            entry = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


BANNER_DIR = HERE.parent / "banner"


def read_text_file(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace").strip()


def banner_texts() -> list[str]:
    """The .txt files of casio_poc/banner, in name order: injected at the
    start of every new chat."""
    texts = [read_text_file(path) for path in sorted(BANNER_DIR.glob("*.txt"))]
    return [text for text in texts if text]


def start_new_chat(journal: "Journal") -> list[str]:
    """Begin a new chat in the journal (unless it is already empty), then
    inject the banner texts. Returns those texts."""
    entries = read_journal(journal.path)
    last_new = max((i for i, e in enumerate(entries) if e.get("kind") == "new"), default=-1)
    if entries and last_new < len(entries) - 1:
        journal.write("new")
    texts = banner_texts()
    for text in texts:
        journal.write("msg", text, src="banner")
    return texts


def session_texts(entries: list[dict]) -> list[str]:
    """The texts injected since the last new chat that the AI gets: those of
    tools/inject.py. Banner texts are only shown on screen (the AI reads the
    banner folder only when asked about it, see banner_context)."""
    texts: list[str] = []
    for entry in entries:
        if entry.get("kind") == "new":
            texts = []
        elif entry.get("kind") == "msg" and entry.get("src") != "banner":
            texts.append(str(entry.get("text", "")))
    return texts


def asks_about_banner(question: str) -> bool:
    words = to_ascii(question).lower()
    return "banni" in words or "banner" in words


def banner_context(question: str) -> list[str]:
    """The banner folder as it is now, but only for a question about it."""
    if not asks_about_banner(question):
        return []
    files = [(path.name, read_text_file(path)) for path in sorted(BANNER_DIR.glob("*.txt"))]
    files = [(name, text) for name, text in files if text]
    if not files:
        return ["Le dossier banner (textes affiches au debut de chaque "
                "discussion) est vide en ce moment."]
    return ["Contenu actuel du dossier banner (textes affiches au debut de "
            "chaque discussion), fichier par fichier:\n"
            + "\n\n".join(f"[{name}]\n{text}" for name, text in files)]


def with_context(question: str, texts: list[str]) -> str:
    """The question for the AI, with the injected texts it has not seen."""
    if not texts:
        return question
    joined = "\n\n".join(texts)
    return ("Textes ajoutes a la session par l'utilisateur (sers-t'en pour "
            f"repondre):\n<<<\n{joined}\n>>>\n\nQuestion: {question}")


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
        # Texts injected since the last new chat (tools/inject.py), and how
        # many of them the current Claude session has already been given
        self.own_lock = threading.Lock()
        self.own_synced = False     # The calculator has our past chat
        self.held: list[str] = []   # Injected texts waiting for an answer to end
        self.answering = False
        self.context: list[str] = []
        self.context_sent = 0
        self.journal_offset = 0
        if journal:
            self.context = session_texts(read_journal(journal.path))
            try:
                self.journal_offset = journal.path.stat().st_size
            except OSError:
                pass

    def note(self, kind: str, text: str = "") -> None:
        if self.journal:
            self.journal.write(kind, text)

    # --- Our own past chat, and injected texts ----------------------------

    def send_history(self) -> None:
        """Give the calculator our chat as the journal has it: what was said
        before this session, then live."""
        text = ""
        if self.journal:
            entries = read_journal(self.journal.path)
            text = keep_tail("".join(format_entry(e) for e in entries), HISTORY_KEEP)
        text += (f"--- {time.strftime('%H:%M')} ---\n\n" if text else WELCOME_TEXT)
        data = text.encode("ascii", "replace")
        with self.own_lock:
            self.link.send("hclear")
            for i in range(0, len(data), 400):
                self.link.send("hchunk", data[i:i + 400])
            self.own_synced = True

    def follow_journal(self) -> None:
        """Pick up the texts that tools/inject.py appends to our journal."""
        while True:
            time.sleep(1)
            try:
                size = self.journal.path.stat().st_size
                if size <= self.journal_offset:
                    self.journal_offset = min(self.journal_offset, size)
                    continue
                with open(self.journal.path, "rb") as f:
                    f.seek(self.journal_offset)
                    data = f.read(size - self.journal_offset)
            except OSError:
                continue
            end = data.rfind(b"\n") + 1          # complete lines only
            self.journal_offset += end
            for line in data[:end].split(b"\n"):
                try:
                    entry = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("kind") == "msg":
                    self.on_injected(str(entry.get("text", "")), format_entry(entry),
                                     for_ai=entry.get("src") != "banner")

    def watch_banner(self) -> None:
        """A .txt file added to casio_poc/banner while the server runs is
        injected at once (and, like the others, at every new chat)."""
        seen = {p.name for p in BANNER_DIR.glob("*.txt")}
        sizes: dict[str, int] = {}
        while True:
            time.sleep(1)
            try:
                current = {p.name: p.stat().st_size for p in BANNER_DIR.glob("*.txt")}
            except OSError:
                continue
            for name in sorted(current):
                if name in seen:
                    continue
                if sizes.get(name) != current[name]:
                    sizes[name] = current[name]   # still being written: wait
                    continue
                seen.add(name)
                sizes.pop(name, None)
                text = read_text_file(BANNER_DIR / name)
                if text:
                    self.journal.write("msg", text, src="banner")
                    self.log(f"[banner] nouveau fichier injecte: {name}")
            seen &= set(current)        # deleted then added again: new again

    def on_injected(self, text: str, calc_text: str, for_ai: bool = True) -> None:
        if for_ai:
            self.context.append(text)
        self.emit("info", f"\n[texte injecte] {text[:300]}\n")
        with self.own_lock:
            if self.answering:
                self.held.append(calc_text)      # after the answer, not inside
            else:
                self.send_own(calc_text)

    def send_own(self, calc_text: str) -> None:
        """Called with own_lock held."""
        if not self.own_synced:
            return                  # the next send_history will include it
        try:
            data = calc_text.encode("ascii", "replace")
            for i in range(0, len(data), 400):
                self.link.send("hchunk", data[i:i + 400])
        except Exception as exc:
            self.log(f"[USB] texte injecte non transmis: {exc}")

    def flush_held(self) -> None:
        with self.own_lock:
            self.answering = False
            for calc_text in self.held:
                self.send_own(calc_text)
            self.held.clear()

    def sync_calc(self) -> None:
        """Everything a calculator needs when it connects. Runs in its own
        thread so that the USB reading loop never waits on it."""
        try:
            self.send_history()
        except Exception as exc:
            self.log(f"[USB] envoi de l'historique impossible: {exc}")
        self.send_draft()
        self.send_peer_all()

    # --- The line being typed, kept while CalcIA is closed ----------------

    def draft_file(self) -> Path:
        return self.chat.workdir / "draft.txt"

    def save_draft(self, text: str) -> None:
        try:
            if text:
                self.draft_file().write_text(text, encoding="ascii", errors="replace")
            else:
                self.draft_file().unlink(missing_ok=True)
        except OSError:
            pass

    def send_draft(self) -> None:
        try:
            text = self.draft_file().read_text(encoding="ascii", errors="replace")
        except OSError:
            return
        if text:
            try:
                self.link.send("draft", text.encode("ascii", "replace")[:240])
            except Exception as exc:
                self.log(f"[USB] saisie non rendue: {exc}")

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
                self.own_synced = False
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
                # Our past chat, then the other one for F4 (an older
                # add-in ignores what it does not know)
                self.peer_synced = self.own_synced = False
                threading.Thread(target=self.sync_calc, daemon=True).start()
            self.calc_said_hello = True
        elif typ == "ask":
            self.start_answer(text)
        elif typ == "reset":
            self.chat.reset()
            self.context, self.context_sent = [], 0
            if self.journal:
                n = len(start_new_chat(self.journal))   # follow_journal shows them
                if n:
                    self.log(f"[banner] {n} texte(s) injecte(s)")
            self.log("[nouvelle discussion]")
        elif typ == "cancel":
            self.chat.cancel()
            self.log("[annule par la calculatrice]")
        elif typ == "banner":
            self.inject_banner()
        elif typ == "draft":
            self.save_draft(text)

    def inject_banner(self) -> None:
        """F6: the banner texts again, in the current chat (follow_journal
        shows them and gives them to the AI like any injected text)."""
        texts = banner_texts() if self.journal else []
        for text in texts:
            self.journal.write("msg", text, src="banner")
        self.log(f"[banner] F6: {len(texts)} texte(s) injecte(s)")
        if not texts:
            why = ("dossier banner vide" if self.journal
                   else "pas de journal (--no-journal)")
            with self.own_lock:
                self.send_own(f"[Bannieres: {why}]\n\n")

    # --- Answer thread ----------------------------------------------------

    def start_answer(self, question: str) -> None:
        if self.worker and self.worker.is_alive():
            self.chat.cancel()
            self.worker.join(timeout=5)
        self.emit("q", f"\n> {question}\n")
        self.note("q", question)
        with self.own_lock:
            self.answering = True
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

        # A new Claude session gets every injected text of this chat, an
        # ongoing one only those it has not seen yet
        texts = self.context if self.chat.session_id is None else self.context[self.context_sent:]
        given = len(self.context)
        texts = texts + banner_context(question)
        answered = False
        try:
            self.chat.ask(with_context(question, texts), on_text)
            self.context_sent = given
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
        finally:
            self.flush_held()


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

    # A fresh Claude session is a new chat: it starts with the banner texts
    if journal and chat.session_id is None:
        start_new_chat(journal)
    # Texts injected since the last new chat (banner, tools/inject.py)
    context = session_texts(read_journal(journal.path)) if journal else []
    if context:
        print(f"[{len(context)} texte(s) injecte(s) seront donnes a l'IA]")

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
            context = start_new_chat(journal) if journal else []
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
            answer = chat.ask(with_context(question, context + banner_context(question)), on_text)
            context = []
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
    if journal:
        # No saved Claude session: this is a new chat, with the banner texts
        # (follow_journal picks them up like any injected text)
        if chat.session_id is None:
            bridge.context = []
            start_new_chat(journal)
        threading.Thread(target=bridge.follow_journal, daemon=True).start()
        threading.Thread(target=bridge.watch_banner, daemon=True).start()
        if bridge.context:
            print(f"{len(bridge.context)} texte(s) injecte(s) seront donnes a l'IA.")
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
