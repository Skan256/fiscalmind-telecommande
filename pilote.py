"""Allume ou éteint le Codespace FiscalMind selon reglages.json.

Lancé par GitHub Actions toutes les 15 minutes, et aussitôt qu'un réglage
change depuis la télécommande. N'a besoin ni du PC ni de Claude.

Décision, dans l'ordre :
  0. crédit gratuit presque épuisé  -> éteint, quoi qu'on demande ;
  1. un forçage en cours (« allumer 3 h », « éteindre jusqu'à minuit ») ;
  2. sinon une des plages horaires, lue dans le fuseau du téléphone ;
  3. sinon éteint.

Le crédit est COMPTÉ ICI, pas lu chez GitHub : l'API de facturation exige
une permission qui donnerait au pilote le droit de modifier le profil. On
additionne le temps passé allumé entre deux passages (précision : un
passage, soit 15 min), multiplié par le nombre de cœurs.

Variables : GH_TOKEN (secret CODESPACE_TOKEN), CODESPACE (nom du Codespace),
NTFY_TOPIC (secret, facultatif : sujet ntfy.sh des notifications),
URL_APP (adresse de la télécommande, pour le clic sur la notification).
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
URL_APP = os.environ.get("URL_APP", "")
NTFY = os.environ.get("NTFY_TOPIC", "").strip()
COEURS = 4
CREDIT_MAX = 120          # heures-cœur gratuites par mois
SEUIL_ARRET = 110         # au-delà : on n'allume plus, pour ne pas être coupé en pleine démo
SEUIL_ALERTE = 90
HISTORIQUE_MAX = 30
SANTE = ("curl -sf -m 5 127.0.0.1:8000/health >/dev/null && "
         "curl -sf -m 5 127.0.0.1:3000/ >/dev/null")


def maintenant() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(d: dt.datetime) -> str:
    return d.isoformat().replace("+00:00", "Z")


def de_iso(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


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
        with urllib.request.urlopen(SITE, timeout=20) as rep:
            return rep.status == 200
    except Exception:
        return False


def notifier(titre: str, message: str, etiquette: str = "") -> None:
    if not NTFY:
        return
    corps = {"topic": NTFY, "title": titre, "message": message}
    if etiquette:
        corps["tags"] = [etiquette]
    if URL_APP:
        corps["click"] = URL_APP
    try:
        req = urllib.request.Request("https://ntfy.sh", data=json.dumps(corps).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"notification non envoyée : {e}")


# ------------------------------------------------------------ réglages
def plages_de(reglages: dict) -> tuple[bool, list[dict]]:
    """Lit le format actuel (plages) et l'ancien (plage unique)."""
    if "plages" in reglages:
        return bool(reglages.get("plages_actives")), reglages.get("plages") or []
    p = reglages.get("plage") or {}
    return bool(p.get("active")), [p] if p else []


def dans_plage(p: dict, local: dt.datetime) -> bool:
    h = local.strftime("%H:%M")
    debut, fin = p.get("debut", "09:00"), p.get("fin", "18:00")
    jours = p.get("jours", [1, 2, 3, 4, 5])
    if debut <= fin:
        return local.isoweekday() in jours and debut <= h < fin
    veille = (local - dt.timedelta(days=1)).isoweekday()  # plage qui passe minuit
    return (local.isoweekday() in jours and h >= debut) or (veille in jours and h < fin)


def decider(reglages: dict, instant: dt.datetime) -> tuple[bool, str]:
    f = reglages.get("forcage") or {}
    if f.get("jusqua") and instant < de_iso(f["jusqua"]):
        allume = f.get("etat") == "allume"
        return allume, f"{'allumé' if allume else 'éteint'} à la demande jusqu'à {f['jusqua']}"
    actives, plages = plages_de(reglages)
    if actives and plages:
        tz = ZoneInfo(reglages.get("fuseau") or "Africa/Tunis")
        local = instant.astimezone(tz)
        for p in plages:
            if dans_plage(p, local):
                return True, f"dans la plage {p.get('debut')}–{p.get('fin')}"
        return False, "hors des plages horaires"
    return False, "aucune plage active ni demande en cours"


# ------------------------------------------------------------ actions
def allumer() -> str:
    etat = etat_codespace()
    for _ in range(36):                      # un arrêt en cours doit finir avant de redémarrer
        if etat not in ("ShuttingDown", "Stopping"):
            break
        time.sleep(5)
        etat = etat_codespace()
    if etat != "Available":
        gh("api", "-X", "POST", f"user/codespaces/{CS}/start", check=False)
        for i in range(150):                 # jusqu'à 12 min 30, vérifié toutes les 5 s
            time.sleep(5)
            etat = etat_codespace()
            if etat == "Available":
                break
            if etat in ("Shutdown", "Stopped") and i % 6 == 5:
                gh("api", "-X", "POST", f"user/codespaces/{CS}/start", check=False)
        else:
            return f"le Codespace ne démarre pas (état {etat})"
    # Un seul aller-retour SSH : vérifier, relancer si besoin, attendre.
    commande = (f"{SANTE} || (bash /workspaces/demarrer_cs.sh >/dev/null 2>&1; "
                f"for i in $(seq 1 150); do {SANTE} && exit 0; sleep 4; done; exit 1)")
    if ssh(commande, timeout=900) != 0:
        return "le site ne répond pas après relance"
    if not site_public_repond():
        fwd = subprocess.Popen(["gh", "codespace", "ports", "forward", "3000:3000", "-c", CS],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(10)  # le port doit être connu de GitHub avant d'être rendu public
            gh("codespace", "ports", "visibility", "3000:public", "-c", CS, check=False, timeout=60)
        finally:
            fwd.terminate()
        for _ in range(20):
            if site_public_repond():
                break
            time.sleep(5)
        else:
            return "le lien public ne répond pas"
    return "en ligne"


def eteindre() -> str:
    if etat_codespace() in ("Available", "Starting", "Provisioning"):
        gh("codespace", "stop", "-c", CS, check=False)
        return "éteint par le pilote"
    return "éteint"


# ------------------------------------------------------------ compteur
def compter(statut: dict, etat_observe: str, instant: dt.datetime) -> None:
    c = statut.setdefault("credit", {})
    mois = instant.strftime("%Y-%m")
    if c.get("mois") != mois:
        c.update({"mois": mois, "heures_coeur": 0.0, "alerte": False})
    obs = statut.get("observation") or {}
    if obs.get("etat") == "Available" and obs.get("quand"):
        ecoule = (instant - de_iso(obs["quand"])).total_seconds() / 3600
        c["heures_coeur"] = round(c.get("heures_coeur", 0) + max(0.0, ecoule) * COEURS, 2)
    c["max"] = CREDIT_MAX
    c["seuil_arret"] = SEUIL_ARRET
    # Éteint et déjà vu éteint : on ne touche à rien, pour ne pas créer une
    # modification à chaque passage (le compteur ne compte que l'allumé).
    if etat_observe == "Available" or obs.get("etat") != etat_observe:
        statut["observation"] = {"etat": etat_observe, "quand": iso(instant)}


def journaliser(statut: dict, evenement: str, instant: dt.datetime) -> None:
    h = statut.setdefault("historique", [])
    entree = {"quand": iso(instant), "evenement": evenement}
    if evenement == "éteint" and statut.get("en_ligne_depuis"):
        entree["duree_min"] = round((instant - de_iso(statut["en_ligne_depuis"])).total_seconds() / 60)
    h.insert(0, entree)
    del h[HISTORIQUE_MAX:]


def main() -> int:
    reglages = json.loads((ICI / "reglages.json").read_text(encoding="utf-8"))
    chemin = ICI / "statut.json"
    statut = json.loads(chemin.read_text(encoding="utf-8")) if chemin.exists() else {}
    avant = statut.get("resultat")

    t0 = maintenant()
    try:
        compter(statut, etat_codespace(), t0)
    except Exception as e:
        print(f"compteur non mis à jour : {e}")
    credit = statut.get("credit", {}).get("heures_coeur", 0)

    voulu, raison = decider(reglages, t0)
    if voulu and credit >= SEUIL_ARRET:
        voulu, raison = False, (f"crédit presque épuisé ({credit:.0f}/{CREDIT_MAX} h-cœur) : "
                                "allumage bloqué jusqu'au mois prochain")
    try:
        resultat = allumer() if voulu else eteindre()
    except Exception as e:  # on note l'erreur plutôt que de planter en silence
        resultat = f"erreur : {e}"

    t1 = maintenant()
    try:
        etat_fin = etat_codespace()
        if etat_fin == "Available" and (statut.get("observation") or {}).get("etat") != "Available":
            statut["observation"] = {"etat": "Available", "quand": iso(t0)}  # le démarrage compte
        compter(statut, etat_fin, t1)
    except Exception as e:
        print(f"compteur non mis à jour : {e}")

    en_ligne = resultat == "en ligne"
    if en_ligne and avant != "en ligne":
        statut["en_ligne_depuis"] = iso(t1)
        journaliser(statut, "en ligne", t1)
        notifier("FiscalMind est en ligne", "Le site est prêt, vous pouvez l'ouvrir.", "white_check_mark")
    elif not en_ligne and avant == "en ligne" and not resultat.startswith("erreur"):
        journaliser(statut, "éteint", t1)
        statut.pop("en_ligne_depuis", None)
        notifier("FiscalMind est éteint", raison, "zzz")
    elif resultat.startswith(("erreur", "le ")) and resultat != avant:
        journaliser(statut, "problème", t1)
        notifier("FiscalMind : problème", resultat[:300], "warning")

    c = statut.get("credit", {})
    if c.get("heures_coeur", 0) >= SEUIL_ALERTE and not c.get("alerte"):
        c["alerte"] = True
        notifier("Crédit GitHub presque épuisé",
                 f"{c['heures_coeur']:.0f} sur {CREDIT_MAX} heures-cœur utilisées ce mois-ci. "
                 f"Au-delà de {SEUIL_ARRET}, le site ne s'allumera plus.", "warning")

    statut.update({"voulu": "allume" if voulu else "eteint", "raison": raison,
                   "resultat": resultat, "verifie_le": iso(t1)})
    print(json.dumps({k: statut[k] for k in ("voulu", "raison", "resultat", "credit")},
                     ensure_ascii=False, indent=2))
    chemin.write_text(json.dumps(statut, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
