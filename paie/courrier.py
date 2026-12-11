"""Envoi d'emails avec pièces jointes.

Deux modes, choisis automatiquement d'après les variables d'environnement :

- **API Brevo (HTTPS)** si `BREVO_API_KEY` est défini. Indispensable chez les
  hébergeurs qui bloquent le SMTP sortant (Render, etc.). Expéditeur = `SMTP_FROM`
  (une adresse validée dans Brevo).
- **SMTP classique** sinon (usage local, serveur dédié…), config `SMTP_*`.
"""

import base64
import json
import mimetypes
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path

import certifi

BREVO_URL = "https://api.brevo.com/v3"


def _mode_brevo() -> bool:
    return bool(os.getenv("BREVO_API_KEY"))


def fournisseur_actif() -> str:
    """Fournisseur réellement utilisé pour l'envoi (pour le journal / l'affichage)."""
    return "brevo" if _mode_brevo() else "ovh"


def config_manquante() -> list[str]:
    """Variables manquantes (liste vide = config complète)."""
    if _mode_brevo():
        manque = []
        if not os.getenv("BREVO_API_KEY"):
            manque.append("BREVO_API_KEY")
        if not (os.getenv("SMTP_FROM") or os.getenv("SMTP_USER")):
            manque.append("SMTP_FROM")  # l'expéditeur validé dans Brevo
        return manque
    requises = ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"]
    return [v for v in requises if not os.getenv(v)]


def _expediteur() -> str:
    return os.getenv("SMTP_FROM") or os.environ["SMTP_USER"]


# ----------------------------------------------------------------- mode Brevo
def _brevo_requete(chemin: str, methode: str = "GET", corps: dict | None = None):
    req = urllib.request.Request(
        BREVO_URL + chemin, method=methode,
        data=json.dumps(corps).encode() if corps is not None else None,
        headers={"api-key": os.environ["BREVO_API_KEY"],
                 "content-type": "application/json", "accept": "application/json"},
    )
    contexte = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(req, timeout=30, context=contexte) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:200]
        raise RuntimeError(f"Brevo {e.code} : {detail}") from None


def _pieces_brevo(pieces_jointes):
    return [{"content": base64.b64encode(Path(p).read_bytes()).decode(), "name": Path(p).name}
            for p in pieces_jointes]


def _message_id(reponse: bytes) -> str:
    """messageId renvoyé par Brevo (chaîne vide si absent / illisible)."""
    try:
        return json.loads(reponse).get("messageId", "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _brevo_envoyer(destinataire, sujet, corps, pieces_jointes) -> str:
    payload = {
        "sender": {"email": _expediteur()},
        "to": [{"email": destinataire}],
        "subject": sujet,
        "textContent": corps,
    }
    if pieces_jointes:  # Brevo refuse un tableau "attachment" vide
        payload["attachment"] = _pieces_brevo(pieces_jointes)
    return _message_id(_brevo_requete("/smtp/email", "POST", payload))


# ----------------------------------------------------------------- mode SMTP
@contextmanager
def _session():
    """Connexion SMTP authentifiée (SSL sur 465, sinon STARTTLS)."""
    hote = os.environ["SMTP_HOST"]
    port = int(os.getenv("SMTP_PORT", "587"))
    utilisateur = os.environ["SMTP_USER"]
    mot_de_passe = os.environ["SMTP_PASSWORD"]
    contexte = ssl.create_default_context(cafile=certifi.where())
    if port == 465:
        smtp = smtplib.SMTP_SSL(hote, port, context=contexte, timeout=30)
    else:
        smtp = smtplib.SMTP(hote, port, timeout=30)
        smtp.starttls(context=contexte)
    try:
        smtp.login(utilisateur, mot_de_passe)
        yield smtp
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


def _construire_message(destinataire, sujet, corps, pieces_jointes) -> EmailMessage:
    message = EmailMessage()
    message["From"] = _expediteur()
    message["To"] = destinataire
    message["Subject"] = sujet
    message.set_content(corps)
    for piece in pieces_jointes:
        piece = Path(piece)
        typ, _ = mimetypes.guess_type(piece.name)
        maintype, subtype = (typ.split("/", 1) if typ else ("application", "octet-stream"))
        message.add_attachment(piece.read_bytes(), maintype=maintype,
                               subtype=subtype, filename=piece.name)
    return message


# ----------------------------------------------------------------- API publique
def tester_connexion() -> None:
    """Vérifie la config sans rien envoyer. Lève en cas d'échec."""
    if _mode_brevo():
        _brevo_requete("/account")          # 401 si clé invalide
        return
    with _session():
        pass


def quota_info() -> dict | None:
    """État du quota d'envoi pour l'affichage (jamais levé — None si indéterminable).

    - Brevo gratuit : {mode, plan, envoyes_jour, limite_jour, reste_jour}
    - Brevo payant  : {mode, plan, credits}
    - SMTP (OVH)    : {mode: "ovh"}
    """
    if not _mode_brevo():
        return {"mode": "ovh"}
    try:
        compte = json.loads(_brevo_requete("/account"))
        plan = (compte.get("plan") or [{}])[0]
        type_ = plan.get("type", "")
        credits = plan.get("credits")
        info = {"mode": "brevo", "plan": type_}
        from datetime import datetime, timezone
        jour = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        stats = json.loads(_brevo_requete(
            f"/smtp/statistics/aggregatedReport?startDate={jour}&endDate={jour}"))
        info["envoyes_jour"] = int(stats.get("requests", 0))
        if type_ == "free" and isinstance(credits, (int, float)):
            info["limite_jour"] = int(credits)
            info["reste_jour"] = max(0, int(credits) - info["envoyes_jour"])
        elif isinstance(credits, (int, float)):
            info["credits"] = int(credits)
        return info
    except Exception:  # noqa: BLE001 — l'affichage du quota ne doit jamais casser l'app
        return {"mode": "brevo"}


def envoyer(destinataire: str, sujet: str, corps: str, pieces_jointes: list) -> str:
    """Envoie UN email (test ou envoi isolé). Renvoie le messageId (Brevo) ou ""."""
    if _mode_brevo():
        return _brevo_envoyer(destinataire, sujet, corps, pieces_jointes)
    with _session() as smtp:
        smtp.send_message(_construire_message(destinataire, sujet, corps, pieces_jointes))
    return ""


@contextmanager
def session_envoi():
    """Contexte d'envoi en lot. Réutilise une connexion SMTP, ou enchaîne les
    appels API Brevo. Usage :

        with session_envoi() as envoyer_un:
            for dest, sujet, corps, pj in lot:
                envoyer_un(dest, sujet, corps, pj)   # lève si échec
    """
    if _mode_brevo():
        yield lambda d, s, c, pj: _brevo_envoyer(d, s, c, pj)
    else:
        with _session() as smtp:
            # send_message renvoie un dict vide si tout est accepté -> "" ici.
            yield lambda d, s, c, pj: (
                smtp.send_message(_construire_message(d, s, c, pj)) and "") or ""


def envoyer_diffusion(destinataires, sujet, corps, pieces_jointes, taille_lot: int = 50):
    """Diffusion : le MÊME message à tous, en copie cachée (BCC), par paquets.

    Beaucoup plus rapide qu'un envoi individuel (un message couvre tout un paquet).
    Les destinataires ne se voient pas entre eux. Renvoie une liste de résultats
    par paquet : [(liste_emails, erreur_ou_None, message_id), …] — un paquet sans
    erreur = servi. message_id n'est renseigné qu'en mode Brevo.
    """
    dests = list(dict.fromkeys(d.strip() for d in destinataires if d and d.strip()))
    paquets = [dests[i:i + taille_lot] for i in range(0, len(dests), taille_lot)]
    resultats = []
    if _mode_brevo():
        for lot in paquets:
            try:
                payload = {
                    "sender": {"email": _expediteur()},
                    "to": [{"email": _expediteur()}],
                    "bcc": [{"email": d} for d in lot],
                    "subject": sujet,
                    "textContent": corps,
                }
                if pieces_jointes:
                    payload["attachment"] = _pieces_brevo(pieces_jointes)
                mid = _message_id(_brevo_requete("/smtp/email", "POST", payload))
                resultats.append((lot, None, mid))
            except Exception as e:  # noqa: BLE001
                resultats.append((lot, str(e), ""))
    else:
        try:
            with _session() as smtp:
                for lot in paquets:
                    try:
                        # To = expéditeur (les destinataires réels sont en enveloppe = BCC)
                        message = _construire_message(_expediteur(), sujet, corps, pieces_jointes)
                        smtp.send_message(message, to_addrs=lot)
                        resultats.append((lot, None, ""))
                    except smtplib.SMTPServerDisconnected:
                        # limite fournisseur atteinte : on s'arrête, le reste sera repris
                        resultats.append((lot, "connexion interrompue (limite fournisseur)", ""))
                        break
                    except Exception as e:  # noqa: BLE001
                        resultats.append((lot, str(e), ""))
        except Exception as e:  # noqa: BLE001 — connexion impossible d'emblée
            resultats.append((dests, str(e), ""))
    return resultats
