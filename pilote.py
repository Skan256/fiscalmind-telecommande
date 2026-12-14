"""Allume ou éteint le Codespace FiscalMind selon reglages.json.

Lancé par GitHub Actions toutes les 15 minutes, et aussitôt qu'un réglage
change depuis la télécommande. N'a besoin ni du PC ni de Claude.

Décision, dans l'ordre :
  1. un forçage en cours (« allumer 3 h », « éteindre jusqu'à minuit ») ;
  2. sinon la plage horaire, lue dans le fuseau choisi sur le téléphone ;
  3. sinon éteint.

Quand il faut que ce soit allumé : démarrer le Codespace, relancer le site
s'il ne répond pas, rouvrir le lien au public. Le passage toutes les 15 min
compte comme une activité, ce qui empêche l'extinction pour inactivité.

Variables : GH_TOKEN (secret CODESPACE_TOKEN), CODESPACE (nom du Codespace).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ICI = Path(__file__).parent
CS = os.environ["CODESPACE"]
SITE = f"https://{CS}-3000.app.github.dev/"
SANTE = ("curl -sf -m 5 127.0.0.1:8000/health >/dev/null && "
         "curl -sf -m 5 127.0.0.1:3000/ >/dev/null")


def gh(*args: str, check: bool = True, timeout: int = 300) -> str:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}… : {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def etat_codespace() -> str:
    return gh("api", f"user/codespaces/{CS}", "--jq", ".state")


def ssh(commande: str, timeout: int = 900) -> int:
    r = subprocess.run(["gh", "codespace", "ssh", "-c", CS, "--", commande],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode


def site_public_repond() -> bool:
    try:
        with urllib.request.urlopen(SITE, timeout=30) as rep:
            return rep.status == 200
    except Exception:
        return False


def decider(reglages: dict, maintenant: dt.datetime) -> tuple[bool, str]:
    f = reglages.get("forcage") or {}
    if f.get("jusqua"):
        fin = dt.datetime.fromisoformat(f["jusqua"].replace("Z", "+00:00"))
        if maintenant < fin:
            allume = f.get("etat") == "allume"
            return allume, f"{'allumé' if allume else 'éteint'} à la demande jusqu'à {f['jusqua']}"
    p = reglages.get("plage") or {}
    if p.get("active"):
        tz = ZoneInfo(reglages.get("fuseau") or "Africa/Tunis")
        local = maintenant.astimezone(tz)
        h = local.strftime("%H:%M")
        debut, fin = p.get("debut", "09:00"), p.get("fin", "18:00")
        jours = p.get("jours", [1, 2, 3, 4, 5])
        if debut <= fin:
            dedans = local.isoweekday() in jours and debut <= h < fin
        else:  # plage qui passe minuit : le jour est celui du début
            veille = (local - dt.timedelta(days=1)).isoweekday()
            dedans = (local.isoweekday() in jours and h >= debut) or \
                     (veille in jours and h < fin)
        if dedans:
            return True, f"dans la plage {debut}–{fin} ({reglages.get('fuseau')})"
        return False, f"hors de la plage {debut}–{fin} ({reglages.get('fuseau')})"
    return False, "aucune plage active ni demande en cours"


def allumer() -> str:
    etat = etat_codespace()
    if etat != "Available":
        gh("api", "-X", "POST", f"user/codespaces/{CS}/start", check=False)
        for _ in range(60):
            time.sleep(10)
            etat = etat_codespace()
            if etat == "Available":
                break
        else:
            return f"le Codespace ne démarre pas (état {etat})"
    if ssh(SANTE, timeout=120) != 0:
        ssh("bash /workspaces/demarrer_cs.sh", timeout=120)
        attente = f"for i in $(seq 1 60); do {SANTE} && exit 0; sleep 10; done; exit 1"
        if ssh(attente, timeout=900) != 0:
            return "le site ne répond pas après relance"
    if not site_public_repond():
        fwd = subprocess.Popen(["gh", "codespace", "ports", "forward", "3000:3000",
                                "-c", CS], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        try:
            time.sleep(15)
            gh("codespace", "ports", "visibility", "3000:public", "-c", CS, check=False)
        finally:
            fwd.terminate()
        for _ in range(12):
            if site_public_repond():
                break
            time.sleep(10)
        else:
            return "le lien public ne répond pas"
    return "en ligne"


def eteindre() -> str:
    if etat_codespace() in ("Available", "Starting"):
        gh("codespace", "stop", "-c", CS, check=False)
        return "éteint par le pilote"
    return "éteint"


def main() -> int:
    reglages = json.loads((ICI / "reglages.json").read_text(encoding="utf-8"))
    maintenant = dt.datetime.now(dt.timezone.utc)
    voulu, raison = decider(reglages, maintenant)
    try:
        resultat = allumer() if voulu else eteindre()
    except Exception as e:  # on note l'erreur plutôt que de planter en silence
        resultat = f"erreur : {e}"
    statut = {"voulu": "allume" if voulu else "eteint", "raison": raison,
              "resultat": resultat,
              "verifie_le": maintenant.isoformat(timespec="seconds")}
    print(json.dumps(statut, ensure_ascii=False, indent=2))
    (ICI / "statut.json").write_text(json.dumps(statut, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
