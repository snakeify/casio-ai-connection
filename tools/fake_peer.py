#!/usr/bin/env python3
"""Pretend to be the other calculator, to test F4 and --peer without a
second PC: appends a short Codex-like conversation to a journal file, one
message every few seconds.

  python tools/fake_peer.py partage/codex.jsonl
  python host/calcia_server.py --peer partage/codex.jsonl   (other terminal)
"""

import argparse
import json
import time
from pathlib import Path

SCRIPT = [
    ("q", "c quoi un reseau de neurones"),
    ("a", "Un modèle fait de couches de « neurones » : chacun fait une somme "
          "pondérée de ses entrées puis applique une activation. On règle les "
          "poids par descente de gradient."),
    ("q", "un masque /24 ca donne quoi"),
    ("a", "255.255.255.0 : 24 bits pour le réseau, 8 pour les machines, "
          "donc 254 adresses utilisables."),
    ("new", ""),
    ("q", "derivee de x^3"),
    ("a", "3x²."),
]


def main() -> None:
    ap = argparse.ArgumentParser(description="Faux journal de l'autre calculatrice")
    ap.add_argument("journal", help="fichier a remplir, ex: partage/codex.jsonl")
    ap.add_argument("--name", default="codex", help="champ 'from' (defaut: codex)")
    ap.add_argument("--delay", type=float, default=4, help="secondes entre deux messages")
    args = ap.parse_args()

    path = Path(args.journal)
    path.parent.mkdir(parents=True, exist_ok=True)
    for kind, text in SCRIPT:
        entry = {"v": 1, "from": args.name, "kind": kind, "text": text,
                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(f"{kind:>3}  {text}", flush=True)
        time.sleep(args.delay)


if __name__ == "__main__":
    main()
