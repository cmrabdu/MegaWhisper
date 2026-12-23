#!/usr/bin/env python3
"""Cherche dans l'historique des dictées les mots à ajouter au vocabulaire.

Prérequis : hunspell et ses dictionnaires fr_FR et en_US.

Tout se passe en local : lit history.jsonl, compare au dictionnaire (hunspell
français + anglais), et liste les mots inconnus fréquents, regroupés par
ressemblance (« kubernetes, cubernetes, kubernétès »), avec un exemple. À toi de décider
quoi mettre dans `vocabulary`, `replacements` ou `confusions` (config.json).

  tools/vocabulaire.py              # mots vus au moins 3 fois
  tools/vocabulaire.py --min 2 --depuis 2026-12-01
"""
import argparse
import collections
import difflib
import json
import os
import re
import subprocess
import unicodedata

DIR = os.environ.get("MEGAWHISPER_DIR") or os.path.expanduser(
    "~/.local/share/whisper-dictation")


def plat(mot):
    """Kubernétès -> kubernetes : pour comparer sans accents ni casse."""
    return "".join(c for c in unicodedata.normalize("NFD", mot.lower())
                   if c.isalnum())


def inconnus(mots):
    """Sous-ensemble des mots absents des dictionnaires fr et en."""
    reste = sorted(mots)
    for dico in ("fr_FR", "en_US"):
        p = subprocess.run(["hunspell", "-d", dico, "-l"], input="\n".join(reste),
                           text=True, capture_output=True, check=True)
        reste = sorted(set(p.stdout.split()))
    return set(reste)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--min", type=int, default=3, help="nombre d'apparitions minimal")
    ap.add_argument("--depuis", default="", help="date AAAA-MM-JJ")
    args = ap.parse_args()

    with open(os.path.join(DIR, "config.json")) as f:
        cfg = json.load(f)
    connus = {plat(m) for t in cfg.get("vocabulary", []) for m in t.split()}
    connus |= {plat(k) for k in cfg.get("replacements", {})}

    compte, exemple = collections.Counter(), {}
    with open(os.path.join(DIR, "history.jsonl")) as f:
        for ligne in f:
            rec = json.loads(ligne)
            if rec["ts"] < args.depuis:
                continue
            texte = (rec.get("raw") or rec["text"]).replace("’", "'")
            texte = re.sub(r"aujourd'hui", "", texte, flags=re.I)
            for m in re.finditer(r"[^\W\d_][\w-]{2,}", texte):
                mot = m.group(0)
                compte[mot] += 1
                exemple[mot] = " ".join(
                    texte[max(0, m.start() - 45):m.end() + 35].split())

    parmot = collections.defaultdict(list)
    for mot in inconnus(compte):
        if mot in compte and plat(mot) not in connus:
            parmot[plat(mot)].append(mot)
    total = {k: sum(compte[m] for m in v) for k, v in parmot.items()}

    vus = set()
    for cle in sorted(total, key=total.get, reverse=True):
        if cle in vus:
            continue
        proches = [c for c in difflib.get_close_matches(cle, total, n=12, cutoff=0.78)
                   if c not in vus]
        vus.update(proches)
        n = sum(total[c] for c in proches)
        if n < args.min:
            continue
        formes = sorted((m for c in proches for m in parmot[c]),
                        key=compte.get, reverse=True)
        print(f"{n:4d}  " + ", ".join(f"{m} ({compte[m]})" for m in formes[:8]))
        print(f"      … {exemple[formes[0]]} …")


if __name__ == "__main__":
    main()
