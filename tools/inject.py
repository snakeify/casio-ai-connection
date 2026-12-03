#!/usr/bin/env python3
"""Inject a text into your own CalcIA session.

The text is appended to YOUR journal (partage/claude.jsonl by default) as a
"msg" entry. Then:
  * it shows on your calculator, at once if the server runs, or in the
    history the calculator gets when it connects;
  * the AI gets it with your next question (every text injected since the
    last new chat, F5);
  * the other calculator sees it too in its F4 view, since it reads your
    journal.

  python tools/inject.py "TU ES BETE"
  python tools/inject.py --file cours.txt

It only ever writes your own journal, on this PC: never a network path, so
never the other calculator's journal.
"""

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_CHARS = 100_000


def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def main() -> None:
    ap = argparse.ArgumentParser(description="Injecter un texte dans ta session CalcIA")
    ap.add_argument("text", nargs="?", help="le texte a injecter")
    ap.add_argument("--file", type=Path, help="injecter le contenu d'un fichier texte")
    ap.add_argument("--me", default="claude", help="ton nom, comme pour le serveur (defaut: claude)")
    ap.add_argument("--share", default=str(ROOT / "partage"),
                    help="dossier de ton journal, comme pour le serveur (defaut: casio_poc/partage)")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if (args.text is None) == (args.file is None):
        ap.error("donne soit un texte, soit --file <fichier>")
    text = read_text_file(args.file) if args.file else args.text
    text = text.strip()
    if not text:
        sys.exit("Rien a injecter: le texte est vide.")
    if len(text) > MAX_CHARS:
        sys.exit(f"Texte trop long ({len(text)} caracteres, maximum {MAX_CHARS}).")

    share = Path(args.share)
    if str(share).startswith(("\\\\", "//")):
        sys.exit("--share doit etre un dossier de ce PC: on n'ecrit jamais chez l'autre.")
    share.mkdir(parents=True, exist_ok=True)
    journal = share / f"{args.me}.jsonl"

    entry = {"v": 1, "from": args.me, "kind": "msg", "text": text,
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with open(journal, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    preview = text if len(text) <= 80 else text[:80] + "..."
    print(f"Injecte dans {journal} ({len(text)} caracteres): {preview}")


if __name__ == "__main__":
    main()
