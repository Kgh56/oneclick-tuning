#!/usr/bin/env python3
"""
OneClick Solutions - Webseite

Start:
    python app.py admin <name>     Admin anlegen (fragt nach Passwort)
    python app.py telegram-id      Chat-ID fuer Telegram herausfinden
    python app.py telegram-test    Testnachricht an Telegram senden
    python app.py                  Server starten (http://localhost:5000, Admin unter /login)

Kunden arbeiten auf der Startseite (web/kunde.html), die ueber /api/... mit
diesem Server spricht: Original hochladen -> 100-%-Treffer im Archiv -> nur die verfuegbaren
Loesungen aus dem Archiv: sofort bezahlen + laden; Anfragen (und Rueckruesten ueber Softwarenummer) erst nach Freigabe
(Telegram-Knopf oder Admin-Bereich). Nichts Passendes: Anfrage (Ticket) mit Fahrzeugdaten.
"""

import getpass
import base64
import hashlib
import hmac
import io
import html
import json
import os
import re
import secrets
import shutil
import smtplib
import ssl
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from functools import wraps
from pathlib import Path, PurePosixPath

from flask import (Flask, abort, flash, g, has_request_context, jsonify, redirect, render_template,
                   request, send_file, session, url_for)
from jinja2 import DictLoader
from werkzeug.security import check_password_hash, generate_password_hash

import oneclick

BASE = Path(__file__).resolve().parent
AUFTRAEGE = BASE / "auftraege"
INSTALLATIONEN = BASE / "installationen.json"   # anonyme Zaehlung: wie viele Programme sind installiert
TICKETS = BASE / "tickets"   # Support-Tickets aus dem Programm (bleiben auf dem Server, nie ins Repository)
EINGANG = BASE / "eingang"   # lose Dateien aus ZIP-Importen, die der Admin selbst zuordnet
EIGENE = BASE / "eigene"   # Admin: eigene Files kostenlos durch das Archiv schicken (24 h)
SICHERUNGEN = BASE / "sicherungen"   # Archiv-Stand vor "Alles löschen" / "Alles neu sortieren"
BENUTZER_DATEI = BASE / "benutzer.json"
KUNDEN_DATEI = BASE / "kunden.json"   # Kundenkonten aus dem Programm (Passwoerter nur als Hash)
CONFIG_DATEI = BASE / "config.json"
SECRET_DATEI = BASE / ".secret_key"
KUNDENSEITE = BASE / "web" / "kunde.html"
RECHTSTEXTE = BASE / "web" / "rechtstexte"   # Standardtexte, wenn unter Einstellungen nichts eingetragen ist
RECHTLICHES = {"impressum": "Impressum", "datenschutz": "Datenschutz", "agb": "AGB",
               "widerruf": "Widerrufsbelehrung", "haftung": "Hinweise zu Einsatz und Haftung"}
STANDARD_WHATSAPP = "4915568540674"   # Support nach dem Download (Admin -> Einstellungen)



class OptionNamen(dict):
    """Anzeigenamen der Loesungen. Kombinationen ('stage1+startstopp') werden zu
    'Stage 1 + Start/Stopp aus'; unbekannte (z. B. geloeschte) zeigen ihren Schluessel."""
    def __missing__(self, key):
        if key and "+" in key:
            return " + ".join(self[k] for k in key.split("+"))
        return key


def option_namen() -> OptionNamen:
    return OptionNamen({**oneclick.alle_optionen(), oneclick.ORIGINAL: oneclick.original_name(),
                        oneclick.MAPPACK: oneclick.mappack_name()})


# ENTWURF: hochgeladen, Kunde waehlt noch die Option; danach entscheidet der Admin
STATUS_TEXT = {
    "ENTWURF": "Option wählen",
    "WARTET": "Wartet auf Freigabe",
    "FREIGEGEBEN": "Freigegeben",
    "ABGELEHNT": "Abgelehnt",
}
# art: wie der 100-%-Treffer zustande kam
ART_TEXT = {
    "identisch": "File identisch mit Archiv",
    "gleiche Stellen": "Alle Tuning-Stellen identisch",
    "softwarenummer": "Treffer über Softwarenummer – bitte prüfen",
    "eigenes File": "Eigenes File",
    "mappack archiv": "Map Pack aus dem Archiv",
    "anfrage": "Anfrage – File muss bearbeitet werden",
}
# Fahrzeugdaten einer Anfrage: (Feld, Bezeichnung, Pflicht)
FAHRZEUG_FELDER = [("marke", "Marke", True), ("modell", "Modell", True), ("baujahr", "Baujahr", True),
                   ("motor", "Motor / Leistung", True), ("motorcode", "Motorcode", False),
                   ("getriebe", "Getriebe", False)]

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
if not SECRET_DATEI.exists():
    SECRET_DATEI.write_text(secrets.token_hex(32))
app.secret_key = SECRET_DATEI.read_text().strip()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

sperre = threading.Lock()
index_sperre = oneclick.INDEX_SPERRE   # dieselbe Sperre wie beim Neu-Einlesen im Hintergrund
eingang_sperre = threading.Lock()
telegram_chats = {}   # zuletzt gesehene Chats (fuer die Einrichtung im Admin-Bereich)
versuche = {}         # (art, ip) -> Zeitstempel, gegen Passwort-Raten und Upload-Flut


# ---------------------------------------------------------------------------
# Daten
# ---------------------------------------------------------------------------

def lade_config() -> dict:
    return json.loads(CONFIG_DATEI.read_text()) if CONFIG_DATEI.exists() else {}


def json_speichern(pfad: Path, daten):
    """Erst komplett in eine Temp-Datei schreiben, dann in einem Schritt austauschen.
    So liest niemand (z. B. die Statusabfrage) eine halb geschriebene Datei."""
    tmp = pfad.with_name(f".{pfad.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(daten, indent=2, ensure_ascii=False))
    os.replace(tmp, pfad)


def speichere_config(aenderungen: dict):
    cfg = lade_config()
    cfg.update(aenderungen)
    json_speichern(CONFIG_DATEI, cfg)


# Von Hand zugeordnete Steuergeraete ({Nummer: ECU}) liegen in config.json (mit im taeglichen Backup)
oneclick.ECU_ZUORDNUNG = lambda: lade_config().get("ecu_zuordnung") or {}


def lade_benutzer() -> dict:
    return json.loads(BENUTZER_DATEI.read_text()) if BENUTZER_DATEI.exists() else {}


def speichere_auftrag(auftrag: dict):
    json_speichern(AUFTRAEGE / auftrag["id"] / "auftrag.json", auftrag)


def finde_auftrag(aid: str):
    if not re.fullmatch(r"[0-9a-f]{32}", aid):   # Auftragsnummern sind immer uuid4().hex
        return None
    pfad = AUFTRAEGE / aid / "auftrag.json"
    return json.loads(pfad.read_text()) if pfad.exists() else None


def lade_auftrag(aid: str) -> dict:
    auftrag = finde_auftrag(aid)
    if auftrag is None:
        abort(404)
    return auftrag


def alle_auftraege() -> list:
    if not AUFTRAEGE.exists():
        return []
    liste = []
    for p in AUFTRAEGE.glob("*/auftrag.json"):
        try:
            liste.append(json.loads(p.read_text()))
        except (OSError, ValueError):   # gerade geloescht/kaputt: diese eine Datei ueberspringen
            continue
    return sorted(liste, key=lambda a: a.get("zeit", ""), reverse=True)


def hat_file(aid: str) -> bool:
    return (AUFTRAEGE / aid / "ergebnis.bin").exists()


def entscheide(aid: str, freigeben: bool, grund: str = "", wer: str = "", preis: int = None) -> str:
    """Auftrag freigeben oder ablehnen. Wird von Webseite und Telegram genutzt.
    preis (Cent): anderer Preis fuer genau diesen Auftrag (sonst der beim Bestellen berechnete)."""
    with sperre:
        auftrag = finde_auftrag(aid)
        if auftrag is None:
            return "Auftrag nicht gefunden."
        if auftrag["status"] != "WARTET":
            return f"Auftrag ist schon {STATUS_TEXT[auftrag['status']].lower()}."
        if freigeben and not hat_file(aid):
            return "Kein File vorhanden. Erst die fertige Datei hochladen."
        auftrag["status"] = "FREIGEGEBEN" if freigeben else "ABGELEHNT"
        if freigeben and preis is not None:
            auftrag["preis"] = preis
        auftrag["grund"] = grund.strip()[:300]
        auftrag["entschieden"] = datetime.now().isoformat(timespec="seconds")
        auftrag["entschieden_von"] = wer
        speichere_auftrag(auftrag)
    telegram_aktualisieren(auftrag)
    entscheidung_mailen(auftrag)
    return "Freigegeben." if freigeben else "Abgelehnt."


def annahme_mailen(a: dict):
    """Kunde per E-Mail informieren, dass wir seine Anfrage angenommen haben und das File jetzt erstellen."""
    if not a.get("konto"):
        return
    datei, loesung = a.get("datei", "dein File"), option_namen()[a["option"]]
    preis = f" · {euro(a['preis'])}" if zahlung_aktiv() and a.get("preis") else ""
    mail_im_hintergrund(a["konto"], f"Anfrage angenommen: {datei}",
                        f"Hallo,\n\nwir haben dein File „{datei}“ geprüft und deine Anfrage ({loesung}) angenommen. "
                        f"Wir erstellen es jetzt für dich – sobald es fertig ist, bekommst du eine E-Mail und kannst es auf "
                        f"{kunden_adresse()} → „Meine Aufträge“ herunterladen.",
                        titel="Anfrage angenommen ✓", box=datei, box_unter=loesung + preis)


def entscheidung_mailen(a: dict):
    """Kunde per E-Mail informieren, dass sein File fertig ist bzw. abgelehnt wurde (ohne Datei/Fahrzeugdaten)."""
    if not a.get("konto"):
        return
    datei = a.get("datei", "dein File")
    loesung = option_namen()[a["option"]] if a.get("option") else ""
    if a["status"] == "FREIGEGEBEN":
        offen = zahlung_offen(a)
        weiter = ("Du kannst es jetzt bezahlen und herunterladen." if offen
                  else "Du kannst es jetzt herunterladen.")
        mail_im_hintergrund(a["konto"], f"Dein File ist fertig: {datei}",
                            f"Hallo,\n\ndein File für „{datei}“{f' ({loesung})' if loesung else ''} ist fertig und freigegeben. {weiter}\n\n"
                            f"Öffne dazu {kunden_adresse()} → „Meine Aufträge“.",
                            titel="Dein File ist fertig 🎉", box=datei,
                            box_unter=" · ".join(x for x in [loesung, f"{euro(a['preis'])} – jetzt bezahlen" if offen else "bereit zum Download"] if x))
    elif a["status"] == "ABGELEHNT":
        grund = f"\nGrund: {a['grund']}" if a.get("grund") else ""
        mail_im_hintergrund(a["konto"], f"Zu deinem Auftrag: {datei}",
                            f"Hallo,\n\nzu deinem Auftrag „{datei}“{f' ({loesung})' if loesung else ''} können wir dir leider kein File anbieten.{grund}\n\n"
                            f"Bei Fragen öffne auf {kunden_adresse()} unter „Support“ ein Ticket – wir helfen gern.",
                            titel="Zu deinem Auftrag", box=datei, box_unter=f"Grund: {a['grund']}" if a.get("grund") else loesung)


def support_mailen(t: dict, rueckfrage: bool = False):
    """Hinweis-Mail bei einer Antwort im Support - hoechstens alle 10 Minuten pro Ticket, ohne Nachrichtentext.
    Setzt t["mail_zuletzt"]; das Ticket speichert der Aufrufer."""
    if not t.get("konto") or time.time() - t.get("mail_zuletzt", 0) < 600:
        return
    t["mail_zuletzt"] = time.time()
    a = finde_auftrag(t.get("auftrag") or "") if t.get("auftrag") else None
    zu = f" zu „{a['datei']}“" if a else ""
    if rueckfrage:
        mail_im_hintergrund(t["konto"], "Rückfrage zu deinem Auftrag",
                            f"Hallo,\n\nwir haben eine kurze Rückfrage zu deinem Auftrag{zu}.\n\n"
                            f"Bitte öffne {kunden_adresse()} → „Support“ und antworte uns – danach geht es direkt weiter.",
                            titel="Kurze Rückfrage zu deinem Auftrag", box=a["datei"] if a else "",
                            box_unter="Antwort unter „Support“" if a else "")
    else:
        mail_im_hintergrund(t["konto"], f"Neue Antwort vom Support (Ticket #{t['id'][:6]})",
                            f"Hallo,\n\nwir haben dir im Support geantwortet.\n\n"
                            f"Öffne {kunden_adresse()} → „Support“, um die Nachricht zu lesen.",
                            titel="Neue Antwort vom Support", box=f"Ticket #{t['id'][:6]}",
                            box_unter=f"zu „{a['datei']}“" if a else TICKET_THEMEN.get(t.get("thema"), ""))


# ---------------------------------------------------------------------------
# E-Mails an Kunden (SMTP-Postfach, Zugangsdaten nur in Admin -> Einstellungen)
# ---------------------------------------------------------------------------

def kunden_adresse() -> str:
    """Wo Kunden OneClick finden (fuer E-Mails): die eingestellte Adresse der Seite, sonst die Adresse, unter der
    gerade gearbeitet wird (z. B. Freigabe im Admin), sonst der Name."""
    b = lade_config().get("basis_url", "").rstrip("/")
    if b.startswith(("https://", "http://")):
        return b
    if has_request_context() and "." in request.host and not request.host.startswith(("127.", "localhost", "[")):
        return request.host_url.rstrip("/")
    return PROGRAMM_NAME


def mail_aktiv() -> bool:
    cfg = lade_config()
    return bool(cfg.get("smtp_host") and cfg.get("smtp_absender"))


MAIL_LOGO = BASE / "web" / "bilder" / "mail-logo.png"
def mail_hinweis() -> str:
    return (f"Diese E-Mail wurde automatisch verschickt. Bitte nicht darauf antworten – schreib uns bei Fragen "
            f"auf {kunden_adresse()} unter „Support“.")


def mail_html(titel: str, text: str, box: str = "", box_unter: str = "", code: bool = False, firma: str = "",
              hinweis: str = "") -> str:
    """Gestaltete HTML-Mail (Tabellen + Inline-Stile, damit Outlook/Gmail/Apple Mail sie gleich zeigen).
    Das Logo kommt als eingebettetes Bild (cid:logo)."""
    e = html.escape
    absaetze = [f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#3b4252">{e(a).replace(chr(10), "<br>")}</p>'
                for a in text.split("\n\n") if a.strip() and not (code and box and box in a and len(a) < 40)]
    box_html = ""
    if box:
        gross = ('font-family:Consolas,Menlo,monospace;font-size:32px;letter-spacing:10px;font-weight:700;color:#0d1424'
                 if code else "font-size:17px;font-weight:700;color:#0d1424;word-break:break-word")
        box_html = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:6px 0 20px">'
                    f'<tr><td style="background:#f5f4f1;border-left:4px solid #e3231b;border-radius:4px;padding:16px 20px;'
                    f'{"text-align:center" if code else ""}"><div style="{gross}">{e(box)}</div>'
                    + (f'<div style="margin-top:6px;font-size:13px;color:#5b6475">{e(box_unter)}</div>' if box_unter else "")
                    + "</td></tr></table>")
    # Das Wichtige (Code, Datei) direkt nach dem ersten Satz zeigen
    stelle = 2 if len(absaetze) > 2 else len(absaetze)
    inhalt = "".join(absaetze[:stelle]) + box_html + "".join(absaetze[stelle:])
    basis = (lade_config().get("basis_url") or "").rstrip("/")
    links = (f' · <a href="{e(basis)}/impressum" style="color:#8b93a5">Impressum</a> · '
             f'<a href="{e(basis)}/datenschutz" style="color:#8b93a5">Datenschutz</a>') if basis.startswith("https://") else ""
    vorschau = e((box + " – " if box else "") + text.split("\n\n")[-1])[:140]
    return f"""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="light"><title>{e(titel)}</title></head>
<body style="margin:0;padding:0;background:#efeeeb;font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{vorschau}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#efeeeb"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:6px;overflow:hidden;box-shadow:0 4px 18px rgba(14,14,15,.08)">
<tr><td style="background:#0e0e0f;padding:22px 28px">
<table role="presentation" cellpadding="0" cellspacing="0"><tr>
<td style="padding-right:12px"><img src="cid:logo" width="40" height="40" alt="" style="display:block;border:0;border-radius:8px"></td>
<td style="font-size:17px;font-weight:800;color:#ffffff;letter-spacing:1px;text-transform:uppercase">OneClick <span style="color:#e3231b">Solutions</span></td>
</tr></table></td></tr>
<tr><td style="height:4px;background:#e3231b;line-height:4px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:30px 28px 14px">
<h1 style="margin:0 0 18px;font-size:22px;line-height:1.3;color:#0d1424">{e(titel)}</h1>
{inhalt}
<p style="margin:4px 0 0;font-size:15px;line-height:1.6;color:#3b4252">Viele Grüße<br><b>{e(firma)}</b></p>
</td></tr>
<tr><td style="padding:18px 28px 24px;border-top:1px solid #e6e9f0;font-size:12px;line-height:1.6;color:#8b93a5">
{e(hinweis or mail_hinweis())}<br>{e(firma)}{links}</td></tr>
</table></td></tr></table></body></html>"""


def mail_senden(an: str, betreff: str, text: str, titel: str = "", box: str = "", box_unter: str = "", code: bool = False,
                hinweis: str = ""):
    """E-Mail verschicken (gestaltete HTML-Fassung mit Logo + reine Textfassung).
    Wirft RuntimeError mit verstaendlicher Meldung."""
    cfg = lade_config()
    if not mail_aktiv():
        raise RuntimeError("E-Mail-Versand ist nicht eingerichtet.")
    absender = cfg["smtp_absender"]
    firma = cfg.get("firmenname") or PROGRAMM_NAME
    m = EmailMessage()
    m["Subject"] = betreff
    m["From"] = formataddr((firma, absender))
    m["To"] = an
    m["Date"] = formatdate(localtime=True)
    m["Message-ID"] = make_msgid(domain=absender.rpartition("@")[2] or None)
    kasten = f"\n\n{box}" + (f"\n{box_unter}" if box_unter else "") if box and not code else ""
    m.set_content(f"{text}{kasten}\n\nViele Grüße\n{firma}\n\n—\n{hinweis or mail_hinweis()}")
    m.add_alternative(mail_html(titel or betreff, text, box, box_unter, code, firma, hinweis), subtype="html")
    if MAIL_LOGO.exists():
        m.get_payload()[1].add_related(MAIL_LOGO.read_bytes(), "image", "png", cid="<logo>")
    port = int(cfg.get("smtp_port") or 587)
    kontext = ssl.create_default_context()
    try:
        if port == 465:
            verbindung = smtplib.SMTP_SSL(cfg["smtp_host"], port, timeout=20, context=kontext)
        else:
            verbindung = smtplib.SMTP(cfg["smtp_host"], port, timeout=20)
        with verbindung as s:
            if port != 465:
                s.starttls(context=kontext)
            if cfg.get("smtp_benutzer"):
                s.login(cfg["smtp_benutzer"], cfg.get("smtp_passwort", ""))
            s.send_message(m)
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("Anmeldung am E-Mail-Postfach fehlgeschlagen – Benutzer/Passwort prüfen "
                           "(bei Gmail ein App-Passwort verwenden).")
    except (smtplib.SMTPException, OSError) as e:
        raise RuntimeError(f"E-Mail konnte nicht gesendet werden: {e}")


def mail_im_hintergrund(an: str, betreff: str, text: str, **gestaltung):
    """Verschicken, ohne die Seite aufzuhalten. Fehler landen nur im Server-Protokoll."""
    if not mail_aktiv() or not KONTO_EMAIL.fullmatch(an or ""):
        return
    def los():
        try:
            mail_senden(an, betreff, text, **gestaltung)
        except RuntimeError as e:
            print(f"E-Mail an Kunde: {e}", file=sys.stderr)
    threading.Thread(target=los, daemon=True).start()


def mail_dienst_text() -> str:
    """Fuer die Datenschutzerklaerung: wer die E-Mails technisch verschickt."""
    host = (lade_config().get("smtp_host") or "").lower()
    if "strato" in host:
        return "STRATO GmbH, Otto-Ostrowski-Straße 7, 10249 Berlin (Auftragsverarbeitung nach Art. 28 DSGVO)"
    if "gmail" in host or "google" in host:
        return ("Google Ireland Limited, Gordon House, Barrow Street, Dublin 4, Irland; dabei können Daten in die USA "
                "übermittelt werden (EU-US Data Privacy Framework)")
    if "ionos" in host or "1und1" in host:
        return "IONOS SE, Elgendorfer Straße 57, 56410 Montabaur"
    return "unseren E-Mail-Anbieter"


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def telegram_api(methode: str, daten: dict, timeout: int = 15):
    token = lade_config().get("telegram_token")
    if not token:
        return None
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{methode}",
        data=json.dumps(daten).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # Benachrichtigung darf den Upload nie blockieren
        print(f"Telegram-Fehler ({methode}): {e}", file=sys.stderr)
        return None


# Datenschutz: Telegram (ausserhalb der EU) bekommt keine personenbezogenen Daten - keinen Dateinamen,
# keine Kontaktangabe, keine Nachricht des Kunden und keine Datei. Details nur im Admin-Bereich.
def telegram_text(a: dict) -> str:
    if a.get("typ") == "anfrage":
        return telegram_text_anfrage(a)
    a = {k: html.escape(v) if isinstance(v, str) else v for k, v in a.items()}
    zeilen = [
        f"🔧 <b>Neuer Auftrag: {html.escape(option_namen()[a['option']])}</b>",
        f"ECU: {a['ecu']}",
        f"Software: {a['software']}",
        (f"Treffer: ⚠️ {ART_TEXT['softwarenummer']}" if a.get("art") == "softwarenummer"
         else f"Treffer: 100 % – {ART_TEXT.get(a['art'], a['art'])}"),
        f"Quelle: {a['quelle'] or '–'}",
    ]
    if zahlung_aktiv() and a.get("preis"):
        zeilen.append(f"Preis: {euro(a['preis'])}")
    if a["status"] == "WARTET" and not lade_config().get("basis_url", "").startswith("https://"):
        zeilen.append("\nDetails im Admin-Bereich.")
    if a["status"] == "FREIGEGEBEN":
        zeilen.append("\n✅ <b>FREIGEGEBEN</b>" + zahlung_zeile(a))
    elif a["status"] == "ABGELEHNT":
        zeilen.append("\n❌ <b>ABGELEHNT</b>" + (f": {a['grund']}" if a.get("grund") else ""))
    return "\n".join(zeilen)


def zahlung_zeile(a: dict) -> str:
    if a.get("bezahlt"):
        return f"\n💶 <b>BEZAHLT</b> ({euro(a.get('betrag') or a.get('preis') or 0)})"
    if zahlung_offen(a):
        return f"\n⏳ Zahlung offen ({euro(a['preis'])})"
    return ""


def telegram_text_anfrage(a: dict) -> str:
    e = lambda x: html.escape(str(x or "–"))
    fz = a.get("fahrzeug") or {}
    fahrzeug = " ".join(x for x in (fz.get("marke"), fz.get("modell"), fz.get("baujahr"), fz.get("motor")) if x)
    zeilen = [f"📩 <b>Neue Anfrage: {e(option_namen()[a['option']])}</b>",
              f"Fahrzeug: {e(fahrzeug)}", f"ECU: {e(ecu_text(a))}", f"Software: {e(a['software'])}"]
    if a["status"] == "WARTET":
        zeilen.append("\nOriginal und alle Angaben im Admin-Bereich. Fertiges File dort hochladen – "
                      "dann bekommt der Kunde es automatisch auf der Seite.")
    elif a["status"] == "FREIGEGEBEN":
        zeilen.append("\n✅ <b>FERTIG – an den Kunden geschickt</b>" + zahlung_zeile(a))
    elif a["status"] == "ABGELEHNT":
        zeilen.append("\n❌ <b>ABGELEHNT</b>" + (f": {e(a['grund'])}" if a.get("grund") else ""))
    return "\n".join(zeilen)


def telegram_knoepfe(a: dict) -> dict:
    zeile = []
    if a["status"] == "WARTET":
        if hat_file(a["id"]):
            zeile.append({"text": "✅ Bestätigen", "callback_data": f"ok:{a['id']}"})
        zeile.append({"text": "❌ Ablehnen", "callback_data": f"nein:{a['id']}"})
    knoepfe = [zeile] if zeile else []
    basis = lade_config().get("basis_url", "")
    if basis.startswith("https://"):
        knoepfe.append([{"text": "Im Admin-Bereich öffnen", "url": f"{basis.rstrip('/')}/auftrag/{a['id']}"}])
    return {"inline_keyboard": knoepfe}


def telegram_melden(auftrag: dict):
    chat = lade_config().get("telegram_chat_id")
    if not chat:
        return
    antwort = telegram_api("sendMessage", {"chat_id": chat, "text": telegram_text(auftrag),
                                           "parse_mode": "HTML", "reply_markup": telegram_knoepfe(auftrag)})
    if antwort and antwort.get("ok"):
        with sperre:
            aktuell = finde_auftrag(auftrag["id"])
            aktuell["tg_nachricht"] = antwort["result"]["message_id"]
            speichere_auftrag(aktuell)


def telegram_aktualisieren(auftrag: dict):
    """Nachricht nach einer Entscheidung anpassen (Knoepfe weg, Ergebnis rein)."""
    chat = lade_config().get("telegram_chat_id")
    if chat and auftrag.get("tg_nachricht"):
        telegram_api("editMessageText", {"chat_id": chat, "message_id": auftrag["tg_nachricht"],
                                         "text": telegram_text(auftrag), "parse_mode": "HTML",
                                         "reply_markup": telegram_knoepfe(auftrag)})


def telegram_schleife():
    """Wartet auf Knopfdruecke in Telegram (Long Polling, kein oeffentlicher Server noetig).
    Darf nie aufhoeren: jeder Fehler wird gemeldet, danach geht es weiter."""
    offset = [None]
    while True:
        try:
            telegram_runde(offset)
        except Exception as e:
            print(f"Telegram-Schleife: {e!r}", file=sys.stderr)
            time.sleep(5)


def telegram_runde(offset: list):
    """Ein Abruf bei Telegram und alle Knopfdruecke darin verarbeiten."""
    cfg = lade_config()
    antwort = telegram_api("getUpdates", {"timeout": 30, "offset": offset[0],
                                          "allowed_updates": ["callback_query", "message"]}, timeout=40)
    if not antwort or not antwort.get("ok"):
        time.sleep(5)
        return
    for update in antwort["result"]:
        offset[0] = update["update_id"] + 1   # vorher setzen: ein kaputtes Update wird nicht endlos wiederholt
        nachricht = update.get("message")
        if nachricht:
            chat = nachricht.get("chat", {})
            telegram_chats[str(chat.get("id"))] = chat.get("title") or chat.get("first_name") or "?"
            if not cfg.get("telegram_chat_id"):
                telegram_api("sendMessage", {"chat_id": chat.get("id"),
                                             "text": "Hallo! Im Admin-Bereich unter Einstellungen kannst du diesen Chat jetzt übernehmen."})
            continue
        cb = update.get("callback_query")
        if not cb:
            continue
        # Nur Knopfdruecke aus dem eingestellten Chat zaehlen
        if str(cb.get("message", {}).get("chat", {}).get("id")) != str(cfg.get("telegram_chat_id")):
            telegram_api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Nicht erlaubt."})
            continue
        aktion, _, aid = cb.get("data", "").partition(":")
        wer = "Telegram: " + cb.get("from", {}).get("first_name", "?")
        text = entscheide(aid, aktion == "ok", wer=wer) if aktion in ("ok", "nein") else "Unbekannt."
        telegram_api("answerCallbackQuery", {"callback_query_id": cb["id"], "text": text})


def benachrichtigen(auftrag: dict):
    telegram_melden(auftrag)


# ---------------------------------------------------------------------------
# Login / Sicherheit
# ---------------------------------------------------------------------------

# Download-Links im Admin tragen ein signiertes, zeitlich begrenztes Zeichen (?dl=...). Grund: Die Mac-Admin-App
# (pywebview/WebKit) laedt Downloads ein zweites Mal ueber macOS herunter - OHNE das Anmelde-Cookie. Ohne Zeichen
# landete dann die Anmeldeseite statt des Files auf dem Mac. Das Zeichen gilt nur fuer genau diesen Pfad und nur GET.
DOWNLOAD_ENDPUNKTE = {"original", "download", "admin_ticket_datei", "sortieren_datei", "archiv_backup", "eigenes_file_ergebnis",
                      "archiv_original", "archiv_mappack"}
DOWNLOAD_GUELTIG = 6 * 3600


def _download_signatur(pfad: str, ablauf: int) -> str:
    return hmac.new(app.secret_key.encode(), f"download|{pfad}|{ablauf}".encode(), hashlib.sha256).hexdigest()[:40]


def download_url(endpunkt: str, **werte) -> str:
    pfad = url_for(endpunkt, **werte)
    ablauf = int(time.time()) + DOWNLOAD_GUELTIG
    return f"{pfad}?dl={ablauf}.{_download_signatur(pfad, ablauf)}"


def download_erlaubt() -> bool:
    """Admin-Download ohne Sitzung, wenn der Link ein gueltiges Zeichen fuer genau diesen Pfad hat."""
    if request.method != "GET" or request.endpoint not in DOWNLOAD_ENDPUNKTE:
        return False
    ablauf, _, sig = request.args.get("dl", "").partition(".")
    if not ablauf.isdigit() or int(ablauf) < time.time():
        return False
    return hmac.compare_digest(sig, _download_signatur(request.path, int(ablauf)))


def admin_noetig(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("admin") and not download_erlaubt():
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


def zu_viele(art: str, limit: int, sekunden: int) -> bool:
    jetzt = time.time()
    schluessel = (art, request.remote_addr or "?")
    liste = [t for t in versuche.get(schluessel, []) if jetzt - t < sekunden]
    versuche[schluessel] = liste
    return len(liste) >= limit


def merken(art: str):
    if len(versuche) > 10000:   # Speicher begrenzen
        versuche.clear()
    versuche.setdefault((art, request.remote_addr or "?"), []).append(time.time())


# Mac-Admin-App: "angemeldet bleiben" (30 Tage). Nach vollstaendiger Anmeldung (Passwort + Code)
# bekommt die App einen zufaelligen Geraeteschluessel; der Server speichert nur dessen Hash.
GERAET_COOKIE = "oc_geraet"
GERAET_TAGE = 30


def geraet_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def aktive_geraete(b: dict) -> list:
    jetzt = time.time()
    return [g for g in b.get("geraete", []) if g.get("bis", 0) > jetzt]


def geraet_merken(antwort, name: str, gewuenscht: bool = False):
    """Schluessel ausstellen, damit das Geraet beim naechsten Start angemeldet ist: in der Mac-Admin-App immer,
    sonst nur, wenn beim Anmelden "angemeldet bleiben" angehakt war (z. B. die Admin-App auf dem iPhone)."""
    if not (ist_admin_app() or gewuenscht):
        return antwort
    benutzer = lade_benutzer()
    b = benutzer.get(name)
    if not b:
        return antwort
    token = secrets.token_urlsafe(32)
    jetzt = time.time()
    b["geraete"] = aktive_geraete(b)[-9:] + [{"hash": geraet_hash(token), "seit": jetzt, "bis": jetzt + GERAET_TAGE * 86400,
                                              "app": ist_admin_app()}]   # Schluessel der Mac-App gilt nur in der Mac-App
    json_speichern(BENUTZER_DATEI, benutzer)
    antwort.set_cookie(GERAET_COOKIE, f"{name}:{token}", max_age=GERAET_TAGE * 86400, httponly=True, samesite="Lax",
                       secure=bool(app.config.get("SESSION_COOKIE_SECURE")), path="/")
    return antwort


def geraet_vergessen():
    """Schluessel dieses Geraets ungueltig machen (beim Abmelden)."""
    name, _, token = request.cookies.get(GERAET_COOKIE, "").rpartition(":")
    if not name or not token:
        return
    benutzer = lade_benutzer()
    b = benutzer.get(name)
    if b and b.get("geraete"):
        h = geraet_hash(token)
        b["geraete"] = [g for g in aktive_geraete(b) if not hmac.compare_digest(g["hash"], h)]
        json_speichern(BENUTZER_DATEI, benutzer)


@app.after_request
def sicherheits_header(antwort):
    if request.path.startswith(("/admin", "/login", "/api/", "/auftrag/", "/download/", "/logout")):
        antwort.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    if request.path.startswith(("/admin", "/api/konto")):   # nie eine alte Kundenliste/Anmeldung aus dem Zwischenspeicher zeigen
        antwort.headers.setdefault("Cache-Control", "no-store")
    antwort.headers.setdefault("X-Content-Type-Options", "nosniff")
    antwort.headers.setdefault("X-Frame-Options", "DENY")
    antwort.headers.setdefault("Referrer-Policy", "same-origin")
    return antwort


@app.before_request
def upload_limit():
    if (request.path in ("/admin/archiv/import", "/admin/archiv/neu") or request.path.startswith("/admin/ticket/")) and session.get("admin"):
        request.max_content_length = 4 * 1024 * 1024 * 1024


@app.before_request
def csrf_pruefen():
    if request.path.startswith("/api/") or request.path == "/stripe/webhook":
        return  # API: keine Cookies (Zugriff ueber die geheime Auftragsnummer); Stripe signiert selbst
    session.setdefault("csrf", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        abort(400)


# ---------------------------------------------------------------------------
# Seiten fuer Kunden
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Zwei-Faktor-Anmeldung (Authenticator-App, TOTP nach RFC 6238)
# ---------------------------------------------------------------------------

def totp_code(geheim: str, zaehler: int) -> str:
    schluessel = base64.b32decode(geheim + "=" * (-len(geheim) % 8))
    h = hmac.new(schluessel, struct.pack(">Q", zaehler), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def totp_pruefen(geheim: str, code: str, zuletzt: int = 0, jetzt: float = None):
    """Zaehlerstand bei richtigem Code (+/- 30 Sekunden Toleranz), sonst None. Ein Code gilt nur einmal."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6 or not geheim:
        return None
    basis = int((time.time() if jetzt is None else jetzt) // 30)
    for z in (basis - 1, basis, basis + 1):
        if z > zuletzt and hmac.compare_digest(totp_code(geheim, z), code):
            return z
    return None


def ersatz_hash(code: str) -> str:
    return hashlib.sha256(re.sub(r"[^0-9a-z]", "", (code or "").lower()).encode()).hexdigest()


def ersatz_neu() -> list:
    return [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(8)]


def zweiter_faktor_ok(b: dict, code: str) -> bool:
    """Code aus der App oder ein Ersatzcode (wird dabei verbraucht). Speichert den Benutzer bei Erfolg."""
    z = totp_pruefen(b.get("totp", ""), code, int(b.get("totp_zuletzt", 0)))
    if z is not None:
        b["totp_zuletzt"] = z
        return True
    h = ersatz_hash(code)
    if len(re.sub(r"[^0-9a-z]", "", (code or "").lower())) == 8 and h in b.get("ersatz", []):
        b["ersatz"].remove(h)
        return True
    return False


def qr_svg(text: str):
    try:
        import segno
    except ImportError:   # ohne Paket: Schluessel zum Abtippen reicht auch
        return None
    puffer = io.BytesIO()
    segno.make(text, error="m").save(puffer, kind="svg", scale=6, border=2, dark="#0d0f14", light="#ffffff", xmldecl=False)
    return puffer.getvalue().decode()


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if zu_viele("login", 5, 15 * 60):
            flash("Zu viele Fehlversuche. Bitte 15 Minuten warten.")
            return render_template("login.html")
        name = request.form.get("name", "").strip()
        b = lade_benutzer().get(name)
        merken_wunsch = request.form.get("merken") == "1"   # "Auf diesem Geraet angemeldet bleiben"
        if b and b.get("rolle") == "admin" and check_password_hash(b["pw"], request.form.get("pw", "")):
            session.clear()
            session["csrf"] = secrets.token_hex(16)
            if b.get("totp"):   # Zwei-Faktor: erst noch der Code aus der App
                session["zfa_name"], session["zfa_seit"], session["zfa_merken"] = name, time.time(), merken_wunsch
                return redirect(url_for("login_code"))
            session["benutzer"], session["admin"] = name, True
            return geraet_merken(redirect(url_for("admin")), name, merken_wunsch)
        merken("login")
        flash("Benutzername oder Passwort falsch.")
    return render_template("login.html")


@app.route("/login/code", methods=["GET", "POST"])
def login_code():
    name = session.get("zfa_name")
    if not name or time.time() - session.get("zfa_seit", 0) > 300:   # 5 Minuten nach dem Passwort
        session.pop("zfa_name", None)
        flash("Bitte erneut anmelden.")
        return redirect(url_for("login"))
    if request.method == "POST":
        if zu_viele("login_code", 5, 15 * 60):
            flash("Zu viele falsche Codes. Bitte 15 Minuten warten.")
            return render_template("login_code.html")
        benutzer = lade_benutzer()
        b = benutzer.get(name)
        if b and b.get("totp") and zweiter_faktor_ok(b, request.form.get("code", "")):
            json_speichern(BENUTZER_DATEI, benutzer)
            merken_wunsch = bool(session.get("zfa_merken"))
            session.clear()
            session["benutzer"], session["admin"] = name, True
            session["csrf"] = secrets.token_hex(16)
            if not b.get("ersatz"):
                flash("Hinweis: Du hast keine Ersatzcodes mehr – bitte unter Einstellungen neue erzeugen.")
            return geraet_merken(redirect(url_for("admin")), name, merken_wunsch)
        merken("login_code")
        flash("Code falsch oder abgelaufen.")
    return render_template("login_code.html")


@app.route("/impressum")
def impressum():
    return rechtsseite("impressum")


def rechtstext(art: str) -> str:
    """Eigener Text aus den Einstellungen, sonst der mitgelieferte Standardtext."""
    eigen = (lade_config().get(art) or "").strip()
    if eigen:
        return eigen
    pfad = RECHTSTEXTE / f"{art}.txt"
    text = pfad.read_text(encoding="utf-8") if pfad.exists() else ""
    tage = int(lade_config().get("aufbewahrung_tage", 90) or 0)
    return text.replace("{AUFBEWAHRUNG}", f"nach {tage} Tagen" if tage else "nicht").replace("{MAILDIENST}", mail_dienst_text())


def rechtsseite(art: str):
    return render_template("text.html", titel=RECHTLICHES[art], text=rechtstext(art))


@app.route("/datenschutz")
def datenschutz():
    return rechtsseite("datenschutz")


@app.route("/agb")
def agb():
    return rechtsseite("agb")


@app.route("/widerruf")
def widerruf():
    return rechtsseite("widerruf")


@app.route("/haftung")
def haftung():
    return rechtsseite("haftung")


@app.template_filter("rechtstext")
def rechtstext_html(text: str):
    """Einfache Formatierung: Zeilen mit '## ' werden Ueberschriften, Links werden klickbar."""
    from markupsafe import Markup, escape
    teile = []
    for zeile in (text or "").split("\n"):
        if zeile.startswith("## "):
            teile.append(f"<h3>{escape(zeile[3:].strip())}</h3>")
        else:
            z = str(escape(zeile))
            z = re.sub(r"(https?://[^\s<]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', z)
            teile.append(z + "\n")
    return Markup("".join(teile))


@app.route("/logout")
def logout():
    geraet_vergessen()
    session.pop("benutzer", None)
    session.pop("admin", None)
    antwort = redirect(url_for("login"))
    antwort.delete_cookie(GERAET_COOKIE, path="/")
    return antwort


@app.route("/fonts/<name>")
def schrift(name):
    """Schriften liegen auf dem eigenen Server (keine Verbindung zu Google & Co. - DSGVO)."""
    if not re.fullmatch(r"[a-z0-9-]+\.woff2?", name) or not (BASE / "web" / "fonts" / name).is_file():
        abort(404)
    art = "font/woff2" if name.endswith(".woff2") else "font/woff"
    antwort = send_file(BASE / "web" / "fonts" / name, mimetype=art, max_age=31536000)
    antwort.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return antwort


PROGRAMM_UA = "OneClickProgramm/"   # Kennung, mit der sich das Windows-Programm meldet
PROGRAMM_NAME = "OneClick Solutions"
PROGRAMM_DOWNLOAD = "https://github.com/Kgh56/oneclick-tuning/releases/download/programm/OneClick-Solutions.exe"
PROGRAMM_DOWNLOAD_MAC = "https://github.com/Kgh56/oneclick-tuning/releases/download/programm/OneClick-Solutions-Mac.zip"


def ist_programm() -> bool:
    return PROGRAMM_UA in request.headers.get("User-Agent", "")


ADMIN_APP_UA = "OneClickAdmin/"   # Mac-App "OneClick Admin" (nur fuer den Betreiber): eigenes Design


def ist_admin_app() -> bool:
    return ADMIN_APP_UA in request.headers.get("User-Agent", "")


WEB_APP_KOPF = "X-OneClick-App"   # die Kundenseite im Browser (PC, Mac, iPhone ...) schickt diesen Kopf bei jeder Anfrage


def ist_web_app() -> bool:
    return request.headers.get(WEB_APP_KOPF) == "web"


@app.before_request
def nur_ueber_programm():
    """Die Kunden-Schnittstelle (/api/...) beantwortet nur die Kundenseite (im Browser oder als App auf dem iPhone)
    und die frueher installierten Programme (Windows/Mac) - keine fremden Abfragen."""
    if (request.path.startswith("/api/") and not ist_programm() and not ist_web_app() and not session.get("admin")
            and not download_erlaubt()):
        return jsonify(fehler=f"Bitte {PROGRAMM_NAME} im Browser öffnen."), 403


@app.before_request
def geraet_anmelden():
    """Gemerktes Geraet (Mac-Admin-App oder iPhone mit "angemeldet bleiben"): ohne erneute Eingabe angemeldet.
    Den Schluessel gibt es nur nach vollstaendiger Anmeldung (Passwort + Code) - in der Mac-App immer, sonst nur auf Wunsch."""
    if session.get("admin") or not request.cookies.get(GERAET_COOKIE):
        return
    if zu_viele("geraet", 10, 15 * 60):
        return
    name, _, token = request.cookies.get(GERAET_COOKIE, "").rpartition(":")
    b = lade_benutzer().get(name) if name and token else None
    if b and b.get("rolle") == "admin":
        h = geraet_hash(token)
        # aeltere Eintraege ohne "app" stammen alle aus der Mac-App
        if any(hmac.compare_digest(g["hash"], h) and (ist_admin_app() or not g.get("app", True)) for g in aktive_geraete(b)):
            session.clear()
            session["benutzer"], session["admin"] = name, True
            session["csrf"] = secrets.token_hex(16)
            return
    merken("geraet")


@app.route("/favicon.svg")
def favicon_svg():
    """Logo als SVG (fuer die Admin-App) - dasselbe wie im Tab-Symbol."""
    m = re.search(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", TEMPLATES["basis.html"])
    antwort = app.response_class(base64.b64decode(m.group(1)), mimetype="image/svg+xml")
    antwort.headers["Cache-Control"] = "public, max-age=86400"
    return antwort


@app.route("/favicon.ico")
def favicon():
    """OneClick-Logo (rot) fuer Browser, die das Symbol selbst abfragen."""
    antwort = send_file(BASE / "web" / "favicon.ico", mimetype="image/x-icon", max_age=86400)
    antwort.headers["Cache-Control"] = "public, max-age=86400"
    return antwort


@app.route("/bilder/<name>")
def bild(name):
    if not re.fullmatch(r"[a-z0-9-]+\.(webp|png)", name) or not (BASE / "web" / "bilder" / name).is_file():
        abort(404)
    return send_file(BASE / "web" / "bilder" / name, mimetype="image/png" if name.endswith(".png") else "image/webp", max_age=86400)


# Fragen der Werbeseite: sichtbar als FAQ und gleichzeitig als strukturierte Daten fuer Google und KI-Antwortdienste
WERBE_FAQ = [
    ("Was kostet OneClick Solutions?", "Nichts. Du bezahlst nur die Files, die du bestellst – zu festen Preisen, ohne Abo und ohne Credits. "
     "Alle Preise siehst du vorher im Reiter „Preise“, immer aktuell."),
    ("Wie lange dauert es, bis ich mein File habe?", "Liegt dein File schon in unserem Archiv, lädst du es direkt nach der Zahlung herunter – rund um die Uhr. "
     "Bei einer Anfrage erstellen wir das File individuell – sobald es fertig ist, bekommst du Bescheid und eine E-Mail."),
    ("Wie bezahle ich?", "Sicher über Stripe direkt bei OneClick – mit Karte, Apple Pay, PayPal und mehr. Die Rechnung kommt per E-Mail."),
    ("Brauche ich ein Konto?", "Ja, einmal kurz registrieren – mit E-Mail-Adresse und Passwort. "
     "Dein Gerät merkt sich die Anmeldung, und deine Aufträge und Tickets findest du auf jedem PC, Mac oder iPhone wieder. "
     "Passwort vergessen? Im Anmeldefenster auf „Passwort vergessen?“ klicken – du bekommst einen Code per E-Mail."),
    ("Gibt es OneClick Solutions auf Englisch?", "Ja. OneClick Solutions gibt es auf Deutsch und Englisch – oben mit einem Klick "
     "auf DE oder EN umschalten."),
    ("Für welche Steuergeräte gibt es Files?", "Für alles, was in unserem Archiv liegt – OneClick zeigt es dir sofort nach dem Laden. "
     "Ist nichts dabei, stellst du eine Anfrage und wir erstellen dein File."),
    ("Brauche ich ein eigenes Flash-Tool?", "Ja. Du liest das Original selbst aus und spielst das fertige File mit deinem eigenen "
     "Flash-Tool auf. Die Checksumme korrigiert dein Flash-Tool beim Schreiben."),
    ("Was mache ich, wenn es ein Problem mit dem File gibt?", "Öffne unter „Support“ ein Ticket oder klick am Auftrag auf „Problem?“. "
     "Häng Fehlercodes, Logs oder Screenshots an – wir antworten dort und schicken dir ein angepasstes File direkt in den Chat."),
    ("Bekomme ich Launch Control, Antilag oder Mapswitch?", "Ja, für VAG: 2-Step / Launch Control, Antilag und No-Lift-Shift "
     "für Bosch ME7 sowie Mapswitch für VAG. Öffne unter „Support“ ein Ticket mit dem Thema „Sonderfunktion“, "
     "nenn Fahrzeug und gewünschte Funktion und häng dein Original-File an – wir melden uns mit Preis und Umsetzung. "
     "Die Funktionen sind für den Motorsport gedacht, nicht für den öffentlichen Straßenverkehr."),
    ("Muss ich etwas installieren? Geht es auch auf dem iPhone?", "Nein, du musst nichts installieren: OneClick Solutions läuft direkt im Browser – "
     "auf Windows-PCs, Macs, iPhone, iPad und Android. Auf dem iPhone kannst du OneClick in Safari über „Teilen → Zum Home-Bildschirm“ "
     "als App mit eigenem Symbol ablegen."),
    ("Wer steckt hinter OneClick Solutions?", "GH-MAPPING, ein Chiptuning-Fileservice aus Dierdorf (Rheinland-Pfalz). "
     "Alle Files im Archiv werden in einer lizenzierten WinOLS-5-Umgebung erstellt und geprüft."),
]


def werbe_daten() -> str:
    """Strukturierte Daten (schema.org) der Werbeseite als JSON-LD."""
    b = basis_adresse()
    daten = {"@context": "https://schema.org", "@graph": [
        {"@type": "Organization", "@id": "https://gh-mapping.de/#business", "name": "GH-MAPPING", "url": "https://gh-mapping.de/",
         "email": "chiptuning2002@gmail.com", "telephone": "+49 155 68540674",
         "address": {"@type": "PostalAddress", "streetAddress": "Hachenburgerstraße 3", "postalCode": "56269",
                     "addressLocality": "Dierdorf", "addressCountry": "DE"}},
        {"@type": "WebSite", "@id": b + "/#website", "url": b + "/", "name": PROGRAMM_NAME, "inLanguage": "de-DE",
         "publisher": {"@id": "https://gh-mapping.de/#business"}},
        {"@type": "WebApplication", "@id": b + "/#programm", "name": PROGRAMM_NAME, "url": b + "/",
         "applicationCategory": "BusinessApplication", "operatingSystem": "Webbrowser (Windows, macOS, iOS, Android)",
         "browserRequirements": "Aktueller Browser (Chrome, Edge, Safari, Firefox)",
         "description": "Chiptuning-Files im Browser bestellen: Original laden, Steuergerät und Software werden erkannt, "
                        "Lösung wählen, sicher über Stripe bezahlen und das File sofort herunterladen. Kein Abo, nichts zu installieren.",
         "screenshot": [b + "/bilder/programm-auswahl.webp?v=3", b + "/bilder/programm-auftraege.webp?v=3", b + "/bilder/programm-support.webp?v=3"],
         "featureList": ["Automatische Erkennung von Steuergerät und Software", "Sofort-Kauf von Files aus dem Archiv",
                         "Anfrage, wenn noch kein File vorhanden ist", "Support-Tickets mit Datei-Anhängen", "Als App auf dem iPhone-Home-Bildschirm",
                         "Kundenkonto mit E-Mail – Aufträge und Tickets auf jedem Gerät", "E-Mail-Benachrichtigung, wenn das File fertig ist",
                         "Live-Preisliste", "Deutsch und Englisch"],
         "inLanguage": ["de", "en"],
         "offers": {"@type": "Offer", "price": "0", "priceCurrency": "EUR"},
         "publisher": {"@id": "https://gh-mapping.de/#business"}},
        {"@type": "HowTo", "name": "Chiptuning-File mit OneClick Solutions bestellen", "step": [
            {"@type": "HowToStep", "position": 1, "name": "Seite öffnen", "text": "OneClick Solutions im Browser öffnen und einmal mit E-Mail registrieren."},
            {"@type": "HowToStep", "position": 2, "name": "Original laden", "text": "Das ausgelesene Original-File hineinziehen oder auswählen."},
            {"@type": "HowToStep", "position": 3, "name": "Lösung wählen", "text": "Eine oder mehrere Lösungen anschalten und auf „Jetzt kaufen“ klicken."},
            {"@type": "HowToStep", "position": 4, "name": "Bezahlen und laden", "text": "Über Stripe bezahlen und das File sofort herunterladen."}]},
        {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
                                            for q, a in WERBE_FAQ]}]}
    return json.dumps(daten, ensure_ascii=False).replace("</", "<\\/")


@app.route("/info")
def programm_seite():
    """Infoseite: was OneClick Solutions ist und wie es geht (fuer Neugierige und Suchmaschinen). Angemeldet wird auf der Startseite."""
    cfg = lade_config()
    return render_template("werbung.html", firma=PROGRAMM_NAME, jahr=datetime.now().year,
                           whatsapp=re.sub(r"[^0-9]", "", cfg.get("support_whatsapp", STANDARD_WHATSAPP) or ""),
                           faq=WERBE_FAQ, jsonld=werbe_daten(), basis=basis_adresse())


@app.route("/programm")
def programm_alt():
    """Alte Adresse der Werbeseite."""
    return redirect(url_for("programm_seite"), code=301)


@app.route("/robots.txt")
def robots_txt():
    text = f"""User-agent: *
Allow: /
Disallow: /admin
Disallow: /login
Disallow: /api/
Disallow: /auftrag/
Disallow: /download/

# KI-Suchmaschinen und Antwort-Dienste ausdruecklich erlaubt (gleiche Regeln)
User-agent: GPTBot
User-agent: OAI-SearchBot
User-agent: ChatGPT-User
User-agent: ClaudeBot
User-agent: Claude-SearchBot
User-agent: PerplexityBot
User-agent: Google-Extended
Allow: /
Disallow: /admin
Disallow: /login
Disallow: /api/
Disallow: /auftrag/
Disallow: /download/

Sitemap: {basis_adresse()}/sitemap.xml
"""
    return app.response_class(text, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    b = basis_adresse()
    seiten = [("/", "1.0"), ("/info", "0.8")] + [(f"/{n}", "0.3") for n in RECHTLICHES]
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "".join(f"  <url><loc>{b}{u}</loc><priority>{pr}</priority></url>\n" for u, pr in seiten) + "</urlset>\n")
    return app.response_class(xml, mimetype="application/xml")


@app.route("/llms.txt")
def llms_txt():
    b = basis_adresse()
    text = (f"# {PROGRAMM_NAME}\n\n> {PROGRAMM_NAME} ist das Online-Portal des Chiptuning-Fileservice GH-MAPPING aus Dierdorf (Deutschland) "
            "im Browser (PC, Mac, iPhone, Android; auf dem iPhone auch als App vom Home-Bildschirm). Kunden laden ihr ausgelesenes Original-File, "
            "OneClick erkennt Steuergerät und Software und zeigt die "
            "verfügbaren Lösungen. Files aus dem Archiv werden sofort gekauft (Stripe) und heruntergeladen; gibt es noch nichts, stellt der "
            "Kunde eine Anfrage. Kein Abo, keine Credits. Die Files werden in einer lizenzierten WinOLS-5-Umgebung erstellt.\n\n"
            "## Funktionen\n- Kundenkonto mit E-Mail und Passwort: Aufträge und Tickets auf jedem Gerät, Passwort zurücksetzen per E-Mail-Code.\n"
            "- E-Mail-Benachrichtigung, wenn ein angefragtes File fertig ist oder der Support antwortet.\n"
            "- Reiter „Preise“ mit der aktuellen Preisliste (live).\n- Auf Deutsch und Englisch.\n"
            "- Support-Tickets mit Datei-Anhängen.\n- Nichts zu installieren; auf dem iPhone als App über „Teilen → Zum Home-Bildschirm“.\n\n"
            f"## Links\n- Anmeldung und Kundenbereich: {b}/\n- Infos: {b}/info\n"
            "- Fileservice-Website: https://gh-mapping.de/\n- Kontakt: chiptuning2002@gmail.com, WhatsApp +49 155 68540674\n\n"
            "## Häufige Fragen\n" + "".join(f"\n### {q}\n{a}\n" for q, a in WERBE_FAQ))
    return app.response_class(text, mimetype="text/plain")


def kundenseite():
    seite = KUNDENSEITE.read_text(encoding="utf-8")
    antwort = app.response_class(seite, mimetype="text/html")
    antwort.headers["Cache-Control"] = "no-cache"   # nach einem Update sofort die neue Seite
    return antwort


@app.route("/")
def start():
    """Kundenseite im Browser (PC, Mac, iPhone, Android): Anmelden, Original hochladen, Loesungen waehlen, Anfragen,
    Herunterladen (alles ueber /api/...). Dieselbe Seite laden auch die frueher installierten Programme."""
    if ist_admin_app():
        return redirect(url_for("admin"))   # Admin-App startet direkt im Admin (bzw. Login)
    return kundenseite()


@app.route("/app")
def web_app():
    """Alte bzw. kurze Adresse der App - die Kundenseite liegt direkt auf der Startseite."""
    return redirect(url_for("start", **request.args))


# Apps fuer den Home-Bildschirm (iPhone/Android): Kundenseite und Admin, jeweils mit eigenem Symbol
WEB_APPS = {"app": {"name": PROGRAMM_NAME, "kurz": "OneClick", "start": "/"},
            "admin": {"name": "OneClick Admin", "kurz": "OC Admin", "start": "/admin"}}


@app.route("/<art>.webmanifest")
def web_manifest(art):
    w = WEB_APPS.get(art)
    if not w:
        abort(404)
    symbole = [{"src": f"/icons/{art}-{g}.png?v=3", "sizes": f"{g}x{g}", "type": "image/png"} for g in (192, 512)]
    symbole.append({"src": f"/icons/{art}-512.png?v=3", "sizes": "512x512", "type": "image/png", "purpose": "maskable"})
    daten = {"id": w["start"], "name": w["name"], "short_name": w["kurz"], "start_url": w["start"], "scope": "/",
             "display": "standalone", "background_color": "#0e0e0f", "theme_color": "#0e0e0f", "lang": "de", "icons": symbole}
    antwort = app.response_class(json.dumps(daten, ensure_ascii=False), mimetype="application/manifest+json")
    antwort.headers["Cache-Control"] = "public, max-age=3600"
    return antwort


@app.route("/icons/<name>")
def app_symbol(name):
    if not re.fullmatch(r"(app|admin)-(180|192|512)\.png", name) or not (BASE / "web" / "icons" / name).is_file():
        abort(404)
    return send_file(BASE / "web" / "icons" / name, mimetype="image/png", max_age=86400)


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_symbol():
    """Fragt das iPhone von selbst ab (Symbol fuer den Home-Bildschirm)."""
    return app_symbol("app-180.png")


class Abgelehnt(Exception):
    """Fehler mit einer Meldung fuer den Kunden (Admin: flash, Kundenseite: JSON)."""


class KeineLoesung(Abgelehnt):
    """Nichts Passendes im Archiv. Das Original ist trotzdem gespeichert (Entwurf), damit der Kunde
    dazu eine Anfrage stellen kann."""
    def __init__(self, text: str, auftrag: dict):
        super().__init__(text)
        self.auftrag = auftrag


def entwurf_anlegen(daten: bytes, dateiname: str, konto: str = "") -> dict:
    """Schritt 1: Original pruefen, 100-%-Treffer suchen, Entwurf mit den verfuegbaren Loesungen anlegen."""
    if zu_viele("upload", 30, 3600):
        raise Abgelehnt("Zu viele Uploads in kurzer Zeit. Bitte später nochmal versuchen.")
    merken("upload")
    if len(daten) < 1024:
        raise Abgelehnt("Die Datei ist zu klein für ein ECU-File.")
    if oneclick.abgas_datei(PurePosixPath(str(dateiname or "").replace("\\", "/")).name):
        raise Abgelehnt("Laut Dateiname ist in diesem File die Abgasreinigung abgeschaltet (z. B. DPF, AGR, AdBlue). "
                        "Solche Files bearbeiten wir nicht. Bitte das unveränderte Original laden.")

    info, loesungen = oneclick.finde_loesungen(daten, bool(lade_config().get("nur_identisch")))
    ecu_liste, vom_archiv = info["ecu"], False
    if not ecu_liste and loesungen:
        # Selbst nicht erkannt, aber ein Archiv-Fahrzeug passt (identisch oder an allen Tuning-Stellen Byte fuer Byte):
        # dann ist es dasselbe Steuergeraet -> den Namen aus dem Archiv uebernehmen (auch von Hand eingetragene)
        index = {e["name"]: e for e in oneclick.lade_index()["eintraege"]}
        ecu_liste = next((index[l["quelle"]]["ecu"] for l in loesungen.values() if (index.get(l["quelle"]) or {}).get("ecu")), [])
        vom_archiv = bool(ecu_liste)
    ecu = ", ".join(ecu_liste) or "?"
    software = ", ".join(oneclick.software_nummern(info)) or "?"
    aid = uuid.uuid4().hex
    ordner = AUFTRAEGE / aid
    ordner.mkdir(parents=True)
    (ordner / "ori.bin").write_bytes(daten)
    for opt, l in loesungen.items():
        (ordner / f"loesung_{opt}.bin").write_bytes(l["daten"])
    auftrag = {
        "id": aid,
        "kunde": "–",
        "konto": konto,
        "datei": Path(dateiname).name or "datei.bin",
        "option": None,
        "status": "ENTWURF",
        "angebot": {opt: {"quelle": l["quelle"], "art": l["art"]}
                    for opt, l in sorted(loesungen.items(), key=lambda t: oneclick.reihen_index(t[0]))},
        "ecu": ecu,
        "software": software,
        "zeit": datetime.now().isoformat(timespec="seconds"),
    }
    if info.get("ecu_gemerkt") or vom_archiv:
        auftrag["ecu_gemerkt"] = True   # von Hand zugeordnet bzw. vom Archiv uebernommen (kann im Admin geaendert werden)
    speichere_auftrag(auftrag)
    if not loesungen:
        raise KeineLoesung(f"Für dieses File haben wir leider noch keine Lösung (ECU: {ecu}, Software: {software}). "
                           "Stell uns einfach eine Anfrage – wir machen dir das File.", auftrag)
    return auftrag


def ecu_kunde_pruefen(text) -> str:
    """Steuergeraet, das der Kunde selbst angibt (nur wenn es im File nicht erkannt wurde)."""
    text = re.sub(r"[^A-Za-z0-9 ._+/-]", "", " ".join(str(text or "").split()))[:40].strip()
    return text


def ecu_text(a: dict) -> str:
    """ECU fuer Anzeige/Telegram: erkannt, sonst die Angabe des Kunden (gekennzeichnet)."""
    if a.get("ecu") in (None, "", "?") and a.get("ecu_kunde"):
        return f"{a['ecu_kunde']} (vom Kunden angegeben)"
    return a.get("ecu") or "?"


ALLEIN_ANFRAGEN = (oneclick.ORIGINAL, oneclick.MAPPACK)   # gibt es nur allein, nicht zusammen mit Tuning-Loesungen


def anfrage_abschicken(aid: str, fahrzeug: dict, wunsch: list, nachricht: str, kontakt: str, ecu_kunde: str = "",
                       pkw: bool = False) -> dict:
    """Ticket: Kunde bittet um ein File, das es im Archiv noch nicht gibt. Das Original liegt schon auf
    dem Server (vom Pruefen). Der Admin laedt spaeter das fertige File hoch oder lehnt ab."""
    fz = {}
    for feld, titel, pflicht in FAHRZEUG_FELDER:
        wert = " ".join(str(fahrzeug.get(feld) or "").split())[:80]
        if pflicht and not wert:
            raise Abgelehnt(f"Bitte „{titel}“ angeben.")
        fz[feld] = wert
    erlaubt = [*oneclick.optionen(), *ALLEIN_ANFRAGEN]   # auch Original (Back 2 Stock) und Map Pack
    wunsch = [o for o in erlaubt if o in wunsch]   # Reihenfolge wie im Archiv, nur bekannte Loesungen
    if not wunsch:
        raise Abgelehnt("Bitte mindestens eine gewünschte Lösung auswählen.")
    for allein in ALLEIN_ANFRAGEN:
        if allein in wunsch and len(wunsch) > 1:
            raise Abgelehnt(f"„{option_namen()[allein]}“ bitte allein anfragen – zusammen mit Tuning-Lösungen geht es nicht.")
    if oneclick.MAPPACK in wunsch and pkw is not True:
        raise Abgelehnt("Map Packs gibt es nur für Autos (PKW). Bitte bestätige, dass dein Fahrzeug ein Auto ist.")
    with sperre:
        auftrag = finde_auftrag(aid)
        if auftrag is None:
            raise Abgelehnt("Das File ist nicht mehr auf dem Server. Bitte nochmal hochladen.")
        if auftrag["status"] != "ENTWURF":
            return auftrag   # schon abgeschickt (z. B. Doppelklick)
        if oneclick.MAPPACK in wunsch and ist_getunt(auftrag):
            raise Abgelehnt("Für ein Map Pack nur das Original-File hochladen – dieses File ist schon getunt. Bitte lade das unveränderte Original hoch.")   # als getuntes File im Archiv erkannt
        if zu_viele("anfrage", 10, 3600):
            raise Abgelehnt("Zu viele Anfragen in kurzer Zeit. Bitte später nochmal versuchen.")
        merken("anfrage")
        ordner = AUFTRAEGE / aid
        for rest in ordner.glob("loesung_*.bin"):
            rest.unlink()
        if auftrag.get("ecu") in (None, "", "?") and ecu_kunde_pruefen(ecu_kunde):
            auftrag["ecu_kunde"] = ecu_kunde_pruefen(ecu_kunde)
        if oneclick.MAPPACK in wunsch:
            auftrag["fahrzeugart"] = "PKW"   # vom Kunden bestaetigt
        auftrag.update(typ="anfrage", option="+".join(wunsch), status="WARTET", art="anfrage", quelle="",
                       preis=preis_von(wunsch),
                       fahrzeug=fz, nachricht=str(nachricht or "").strip()[:1000],
                       kunde=str(kontakt or "").strip()[:100] or "–", angebot={},
                       zeit=datetime.now().isoformat(timespec="seconds"))
        speichere_auftrag(auftrag)
    threading.Thread(target=benachrichtigen, args=(auftrag,), daemon=True).start()
    return auftrag


def ist_getunt(a: dict) -> bool:
    """Ist das hochgeladene File nachweislich ein getuntes File aus dem Archiv (Byte fuer Byte, nicht nur ueber die
    Softwarenummer vermutet)? Dann gibt es kein Map Pack - dafuer brauchen wir das unveraenderte Original."""
    return (a.get("angebot") or {}).get(oneclick.ORIGINAL, {}).get("art") in ("identisch", "gleiche Stellen")


def fahrzeug_text(a: dict) -> str:
    fz = a.get("fahrzeug") or {}
    teile = [fz.get("marke"), fz.get("modell"), fz.get("baujahr"), fz.get("motor")]
    return " · ".join(x for x in teile if x)


def auftrag_abschicken(aid: str, gewaehlt: set, kontakt: str) -> dict:
    """Schritt 2: eine oder mehrere der angebotenen Loesungen -> wartet auf Freigabe."""
    with sperre:
        auftrag = finde_auftrag(aid)
        if auftrag is None:
            raise Abgelehnt("Auftrag nicht gefunden.")
        if auftrag["status"] != "ENTWURF":
            return auftrag   # schon abgeschickt (z. B. Doppelklick)
        angebot = auftrag["angebot"]
        auswahl = [o for o in angebot if o in gewaehlt]   # Reihenfolge wie angeboten
        if not auswahl or len(auswahl) != len(gewaehlt):
            raise Abgelehnt("Bitte eine oder mehrere der angezeigten Lösungen wählen.")
        if oneclick.ORIGINAL in auswahl and len(auswahl) > 1:
            raise Abgelehnt(f"„{oneclick.original_name()}“ kann nicht mit anderen Lösungen kombiniert werden.")
        ordner = AUFTRAEGE / aid
        if len(auswahl) == 1:
            (ordner / f"loesung_{auswahl[0]}.bin").replace(ordner / "ergebnis.bin")
        else:
            daten = oneclick.kombiniere((ordner / "ori.bin").read_bytes(),
                                        [(ordner / f"loesung_{o}.bin").read_bytes() for o in auswahl])
            if daten is None:
                raise Abgelehnt(f"Die Kombination {option_namen()['+'.join(auswahl)]} ist leider nicht möglich, "
                                "weil sich die Lösungen gegenseitig überschneiden. Bitte anders wählen.")
            (ordner / "ergebnis.bin").write_bytes(daten)
        for rest in ordner.glob("loesung_*.bin"):
            rest.unlink()
        arten = {angebot[o]["art"] for o in auswahl}
        art = ("softwarenummer" if "softwarenummer" in arten
               else "identisch" if arten == {"identisch"} else "gleiche Stellen")
        auftrag.update(option="+".join(auswahl), status="WARTET", preis=preis_von(auswahl),
                       kunde=kontakt.strip()[:100] or "–",
                       quelle=", ".join(dict.fromkeys(angebot[o]["quelle"] for o in auswahl)),
                       art=art,
                       zeit=datetime.now().isoformat(timespec="seconds"))
        if sofort_kauf(art, auftrag.get("preis") or 0):
            # File aus dem Archiv (Byte fuer Byte nachgewiesen): sofort freigegeben -> Kunde bezahlt und laedt direkt.
            # Rueckruesten nur ueber die Softwarenummer bleibt bei der Freigabe durch den Admin.
            # Ohne aktive Bezahlung oder ohne Preis waere das File gratis -> dann entscheidet der Admin.
            auftrag.update(status="FREIGEGEBEN", entschieden=datetime.now().isoformat(timespec="seconds"),
                           entschieden_von="automatisch (Archiv)")
        speichere_auftrag(auftrag)
    threading.Thread(target=benachrichtigen, args=(auftrag,), daemon=True).start()
    return auftrag


# ---------------------------------------------------------------------------
# Bezahlen mit Stripe: erst Freigabe, dann Zahlung, dann Download
# ---------------------------------------------------------------------------

STRIPE_API = "https://api.stripe.com/v1"
ZUSTIMMUNG_TEXT = ("Ich habe die AGB und die Hinweise zu Einsatz und Haftung gelesen und akzeptiere sie. "
                   "Ich verlange ausdrücklich, dass ihr vor Ablauf der Widerrufsfrist mit der Ausführung beginnt. "
                   "Mir ist bekannt, dass ich mit Beginn der Ausführung mein Widerrufsrecht verliere.")
_stripe_zuletzt = {}   # Auftrag -> Zeitpunkt der letzten Nachfrage bei Stripe (nicht oefter als alle 5 s)


def zahlung_aktiv() -> bool:
    return bool(lade_config().get("stripe_key"))


MAPPACK_PREIS = 1750   # Map Pack: fuer alle derselbe Preis (17,50 EUR), unter Preise aenderbar


def preise() -> dict:
    """Feste Preise pro Loesung in Cent (Admin -> Archiv -> Lösungen)."""
    roh = lade_config().get("preise") or {}
    p = {k: v for k, v in roh.items() if isinstance(v, int) and v > 0}
    p.setdefault(oneclick.MAPPACK, MAPPACK_PREIS)
    return p


def preis_von(optionen) -> int:
    p = preise()
    return sum(p.get(teil, 0) for o in optionen for teil in o.split("+"))


def euro(cent: int) -> str:
    text = f"{(cent or 0) / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{text} €"


def cent_aus(text: str) -> int:
    """'249', '249,00', '1.249,50 €' -> Cent."""
    t = str(text).replace("€", "").replace(" ", "").strip()
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        wert = round(float(t) * 100)
    except ValueError:
        raise ValueError(f"„{text}“ ist kein gültiger Preis.")
    if wert < 0 or wert > 10_000_000:
        raise ValueError(f"„{text}“ ist kein gültiger Preis.")
    return wert


def sofort_kauf(art: str, preis: int) -> bool:
    """Archiv-File ohne Freigabe verkaufen? Nur mit Byte-Nachweis UND aktiver Bezahlung mit Preis -
    sonst waere das File gratis und der Admin muss selbst entscheiden."""
    return (art != "softwarenummer" and lade_config().get("archiv_sofort", True) is not False
            and zahlung_aktiv() and preis > 0)


def zahlung_offen(a: dict) -> bool:
    return (a.get("status") == "FREIGEGEBEN" and (a.get("preis") or 0) > 0 and not a.get("bezahlt")
            and zahlung_aktiv())


def stripe_anfrage(methode: str, pfad: str, felder: list = None) -> dict:
    schluessel = lade_config().get("stripe_key", "")
    daten = urllib.parse.urlencode(felder).encode() if felder is not None else None
    req = urllib.request.Request(STRIPE_API + pfad, data=daten, method=methode,
                                 headers={"Authorization": f"Bearer {schluessel}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            text = json.loads(e.read())["error"]["message"]
        except Exception:
            text = f"HTTP {e.code}"
        raise RuntimeError(f"Stripe: {text}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"Stripe nicht erreichbar: {e}")


def basis_adresse() -> str:
    basis = lade_config().get("basis_url", "").rstrip("/")
    return basis if basis.startswith(("https://", "http://")) else request.host_url.rstrip("/")


def bezahlen_starten(aid: str, zustimmung: bool) -> str:
    """Stripe-Bezahlseite fuer einen freigegebenen Auftrag -> URL."""
    auftrag = finde_auftrag(aid)
    if auftrag is None:
        raise Abgelehnt("Auftrag nicht gefunden.")
    if not zahlung_offen(auftrag):
        raise Abgelehnt("Für diesen Auftrag ist nichts zu bezahlen.")
    if not zustimmung:
        raise Abgelehnt("Bitte bestätige vorher den Hinweis zum Widerrufsrecht.")
    if zu_viele("bezahlen", 20, 3600):
        raise Abgelehnt("Zu viele Versuche. Bitte später nochmal.")
    merken("bezahlen")
    try:
        if auftrag.get("stripe_session"):   # noch offene Bezahlseite weiterverwenden
            s = stripe_anfrage("GET", f"/checkout/sessions/{auftrag['stripe_session']}")
            if s.get("payment_status") == "paid":
                zahlung_verbuchen(s)
                raise Abgelehnt("Schon bezahlt – du kannst jetzt herunterladen.")
            if s.get("status") == "open" and s.get("amount_total") == auftrag["preis"]:
                return s["url"]
        basis = basis_adresse()
        name = option_namen()[auftrag["option"]]
        s = stripe_anfrage("POST", "/checkout/sessions", [
            ("mode", "payment"),
            ("locale", "de"),
            ("success_url", f"{basis}/?bezahlt={aid}"),
            ("cancel_url", f"{basis}/?abgebrochen={aid}"),
            ("client_reference_id", aid),
            ("metadata[auftrag]", aid),
            ("payment_intent_data[metadata][auftrag]", aid),
            ("line_items[0][quantity]", "1"),
            ("line_items[0][price_data][currency]", "eur"),
            ("line_items[0][price_data][unit_amount]", str(auftrag["preis"])),
            ("line_items[0][price_data][product_data][name]", name),
            ("line_items[0][price_data][product_data][description]", f"ECU-File · Auftrag {aid[:8]}"),
            ("invoice_creation[enabled]", "true"),   # Rechnung per E-Mail von Stripe
        ])
    except RuntimeError as e:
        print(f"Bezahlen fehlgeschlagen ({aid}): {e}", file=sys.stderr)
        raise Abgelehnt("Die Bezahlseite ist gerade nicht erreichbar. Bitte gleich nochmal versuchen.")
    with sperre:
        aktuell = finde_auftrag(aid)
        aktuell.update(stripe_session=s["id"], zustimmung=datetime.now().isoformat(timespec="seconds"),
                       zustimmung_text=ZUSTIMMUNG_TEXT)
        speichere_auftrag(aktuell)
    return s["url"]


def zahlung_verbuchen(s: dict) -> bool:
    """Stripe-Checkout-Session (bezahlt) dem Auftrag gutschreiben. Prueft Betrag und Waehrung.
    Sitzungen aus dem WinOLS-Shop (metadata "bestellung") gehen an die Bestellung."""
    if (s.get("metadata") or {}).get("bestellung"):
        return shop_zahlung_verbuchen(s)
    aid = (s.get("metadata") or {}).get("auftrag") or s.get("client_reference_id") or ""
    if s.get("payment_status") != "paid":
        return False
    with sperre:
        auftrag = finde_auftrag(aid)
        if auftrag is None or auftrag.get("bezahlt"):
            return False
        if s.get("currency") != "eur" or s.get("amount_total") != auftrag.get("preis"):
            print(f"Zahlung passt nicht zum Auftrag {aid}: {s.get('amount_total')} {s.get('currency')}", file=sys.stderr)
            return False
        auftrag.update(bezahlt=True, bezahlt_am=datetime.now().isoformat(timespec="seconds"),
                       betrag=s["amount_total"], zahlung_id=s.get("payment_intent") or s.get("id"),
                       stripe_session=s.get("id"))
        speichere_auftrag(auftrag)
    umsatz_buchen(auftrag)
    def melden():
        chat = lade_config().get("telegram_chat_id")
        if chat:
            telegram_api("sendMessage", {"chat_id": chat, "parse_mode": "HTML", "text":
                         f"💶 <b>Bezahlt:</b> {html.escape(option_namen()[auftrag['option']])} – {euro(auftrag['betrag'])}"})
        telegram_aktualisieren(auftrag)
    threading.Thread(target=melden, daemon=True).start()
    return True


def stripe_pruefen(auftrag: dict) -> dict:
    """Bei Stripe nachfragen, ob die Bezahlseite eines Auftrags bezahlt wurde (falls der Webhook fehlt)."""
    sid = auftrag.get("stripe_session")
    if not sid or time.time() - _stripe_zuletzt.get(auftrag["id"], 0) < 5:
        return auftrag
    _stripe_zuletzt[auftrag["id"]] = time.time()
    if len(_stripe_zuletzt) > 5000:
        _stripe_zuletzt.clear()
    try:
        zahlung_verbuchen(stripe_anfrage("GET", f"/checkout/sessions/{sid}"))
    except RuntimeError as e:
        print(f"Stripe-Prüfung ({auftrag['id']}): {e}", file=sys.stderr)
    return finde_auftrag(auftrag["id"]) or auftrag


def stripe_signatur_ok(inhalt: bytes, kopf: str, geheim: str, toleranz: int = 300) -> bool:
    teile = [x.split("=", 1) for x in kopf.split(",") if "=" in x]
    zeit = next((v for k, v in teile if k == "t"), "")
    signaturen = [v for k, v in teile if k == "v1"]
    try:
        if not signaturen or abs(time.time() - int(zeit)) > toleranz:
            return False
    except ValueError:
        return False
    erwartet = hmac.new(geheim.encode(), zeit.encode() + b"." + inhalt, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(erwartet, s) for s in signaturen)


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    geheim = lade_config().get("stripe_webhook_secret", "")
    if not geheim or not stripe_signatur_ok(request.get_data(), request.headers.get("Stripe-Signature", ""), geheim):
        abort(400)
    ereignis = request.get_json(silent=True) or {}
    if ereignis.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        zahlung_verbuchen((ereignis.get("data") or {}).get("object") or {})
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Kundenkonten: Kunden registrieren sich einmal im Programm (E-Mail-Adresse + Passwort).
# Danach merkt sich das Programm einen zufaelligen Schluessel (auf dem Server nur als Hash) und
# schickt ihn bei jeder Anfrage im Kopf "X-Konto" mit. Auftraege und Tickets haengen am Konto.
# Schluessel in kunden.json ist die E-Mail-Adresse in Kleinbuchstaben.
# ---------------------------------------------------------------------------
konto_sperre = threading.Lock()
KONTO_EMAIL = re.compile(r"[^@\s\"'<>(),;:\\]{1,64}@[A-Za-z0-9ÄÖÜäöüß.-]{1,180}\.[A-Za-z]{2,24}")


def email_kurz(email: str) -> str:
    """Fuer Telegram (ausserhalb der EU): nur gekuerzt, z. B. ma***@gmail.com."""
    lokal, _, domain = email.partition("@")
    return f"{lokal[:2]}***@{domain}"
KONTO_DUMMY_HASH = generate_password_hash("dummy-passwort-nur-fuer-gleiche-laufzeit")


def lade_kunden() -> dict:
    try:
        return json.loads(KUNDEN_DATEI.read_text()) if KUNDEN_DATEI.exists() else {}
    except (OSError, ValueError):
        return {}


def konto_schluessel_neu(k: dict) -> str:
    """Neuen Anmelde-Schluessel fuer ein Geraet ausstellen (hoechstens 10 Geraete je Konto)."""
    token = secrets.token_urlsafe(32)
    k["schluessel"] = (k.get("schluessel") or [])[-9:] + [
        {"hash": geraet_hash(token), "seit": datetime.now().isoformat(timespec="seconds")}]
    return token


def konto_aus_anfrage():
    """(Schluessel, Konto) des angemeldeten Kunden oder None. Der Schluessel kommt im Kopf "X-Konto";
    nur Downloads (GET) duerfen ihn als ?k=... mitgeben, weil das Programm dort selbst herunterlaedt."""
    nur_download = request.method == "GET" and request.endpoint in ("download", "api_ticket_datei")
    token = request.headers.get("X-Konto") or (request.args.get("k") if nur_download else "") or ""
    if not token or len(token) > 100:
        return None
    h = geraet_hash(token)
    for schluessel, k in lade_kunden().items():
        if any(hmac.compare_digest(s["hash"], h) for s in k.get("schluessel", [])):
            return None if k.get("gesperrt") else (schluessel, k)
    return None


def konto_noetig(f):
    """Kunden-Schnittstelle nur fuer angemeldete Kunden. Der Admin (Sitzung) darf immer.
    Ist im Portal ein Kundenkonto angemeldet, zaehlt dieses - auch wenn im selben Browser der Admin offen ist
    (sonst wuerde z. B. eine Bestellung beim Testen ohne Konto ankommen)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        gefunden = konto_aus_anfrage()
        if not gefunden and session.get("admin"):
            g.konto = None
            return f(*args, **kwargs)
        if not gefunden:
            return jsonify(fehler="Bitte melde dich an.", anmelden=True), 401
        g.konto = gefunden[0]
        heute = datetime.now().strftime("%Y-%m-%d")
        if gefunden[1].get("zuletzt") != heute:   # hoechstens einmal am Tag schreiben
            with konto_sperre:
                alle = lade_kunden()
                if g.konto in alle:
                    alle[g.konto]["zuletzt"] = heute
                    json_speichern(KUNDEN_DATEI, alle)
        return f(*args, **kwargs)
    return wrapper


def eigener_auftrag(aid: str, fehlt_ok: bool = False):
    """Auftrag des angemeldeten Kunden (404 bei fremden). Alte Auftraege aus der Zeit vor den Konten
    gehoeren dem ersten Konto, das ihre geheime Nummer kennt. fehlt_ok: unbekannte Nummer -> None,
    damit die eigentliche Funktion ihre verstaendliche Meldung geben kann."""
    with sperre:
        a = finde_auftrag(aid)
        if a is None:
            if fehlt_ok:
                return None
            abort(404)
        if g.get("konto") is None:   # Admin
            return a
        if not a.get("konto"):
            a["konto"] = g.konto
            speichere_auftrag(a)
        elif a["konto"] != g.konto:
            abort(404)
    return a


def eigenes_ticket(tid: str):
    """Ticket des angemeldeten Kunden oder None (fremd/unbekannt). Alte Tickets werden uebernommen."""
    with ticket_sperre:
        t = finde_ticket(tid)
        if t is None or g.get("konto") is None:
            return t
        if not t.get("konto"):
            t["konto"] = g.konto
            speichere_ticket(t)
        elif t["konto"] != g.konto:
            return None
    return t


def konto_melden(email: str):
    chat = lade_config().get("telegram_chat_id")
    if chat:
        telegram_api("sendMessage", {"chat_id": chat, "text": f"👤 <b>Neuer Kunde registriert:</b> {html.escape(email_kurz(email))}",
                                     "parse_mode": "HTML"})


def konto_eingabe() -> tuple[str, str]:
    """(E-Mail in Kleinbuchstaben, Passwort)."""
    daten = request.get_json(silent=True)
    daten = daten if isinstance(daten, dict) else {}
    return str(daten.get("email") or daten.get("name") or "").strip().lower()[:254], str(daten.get("passwort") or "")


@app.route("/api/konto/registrieren", methods=["POST"])
def api_konto_registrieren():
    name, pw = konto_eingabe()
    if not KONTO_EMAIL.fullmatch(name):
        return jsonify(fehler="Bitte eine gültige E-Mail-Adresse eingeben."), 422
    if not 8 <= len(pw) <= 200:
        return jsonify(fehler="Das Passwort muss mindestens 8 Zeichen haben."), 422
    if zu_viele("registrieren", 5, 3600):
        return jsonify(fehler="Zu viele Registrierungen in kurzer Zeit. Bitte später nochmal versuchen."), 429
    with konto_sperre:
        alle = lade_kunden()
        if name.casefold() in alle:
            return jsonify(fehler="Mit dieser E-Mail-Adresse gibt es schon ein Konto. Bitte melde dich an."), 409
        heute = datetime.now().strftime("%Y-%m-%d")
        k = {"name": name, "pw": generate_password_hash(pw), "seit": datetime.now().isoformat(timespec="seconds"),
             "zuletzt": heute}
        token = konto_schluessel_neu(k)
        alle[name.casefold()] = k
        json_speichern(KUNDEN_DATEI, alle)
    merken("registrieren")
    threading.Thread(target=konto_melden, args=(name,), daemon=True).start()
    return jsonify(name=name, schluessel=token)


@app.route("/api/konto/anmelden", methods=["POST"])
def api_konto_anmelden():
    name, pw = konto_eingabe()
    if zu_viele("konto_login", 10, 15 * 60):
        return jsonify(fehler="Zu viele Fehlversuche. Bitte 15 Minuten warten."), 429
    with konto_sperre:
        alle = lade_kunden()
        k = alle.get(name.casefold())
        if not (k and check_password_hash(k["pw"], pw)):
            if not k:
                check_password_hash(KONTO_DUMMY_HASH, pw)   # gleiche Laufzeit: verraet nicht, ob es die Adresse gibt
            merken("konto_login")
            return jsonify(fehler="E-Mail-Adresse oder Passwort falsch."), 401
        if k.get("gesperrt"):
            return jsonify(fehler="Dieses Konto ist gesperrt. Bitte melde dich beim Support."), 403
        token = konto_schluessel_neu(k)
        k["zuletzt"] = datetime.now().strftime("%Y-%m-%d")
        json_speichern(KUNDEN_DATEI, alle)
    return jsonify(name=k["name"], schluessel=token)


RESET_MINUTEN = 30


@app.route("/api/konto/passwort-vergessen", methods=["POST"])
def api_konto_passwort_vergessen():
    """Code per E-Mail schicken. Antwortet immer gleich - verraet nicht, ob es die Adresse gibt."""
    email, _ = konto_eingabe()
    if not mail_aktiv():
        return jsonify(fehler="Passwort zurücksetzen per E-Mail ist gerade nicht möglich. Bitte melde dich beim Support."), 503
    if not KONTO_EMAIL.fullmatch(email):
        return jsonify(fehler="Bitte eine gültige E-Mail-Adresse eingeben."), 422
    if zu_viele("pw_vergessen", 5, 3600):
        return jsonify(fehler="Zu viele Versuche. Bitte später nochmal versuchen."), 429
    merken("pw_vergessen")
    code = None
    with konto_sperre:
        alle = lade_kunden()
        k = alle.get(email)
        jetzt = time.time()
        if k and not k.get("gesperrt") and jetzt - (k.get("reset") or {}).get("gesendet", 0) > 60:   # hoechstens 1x pro Minute
            code = f"{secrets.randbelow(1000000):06d}"
            k["reset"] = {"hash": geraet_hash(email + ":" + code), "bis": jetzt + RESET_MINUTEN * 60, "gesendet": jetzt, "versuche": 0}
            json_speichern(KUNDEN_DATEI, alle)
    if code:
        mail_im_hintergrund(email, "Dein Code zum Zurücksetzen des Passworts",
                            f"Hallo,\n\njemand – hoffentlich du – möchte das Passwort für dein {PROGRAMM_NAME}-Konto zurücksetzen.\n\n"
                            f"Dein Code: {code}\n\nGib ihn auf der Anmeldeseite ein. Er gilt {RESET_MINUTEN} Minuten.\n\n"
                            "Wenn du das nicht warst, ignoriere diese E-Mail einfach – dein Passwort bleibt unverändert.",
                            titel="Dein Code zum Zurücksetzen", box=code, box_unter=f"gültig {RESET_MINUTEN} Minuten", code=True)
    return jsonify(ok=True)


@app.route("/api/konto/passwort-neu", methods=["POST"])
def api_konto_passwort_neu():
    """Code aus der E-Mail + neues Passwort. Danach sind alle anderen Geraete abgemeldet."""
    email, pw = konto_eingabe()
    daten = request.get_json(silent=True)
    code = re.sub(r"\D", "", str((daten or {}).get("code") or "") if isinstance(daten, dict) else "")
    if not 8 <= len(pw) <= 200:
        return jsonify(fehler="Das neue Passwort muss mindestens 8 Zeichen haben."), 422
    if zu_viele("pw_code", 10, 3600):
        return jsonify(fehler="Zu viele Versuche. Bitte später nochmal versuchen."), 429
    with konto_sperre:
        alle = lade_kunden()
        k = alle.get(email)
        r = (k or {}).get("reset") or {}
        if not k or not r or time.time() > r.get("bis", 0) or r.get("versuche", 0) >= 5:
            merken("pw_code")
            return jsonify(fehler="Der Code ist abgelaufen oder falsch. Bitte einen neuen Code anfordern."), 400
        if not hmac.compare_digest(r["hash"], geraet_hash(email + ":" + code)):
            r["versuche"] = r.get("versuche", 0) + 1
            json_speichern(KUNDEN_DATEI, alle)
            merken("pw_code")
            return jsonify(fehler="Der Code stimmt nicht. Bitte nochmal prüfen."), 400
        if k.get("gesperrt"):
            return jsonify(fehler="Dieses Konto ist gesperrt. Bitte melde dich beim Support."), 403
        k["pw"] = generate_password_hash(pw)
        k["schluessel"] = []   # alle anderen Geraete abmelden
        k.pop("reset", None)
        token = konto_schluessel_neu(k)
        k["zuletzt"] = datetime.now().strftime("%Y-%m-%d")
        json_speichern(KUNDEN_DATEI, alle)
    return jsonify(name=k["name"], schluessel=token)


@app.route("/api/konto")
@konto_noetig
def api_konto():
    k = lade_kunden().get(g.konto or "", {})
    return jsonify(name=k.get("name", ""))


@app.route("/api/konto/abmelden", methods=["POST"])
@konto_noetig
def api_konto_abmelden():
    """Nur dieses Geraet abmelden (Schluessel ungueltig machen)."""
    h = geraet_hash(request.headers.get("X-Konto", ""))
    with konto_sperre:
        alle = lade_kunden()
        if g.konto in alle:
            alle[g.konto]["schluessel"] = [s for s in alle[g.konto].get("schluessel", []) if not hmac.compare_digest(s["hash"], h)]
            json_speichern(KUNDEN_DATEI, alle)
    return jsonify(ok=True)


def konto_name(schluessel: str) -> str:
    """Anzeigename eines Kontos (so geschrieben, wie der Kunde ihn registriert hat)."""
    return lade_kunden().get(schluessel or "", {}).get("name") or (schluessel or "")


app.jinja_env.globals["konto_name"] = konto_name
app.jinja_env.globals["download_url"] = download_url


@app.route("/admin/kunden", methods=["GET", "POST"])
@admin_noetig
def admin_kunden():
    if request.method == "POST":
        schluessel, aktion = request.form.get("konto", ""), request.form.get("aktion", "")
        with konto_sperre:
            alle = lade_kunden()
            k = alle.get(schluessel)
            if not k:
                flash("Konto nicht gefunden.")
                return redirect(url_for("admin_kunden"))
            name = k["name"]
            if aktion == "sperren":
                k["gesperrt"], k["schluessel"] = True, []
                flash(f"„{name}“ ist gesperrt und überall abgemeldet.")
            elif aktion == "entsperren":
                k.pop("gesperrt", None)
                flash(f"„{name}“ ist wieder freigeschaltet. Der Kunde muss sich neu anmelden.")
            elif aktion == "passwort":
                neu = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(10))
                k["pw"], k["schluessel"] = generate_password_hash(neu), []
                session["neues_passwort"] = {"name": name, "pw": neu}
            elif aktion == "loeschen":
                del alle[schluessel]
            else:
                abort(400)
            json_speichern(KUNDEN_DATEI, alle)
        if aktion == "loeschen":   # Auftraege/Tickets bleiben, gehoeren aber niemandem mehr (auch nicht bei gleichem Namen)
            with sperre:
                for a in alle_auftraege():
                    if a.get("konto") == schluessel:
                        a["konto"] = f"gelöscht:{schluessel}"
                        speichere_auftrag(a)
            with ticket_sperre:
                for t in alle_tickets():
                    if t.get("konto") == schluessel:
                        t["konto"] = f"gelöscht:{schluessel}"
                        speichere_ticket(t)
            with shop_sperre:
                bestellungen = lade_bestellungen()
                if any(b.get("konto") == schluessel for b in bestellungen):
                    for b in bestellungen:
                        if b.get("konto") == schluessel:
                            b["konto"] = f"gelöscht:{schluessel}"
                    json_speichern(BESTELLUNGEN_DATEI, bestellungen)
            flash(f"Konto „{name}“ gelöscht. Aufträge, Tickets und Credit-Bestellungen bleiben im Admin erhalten.")
        return redirect(url_for("admin_kunden") + (f"#k-{schluessel}" if aktion != "loeschen" else ""))
    zahlen = {}
    for a in alle_auftraege():
        if a.get("konto") and a["status"] != "ENTWURF":
            z = zahlen.setdefault(a["konto"], {"auftraege": 0, "umsatz": 0})
            z["auftraege"] += 1
            z["umsatz"] += (a.get("betrag") or a.get("preis") or 0) if a.get("bezahlt") else 0
    # Nur die Anzeige-Felder: k["schluessel"] ist die Geraete-Liste und darf die Konto-ID nicht ueberschreiben
    kunden = sorted(({"id": s, "name": k.get("name") or s, "seit": k.get("seit", ""), "zuletzt": k.get("zuletzt", ""),
                      "gesperrt": bool(k.get("gesperrt")), **zahlen.get(s, {"auftraege": 0, "umsatz": 0})}
                     for s, k in lade_kunden().items()),
                    key=lambda k: k.get("seit", ""), reverse=True)
    return render_template("kunden.html", kunden=kunden, neues_passwort=session.pop("neues_passwort", None), euro=euro)



# ---------------------------------------------------------------------------
# WinOLS-Credits: GH-MAPPING verkauft als WinOLS-Reseller Credits. Kunden kaufen ein Credit-Paket im Portal
# (mit ihrer WinOLS-Kundennummer), zahlen ueber Stripe - ist Stripe nicht eingerichtet, verbucht der Admin die
# Zahlung von Hand. Danach bucht der Admin die Credits auf das WinOLS-Konto des Kunden und markiert die Bestellung
# als erledigt; mit den Credits kauft der Kunde in WinOLS Projekte bei GH-MAPPING. Pakete: shop.json,
# Bestellungen: bestellungen.json.
# ---------------------------------------------------------------------------
SHOP_DATEI = BASE / "shop.json"
BESTELLUNGEN_DATEI = BASE / "bestellungen.json"
shop_sperre = threading.Lock()
SHOP_ARTEN = {"credits": "WinOLS-Credits"}
SHOP_ANGABE = "WinOLS-Kundennummer"
KUNDENNUMMER = re.compile(r"\d{3,12}")   # EVC-Kundennummer (wie die Anmeldung bei evc.de)
BESTELL_STATUS = {"OFFEN": "Bezahlung offen", "BEZAHLT": "Bezahlt – in Bearbeitung", "ERLEDIGT": "Erledigt", "STORNIERT": "Storniert"}
SHOP_ZUSTIMMUNG_TEXT = ("Ich habe die AGB gelesen und akzeptiere sie. Ich verlange ausdrücklich, dass ihr vor Ablauf der Widerrufsfrist "
                        "mit der Ausführung beginnt. Mir ist bekannt, dass ich mit Beginn der Ausführung mein Widerrufsrecht verliere.")


def shop_produkte(nur_aktiv: bool = False) -> list:
    try:
        liste = json.loads(SHOP_DATEI.read_text()) if SHOP_DATEI.exists() else []
    except (OSError, ValueError):
        liste = []
    liste = [p for p in liste if isinstance(p, dict) and p.get("id")]
    return [p for p in liste if p.get("aktiv")] if nur_aktiv else liste


def shop_produkt(pid: str):
    return next((p for p in shop_produkte() if p["id"] == pid), None)


def produkt_aus_formular(form, alt: dict = None) -> dict:
    """Credit-Paket aus dem Admin-Formular pruefen. Wirft ValueError mit verstaendlicher Meldung."""
    try:
        credits = int(str(form.get("credits") or "").replace(".", "").strip())
    except ValueError:
        credits = 0
    if not 1 <= credits <= 1_000_000:
        raise ValueError("Bitte die Anzahl Credits eingeben, z. B. 50.")
    name = " ".join(str(form.get("name") or "").split())[:60] or f"{credits} WinOLS-Credits"
    preis = cent_aus(form.get("preis") or "")
    if preis <= 0:
        raise ValueError("Bitte einen Preis größer als 0 € eingeben.")
    try:
        menge = max(1, min(50, int(form.get("max_menge") or 10)))
    except ValueError:
        menge = 10
    return {**(alt or {}), "id": (alt or {}).get("id") or secrets.token_hex(5), "name": name, "art": "credits", "credits": credits,
            "preis": preis, "beschreibung": str(form.get("beschreibung") or "").strip()[:500], "angabe": SHOP_ANGABE,
            "angabe_pflicht": True, "max_menge": menge, "aktiv": form.get("aktiv") == "1"}


def lade_bestellungen() -> list:
    try:
        return json.loads(BESTELLUNGEN_DATEI.read_text()) if BESTELLUNGEN_DATEI.exists() else []
    except (OSError, ValueError):
        return []


def bestellung_finden(bid: str):
    return next((b for b in lade_bestellungen() if b.get("id") == bid), None)


def bestellung_aendern(bid: str, **neu) -> dict:
    """Eine Bestellung aktualisieren (Aufrufer haelt shop_sperre). -> neue Bestellung"""
    alle = lade_bestellungen()
    b = next((x for x in alle if x.get("id") == bid), None)
    if b is None:
        raise Abgelehnt("Bestellung nicht gefunden.")
    b.update(neu)
    json_speichern(BESTELLUNGEN_DATEI, alle)
    return b


def shop_eigene(bid: str) -> dict:
    """Bestellung des angemeldeten Kunden (404 bei fremden)."""
    b = bestellung_finden(bid)
    if b is None or (g.konto is not None and b.get("konto") != g.konto):
        abort(404)
    return b


def api_produkt(p: dict) -> dict:
    return {"id": p["id"], "name": p["name"], "art": "credits", "credits": p.get("credits", 0), "preis": p["preis"],
            "preis_text": euro(p["preis"]), "beschreibung": p.get("beschreibung", ""), "angabe": SHOP_ANGABE,
            "angabe_pflicht": True, "max_menge": p.get("max_menge", 10)}


def api_bestellung(b: dict) -> dict:
    return {"id": b["id"], "nr": b["id"][:8].upper(), "zeit": b["zeit"], "produkt": b["produkt_name"], "art": b.get("art", "sonstiges"),
            "menge": b["menge"], "credits": b.get("credits_gesamt", 0), "preis": b["preis"], "summe": b["summe"], "summe_text": euro(b["summe"]),
            "status": b["status"], "status_text": BESTELL_STATUS[b["status"]], "angabe_titel": b.get("angabe_titel", ""),
            "angabe": b.get("angabe", ""), "lieferung": b.get("lieferung", ""), "grund": b.get("grund", ""),
            "online_zahlen": b["status"] == "OFFEN" and zahlung_aktiv(),
            "automatisch": b["status"] == "BEZAHLT" and evc_auto() and (b.get("evc") or {}).get("status") in (None, "laeuft")}


def shop_checkout(b: dict) -> str:
    """Stripe-Bezahlseite fuer eine Bestellung -> URL (eine noch offene Seite wird weiterverwendet)."""
    if b.get("stripe_session"):
        s = stripe_anfrage("GET", f"/checkout/sessions/{b['stripe_session']}")
        if s.get("payment_status") == "paid":
            zahlung_verbuchen(s)
            raise Abgelehnt("Schon bezahlt – danke! Wir kümmern uns um deine Bestellung.")
        if s.get("status") == "open" and s.get("amount_total") == b["summe"]:
            return s["url"]
    basis = basis_adresse()
    s = stripe_anfrage("POST", "/checkout/sessions", [
        ("mode", "payment"),
        ("locale", "de"),
        ("success_url", f"{basis}/?shop_bezahlt={b['id']}"),
        ("cancel_url", f"{basis}/?shop_abgebrochen={b['id']}"),
        ("client_reference_id", f"shop-{b['id']}"),
        ("metadata[bestellung]", b["id"]),
        ("payment_intent_data[metadata][bestellung]", b["id"]),
        ("line_items[0][quantity]", str(b["menge"])),
        ("line_items[0][price_data][currency]", "eur"),
        ("line_items[0][price_data][unit_amount]", str(b["preis"])),
        ("line_items[0][price_data][product_data][name]", b["produkt_name"]),
        ("line_items[0][price_data][product_data][description]", f"WinOLS-Credits · Bestellung {b['id'][:8].upper()}"),
        ("invoice_creation[enabled]", "true"),   # Rechnung per E-Mail von Stripe
    ])
    with shop_sperre:
        bestellung_aendern(b["id"], stripe_session=s["id"])
    return s["url"]


def shop_zahlung_verbuchen(s: dict) -> bool:
    """Bezahlte Stripe-Sitzung einer Bestellung gutschreiben. Prueft Betrag und Waehrung."""
    bid = (s.get("metadata") or {}).get("bestellung") or ""
    if s.get("payment_status") != "paid":
        return False
    with shop_sperre:
        b = bestellung_finden(bid)
        if b is None or b["status"] != "OFFEN":
            return False
        if s.get("currency") != "eur" or s.get("amount_total") != b["summe"]:
            print(f"Zahlung passt nicht zur Bestellung {bid}: {s.get('amount_total')} {s.get('currency')}", file=sys.stderr)
            return False
        b = bestellung_aendern(bid, status="BEZAHLT", bezahlt_am=datetime.now().isoformat(timespec="seconds"),
                               betrag=s["amount_total"], zahlung_id=s.get("payment_intent") or s.get("id"), stripe_session=s.get("id"))
    shop_nach_zahlung(b)
    return True


def shop_nach_zahlung(b: dict):
    """Umsatz buchen; dann Credits automatisch ueber EVC buchen - oder Admin (Telegram) und Kunde (E-Mail) informieren."""
    umsatz_eintrag_buchen({"id": f"shop:{b['id']}", "am": b["bezahlt_am"], "betrag": b["betrag"], "option": "",
                           "name": "WinOLS-Credits", "konto": b.get("konto") or "", "typ": "shop"})
    if evc_auto():
        evc_starten(b["id"])
        return
    def melden():
        chat = lade_config().get("telegram_chat_id")
        if chat:
            telegram_api("sendMessage", {"chat_id": chat, "parse_mode": "HTML", "text":
                         f"🛒 <b>WinOLS-Credits bezahlt:</b> {b['menge']} × {html.escape(b['produkt_name'])} = "
                         f"{b.get('credits_gesamt', 0)} Credits – {euro(b['betrag'])}\n"
                         f"Bitte buchen und im Admin unter „WinOLS-Credits“ als erledigt markieren."})
    threading.Thread(target=melden, daemon=True).start()
    shop_zahlung_mailen(b)


def shop_zahlung_mailen(b: dict):
    if b.get("konto"):
        mail_im_hintergrund(b["konto"], f"Danke für deine Bestellung: {b.get('credits_gesamt', 0)} WinOLS-Credits",
                            f"Hallo,\n\nwir haben deine Zahlung erhalten und buchen dir jetzt {b.get('credits_gesamt', 0)} WinOLS-Credits "
                            f"auf deine WinOLS-Kundennummer {b.get('angabe', '')}. Sobald sie gebucht sind, bekommst du eine E-Mail – "
                            f"dann kannst du damit in WinOLS Projekte bei uns kaufen.\n\n"
                            f"Den Stand siehst du jederzeit auf {kunden_adresse()} → „WinOLS Credits“.",
                            titel="Zahlung erhalten ✓", box=f"{b.get('credits_gesamt', 0)} WinOLS-Credits",
                            box_unter=f"{euro(b['betrag'])} · Bestellung {b['id'][:8].upper()}")


def shop_stripe_pruefen(b: dict) -> dict:
    """Bei Stripe nachfragen, ob eine offene Bestellung bezahlt ist (falls der Webhook fehlt)."""
    sid = b.get("stripe_session")
    schluessel = f"shop:{b['id']}"
    if b["status"] != "OFFEN" or not sid or not zahlung_aktiv() or time.time() - _stripe_zuletzt.get(schluessel, 0) < 5:
        return b
    _stripe_zuletzt[schluessel] = time.time()
    try:
        zahlung_verbuchen(stripe_anfrage("GET", f"/checkout/sessions/{sid}"))
    except RuntimeError as e:
        print(f"Stripe-Prüfung (Bestellung {b['id']}): {e}", file=sys.stderr)
    return bestellung_finden(b["id"]) or b


@app.route("/api/shop")
@konto_noetig
def api_shop():
    eigene = [b for b in lade_bestellungen() if g.konto is not None and b.get("konto") == g.konto]
    eigene = [shop_stripe_pruefen(b) for b in eigene]
    return jsonify(produkte=[api_produkt(p) for p in shop_produkte(nur_aktiv=True)], zahlung_aktiv=zahlung_aktiv(), automatisch=evc_auto(),
                   bestellungen=[api_bestellung(b) for b in sorted(eigene, key=lambda b: b["zeit"], reverse=True)])


@app.route("/api/shop/bestellen", methods=["POST"])
@konto_noetig
def api_shop_bestellen():
    daten = request.get_json(silent=True) or {}
    p = shop_produkt(str(daten.get("produkt") or ""))
    if p is None or not p.get("aktiv"):
        return jsonify(fehler="Dieses Produkt gibt es gerade nicht mehr. Bitte die Seite neu laden."), 422
    if g.konto is None:
        return jsonify(fehler="Du bist gerade nur als Admin angemeldet. Zum Bestellen bitte im Portal mit einem Kundenkonto anmelden."), 422
    try:
        menge = int(daten.get("menge") or 1)
    except (TypeError, ValueError):
        menge = 0
    if not 1 <= menge <= p.get("max_menge", 10):
        return jsonify(fehler=f"Bitte eine Menge von 1 bis {p.get('max_menge', 10)} wählen."), 422
    angabe = re.sub(r"\s+", "", str(daten.get("angabe") or ""))[:40]
    if not KUNDENNUMMER.fullmatch(angabe):
        return jsonify(fehler="Bitte deine WinOLS-Kundennummer eintragen – darauf buchen wir die Credits.", feld="angabe"), 422
    if daten.get("zustimmung") is not True:
        return jsonify(fehler="Bitte bestätige vorher die AGB und den Hinweis zum Widerrufsrecht."), 422
    if zu_viele("shop", 20, 3600):
        return jsonify(fehler="Zu viele Bestellungen in kurzer Zeit. Bitte später nochmal."), 429
    merken("shop")
    problem = evc_kunde_pruefen(angabe)
    if problem:
        return jsonify(fehler=problem[0], feld=problem[1]), 409 if problem[1] == "evc" else 422
    jetzt = datetime.now().isoformat(timespec="seconds")
    b = {"id": secrets.token_hex(8), "zeit": jetzt, "konto": g.konto, "produkt_id": p["id"], "produkt_name": p["name"],
         "art": "credits", "menge": menge, "credits": p.get("credits", 0), "credits_gesamt": p.get("credits", 0) * menge,
         "preis": p["preis"], "summe": p["preis"] * menge, "status": "OFFEN", "angabe_titel": SHOP_ANGABE, "angabe": angabe, "nachricht": str(daten.get("nachricht") or "").strip()[:500],
         "zustimmung": jetzt, "zustimmung_text": SHOP_ZUSTIMMUNG_TEXT}
    with shop_sperre:
        alle = lade_bestellungen()
        alle.append(b)
        json_speichern(BESTELLUNGEN_DATEI, alle)
    url = ""
    if zahlung_aktiv():
        try:
            url = shop_checkout(b)
        except (RuntimeError, Abgelehnt) as e:
            print(f"Shop-Bezahlseite ({b['id']}): {e}", file=sys.stderr)
            return jsonify(fehler="Die Bezahlseite ist gerade nicht erreichbar. Deine Bestellung ist gespeichert – "
                                  "du kannst sie gleich unter „Meine Bestellungen“ bezahlen.",
                           bestellung=api_bestellung(bestellung_finden(b["id"]) or b)), 502
    else:   # ohne Online-Bezahlung: Admin meldet sich mit den Zahlungsdaten
        def melden():
            chat = lade_config().get("telegram_chat_id")
            if chat:
                telegram_api("sendMessage", {"chat_id": chat, "parse_mode": "HTML", "text":
                             f"🛒 <b>WinOLS-Credits bestellt (Zahlung offen):</b> {menge} × {html.escape(p['name'])} – {euro(b['summe'])}"})
        threading.Thread(target=melden, daemon=True).start()
    return jsonify(bestellung=api_bestellung(bestellung_finden(b["id"]) or b), url=url)


@app.route("/api/shop/<bid>")
@konto_noetig
def api_shop_bestellung(bid):
    return jsonify(api_bestellung(shop_stripe_pruefen(shop_eigene(bid))))


@app.route("/api/shop/<bid>/bezahlen", methods=["POST"])
@konto_noetig
def api_shop_bezahlen(bid):
    b = shop_eigene(bid)
    if b["status"] != "OFFEN" or not zahlung_aktiv():
        return jsonify(fehler="Für diese Bestellung ist online nichts zu bezahlen."), 422
    if (request.get_json(silent=True) or {}).get("zustimmung") is not True:
        return jsonify(fehler="Bitte bestätige vorher die AGB und den Hinweis zum Widerrufsrecht."), 422
    if zu_viele("bezahlen", 20, 3600):
        return jsonify(fehler="Zu viele Versuche. Bitte später nochmal."), 429
    merken("bezahlen")
    try:
        url = shop_checkout(b)
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422
    except RuntimeError as e:
        print(f"Shop-Bezahlseite ({bid}): {e}", file=sys.stderr)
        return jsonify(fehler="Die Bezahlseite ist gerade nicht erreichbar. Bitte gleich nochmal versuchen."), 502
    with shop_sperre:
        bestellung_aendern(bid, zustimmung=datetime.now().isoformat(timespec="seconds"), zustimmung_text=SHOP_ZUSTIMMUNG_TEXT)
    return jsonify(url=url)


@app.route("/api/shop/<bid>/zurueckziehen", methods=["POST"])
@konto_noetig
def api_shop_zurueckziehen(bid):
    """Der Kunde zieht eine noch nicht bezahlte Bestellung zurueck."""
    b = shop_stripe_pruefen(shop_eigene(bid))
    with shop_sperre:
        b = bestellung_finden(bid)
        if b["status"] != "OFFEN":
            return jsonify(fehler="Die Bestellung ist schon bezahlt – schreib uns im Support, wir helfen dir."), 422
        b = bestellung_aendern(bid, status="STORNIERT", grund="Von dir zurückgezogen.", storniert_am=datetime.now().isoformat(timespec="seconds"))
    return jsonify(api_bestellung(b))



# ---------- EVC-Reseller-API: Credits nach der Zahlung automatisch buchen ----------
# Doku: evc.de -> Konto -> Reseller -> Webshop Integration (API). Zugang (API-ID, EVC-Kontonummer, API-Kennwort)
# nur in Admin -> Einstellungen, nie im Code. Credits bucht EVC nur fuer "persoenliche Kunden" des Resellers;
# neue Kunden traegt addcustomer ein, EVC schickt ihnen dann eine E-Mail zur Bestaetigung.
EVC_API = "https://services.evc.de/services/api_resellercredits2.asp"
EVC_NEU_PRO_TAG = 3          # so viele neue EVC-Kundennummern darf ein Kundenkonto am Tag eintragen lassen
EVC_NACHBUCHEN = 36          # eindeutig fehlgeschlagene Buchungen: so oft erneut versuchen (alle 10 Minuten)
evc_neu_versuche = {}


class EvcFehler(Exception):
    """EVC hat eindeutig geantwortet, dass es nicht geklappt hat - es wurde nichts geaendert."""


def evc_zugang() -> dict:
    c = lade_config()
    z = {"apiid": c.get("evc_apiid", ""), "username": c.get("evc_nutzer", ""), "password": c.get("evc_passwort", "")}
    return z if all(z.values()) else {}


def evc_auto() -> bool:
    return bool(evc_zugang()) and lade_config().get("evc_auto") is True


def evc_http(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "OneClick"}), timeout=20) as r:
        return r.read(500_000).decode("utf-8", "replace")


def evc_wert(verb: str, **werte):
    """Ein Aufruf der EVC-API -> (value, message) aus "data" (bei Listen: (Liste, "")).
    EvcFehler: EVC sagt eindeutig "fehlgeschlagen" (success false). RuntimeError: keine oder unklare Antwort."""
    z = evc_zugang()
    if not z:
        raise EvcFehler("Der EVC-Zugang ist noch nicht eingerichtet (Einstellungen → WinOLS-Credits automatisch buchen).")
    url = EVC_API + "?" + urllib.parse.urlencode({**z, "verb": verb, **{k: str(v) for k, v in werte.items()}, "bPureJson": "1"})
    try:
        roh = evc_http(url)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"EVC antwortet mit Fehler {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise RuntimeError("EVC ist gerade nicht erreichbar") from None   # ohne Adresse - darin steht das Kennwort
    try:
        d = json.loads(roh)
    except ValueError:
        raise RuntimeError("EVC hat unerwartet geantwortet") from None
    if not isinstance(d, dict) or not isinstance(d.get("success"), bool):
        raise RuntimeError("EVC hat unerwartet geantwortet")
    if not d["success"]:
        raise EvcFehler(str(d.get("message") or "fehlgeschlagen")[:200])
    daten = d.get("data")
    if isinstance(daten, dict):
        return daten.get("value"), str(daten.get("message") or "")[:200]
    return daten, ""


def evc_kunde_pruefen(nummer: str):
    """Vor dem Bezahlen: gibt es die Kundennummer bei EVC, und ist sie unser persoenlicher Kunde?
    -> None (passt - oder EVC gerade nicht erreichbar) oder (Fehlertext fuer den Kunden, Feld)."""
    if not evc_zugang():
        return None
    try:
        wert, _ = evc_wert("checkevccustomer", customer=nummer)
        if wert is False:
            return ("Diese WinOLS-Kundennummer kennt EVC nicht. Bitte genau prüfen – es ist deine Kundennummer bei EVC "
                    "(die, mit der du dich auf evc.de anmeldest).", "angabe")
        wert, _ = evc_wert("checkcustomer", customer=nummer)
        if wert is not False:
            return None
        jetzt = time.time()
        liste = [t for t in evc_neu_versuche.get(g.konto or "", []) if jetzt - t < 86400]
        if len(liste) >= EVC_NEU_PRO_TAG:
            return ("Du hast heute schon mehrere Kundennummern eingetragen. Bitte bestätige die E-Mail von EVC "
                    "oder schreib uns im Support.", "evc")
        evc_neu_versuche[g.konto or ""] = liste + [jetzt]
        try:
            evc_wert("addcustomer", customer=nummer)
        except EvcFehler as e:   # z. B. schon eingetragen, aber noch nicht bestaetigt
            print(f"EVC addcustomer: {e}", file=sys.stderr)
        return ("Fast geschafft: EVC hat dir gerade eine E-Mail geschickt. Bitte bestätige darin, dass wir dir "
                "Credits buchen dürfen – danach hier nochmal auf „Weiter zur Bezahlung“ klicken.", "evc")
    except (EvcFehler, RuntimeError) as e:   # EVC nicht erreichbar: trotzdem bestellen lassen, Buchung wird nachgeholt
        print(f"EVC-Prüfung: {e}", file=sys.stderr)
        return None


def evc_starten(bid: str):
    threading.Thread(target=evc_buchen, args=(bid,), daemon=True).start()


def evc_buchen(bid: str, wer: str = "automatisch") -> str:
    """Credits einer bezahlten Bestellung ueber EVC gutschreiben - nie doppelt.
    -> "gebucht", "fehler" (EVC sagt eindeutig nein, nichts gebucht), "unklar" (keine Antwort) oder "" (nichts zu tun)."""
    jetzt = datetime.now().isoformat(timespec="seconds")
    with shop_sperre:
        b = bestellung_finden(bid)
        e = (b or {}).get("evc") or {}
        if not b or b["status"] != "BEZAHLT" or e.get("status") in ("laeuft", "gebucht", "unklar"):
            return ""
        b = bestellung_aendern(bid, evc={**e, "status": "laeuft", "zeit": jetzt, "versuche": e.get("versuche", 0) + 1})
    try:
        wert, meldung = evc_wert("addcustomeraccount", customer=b["angabe"], credits=b["credits_gesamt"])
        ergebnis = "fehler" if wert is False else "gebucht"
        text = meldung or (f"neuer Stand bei EVC: {wert}" if isinstance(wert, (int, float)) and not isinstance(wert, bool) else "")
    except EvcFehler as x:
        ergebnis, text = "fehler", str(x)
    except RuntimeError as x:
        ergebnis, text = "unklar", str(x)
    jetzt = datetime.now().isoformat(timespec="seconds")
    with shop_sperre:
        e = {**(bestellung_finden(bid).get("evc") or {}), "status": ergebnis, "meldung": text[:200], "zeit": jetzt}
        neu = {"evc": e}
        if ergebnis == "gebucht":
            neu.update(status="ERLEDIGT", erledigt_am=jetzt, erledigt_von=wer, lieferung=shop_lieferung_vorschlag(b))
        b = bestellung_aendern(bid, **neu)
    chat = lade_config().get("telegram_chat_id")
    kurz = f"{b['credits_gesamt']} Credits ({b['menge']} × {html.escape(b['produkt_name'])}, {euro(b.get('betrag') or b['summe'])})"
    if ergebnis == "gebucht":
        shop_erledigt_mailen(b)
        nachricht = f"✅ <b>WinOLS-Credits automatisch gebucht:</b> {kurz}"
    elif ergebnis == "fehler":
        nachricht = (f"⚠️ <b>Credits nicht gebucht:</b> {kurz}\nEVC: {html.escape(text)}\n"
                     f"Wird automatisch erneut versucht – oder im Admin unter „WinOLS-Credits“ von Hand erledigen.")
    else:
        nachricht = (f"⚠️ <b>EVC hat nicht geantwortet:</b> {kurz}\nBitte im Admin unter „WinOLS-Credits“ bei EVC nachsehen, "
                     f"ob die Credits gebucht sind – es wird nicht automatisch erneut gebucht.")
    if ergebnis != "gebucht" and e.get("versuche", 1) == 1:
        shop_zahlung_mailen(b)   # der Kunde weiss, dass die Zahlung da ist
    if chat and (ergebnis != "fehler" or e.get("versuche", 1) == 1):
        threading.Thread(target=telegram_api, args=("sendMessage", {"chat_id": chat, "parse_mode": "HTML", "text": nachricht}),
                         daemon=True).start()
    return ergebnis


def evc_nachbuchen() -> int:
    """Eindeutig fehlgeschlagene Buchungen erneut versuchen (z. B. Kunde hat die EVC-Mail inzwischen bestaetigt)
    und bezahlte Bestellungen buchen, die noch nie versucht wurden (z. B. Neustart direkt nach der Zahlung).
    "unklar" wird nie automatisch wiederholt."""
    if not evc_auto():
        return 0
    n = 0
    grenze = (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")
    for b in lade_bestellungen():
        e = b.get("evc") or {}
        if b.get("status") != "BEZAHLT":
            continue
        if (e.get("status") == "fehler" and e.get("versuche", 0) < EVC_NACHBUCHEN) or (not e and (b.get("bezahlt_am") or "") < grenze):
            evc_buchen(b["id"])
            n += 1
    return n


def evc_schleife():
    while True:
        time.sleep(600)
        try:
            evc_nachbuchen()
        except Exception as e:   # Hintergrund darf nie sterben
            print(f"EVC-Nachbuchen: {e}", file=sys.stderr)


# ---------- Admin ----------

@app.route("/admin/shop", methods=["GET", "POST"])
@admin_noetig
def admin_shop():
    if request.method == "POST":
        aktion, pid = request.form.get("aktion"), request.form.get("id", "")
        with shop_sperre:
            produkte = shop_produkte()
            alt = next((p for p in produkte if p["id"] == pid), None) if pid else None
            try:
                if aktion == "produkt":
                    if pid and alt is None:
                        abort(404)
                    neu = produkt_aus_formular(request.form, alt)
                    produkte = [neu if p["id"] == neu["id"] else p for p in produkte] if alt else produkte + [neu]
                    flash(f"„{neu['name']}“ {'gespeichert' if alt else 'angelegt'}{'' if neu['aktiv'] else ' (ausgeblendet – Kunden sehen es noch nicht)'}.")
                elif aktion == "loeschen" and alt:
                    produkte = [p for p in produkte if p["id"] != pid]
                    flash(f"„{alt['name']}“ gelöscht. Bestehende Bestellungen bleiben erhalten.")
                elif aktion in ("hoch", "runter") and alt:
                    i = produkte.index(alt)
                    j = i - 1 if aktion == "hoch" else i + 1
                    if 0 <= j < len(produkte):
                        produkte[i], produkte[j] = produkte[j], produkte[i]
                else:
                    abort(400)
                json_speichern(SHOP_DATEI, produkte)
            except ValueError as e:
                flash(str(e))
        return redirect(url_for("admin_shop") + "#produkte")
    alle = sorted(lade_bestellungen(), key=lambda b: b["zeit"], reverse=True)
    offen = [b for b in alle if b["status"] == "BEZAHLT"]
    return render_template("shop.html", titel="WinOLS-Credits", produkte=shop_produkte(), arten=SHOP_ARTEN, zu_erledigen=offen,
                           unbezahlt=[b for b in alle if b["status"] == "OFFEN"],
                           fertig=[b for b in alle if b["status"] in ("ERLEDIGT", "STORNIERT")][:60],
                           status_text=BESTELL_STATUS, euro=euro, zahlung=zahlung_aktiv(), standard_angabe=SHOP_ANGABE,
                           evc_zugang=bool(evc_zugang()), evc_auto=evc_auto(),
                           evc_alt=(datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds"),
                           vorschlag=shop_lieferung_vorschlag)


def shop_erledigt_mailen(b: dict):
    if b.get("konto"):
        mail_im_hintergrund(b["konto"], f"Deine WinOLS-Credits sind gebucht: {b.get('credits_gesamt', 0)} Credits",
                            f"Hallo,\n\ndeine Bestellung ist erledigt:\n\n{b['lieferung']}\n\n"
                            f"Die Details findest du auf {kunden_adresse()} → „WinOLS Credits“.",
                            titel="Credits gebucht ✓", box=f"{b.get('credits_gesamt', 0)} WinOLS-Credits",
                            box_unter=f"Bestellung {b['id'][:8].upper()}")


def shop_lieferung_vorschlag(b: dict) -> str:
    return (f"{b.get('credits_gesamt', 0)} WinOLS-Credits wurden auf deine WinOLS-Kundennummer {b.get('angabe', '')} gebucht. "
            f"Du kannst sie jetzt in WinOLS für Projekte bei uns einsetzen.")


@app.route("/admin/shop/bestellung/<bid>", methods=["POST"])
@admin_noetig
def admin_shop_bestellung(bid):
    aktion = request.form.get("aktion")
    jetzt = datetime.now().isoformat(timespec="seconds")
    mail = None
    with shop_sperre:
        b = bestellung_finden(bid)
        if b is None:
            abort(404)
        if aktion == "bezahlt" and b["status"] == "OFFEN":   # z. B. Ueberweisung oder bar
            b = bestellung_aendern(bid, status="BEZAHLT", bezahlt_am=jetzt, betrag=b["summe"], zahlung_id="von Hand verbucht",
                                   bezahlt_von=session["benutzer"])
            flash("Zahlung verbucht. " + ("Die Credits werden jetzt automatisch über EVC gebucht." if evc_auto()
                                          else "Jetzt die Credits buchen und danach als erledigt markieren."))
            mail = "bezahlt"
        elif aktion in ("evc_buchen", "evc_nochmal") and b["status"] == "BEZAHLT" and evc_zugang():
            e = b.get("evc") or {}
            alt_laeuft = e.get("status") == "laeuft" and e.get("zeit", "") < (datetime.now() - timedelta(minutes=2)).isoformat(timespec="seconds")
            if e.get("status") in ("unklar",) or alt_laeuft:
                if aktion != "evc_nochmal" or request.form.get("geprueft") != "1":
                    flash("Bitte zuerst bei EVC nachsehen, ob die Credits schon gebucht sind, und das Häkchen setzen.")
                    return redirect(url_for("admin_shop"))
                bestellung_aendern(bid, evc={**e, "status": "fehler"})
            elif e.get("status") not in (None, "fehler"):
                flash("Das läuft gerade schon.")
                return redirect(url_for("admin_shop"))
            mail = "evc"
        elif aktion == "evc_verlauf" and evc_zugang():
            mail = "evc_verlauf"
        elif aktion == "erledigt" and b["status"] == "BEZAHLT":
            text = str(request.form.get("lieferung") or "").strip()[:1000] or shop_lieferung_vorschlag(b)
            b = bestellung_aendern(bid, status="ERLEDIGT", erledigt_am=jetzt, lieferung=text, erledigt_von=session["benutzer"],
                                   evc={**(b.get("evc") or {}), "status": "von Hand"})
            flash("Erledigt – der Kunde bekommt Bescheid.")
            mail = "erledigt"
        elif aktion == "storno" and b["status"] in ("OFFEN", "BEZAHLT"):
            if b["status"] == "BEZAHLT" and request.form.get("erstattet") != "1":
                flash("Die Bestellung ist schon bezahlt: Bitte zuerst das Geld erstatten (bei Stripe unter Zahlungen → "
                      "„Erstatten“) und dann das Häkchen setzen.")
                return redirect(url_for("admin_shop"))
            war_bezahlt = b["status"] == "BEZAHLT"
            b = bestellung_aendern(bid, status="STORNIERT", storniert_am=jetzt, grund=str(request.form.get("grund") or "").strip()[:300],
                                   erstattet=war_bezahlt)
            if war_bezahlt:
                umsatz_stornieren(f"shop:{bid}")
            flash("Bestellung storniert." + (" Der Umsatz ist herausgerechnet." if war_bezahlt else ""))
            mail = "storno"
        else:
            flash("Das geht bei dieser Bestellung nicht (mehr).")
    if mail == "evc":
        ergebnis = evc_buchen(bid, wer=session["benutzer"])
        x = (bestellung_finden(bid).get("evc") or {})
        flash({"gebucht": "✓ Über EVC gebucht – der Kunde bekommt Bescheid.",
               "fehler": f"EVC hat nicht gebucht: {x.get('meldung') or 'ohne Begründung'}",
               "unklar": f"Keine klare Antwort von EVC ({x.get('meldung')}). Bitte bei EVC nachsehen, bevor du es nochmal versuchst."}
              .get(ergebnis, "Nichts zu tun."))
    elif mail == "evc_verlauf":
        try:
            liste, _ = evc_wert("getrecentaccountchanges", lastndays=30, customer=b["angabe"])
            zeilen = [f"{x.get('Date', '')[:16].replace('T', ' ')}: {x.get('CreditsBefore')} → {x.get('CreditsAfter')} ({x.get('Description') or x.get('Filename') or ''})"
                      for x in (liste if isinstance(liste, list) else [])[:6]]
            flash(f"EVC – letzte Buchungen bei Kundennummer {b['angabe']}: " + (" · ".join(zeilen) if zeilen else "keine in den letzten 30 Tagen."))
        except (EvcFehler, RuntimeError) as e:
            flash(f"EVC-Abfrage fehlgeschlagen: {e}")
    elif mail == "bezahlt":
        shop_nach_zahlung(b)
    elif mail == "erledigt":
        shop_erledigt_mailen(b)
    elif mail == "storno" and b.get("konto"):
        grund = f"\nGrund: {b['grund']}" if b.get("grund") else ""
        erst = "\nDas Geld haben wir dir erstattet – je nach Zahlart ist es in ein paar Tagen wieder auf deinem Konto." if b.get("erstattet") else ""
        mail_im_hintergrund(b["konto"], f"Deine Bestellung wurde storniert: {b['produkt_name']}",
                            f"Hallo,\n\ndeine Bestellung über {b.get('credits_gesamt', 0)} WinOLS-Credits ({b['menge']} × {b['produkt_name']}) "
                            f"wurde storniert.{grund}{erst}\n\n"
                            f"Bei Fragen öffne auf {kunden_adresse()} unter „Support“ ein Ticket.",
                            titel="Bestellung storniert", box=f"{b['menge']} × {b['produkt_name']}",
                            box_unter=f"Grund: {b['grund']}" if b.get("grund") else f"Bestellung {b['id'][:8].upper()}")
    return redirect(url_for("admin_shop"))


# ---------------------------------------------------------------------------
# Rundmail: eine E-Mail an alle Kunden (z. B. "Support faellt heute aus") - im Design der automatischen E-Mails
# ---------------------------------------------------------------------------

RUNDMAIL_PAUSE = 1.0   # Sekunden zwischen zwei E-Mails (schont das Postfach, Anbieter begrenzen sonst)
rundmail_lauf = {"laeuft": False}
rundmail_sperre = threading.Lock()
WOCHENTAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]


def rundmail_empfaenger() -> list:
    """E-Mail-Adressen aller Kundenkonten - gesperrte nicht, jede Adresse nur einmal."""
    gesehen, liste = set(), []
    for k in lade_kunden().values():
        adresse = str(k.get("name") or "").strip()
        if k.get("gesperrt") or not KONTO_EMAIL.fullmatch(adresse) or adresse.lower() in gesehen:
            continue
        gesehen.add(adresse.lower())
        liste.append(adresse)
    return sorted(liste, key=str.lower)


def rundmail_hinweis() -> str:
    return (f"Du bekommst diese E-Mail, weil du ein Kundenkonto bei {PROGRAMM_NAME} hast. Bitte nicht direkt antworten – "
            f"bei Fragen erreichst du uns auf {kunden_adresse()} unter „Support“.")


def rundmail_felder(form) -> dict:
    def feld(name, laenge, zeilen=False):
        wert = str(form.get(name) or "").replace("\r\n", "\n").strip()[:laenge]
        return wert if zeilen else " ".join(wert.split())
    return {"betreff": feld("betreff", 150), "titel": feld("titel", 150), "text": feld("text", 5000, zeilen=True),
            "box": feld("box", 200), "box_unter": feld("box_unter", 200)}


def rundmail_senden(empfaenger: list, f: dict, hinweis: str):
    """Im Hintergrund an jeden Kunden einzeln - niemand sieht die Adressen der anderen."""
    fehler = []
    for i, an in enumerate(empfaenger):
        try:
            mail_senden(an, f["betreff"], f["text"], titel=f["titel"], box=f["box"], box_unter=f["box_unter"], hinweis=hinweis)
        except RuntimeError as e:
            fehler.append(f"{an}: {e}")
        with rundmail_sperre:
            rundmail_lauf.update(gesendet=i + 1 - len(fehler), anzahl_fehler=len(fehler), fehler=fehler[-20:])
        if len(fehler) >= 3 and len(fehler) == i + 1:   # die ersten drei gingen nicht -> Postfach/Zugang pruefen, nicht weiter
            with rundmail_sperre:
                rundmail_lauf["abgebrochen"] = True
            break
        if i + 1 < len(empfaenger):
            time.sleep(RUNDMAIL_PAUSE)
    with rundmail_sperre:
        rundmail_lauf["ende"] = datetime.now().isoformat(timespec="seconds")
        eintrag = {k: rundmail_lauf.get(k) for k in ("start", "ende", "betreff", "gesamt", "gesendet", "anzahl_fehler", "abgebrochen")}
    try:
        speichere_config({"rundmail_verlauf": (lade_config().get("rundmail_verlauf") or [])[-9:] + [eintrag]})
    finally:   # erst wenn der Verlauf gespeichert ist, gilt die Rundmail als fertig
        with rundmail_sperre:
            rundmail_lauf["laeuft"] = False


@app.route("/admin/rundmail", methods=["GET", "POST"])
@admin_noetig
def admin_rundmail():
    empfaenger = rundmail_empfaenger()
    f = rundmail_felder(request.form) if request.method == "POST" else rundmail_felder({})
    if request.method == "POST":
        aktion = request.form.get("aktion", "")
        firma = lade_config().get("firmenname") or PROGRAMM_NAME
        if aktion == "vorschau":
            vorschau = mail_html(f["titel"] or f["betreff"] or "Betreff", f["text"] or "Hier steht dein Text …", f["box"], f["box_unter"],
                                 firma=firma, hinweis=rundmail_hinweis())
            return app.response_class(vorschau.replace('src="cid:logo"', 'src="/bilder/mail-logo.png"'), mimetype="text/html")
        fehlt = [n for n, w in (("Betreff", f["betreff"]), ("Text", f["text"])) if not w]
        if aktion not in ("test", "senden"):
            abort(400)
        if fehlt:
            flash(f"Bitte {' und '.join(fehlt)} ausfüllen.")
        elif not mail_aktiv():
            flash("Der E-Mail-Versand ist noch nicht eingerichtet – unter Einstellungen → E-Mail-Versand eintragen.")
        elif aktion == "test":
            an = str(request.form.get("test_an") or "").strip()
            if not KONTO_EMAIL.fullmatch(an):
                flash("Bitte eine gültige E-Mail-Adresse für die Testmail eingeben.")
            else:
                try:
                    mail_senden(an, f"[Test] {f['betreff']}", f["text"], titel=f["titel"], box=f["box"], box_unter=f["box_unter"],
                                hinweis=rundmail_hinweis())
                    flash(f"Testmail an {an} geschickt – schau in dein Postfach. Wenn alles passt, unten an alle senden.")
                except RuntimeError as e:
                    flash(str(e))
        elif request.form.get("bestaetigt") != "1":
            flash("Bitte das Häkchen setzen, dass die E-Mail an alle Kunden gehen soll.")
        elif not empfaenger:
            flash("Es gibt noch keine Kundenkonten mit E-Mail-Adresse.")
        else:
            with rundmail_sperre:
                if rundmail_lauf.get("laeuft"):
                    flash("Es wird gerade schon eine Rundmail verschickt – bitte warten, bis sie fertig ist.")
                    return redirect(url_for("admin_rundmail") + "#stand")
                rundmail_lauf.clear()
                rundmail_lauf.update(laeuft=True, start=datetime.now().isoformat(timespec="seconds"), betreff=f["betreff"],
                                     gesamt=len(empfaenger), gesendet=0, anzahl_fehler=0, fehler=[])
            threading.Thread(target=rundmail_senden, args=(empfaenger, f, rundmail_hinweis()), daemon=True).start()
            flash(f"Die Rundmail wird jetzt an {len(empfaenger)} Kunden verschickt – jeder bekommt sie einzeln.")
            return redirect(url_for("admin_rundmail") + "#stand")
    jetzt = datetime.now()
    with rundmail_sperre:
        lauf = dict(rundmail_lauf)
    return render_template("rundmail.html", titel="Rundmail", f=f, anzahl=len(empfaenger), mail_bereit=mail_aktiv(),
                           test_an=lade_config().get("smtp_absender", ""), lauf=lauf,
                           verlauf=list(reversed(lade_config().get("rundmail_verlauf") or [])),
                           heute=f"{WOCHENTAGE[jetzt.weekday()]}, {jetzt.day}. {MONATE[jetzt.month - 1]}")


@app.route("/admin/rundmail/stand")
@admin_noetig
def admin_rundmail_stand():
    with rundmail_sperre:
        return jsonify(dict(rundmail_lauf))


@app.route("/api/konto/auftraege")
@konto_noetig
def api_konto_auftraege():
    """Alle abgeschickten Auftraege und Anfragen des Kontos (auch auf einem neuen PC)."""
    return jsonify(auftraege=[api_auftrag(a) for a in alle_auftraege()
                              if a.get("konto") == g.konto and a["status"] != "ENTWURF"][:200])


@app.route("/api/konto/tickets")
@konto_noetig
def api_konto_tickets():
    return jsonify(tickets=[api_ticket(t) for t in alle_tickets() if t.get("konto") == g.konto][:100])


# ---------------------------------------------------------------------------
# Schnittstelle fuer die Kundenseite (JSON, ohne Cookies)
# ---------------------------------------------------------------------------

def api_auftrag(a: dict) -> dict:
    namen = option_namen()
    return {
        "id": a["id"], "datei": a["datei"], "ecu": a["ecu"], "software": a["software"],
        "zeit": a["zeit"], "status": a["status"], "status_text": STATUS_TEXT[a["status"]],
        "option": a.get("option"), "option_name": namen[a["option"]] if a.get("option") else None,
        "ticket": a.get("ticket", "") if a.get("ticket") and finde_ticket(a["ticket"]) else "",
        "angebot": [{"key": o, "name": namen[o], "sofort": sofort_kauf(a["angebot"][o].get("art"), preis_von([o]))}
                    for o in a.get("angebot", {})] if a["status"] == "ENTWURF" else [],
        "grund": a.get("grund", ""),
        "typ": a.get("typ", "auftrag"), "fahrzeug": fahrzeug_text(a),
        "preis": a.get("preis", 0) if zahlung_aktiv() else 0,
        "preis_text": euro(a["preis"]) if zahlung_aktiv() and a.get("preis") else "",
        "zahlung": "bezahlt" if a.get("bezahlt") else "offen" if zahlung_offen(a) else None,
        "angenommen": bool(a.get("angenommen")) and a["status"] == "WARTET",
        "getunt": a["status"] == "ENTWURF" and ist_getunt(a),
    }


installation_sperre = threading.Lock()


def lade_installationen() -> dict:
    try:
        return json.loads(INSTALLATIONEN.read_text()) if INSTALLATIONEN.exists() else {}
    except (OSError, ValueError):
        return {}


@app.route("/api/hallo", methods=["POST"])
def api_hallo():
    """Das Programm meldet sich beim Start: zufaellige Installations-Kennung, Windows/Mac, Version.
    Keine Kundendaten, keine IP - nur zum Zaehlen der Installationen."""
    daten = request.get_json(silent=True)
    daten = daten if isinstance(daten, dict) else {}
    kennung = str(daten.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", kennung):
        return jsonify(fehler="Ungültige Kennung."), 422
    if zu_viele("hallo", 60, 3600):
        return jsonify(ok=True)
    merken("hallo")
    plattform = "mac" if daten.get("plattform") == "mac" else "windows"
    version = re.sub(r"[^0-9.]", "", str(daten.get("version") or ""))[:12]
    heute = datetime.now().strftime("%Y-%m-%d")
    with installation_sperre:
        alle = lade_installationen()
        if len(alle) >= 200000 and kennung not in alle:   # Schutz vor Muell
            return jsonify(ok=True)
        e = alle.get(kennung) or {"erst": heute}
        e.update(zuletzt=heute, plattform=plattform, version=version)
        alle[kennung] = e
        json_speichern(INSTALLATIONEN, alle)
    return jsonify(ok=True)


def installations_statistik() -> dict:
    alle = list(lade_installationen().values())
    heute = datetime.now().date()
    tage = lambda d: (heute - datetime.strptime(d, "%Y-%m-%d").date()).days
    versionen = {}
    for e in alle:
        if tage(e["zuletzt"]) <= 30:
            versionen[e.get("version") or "?"] = versionen.get(e.get("version") or "?", 0) + 1
    return {"gesamt": len(alle),
            "windows": sum(e.get("plattform") != "mac" for e in alle),
            "mac": sum(e.get("plattform") == "mac" for e in alle),
            "aktiv_30": sum(tage(e["zuletzt"]) <= 30 for e in alle),
            "aktiv_7": sum(tage(e["zuletzt"]) <= 7 for e in alle),
            "neu_7": sum(tage(e["erst"]) <= 7 for e in alle),
            "neu_30": sum(tage(e["erst"]) <= 30 for e in alle),
            "versionen": sorted(versionen.items(), key=lambda x: [int(t) if t.isdigit() else 0 for t in x[0].split(".")], reverse=True)}


DOWNLOADS = BASE / "downloads.json"   # frueher: Klicks auf "Herunterladen" auf der Werbeseite (nur noch Anzeige)


@app.route("/download/<plattform>")
def programm_download(plattform):
    """Frueher der Programm-Download (Windows/Mac). Das Programm gibt es nicht mehr zum Laden - alles laeuft im Browser:
    alte Links fuehren direkt zur Anmeldung."""
    if plattform not in ("windows", "mac"):
        abort(404)
    return redirect(url_for("start"))


def download_statistik() -> dict:
    try:
        d = json.loads(DOWNLOADS.read_text()) if DOWNLOADS.exists() else {}
    except (OSError, ValueError):
        d = {}
    monat = d.get("monate", {}).get(datetime.now().strftime("%Y-%m"), {})
    return {"windows": d.get("windows", 0), "mac": d.get("mac", 0),
            "monat": monat.get("windows", 0) + monat.get("mac", 0)}


@app.route("/api/info")
def api_info():
    namen = option_namen()
    return jsonify(firma=PROGRAMM_NAME, api=1, ui=str(KUNDENSEITE.stat().st_mtime_ns),
                   original=oneclick.ORIGINAL,
                   optionen=[{"key": o, "name": namen[o]} for o in [*oneclick.optionen(), oneclick.ORIGINAL, oneclick.MAPPACK]],   # fuer Anfragen
                   mappack=oneclick.MAPPACK,
                   fahrzeug_felder=[{"key": f, "name": n, "pflicht": p} for f, n, p in FAHRZEUG_FELDER],
                   zahlung_aktiv=zahlung_aktiv(), preise=preise() if zahlung_aktiv() else {},
                   support_whatsapp=lade_config().get("support_whatsapp", STANDARD_WHATSAPP))


@app.route("/api/preise")
def api_preise():
    """Preisliste fuer den Reiter "Preise" im Programm. Das Programm fragt regelmaessig nach;
    "stand" aendert sich, sobald der Admin einen Preis oder Namen aendert."""
    namen, p = option_namen(), preise()
    zahlung = zahlung_aktiv()
    liste = [{"key": k, "name": namen[k], "preis": p.get(k, 0) if zahlung else 0, "original": k == oneclick.ORIGINAL,
              "mappack": k == oneclick.MAPPACK}
             for k in [*oneclick.optionen(), oneclick.ORIGINAL, oneclick.MAPPACK]]
    shop = [{"id": p["id"], "name": p["name"], "preis": p["preis"], "credits": p.get("credits", 0)} for p in shop_produkte(nur_aktiv=True)]
    stand = hashlib.sha1(json.dumps([liste, zahlung, shop], sort_keys=True).encode()).hexdigest()[:12]
    antwort = jsonify(liste=liste, zahlung_aktiv=zahlung, stand=stand, shop=shop)
    antwort.headers["Cache-Control"] = "no-store"
    return antwort


@app.route("/api/pruefen", methods=["POST"])
@konto_noetig
def api_pruefen():
    datei = request.files.get("datei")
    if not datei or not datei.filename:
        return jsonify(fehler="Bitte eine Originaldatei auswählen."), 400
    try:
        return jsonify(api_auftrag(entwurf_anlegen(datei.read(), datei.filename, g.konto or "")))
    except KeineLoesung as e:   # Anfrage moeglich: Entwurf-Nummer mitschicken
        return jsonify(fehler=str(e), anfrage=True, **api_auftrag(e.auftrag)), 422
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422


@app.route("/api/auftrag/<aid>/bestellen", methods=["POST"])
@konto_noetig
def api_bestellen(aid):
    eigener_auftrag(aid, fehlt_ok=True)
    daten = request.get_json(silent=True)
    daten = daten if isinstance(daten, dict) else {}
    optionen = daten.get("optionen")
    optionen = {str(o) for o in optionen} if isinstance(optionen, list) else set()
    try:
        auftrag = auftrag_abschicken(aid, optionen, str(daten.get("kontakt") or ""))
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422
    return jsonify(api_auftrag(auftrag))


@app.route("/api/auftrag/<aid>/anfrage", methods=["POST"])
@konto_noetig
def api_anfrage(aid):
    eigener_auftrag(aid, fehlt_ok=True)
    daten = request.get_json(silent=True)
    daten = daten if isinstance(daten, dict) else {}
    fahrzeug = daten.get("fahrzeug") if isinstance(daten.get("fahrzeug"), dict) else {}
    wunsch = [str(o) for o in daten.get("wunsch")] if isinstance(daten.get("wunsch"), list) else []
    try:
        auftrag = anfrage_abschicken(aid, fahrzeug, wunsch, str(daten.get("nachricht") or ""),
                                     str(daten.get("kontakt") or ""), str(daten.get("ecu") or ""), pkw=daten.get("pkw") is True)
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422
    return jsonify(api_auftrag(auftrag))


@app.route("/api/auftrag/<aid>")
@konto_noetig
def api_auftrag_status(aid):
    auftrag = eigener_auftrag(aid)
    if zahlung_offen(auftrag):   # falls die Meldung von Stripe (Webhook) noch fehlt: selbst nachfragen
        auftrag = stripe_pruefen(auftrag)
    return jsonify(api_auftrag(auftrag))


@app.route("/api/auftrag/<aid>/bezahlen", methods=["POST"])
@konto_noetig
def api_bezahlen(aid):
    eigener_auftrag(aid, fehlt_ok=True)
    daten = request.get_json(silent=True)
    daten = daten if isinstance(daten, dict) else {}
    try:
        return jsonify(url=bezahlen_starten(aid, daten.get("zustimmung") is True))
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422


def ecu_namen() -> list:
    """Bisher von Hand vergebene Steuergeraete-Namen (Vorschlagsliste)."""
    return sorted(set((lade_config().get("ecu_zuordnung") or {}).values()), key=str.lower)


def ecu_gruppen() -> dict:
    """{ECU-Name: [Nummern]} fuer die Liste im Archiv. Ueber das File gemerkte Zuordnungen (ohne Nummern im File)
    erscheinen als „File <Archivname>“."""
    gruppen, dateien = {}, None
    for nummer, name in sorted((lade_config().get("ecu_zuordnung") or {}).items()):
        if nummer.startswith("sha256:"):
            if dateien is None:
                dateien = {e.get("sha256") or e.get("ori_sha256"): e["name"] for e in oneclick.lade_index()["eintraege"]}
            nummer = f"File „{dateien[nummer[7:]]}“" if nummer[7:] in dateien else f"File {nummer[7:17]}…"
        gruppen.setdefault(name, []).append(nummer)
    return dict(sorted(gruppen.items(), key=lambda t: t[0].lower()))


app.jinja_env.globals["ecu_namen"] = ecu_namen
app.jinja_env.globals["ecu_gruppen"] = ecu_gruppen


@app.route("/admin/ecu", methods=["POST"])
@admin_noetig
def ecu_zuordnen():
    """Steuergeraet von Hand zuordnen (Auftrag oder Archiv-Eintrag). Gemerkt wird es ueber die Software-/Teilenummern
    im File: jedes spaetere File mit diesen Nummern wird automatisch so erkannt. Leerer Name = Zuordnung vergessen."""
    aid, archiv_name = request.form.get("auftrag", ""), request.form.get("archiv", "")
    vergessen = request.form.get("vergessen", "")
    zurueck = url_for("admin_archiv") + "#ecu"
    name = ecu_kunde_pruefen(request.form.get("ecu", ""))
    zuordnung = dict(lade_config().get("ecu_zuordnung") or {})
    if vergessen:   # aus der Liste "Gemerkte Steuergeraete"
        nummern = [n for n, e in zuordnung.items() if e == vergessen]
        name = ""
    else:
        if aid:
            lade_auftrag(aid)   # 404 bei unbekannter Nummer
            daten = (AUFTRAEGE / aid / "ori.bin").read_bytes()
            zurueck = url_for("auftrag_ansicht", aid=aid)
        else:
            e = next((x for x in oneclick.lade_index()["eintraege"] if x["name"] == archiv_name), None)
            if e is None:
                abort(404)
            daten = oneclick.archiv_datei(e).read_bytes()
        nummern = oneclick.merk_schluessel(oneclick.erkenne(daten))   # Nummern im File, sonst das File selbst
    for n in nummern:
        if name:
            zuordnung[n] = name
        else:
            zuordnung.pop(n, None)
    if nummern:
        speichere_config({"ecu_zuordnung": zuordnung})
        with index_sperre:
            oneclick.ecu_im_index_nachtragen()
    # Auftraege mit diesen Nummern (ohne selbst erkannte ECU) gleich mit anpassen
    with sperre:
        for a in alle_auftraege():
            eigene = set((a.get("software") or "").split(", "))
            if (a["id"] == aid or eigene & set(nummern)) and (a.get("ecu") in (None, "", "?") or a.get("ecu_gemerkt")):
                a["ecu"] = name or "?"
                a.pop("ecu_gemerkt", None)
                if name:
                    a["ecu_gemerkt"] = True   # von Hand -> bleibt im Admin aenderbar
                speichere_auftrag(a)
    if vergessen:
        flash(f"Zuordnung „{vergessen}“ vergessen.")
    elif not nummern:
        flash("In diesem File steht keine lesbare Software- oder Teilenummer – das Steuergerät kann nicht gemerkt werden"
              + (" (für diesen Auftrag ist es eingetragen)." if aid and name else "."))
    elif name and all(n.startswith("sha256:") for n in nummern):
        flash(f"Gemerkt: Dieses File hat keine lesbare Software- oder Teilenummer – es wird über das File selbst als „{name}“ "
              "erkannt, auch wenn ein Kunde genau dieses Original hochlädt.")
    elif name:
        flash(f"Gemerkt: Files mit {', '.join(nummern)} werden ab jetzt als „{name}“ erkannt.")
    else:
        flash("Zuordnung entfernt.")
    return redirect(zurueck)


@app.route("/auftrag/<aid>")
@admin_noetig
def auftrag_ansicht(aid):
    a = lade_auftrag(aid)
    chat = finde_ticket(a.get("ticket") or "") if session.get("admin") else None
    mp_archiv = mp_ziel = None
    if a.get("option") == oneclick.MAPPACK and a["status"] == "WARTET" and session.get("admin"):
        ori = (AUFTRAEGE / aid / "ori.bin").read_bytes()
        mp_archiv = oneclick.mappack_treffer(ori)         # fertiges Map Pack im Archiv?
        mp_ziel = oneclick.identisches_original(ori)      # hier wuerde ein neues Map Pack abgelegt
    return render_template("auftrag.html", a=a, hat_file=hat_file(aid), chat=api_ticket(chat) if chat else None,
                           fahrzeug_felder=FAHRZEUG_FELDER, zahlung=zahlung_aktiv(), euro=euro,
                           stripe_key=lade_config().get("stripe_key", ""), mp_archiv=mp_archiv, mp_ziel=mp_ziel,
                           mp_ziel_hat=bool(mp_ziel) and oneclick.mappack_pfad(mp_ziel).is_file())


@app.route("/auftrag/<aid>/status")
@admin_noetig
def auftrag_status(aid):
    return jsonify(status=lade_auftrag(aid)["status"])


@app.route("/auftrag/<aid>/download")
@app.route("/api/auftrag/<aid>/download")
def download(aid):
    admin = bool(session.get("admin")) or download_erlaubt()
    if admin:
        auftrag = lade_auftrag(aid)
    else:   # Kunde: nur mit Anmeldung und nur eigene Auftraege
        gefunden = konto_aus_anfrage()
        if not gefunden:
            return jsonify(fehler="Bitte melde dich an.", anmelden=True), 401
        g.konto = gefunden[0]
        auftrag = eigener_auftrag(aid)
    if auftrag["status"] != "FREIGEGEBEN" and not (admin and auftrag["status"] != "ENTWURF"):
        abort(403)
    if not hat_file(aid):
        abort(404)
    if not admin and zahlung_offen(auftrag):
        auftrag = stripe_pruefen(auftrag)
        if zahlung_offen(auftrag):
            return jsonify(fehler="Bitte zuerst bezahlen – danach kannst du das File herunterladen."), 402
    # immer als Datei ausliefern - auch das Map Pack (.json), sonst liest die Kundenseite es als Antwort statt als Download
    return send_file(AUFTRAEGE / aid / "ergebnis.bin", as_attachment=True, download_name=download_dateiname(auftrag),
                     mimetype="application/octet-stream")


DOWNLOAD_PRAEFIX = "GH-MAPPING"   # steht vor jedem File, das Kunden herunterladen


def download_dateiname(auftrag: dict) -> str:
    """z. B. GH-MAPPING_Golf7_ORI_stage1.bin - Name des Kunden-Originals, davor die Firma, dahinter die Loesung.
    Laedt ein Kunde ein File von uns wieder hoch (z. B. fuers Original), kommt die Firma nicht doppelt davor."""
    stamm = re.sub(rf"^(?:{re.escape(DOWNLOAD_PRAEFIX)}[ _-]*)+", "", Path(auftrag["datei"]).stem, flags=re.I) or "file"
    if auftrag.get("option") == oneclick.MAPPACK:
        return f"{DOWNLOAD_PRAEFIX}_{stamm}_MapPack.json"
    return f"{DOWNLOAD_PRAEFIX}_{stamm}_{auftrag['option']}.bin"


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@app.route("/auftrag/<aid>/original")
@admin_noetig
def original(aid):
    auftrag = lade_auftrag(aid)
    return send_file(AUFTRAEGE / aid / "ori.bin", as_attachment=True, download_name=auftrag["datei"])


@app.route("/admin")
@admin_noetig
def admin():
    alle = [a for a in alle_auftraege() if a["status"] != "ENTWURF"]
    wartend = [a for a in alle if a["status"] == "WARTET"]
    return render_template("admin.html", wartend=wartend, alle=alle[:100],
                           archiv=len(oneclick.lade_index()["eintraege"]), index_neubau=oneclick.index_neubau_laeuft(),
                           freigegeben=sum(a["status"] == "FREIGEGEBEN" for a in alle),
                           telegram=bool(lade_config().get("telegram_chat_id")),
                           zahlung=zahlung_aktiv(), euro=euro,
                           bezahlt=sum(a.get("betrag") or 0 for a in alle if a.get("bezahlt")))


# ---------------------------------------------------------------------------
# Umsatz: eigenes Umsatzbuch, damit die Zahlen auch nach dem automatischen Loeschen
# alter Auftraege erhalten bleiben (nur Datum, Betrag, Loesung, Konto - keine Dateien)
# ---------------------------------------------------------------------------
UMSATZ_DATEI = BASE / "umsatz.json"
umsatz_sperre = threading.Lock()
MONATE_KURZ = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]


def lade_umsatz() -> list:
    try:
        return json.loads(UMSATZ_DATEI.read_text()) if UMSATZ_DATEI.exists() else []
    except (OSError, ValueError):
        return []


def umsatz_eintrag(a: dict) -> dict:
    return {"id": a["id"], "am": a.get("bezahlt_am") or a.get("zeit", ""), "betrag": a.get("betrag") or a.get("preis") or 0,
            "option": a.get("option") or "", "konto": a.get("konto") or "", "typ": a.get("typ", "auftrag")}


def umsatz_buchen(a: dict):
    umsatz_eintrag_buchen(umsatz_eintrag(a))


def umsatz_eintrag_buchen(e: dict):
    """Eine Zahlung ins Umsatzbuch (jede nur einmal)."""
    with umsatz_sperre:
        alle = lade_umsatz()
        if not any(x["id"] == e["id"] for x in alle):
            alle.append(e)
            json_speichern(UMSATZ_DATEI, alle)


def umsatz_stornieren(eid: str):
    """Erstattete Zahlung (z. B. stornierte WinOLS-Bestellung) nicht mehr mitzaehlen - bleibt aber im Buch stehen."""
    with umsatz_sperre:
        alle = lade_umsatz()
        for x in alle:
            if x["id"] == eid:
                x["storniert"] = True
        json_speichern(UMSATZ_DATEI, alle)


def umsatz_buchungen() -> list:
    """Alle Zahlungen. Bezahlte Auftraege, die noch nicht im Umsatzbuch stehen (z. B. von vor dieser
    Funktion), werden dabei nachgetragen."""
    with umsatz_sperre:
        alle = lade_umsatz()
        bekannt = {e["id"] for e in alle}
        neu = [umsatz_eintrag(a) for a in alle_auftraege() if a.get("bezahlt") and a["id"] not in bekannt]
        if neu:
            alle += neu
            json_speichern(UMSATZ_DATEI, alle)
    return alle


def umsatz_auswertung(heute=None) -> dict:
    heute = heute or datetime.now()
    buchungen = umsatz_buchungen()
    # die letzten 12 Monate inkl. des laufenden
    schluessel = []
    j, m = heute.year, heute.month
    for _ in range(12):
        schluessel.append(f"{j:04d}-{m:02d}")
        j, m = (j, m - 1) if m > 1 else (j - 1, 12)
    schluessel.reverse()
    monate = {k: {"umsatz": 0, "anzahl": 0} for k in schluessel}
    loesungen, kunden = {}, {}
    namen = option_namen()
    for b in buchungen:
        k = (b.get("am") or "")[:7]
        if k not in monate or b.get("storniert"):
            continue
        monate[k]["umsatz"] += b["betrag"]
        monate[k]["anzahl"] += 1
        name = b.get("name") or (namen[b["option"]] if b.get("option") else "Sonstiges")
        loesungen.setdefault(name, {"umsatz": 0, "anzahl": 0})
        loesungen[name]["umsatz"] += b["betrag"]
        loesungen[name]["anzahl"] += 1
        konto = b.get("konto") or ""
        anzeige = ("gelöschtes Konto" if konto.startswith("gelöscht:") else konto) or "ohne Konto"
        kunden.setdefault(anzeige, {"umsatz": 0, "anzahl": 0})
        kunden[anzeige]["umsatz"] += b["betrag"]
        kunden[anzeige]["anzahl"] += 1
    liste = [{"schluessel": k, "name": f"{MONATE_KURZ[int(k[5:]) - 1]} {k[2:4]}",
              "lang": f"{MONATE_KURZ[int(k[5:]) - 1]} {k[:4]}", **v} for k, v in monate.items()]
    # Achse in glatten Euro-Stufen (hoechstens 4 Linien ueber der Null)
    hoechst = max(x["umsatz"] for x in liste)
    stufe = 0
    for s in (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000):
        stufe = s * 100
        if hoechst <= stufe * 4:
            break
    achse_max = -(-hoechst // stufe) * stufe if hoechst else 0
    linien = [achse_max - i * stufe for i in range(achse_max // stufe)] if achse_max else []
    jetzt, vor = liste[-1], liste[-2]
    summe = sum(x["umsatz"] for x in liste)
    anzahl = sum(x["anzahl"] for x in liste)
    monat_jetzt = heute.strftime("%Y-%m")
    konten = lade_kunden()
    return {
        "monate": liste, "achse_max": achse_max, "linien": linien,
        "monat": jetzt, "vormonat": vor,
        "veraenderung": round((jetzt["umsatz"] - vor["umsatz"]) * 100 / vor["umsatz"]) if vor["umsatz"] else None,
        "summe": summe, "anzahl": anzahl, "schnitt": summe // anzahl if anzahl else 0,
        "kunden_gesamt": len(konten), "kunden_neu": sum((k.get("seit") or "").startswith(monat_jetzt) for k in konten.values()),
        "loesungen": sorted(loesungen.items(), key=lambda x: -x[1]["umsatz"])[:8],
        "kunden": sorted(kunden.items(), key=lambda x: -x[1]["umsatz"])[:10],
    }


@app.route("/admin/umsatz")
@admin_noetig
def admin_umsatz():
    return render_template("umsatz.html", u=umsatz_auswertung(), euro=euro, zahlung=zahlung_aktiv())


@app.route("/admin/suche")
@admin_noetig
def auftrag_suche():
    """Auftrag ueber die Kurz-Nummer finden (der Kunde schickt sie per WhatsApp)."""
    q = re.sub(r"[^0-9a-f]", "", request.args.get("q", "").lower())
    if len(q) < 4:
        flash("Bitte mindestens die ersten 4 Zeichen der Auftrags-Nr. eingeben.")
        return redirect(url_for("admin"))
    treffer = [a for a in alle_auftraege() if a["id"].startswith(q) and a["status"] != "ENTWURF"]
    if len(treffer) == 1:
        return redirect(url_for("auftrag_ansicht", aid=treffer[0]["id"]))
    flash("Kein Auftrag mit dieser Nummer gefunden (vielleicht schon gelöscht)." if not treffer
          else f"{len(treffer)} Aufträge passen – bitte mehr Zeichen eingeben.")
    return redirect(url_for("admin"))


# ---------------------------------------------------------------------------
# Support-Tickets: Kunde schreibt aus dem Programm, Admin antwortet im Admin-Bereich
# ---------------------------------------------------------------------------

TICKET_THEMEN = {"file": "Problem mit einem File", "auto": "Fehler am Auto nach dem Aufspielen",
                 "bestellung": "Frage zu Bestellung / Zahlung", "sonstiges": "Sonstiges",
                 "sonderfunktion": "Anfrage Sonderfunktion (Launch, Antilag, NLS, Mapswitch)",
                 "rueckfrage": "Rückfrage zu deinem Auftrag"}   # startet der Admin am Auftrag
TICKET_STATUS = {"OFFEN": "Offen", "BEANTWORTET": "Beantwortet", "GESCHLOSSEN": "Geschlossen"}
ticket_sperre = threading.Lock()


def finde_ticket(tid: str):
    if not re.fullmatch(r"[0-9a-f]{32}", tid or ""):
        return None
    pfad = TICKETS / f"{tid}.json"
    return json.loads(pfad.read_text()) if pfad.exists() else None


def speichere_ticket(t: dict):
    TICKETS.mkdir(parents=True, exist_ok=True)
    json_speichern(TICKETS / f"{t['id']}.json", t)


def alle_tickets() -> list:
    if not TICKETS.exists():
        return []
    liste = []
    for p in TICKETS.glob("*.json"):
        try:
            liste.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return sorted(liste, key=lambda t: t["nachrichten"][-1]["zeit"] if t.get("nachrichten") else t["zeit"], reverse=True)


def api_ticket(t: dict) -> dict:
    a = finde_auftrag(t.get("auftrag") or "") if t.get("auftrag") else None
    return {"id": t["id"], "kurz": t["id"][:6], "thema": t["thema"], "thema_text": TICKET_THEMEN.get(t["thema"], t["thema"]),
            "status": t["status"], "status_text": TICKET_STATUS.get(t["status"], t["status"]), "zeit": t["zeit"],
            "auftrag": t.get("auftrag") or "", "datei": (a or {}).get("datei", ""),
            "nachrichten": [{"von": n["von"], "text": n["text"], "zeit": n["zeit"], **({"datei": n["datei"]} if n.get("datei") else {})}
                            for n in t.get("nachrichten", [])]}


def ticket_anhang(t: dict, fid: str):
    """(Pfad, Dateiname) eines Anhangs im Ticket - nur Dateien, die wirklich an einer Nachricht haengen."""
    if not re.fullmatch(r"[0-9a-f]{12}", fid or ""):
        return None
    for n in t.get("nachrichten", []):
        d = n.get("datei")
        if d and d.get("id") == fid:
            pfad = TICKETS / "anhang" / t["id"] / fid
            return (pfad, d["name"]) if pfad.exists() else None
    return None


def ticket_text(t: dict, neu: bool) -> str:
    """Datensparsam fuer Telegram: nur Nummer und Thema, kein Nachrichtentext, keine Kontaktdaten."""
    zeile = f"🎫 <b>{'Neues Support-Ticket' if neu else 'Neue Nachricht im Ticket'}</b> #{t['id'][:6]}\n{TICKET_THEMEN.get(t['thema'], '')}"
    basis = (lade_config().get("basis_url") or "").rstrip("/")
    return zeile + (f"\n{basis}/admin/ticket/{t['id']}" if basis else "")


def ticket_melden(t: dict, neu: bool):
    chat = lade_config().get("telegram_chat_id")
    if chat:
        telegram_api("sendMessage", {"chat_id": chat, "text": ticket_text(t, neu), "parse_mode": "HTML",
                                     "disable_web_page_preview": True})


def ticket_text_pruefen(text) -> str:
    text = str(text or "").strip()[:3000]
    if len(text) < 3:
        raise Abgelehnt("Bitte beschreibe kurz dein Anliegen.")
    return text


TICKET_ANHAENGE_KUNDE = 20   # Dateien pro Ticket vom Kunden


def ticket_eingabe() -> tuple[dict, object]:
    """Daten einer Ticket-Nachricht aus dem Programm: JSON oder (mit Datei) multipart."""
    if request.files or request.form:
        return request.form.to_dict(), request.files.get("datei")
    daten = request.get_json(silent=True)
    return (daten if isinstance(daten, dict) else {}), None


def ticket_datei_lesen(datei) -> tuple[str, bytes] | None:
    """Hochgeladene Datei pruefen. None = keine Datei; Abgelehnt bei leerer oder unzulaessiger Datei."""
    if not datei or not datei.filename:
        return None
    roh = PurePosixPath(datei.filename.replace("\\", "/")).name
    # Umlaute lesbar umschreiben statt "-" ("Prüfstand Log.csv" -> "Pruefstand-Log.csv"). Vorher NFC: der Mac
    # liefert Umlaute in Dateinamen oft zerlegt (u + Trema als zwei Zeichen)
    roh = unicodedata.normalize("NFC", roh).translate(
        str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"}))
    endung = sicherer_name(PurePosixPath(roh).suffix)[:10]          # Endung bleibt auch bei langen Namen
    name = sicherer_name(PurePosixPath(roh).stem if endung != "unbenannt" else roh)
    name = name + "." + endung if endung != "unbenannt" and name != "unbenannt" else name
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name):   # unter Windows nicht speicherbar
        name = "datei-" + name
    if oneclick.abgas_datei(name):
        raise Abgelehnt("Files zur Abschaltung der Abgasreinigung werden nicht unterstützt.")
    daten = datei.read()
    if not daten:
        raise Abgelehnt("Die Datei ist leer.")
    return name, daten


def ticket_datei_ablegen(tid: str, name: str, daten: bytes) -> dict:
    fid = uuid.uuid4().hex[:12]
    ordner = TICKETS / "anhang" / tid
    ordner.mkdir(parents=True, exist_ok=True)
    (ordner / fid).write_bytes(daten)
    return {"id": fid, "name": name, "groesse": len(daten)}


def kunde_ticket_datei(datei):
    """Datei vom Kunden pruefen inkl. Mengenbegrenzung."""
    gelesen = ticket_datei_lesen(datei)
    if gelesen:
        if zu_viele("ticketdatei", 20, 3600):
            raise Abgelehnt("Zu viele Dateien in kurzer Zeit. Bitte kurz warten.")
        merken("ticketdatei")
    return gelesen


@app.route("/api/ticket", methods=["POST"])
@konto_noetig
def api_ticket_neu():
    daten, datei = ticket_eingabe()
    try:
        thema = str(daten.get("thema") or "")
        if thema not in TICKET_THEMEN:
            raise Abgelehnt("Bitte ein Thema wählen.")
        text = ticket_text_pruefen(daten.get("text"))
        if zu_viele("ticket", 10, 3600):
            raise Abgelehnt("Zu viele Tickets in kurzer Zeit. Bitte später nochmal versuchen.")
        gelesen = kunde_ticket_datei(datei)
        merken("ticket")
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422
    aid = str(daten.get("auftrag") or "")
    a = finde_auftrag(aid)
    if a and g.konto and a.get("konto") not in (None, "", g.konto):   # nur eigene Auftraege verknuepfen
        a = None
    jetzt = datetime.now().isoformat(timespec="seconds")
    t = {"id": uuid.uuid4().hex, "thema": thema, "status": "OFFEN", "zeit": jetzt, "konto": g.konto or "",
         "auftrag": aid if a else "", "kontakt": str(daten.get("kontakt") or "").strip()[:100],
         "nachrichten": [{"von": "kunde", "text": text, "zeit": jetzt}]}
    with ticket_sperre:
        if gelesen:
            t["nachrichten"][0]["datei"] = ticket_datei_ablegen(t["id"], *gelesen)
        speichere_ticket(t)
    threading.Thread(target=ticket_melden, args=(t, True), daemon=True).start()
    return jsonify(api_ticket(t))


@app.route("/api/ticket/<tid>")
@konto_noetig
def api_ticket_lesen(tid):
    t = eigenes_ticket(tid)
    if t is None:
        return jsonify(fehler="Ticket nicht gefunden (vielleicht schon gelöscht)."), 404
    return jsonify(api_ticket(t))


@app.route("/api/ticket/<tid>/datei/<fid>")
@konto_noetig
def api_ticket_datei(tid, fid):
    t = eigenes_ticket(tid)
    anhang = ticket_anhang(t, fid) if t else None
    if anhang is None:
        return jsonify(fehler="Datei nicht gefunden (vielleicht schon gelöscht)."), 404
    return send_file(anhang[0], as_attachment=True, download_name=anhang[1], mimetype="application/octet-stream")


@app.route("/api/ticket/<tid>/nachricht", methods=["POST"])
@konto_noetig
def api_ticket_nachricht(tid):
    daten, datei = ticket_eingabe()
    if eigenes_ticket(tid) is None:
        return jsonify(fehler="Ticket nicht gefunden (vielleicht schon gelöscht)."), 404
    try:
        text = str(daten.get("text") or "").strip()[:3000]
        if not (datei and datei.filename):
            text = ticket_text_pruefen(text)
        if zu_viele("ticketnachricht", 30, 3600):
            raise Abgelehnt("Zu viele Nachrichten in kurzer Zeit. Bitte kurz warten.")
        gelesen = kunde_ticket_datei(datei)
        merken("ticketnachricht")
    except Abgelehnt as e:
        return jsonify(fehler=str(e)), 422
    with ticket_sperre:
        t = finde_ticket(tid)
        if t is None:
            return jsonify(fehler="Ticket nicht gefunden (vielleicht schon gelöscht)."), 404
        if len(t["nachrichten"]) >= 200:
            return jsonify(fehler="Dieses Ticket ist voll. Bitte ein neues Ticket öffnen."), 422
        n = {"von": "kunde", "text": text, "zeit": datetime.now().isoformat(timespec="seconds")}
        if gelesen:
            if sum(1 for x in t["nachrichten"] if x["von"] == "kunde" and x.get("datei")) >= TICKET_ANHAENGE_KUNDE:
                return jsonify(fehler="In diesem Ticket sind schon genug Dateien. Bitte ein neues Ticket öffnen."), 422
            n["datei"] = ticket_datei_ablegen(tid, *gelesen)
        t["nachrichten"].append(n)
        t["status"] = "OFFEN"
        speichere_ticket(t)
    threading.Thread(target=ticket_melden, args=(t, False), daemon=True).start()
    return jsonify(api_ticket(t))


@app.route("/admin/tickets")
@admin_noetig
def admin_tickets():
    tickets = alle_tickets()
    tickets.sort(key=lambda t: t["status"] != "OFFEN")   # offene zuerst (sonst neueste zuerst)
    return render_template("tickets.html", tickets=[api_ticket(t) | {"kontakt": t.get("kontakt", ""), "konto": t.get("konto", "")}
                                                    for t in tickets])


@app.route("/admin/ticket/<tid>/daten")
@admin_noetig
def admin_ticket_daten(tid):
    """Fuer das automatische Nachladen auf der Ticket-Seite."""
    t = finde_ticket(tid)
    if t is None:
        return jsonify(fehler="nicht gefunden"), 404
    return jsonify(api_ticket(t))


@app.route("/admin/tickets/stand")
@admin_noetig
def admin_tickets_stand():
    """Fuer die Ticket-Liste: aendert sich, sobald irgendwo eine Nachricht dazukommt."""
    return jsonify(stand=[[t["id"], len(t.get("nachrichten", [])), t["status"]] for t in alle_tickets()])


@app.route("/admin/ticket/<tid>/datei/<fid>")
@admin_noetig
def admin_ticket_datei(tid, fid):
    t = finde_ticket(tid)
    anhang = ticket_anhang(t, fid) if t else None
    if anhang is None:
        abort(404)
    return send_file(anhang[0], as_attachment=True, download_name=anhang[1], mimetype="application/octet-stream")


@app.route("/admin/ticket/<tid>", methods=["GET", "POST"])
@admin_noetig
def admin_ticket(tid):
    t = finde_ticket(tid)
    if t is None:
        abort(404)
    if request.method == "POST":
        aktion = request.form.get("aktion")
        with ticket_sperre:
            t = finde_ticket(tid)
            if aktion == "antworten":
                text = request.form.get("text", "").strip()[:5000]
                try:
                    gelesen = ticket_datei_lesen(request.files.get("datei"))
                except Abgelehnt as e:
                    flash("Nicht gesendet – " + str(e))
                    return redirect(url_for("admin_ticket", tid=tid))
                anhang = ticket_datei_ablegen(tid, *gelesen) if gelesen else None
                if text or anhang:
                    n = {"von": "admin", "text": text, "zeit": datetime.now().isoformat(timespec="seconds")}
                    if anhang:
                        n["datei"] = anhang
                    t["nachrichten"].append(n)
                    t["status"] = "BEANTWORTET"
                    support_mailen(t)
                    flash("Antwort gesendet – der Kunde sieht sie in seinem Konto unter „Support“." + (f" Datei „{anhang['name']}“ ist angehängt." if anhang else ""))
                else:
                    flash("Bitte eine Antwort eintippen oder eine Datei anhängen.")
            elif aktion == "schliessen":
                t["status"] = "GESCHLOSSEN"
                flash("Ticket geschlossen.")
            elif aktion == "oeffnen":
                t["status"] = "OFFEN"
                flash("Ticket wieder geöffnet.")
            speichere_ticket(t)
        return redirect(url_for("admin_ticket", tid=tid))
    return render_template("ticket.html", t=api_ticket(t) | {"kontakt": t.get("kontakt", ""), "konto": t.get("konto", "")},
                           auftrag=finde_auftrag(t.get("auftrag") or "") if t.get("auftrag") else None)


@app.route("/admin/auftrag/<aid>/rueckfrage", methods=["POST"])
@admin_noetig
def admin_rueckfrage(aid):
    """Admin schreibt dem Kunden zu einem Auftrag/einer Anfrage - der Chat erscheint im Konto des Kunden."""
    text = request.form.get("text", "").strip()[:5000]
    try:
        gelesen = ticket_datei_lesen(request.files.get("datei"))
    except Abgelehnt as e:
        flash("Nicht gesendet – " + str(e))
        return redirect(url_for("auftrag_ansicht", aid=aid))
    if not text and not gelesen:
        flash("Bitte eine Nachricht eintippen oder eine Datei anhängen.")
        return redirect(url_for("auftrag_ansicht", aid=aid))
    with sperre:
        auftrag = finde_auftrag(aid)
        if auftrag is None:
            abort(404)
        jetzt = datetime.now().isoformat(timespec="seconds")
        with ticket_sperre:
            t = finde_ticket(auftrag.get("ticket") or "")
            if t is None:
                t = {"id": uuid.uuid4().hex, "thema": "rueckfrage", "status": "BEANTWORTET", "zeit": jetzt, "auftrag": aid,
                     "konto": auftrag.get("konto", ""), "kontakt": auftrag.get("kunde", "") if auftrag.get("kunde") != "–" else "", "nachrichten": []}
            n = {"von": "admin", "text": text, "zeit": jetzt}
            if gelesen:
                n["datei"] = ticket_datei_ablegen(t["id"], *gelesen)
            t["nachrichten"].append(n)
            t["status"] = "BEANTWORTET"
            support_mailen(t, rueckfrage=True)
            speichere_ticket(t)
        if auftrag.get("ticket") != t["id"]:
            auftrag["ticket"] = t["id"]
            speichere_auftrag(auftrag)
    flash("Nachricht gesendet – der Kunde sieht sie in wenigen Sekunden in seinem Konto. Seine Antwort kommt hier im Chat an.")
    return redirect(url_for("admin_ticket", tid=t["id"]))


@app.route("/admin/wartend")
@admin_noetig
def admin_wartend():
    return jsonify(ids=[a["id"] for a in alle_auftraege() if a["status"] == "WARTET"])


@app.route("/admin/auftrag/<aid>/entscheiden", methods=["POST"])
@admin_noetig
def admin_entscheiden(aid):
    freigeben = request.form.get("aktion") == "ok"
    try:
        preis = cent_aus(request.form["preis"]) if request.form.get("preis", "").strip() else None
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("auftrag_ansicht", aid=aid))
    flash(entscheide(aid, freigeben, request.form.get("grund", ""), wer=session["benutzer"], preis=preis))
    zurueck = request.form.get("zurueck", "")
    if not (zurueck.startswith("/") and not zurueck.startswith("//")):   # nur Seiten dieses Servers
        zurueck = url_for("auftrag_ansicht", aid=aid)
    return redirect(zurueck)


@app.route("/admin/auftrag/<aid>/annehmen", methods=["POST"])
@admin_noetig
def anfrage_annehmen(aid):
    """Anfrage (z. B. Map Pack) nach dem Ansehen des Files annehmen - der Kunde bekommt Bescheid.
    Danach laedt der Admin das fertige File hoch (oder lehnt doch noch ab)."""
    with sperre:
        auftrag = lade_auftrag(aid)
        if auftrag.get("typ") != "anfrage" or auftrag["status"] != "WARTET":
            flash(f"Auftrag ist schon {STATUS_TEXT[auftrag['status']].lower()}.")
            return redirect(url_for("auftrag_ansicht", aid=aid))
        if auftrag.get("angenommen"):
            flash("Die Anfrage ist schon angenommen.")
            return redirect(url_for("auftrag_ansicht", aid=aid))
        auftrag["angenommen"] = datetime.now().isoformat(timespec="seconds")
        auftrag["angenommen_von"] = session["benutzer"]
        speichere_auftrag(auftrag)
    annahme_mailen(auftrag)
    flash("Anfrage angenommen – der Kunde bekommt Bescheid. Lade jetzt das fertige Map Pack hoch."
          if auftrag.get("option") == oneclick.MAPPACK else "Anfrage angenommen – der Kunde bekommt Bescheid.")
    return redirect(url_for("auftrag_ansicht", aid=aid))


@app.route("/admin/auftrag/<aid>/kennungen")
@admin_noetig
def auftrag_kennungen(aid):
    """Kennungen im File des Kunden ansehen (Steuergeraet, Hardware-, Softwarenummer) - nur lesen."""
    a = lade_auftrag(aid)
    daten = (AUFTRAEGE / aid / "ori.bin").read_bytes()
    wichtig, weitere = kennungen_lesen(daten)
    return render_template("kennungen.html", titel=f"Kennungen: {a['datei']}", e=None, a=a, wichtig=wichtig, weitere=weitere,
                           groesse=len(daten))


@app.route("/admin/auftrag/<aid>/fertig", methods=["POST"])
@admin_noetig
def fertig_hochladen(aid):
    """Selbst bearbeitetes File hochladen und freigeben, optional ins Archiv uebernehmen."""
    lade_auftrag(aid)
    datei = request.files.get("datei")
    if not datei or not datei.filename:
        flash("Bitte die fertige Datei auswählen.")
        return redirect(url_for("auftrag_ansicht", aid=aid))
    try:
        preis = cent_aus(request.form["preis"]) if request.form.get("preis", "").strip() else None
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("auftrag_ansicht", aid=aid))
    daten = datei.read()
    ori = (AUFTRAEGE / aid / "ori.bin").read_bytes()
    mappack = lade_auftrag(aid).get("option") == oneclick.MAPPACK
    if mappack and not lade_auftrag(aid).get("angenommen"):
        flash("Bitte sieh dir das File zuerst an und nimm die Anfrage an – danach kannst du das Map Pack hochladen.")
        return redirect(url_for("auftrag_ansicht", aid=aid))
    if mappack:   # Map Pack: WinOLS-Export als .json statt eines Steuergeraete-Files, immer zum festen Preis
        preis = None
        try:
            mappack_pruefen(datei.filename, daten)
        except ValueError as e:
            flash(str(e))
            return redirect(url_for("auftrag_ansicht", aid=aid))
    elif len(daten) != len(ori):
        flash("Die fertige Datei hat eine andere Größe als das Original.")
        return redirect(url_for("auftrag_ansicht", aid=aid))

    with sperre:
        auftrag = lade_auftrag(aid)
        if auftrag["status"] != "WARTET":
            flash(f"Auftrag ist schon {STATUS_TEXT[auftrag['status']].lower()}.")
            return redirect(url_for("auftrag_ansicht", aid=aid))
        (AUFTRAEGE / aid / "ergebnis.bin").write_bytes(daten)
        auftrag["art"] = "eigenes File"
        speichere_auftrag(auftrag)
    meldung = entscheide(aid, True, wer=session["benutzer"], preis=preis)

    if mappack:
        meldung += mappack_ablegen(ori, daten)
    name = "" if mappack else request.form.get("archiv_name", "").strip()
    if name:
        try:
            if "+" in auftrag["option"]:
                raise ValueError("Kombinationen werden nicht ins Archiv übernommen, nur einzelne Lösungen.")
            with index_sperre:
                oneclick.lerne(ori, daten, name, auftrag["option"])
            meldung += f" Als '{name}' ins Archiv übernommen."
        except ValueError as e:
            meldung += f" Nicht ins Archiv übernommen: {e}"
    flash(meldung)
    return redirect(url_for("auftrag_ansicht", aid=aid))


def mappack_pruefen(dateiname: str, daten: bytes):
    """Hochgeladenes Map Pack: .json mit gueltigem Inhalt (WinOLS-Export). Wirft ValueError."""
    try:
        if not dateiname.lower().endswith(".json"):
            raise ValueError
        json.loads(daten.decode("utf-8-sig"))
    except ValueError:
        raise ValueError("Bitte das Map Pack als .json-Datei hochladen (aus WinOLS exportiert).") from None


def mappack_ablegen(ori: bytes, daten: bytes) -> str:
    """Nach dem Hochladen zu einer Anfrage: Map Pack auf Wunsch im Archiv ablegen - beim gleichen Original
    oder als neuer Eintrag mit dem Original des Kunden. Ueberschreibt nie. Rueckgabe: Text fuer die Meldung."""
    neu_name = request.form.get("mappack_name", "").strip()
    if request.form.get("mappack_archiv") != "1" and not neu_name:
        return ""
    try:
        with index_sperre:
            ziel = oneclick.identisches_original(ori)
            if ziel:
                oneclick.mappack_speichern(ziel, daten)
            else:
                ziel = neu_name
                if not ziel:
                    raise ValueError("Bitte einen Archivnamen eingeben.")
                oneclick.mappack_speichern(ziel, daten, ori)
        return f" Map Pack im Archiv bei „{ziel}“ gespeichert."
    except ValueError as e:
        return f" Map Pack nicht im Archiv gespeichert: {e}"


@app.route("/admin/auftrag/<aid>/mappack-archiv", methods=["POST"])
@admin_noetig
def mappack_aus_archiv(aid):
    """Map Pack aus dem Archiv an den Kunden schicken (auf Wunsch zugleich die Anfrage annehmen).
    Die Datei im Archiv bleibt unveraendert - der Auftrag bekommt eine Kopie."""
    zurueck = redirect(url_for("auftrag_ansicht", aid=aid))
    if lade_auftrag(aid).get("option") != oneclick.MAPPACK:
        abort(404)
    treffer = oneclick.mappack_treffer((AUFTRAEGE / aid / "ori.bin").read_bytes())
    if not treffer or treffer["name"] != request.form.get("name"):
        flash("Das passende Map Pack im Archiv hat sich geändert – bitte die Anfrage nochmal ansehen.")
        return zurueck
    daten = oneclick.mappack_pfad(treffer["name"]).read_bytes()
    with sperre:
        a = lade_auftrag(aid)
        if a["status"] != "WARTET":
            flash(f"Auftrag ist schon {STATUS_TEXT[a['status']].lower()}.")
            return zurueck
        if not a.get("angenommen"):
            if request.form.get("annehmen") != "1":
                flash("Bitte die Anfrage zuerst annehmen.")
                return zurueck
            a["angenommen"] = datetime.now().isoformat(timespec="seconds")
            a["angenommen_von"] = session["benutzer"]
        (AUFTRAEGE / aid / "ergebnis.bin").write_bytes(daten)
        a.update(art="mappack archiv", quelle=treffer["name"])
        speichere_auftrag(a)
    meldung = entscheide(aid, True, wer=session["benutzer"])
    flash(f"{meldung} Map Pack aus dem Archiv („{treffer['name']}“) an den Kunden geschickt.")
    return zurueck


@app.route("/admin/index", methods=["POST"])
@admin_noetig
def index_neu():
    with index_sperre:
        oneclick.baue_index()
    flash("Archiv neu eingelesen.")
    return redirect(url_for("admin"))


# ---------------------------------------------------------------------------
# Aufraeumen
# ---------------------------------------------------------------------------

def sicherer_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")[:120] or "unbenannt"


def aufraeumen() -> int:
    """Alte, erledigte Auftraege und nicht abgeschlossene Entwuerfe loeschen. Das Archiv bleibt unangetastet."""
    tage = int(lade_config().get("aufbewahrung_tage", 90) or 0) or 36500   # 0 = nie
    grenze = datetime.now() - timedelta(days=tage)
    entwurf_grenze = datetime.now() - timedelta(days=1)
    geloescht = 0
    for a in alle_auftraege():
        zeit = datetime.fromisoformat(a["zeit"])
        if (a["status"] == "ENTWURF" and zeit < entwurf_grenze) or \
                (a["status"] not in ("WARTET", "ENTWURF") and zeit < grenze):
            shutil.rmtree(AUFTRAEGE / a["id"], ignore_errors=True)
            geloescht += 1
    for t in alle_tickets():   # Tickets: nach der Aufbewahrungsfrist ab der letzten Nachricht
        letzte = t["nachrichten"][-1]["zeit"] if t.get("nachrichten") else t["zeit"]
        if datetime.fromisoformat(letzte) < grenze:
            (TICKETS / f"{t['id']}.json").unlink(missing_ok=True)
            shutil.rmtree(TICKETS / "anhang" / t["id"], ignore_errors=True)
    return geloescht


def hintergrund():
    """Alle 6 Stunden aufraeumen."""
    while True:
        try:
            n = aufraeumen()
            if n:
                print(f"Aufgeräumt: {n} alte Aufträge gelöscht.")
        except Exception as e:  # Hintergrund darf nie sterben
            print(f"Hintergrund-Fehler: {e}", file=sys.stderr)
        time.sleep(6 * 3600)


# ---------------------------------------------------------------------------
# Admin: Archiv
# ---------------------------------------------------------------------------

def flache_gruppe(name: str) -> str:
    """Gruppenschluessel fuer Dateien ohne Ordner: 'Golf7_ORI.bin' und 'Golf7_Stage1.bin' -> 'golf7'."""
    stamm = Path(name).stem.lower()
    for muster in [oneclick.MUSTER_ORI, *oneclick.MUSTER_OPTION.values(), re.compile(r"mod|tuned|tuning")]:
        stamm = muster.sub(" ", stamm)
    return re.sub(r"[\s_.-]+", "_", stamm).strip("_") or "datei"


def sha(daten: bytes) -> str:
    return hashlib.sha256(daten).hexdigest()


def archiv_kennt() -> tuple:
    """Fingerabdruecke im Archiv: ({sha Original: Name}, {sha Tuning-File: (Name, Option)})."""
    oris, mods = {}, {}
    for e in oneclick.lade_index()["eintraege"]:
        oris.setdefault(e.get("ori_sha256"), e["name"])
        for opt, o in e["optionen"].items():
            mods.setdefault(o["sha256"], (e["name"], opt))
    oris.pop(None, None)
    return oris, mods


def ordner_vereinheitlichen(ziel: Path) -> dict:
    """Dateien eines Archiv-Ordners eindeutig benennen (ori.bin, stage1.bin ...) -> {Option: Pfad}."""
    ori_name, vorhanden = oneclick.klassifiziere([p.name for p in ziel.iterdir() if p.is_file()])
    if ori_name and ori_name != "ori.bin":
        (ziel / ori_name).rename(ziel / "ori.bin")
    for opt, n in vorhanden.items():
        if n != f"{opt}.bin":
            (ziel / n).rename(ziel / f"{opt}.bin")
    return {opt: ziel / f"{opt}.bin" for opt in vorhanden}


def archiv_speichern(name: str, ori: bytes, mods: dict, ersetzen: bool = True, index: bool = True) -> dict:
    """Fahrzeug anlegen oder ergaenzen und dabei Doppelte erkennen (Aufrufer haelt index_sperre).
    Ist das Original schon im Archiv (auch unter anderem Namen), wird dort ergaenzt statt doppelt angelegt.
    -> {"name", "neu", "vorhanden_als", "gespeichert", "ersetzt", "gleich", "anderswo", "konflikt"}"""
    oris, mod_shas = archiv_kennt()
    erg = {"name": name, "neu": False, "vorhanden_als": None, "gespeichert": [], "ersetzt": [],
           "gleich": [], "anderswo": {}, "konflikt": []}
    bekannt = oris.get(sha(ori))
    if bekannt:
        erg["vorhanden_als"] = bekannt if bekannt != name else None
        name = erg["name"] = bekannt
    ziel = oneclick.ARCHIV / name
    if ziel.exists() and not bekannt:
        ori_name, _ = oneclick.klassifiziere([p.name for p in ziel.iterdir() if p.is_file()])
        if ori_name:
            raise Abgelehnt(f"„{name}“ gibt es schon mit einem anderen Original. Bitte einen anderen Namen wählen.")
    vorhanden = ordner_vereinheitlichen(ziel) if ziel.exists() else {}
    for opt, d in mods.items():
        if opt in vorhanden and vorhanden[opt].read_bytes() == d:
            erg["gleich"].append(opt)
        elif sha(d) in mod_shas and mod_shas[sha(d)][0] != name:
            erg["anderswo"][opt] = mod_shas[sha(d)]   # gleiches Tuning-File bei anderem Original: Verwechslung?
        elif opt in vorhanden and not ersetzen:
            erg["konflikt"].append(opt)
        else:
            (erg["ersetzt"] if opt in vorhanden else erg["gespeichert"]).append(opt)
    if not ziel.exists():
        ziel.mkdir(parents=True)
        erg["neu"] = True
    if not (ziel / "ori.bin").exists():
        (ziel / "ori.bin").write_bytes(ori)
    for opt in erg["gespeichert"] + erg["ersetzt"]:
        (ziel / f"{opt}.bin").write_bytes(mods[opt])
    if index:
        oneclick.baue_index()
    return erg


def archiv_meldungen(erg: dict, quelle: str = "") -> list:
    namen = option_namen()
    liste = lambda opts: ", ".join(namen[o] for o in opts)
    vor = f"{quelle}: " if quelle else ""
    m = []
    if erg["vorhanden_als"]:
        m.append(f"{vor}Dieses Original ist schon im Archiv als „{erg['vorhanden_als']}“ – kein doppeltes Fahrzeug angelegt.")
    if erg["gespeichert"]:
        m.append(f"„{erg['name']}“ {'angelegt mit' if erg['neu'] else 'ergänzt:'} {liste(erg['gespeichert'])}.")
    elif erg["neu"]:
        m.append(f"„{erg['name']}“ als reines Original angelegt (für Rückrüsten über die Softwarenummer).")
    if erg["ersetzt"]:
        m.append(f"„{erg['name']}“: {liste(erg['ersetzt'])} durch die neue Datei ersetzt.")
    if erg["gleich"]:
        m.append(f"„{erg['name']}“: {liste(erg['gleich'])} schon genau so vorhanden – übersprungen.")
    for opt, (n, o) in erg["anderswo"].items():
        m.append(f"Nicht gespeichert – {namen[opt]}: genau dieses File liegt schon bei „{n}“ ({namen[o]}). "
                 "Falsches Original ausgewählt?")
    if erg["konflikt"]:
        m.append(f"„{erg['name']}“: {liste(erg['konflikt'])} gibt es schon mit anderem Inhalt – nicht überschrieben.")
    if not m:
        m.append(f"„{erg['name']}“: alles schon vorhanden, nichts geändert.")
    return m


# ---------------------------------------------------------------------------
# Sortieren: lose Dateien selbst zu Fahrzeugen zuordnen
# ---------------------------------------------------------------------------

BLOCK = 4096
AEHNLICH = 0.5   # Anteil gleicher (nicht leerer) 4-KB-Bloecke, ab dem zwei Files zum selben Fahrzeug gehoeren


def block_abdruck(daten: bytes) -> list:
    """Pro 4-KB-Block ein Hash; leere Bloecke (nur ein Bytewert, z. B. FF) zaehlen nicht."""
    aus, daten = [], bytes(daten)
    for i in range(0, len(daten), BLOCK):
        x = daten[i:i + BLOCK]
        aus.append(None if x.count(x[:1]) == len(x) else hash(x))
    return aus


def aehnlichkeit(a: list, b: list) -> float:
    """0..1: wie viele inhaltliche Bloecke gleich sind (Original vs. Tuning meist > 0,8, fremde Files ~0)."""
    if len(a) != len(b):
        return 0.0
    zaehl = sum(1 for x in a if x is not None)
    if not zaehl:
        return 1.0 if a == b else 0.0
    return sum(1 for x, y in zip(a, b) if x is not None and x == y) / zaehl


def gruppieren(abdruecke: list) -> list:
    """Dateien mit gleicher Groesse und aehnlichem Inhalt in Gruppen -> Gruppennummer je Datei."""
    eltern = list(range(len(abdruecke)))
    def wurzel(i):
        while eltern[i] != i:
            eltern[i] = eltern[eltern[i]]
            i = eltern[i]
        return i
    nach_groesse = {}
    for i, a in enumerate(abdruecke):
        nach_groesse.setdefault(len(a), []).append(i)
    for liste in nach_groesse.values():
        for n, i in enumerate(liste):
            for j in liste[n + 1:]:
                if wurzel(i) != wurzel(j) and aehnlichkeit(abdruecke[i], abdruecke[j]) >= AEHNLICH:
                    eltern[wurzel(j)] = wurzel(i)
    nummern, aus = {}, []
    for i in range(len(abdruecke)):
        aus.append(nummern.setdefault(wurzel(i), len(nummern) + 1))
    return aus


def stapel_datei(sid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", sid):
        abort(404)
    return EINGANG / sid / "stapel.json"


def lade_stapel(sid: str) -> dict:
    pfad = stapel_datei(sid)
    if not pfad.exists():
        abort(404)
    return json.loads(pfad.read_text())


def alle_stapel() -> list:
    if not EINGANG.exists():
        return []
    liste = []
    for p in EINGANG.glob("*/stapel.json"):
        try:
            liste.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return sorted(liste, key=lambda s: s["zeit"])


def sichtbar(d: dict) -> bool:
    """Files mit Abgas-Abschaltung im Namen werden in 'Sortieren' ausgeblendet (sie werden nie uebernommen)."""
    return not oneclick.abgas_datei(d["name"])


def eingang_anzahl() -> int:
    return sum(1 for s in alle_stapel() for d in s["dateien"] if sichtbar(d))


_abdruck_cache, _auswertung_cache = {}, {}


def archiv_abdruck(pfad: Path) -> list:
    """Abdruck einer Archiv-Datei, zwischengespeichert bis sich die Datei aendert."""
    schluessel = (str(pfad), pfad.stat().st_mtime_ns)
    if schluessel not in _abdruck_cache:
        if len(_abdruck_cache) > 3000:
            _abdruck_cache.clear()
        _abdruck_cache[schluessel] = block_abdruck(pfad.read_bytes())
    return _abdruck_cache[schluessel]


def gruppe_auswerten(stapel: dict, gid: int):
    """Wie _gruppe_auswerten, aber zwischengespeichert bis sich Gruppe oder Archiv aendern."""
    index = oneclick.lade_index()
    schluessel = (stapel["id"], gid, tuple(sorted(d["id"] for d in stapel["dateien"] if d["gruppe"] == gid)), index.get("zeit"))
    if schluessel not in _auswertung_cache:
        if len(_auswertung_cache) > 2000:
            _auswertung_cache.clear()
        _auswertung_cache[schluessel] = _gruppe_auswerten(stapel, gid)
    return json.loads(json.dumps(_auswertung_cache[schluessel]))   # Kopie


def _gruppe_auswerten(stapel: dict, gid: int):
    """Vorschlaege fuer eine Gruppe: Original, Rollen, Name, passender Archiv-Eintrag, Abweichungen."""
    ordner = EINGANG / stapel["id"]
    dateien = [d for d in stapel["dateien"] if d["gruppe"] == gid]
    inhalt = {d["id"]: (ordner / f"{d['id']}.bin").read_bytes() for d in dateien}
    abdruck = {k: block_abdruck(v) for k, v in inhalt.items()}
    oris, mods_bekannt = archiv_kennt()
    for d in dateien:
        d["bekannt"] = oris.get(d["sha"]) and f"Original von „{oris[d['sha']]}“" \
            or (d["sha"] in mods_bekannt and "{} bei „{}“".format(option_namen()[mods_bekannt[d['sha']][1]], mods_bekannt[d['sha']][0])) or ""
    # Original: 1. schon im Archiv als Original, 2. Dateiname, 3. "Mitte" der Gruppe (ab 3 Files)
    ori_name, rollen = oneclick.klassifiziere([d["name"] for d in dateien])
    for d in dateien:
        d["abgas"] = oneclick.abgas_datei(d["name"])
    kandidaten = [d for d in dateien if not d["abgas"]]
    ori = next((d for d in kandidaten if d["sha"] in oris), None)
    ori_grund = "archiv" if ori else None
    if ori is None:
        ori = next((d for d in kandidaten if d["name"] == ori_name), None)
        ori_grund = "name" if ori else None
    if ori is None and len(dateien) >= 3 and kandidaten:
        # "Mitte" der Gruppe: das File, das allen anderen am aehnlichsten ist (auch Abgas-Files zaehlen als Vergleich,
        # koennen aber selbst kein Original sein)
        summen = sorted(((sum(aehnlichkeit(abdruck[d["id"]], abdruck[x["id"]]) for x in dateien if x is not d), n)
                         for n, d in enumerate(dateien)), reverse=True)
        mitte = dateien[summen[0][1]]
        if not mitte["abgas"]:
            ori = mitte
            # eindeutig nur, wenn das "mittlere" File klar aehnlicher zu allen anderen ist als das zweitbeste
            ori_grund = "mitte" if summen[0][0] - summen[1][0] >= 0.03 * (len(dateien) - 1) else "mitte-unsicher"
    # Passt die Gruppe zu einem Original im Archiv?
    archiv = None
    if ori is None or ori["sha"] not in oris:
        probe = abdruck[(ori or dateien[0])["id"]]
        info = oneclick.erkenne(inhalt[(ori or dateien[0])["id"]])
        nummern = set(oneclick.software_nummern(info))
        for e in oneclick.lade_index()["eintraege"]:
            andere = set(oneclick.software_nummern(e))
            if e["groesse"] == len(inhalt[dateien[0]["id"]]) and not (nummern and andere and not nummern & andere):
                a = aehnlichkeit(probe, archiv_abdruck(oneclick.archiv_datei(e)))
                if a >= AEHNLICH and (archiv is None or a > archiv[1]):
                    archiv = (e["name"], a)
    namen_rolle = {n: k for k, n in rollen.items()}
    for d in dateien:
        if d["abgas"] or (d["bekannt"] and not (ori and d is ori)):
            d["vorschlag"] = "ignorieren"
        elif ori and d is ori:
            d["vorschlag"] = oneclick.ORIGINAL
        else:
            d["vorschlag"] = namen_rolle.get(d["name"], "")
        bezug = abdruck[ori["id"]] if ori else None
        d["abweichung"] = None if bezug is None or d is ori else round((1 - aehnlichkeit(abdruck[d["id"]], bezug)) * 100, 1)
        d["name_vorschlag"] = sicherer_name(Path(d["name"]).stem)
        d["loesung_name"] = oneclick.loesung_aus_name(d["name"]) if not (ori and d is ori) else None
    gemeinsam = os.path.commonprefix([Path(d["name"]).stem for d in dateien]).strip(" _-.")
    ohne_namen = f"{dateien[0]['ecu'].split(',')[0]}_{dateien[0]['software'].split(',')[0]}".replace("?", "unbekannt")
    vorschlag = gemeinsam if len(gemeinsam) >= 4 else Path((ori or dateien[0])["name"]).stem
    if len(re.findall(r"[A-Za-z]", vorschlag)) < 3:   # "1001.bin" sagt nichts -> Steuergeraet + Software
        vorschlag = ohne_namen
    name = archiv[0] if archiv else oris.get(ori["sha"]) if ori and ori["sha"] in oris else vorschlag
    return {"id": gid, "dateien": dateien, "name": sicherer_name(name), "archiv": archiv[0] if archiv else None,
            "ori_id": ori["id"] if ori else None, "ori_grund": ori_grund,
            "groesse": len(inhalt[dateien[0]["id"]]), "ecu": dateien[0]["ecu"], "software": dateien[0]["software"]}


def eingang_anlegen(dateien: list, quelle: str) -> dict:
    """Lose Dateien [(name, inhalt)] als Stapel zum Sortieren ablegen und automatisch gruppieren.
    inhalt darf auch eine Funktion sein, die die Bytes erst liefert: so liegt beim ZIP-Import
    immer nur eine Datei im Arbeitsspeicher, egal wie gross das ZIP ist."""
    oris, mods = archiv_kennt()
    sid = uuid.uuid4().hex
    ordner = EINGANG / sid
    ordner.mkdir(parents=True)
    eintraege, abdruecke = [], []
    for name, daten in dateien:
        if len(eintraege) >= 3000:
            break
        daten = daten() if callable(daten) else daten
        if len(daten) < 1024:
            continue
        fid = uuid.uuid4().hex[:12]
        (ordner / f"{fid}.bin").write_bytes(daten)
        info = oneclick.erkenne(daten)
        abdruecke.append(block_abdruck(daten))
        eintraege.append({"id": fid, "name": PurePosixPath(name).name[:150], "groesse": len(daten), "sha": sha(daten),
                          "ecu": ", ".join(info["ecu"]) or "?",
                          "software": ", ".join(oneclick.software_nummern(info)) or "?"})
        del daten
    for e, gid in zip(eintraege, gruppieren(abdruecke)):
        e["gruppe"] = gid
    stapel = {"id": sid, "quelle": PurePosixPath(quelle or "ZIP").name[:120],
              "zeit": datetime.now().isoformat(timespec="seconds"), "dateien": eintraege}
    json_speichern(ordner / "stapel.json", stapel)
    bekannt = sum(1 for e in eintraege if e["sha"] in oris or e["sha"] in mods)
    return {"id": sid, "dateien": len(eintraege), "gruppen": len({e["gruppe"] for e in eintraege}), "bekannt": bekannt}


def rolle_lesen(wert: str) -> str:
    """Formularwert -> 'original' | 'ignorieren' | Loesung | Kombination ('stage1+popsbangs') | ''."""
    teile = [x for x in (wert or "").split(",") if x]
    if not teile:
        return ""
    if teile in (["original"], [oneclick.ORIGINAL]):
        return oneclick.ORIGINAL
    if teile == ["ignorieren"]:
        return "ignorieren"
    unbekannt = [x for x in teile if x not in oneclick.optionen()]
    if unbekannt or len(teile) != len(set(teile)):
        raise Abgelehnt("Unbekannte Auswahl bei einer Datei. Bitte Seite neu laden.")
    return oneclick.kombi_schluessel(teile)


def gruppe_uebernehmen(sid: str, gid: int, name: str, rollen: dict, namen_ori: dict = None, index: bool = True,
                       zu: dict = None) -> list:
    """Rollen {Datei-ID: Formularwert} pruefen und ins Archiv uebernehmen.
    Mehrere Originale = mehrere Fahrzeuge: jedes Tuning-File kommt zum Original, dem es am aehnlichsten ist.
    Ein File kann mehrere Loesungen enthalten (z. B. Stage 1 + Pops & Bangs)."""
    stapel = lade_stapel(sid)
    dateien = {d["id"]: d for d in stapel["dateien"] if d["gruppe"] == gid}
    if not dateien:
        raise Abgelehnt("Diese Gruppe gibt es nicht mehr.")
    ordner = EINGANG / sid
    lesen = lambda f: (ordner / f"{f}.bin").read_bytes()
    rolle = {f: "ignorieren" if not sichtbar(dateien[f]) and not rollen.get(f) else rolle_lesen(rollen.get(f, ""))
             for f in dateien}
    abgas = [dateien[f]["name"] for f, r in rolle.items() if r != "ignorieren" and oneclick.abgas_datei(dateien[f]["name"])]
    if abgas:
        raise Abgelehnt(f"{', '.join(abgas[:3])}: laut Dateiname mit Abschaltung der Abgasreinigung – solche Files werden "
                        "nicht übernommen. Bitte auf „Ignorieren“ lassen.")
    offen = [dateien[f]["name"] for f, r in rolle.items() if not r]
    if offen:
        raise Abgelehnt(f"Bitte für jede Datei auswählen, was sie ist (oder „Ignorieren“): {', '.join(offen[:5])}")
    namen = option_namen()
    namen_ori = namen_ori or {}
    ori_ids = [f for f, r in rolle.items() if r == oneclick.ORIGINAL]
    tuning = [f for f, r in rolle.items() if r not in (oneclick.ORIGINAL, "ignorieren")]

    # Fahrzeuge bilden: {Name: (Original-Inhalt, [Tuning-IDs])}
    fahrzeuge = {}
    if ori_ids:
        abdruck = {f: block_abdruck(lesen(f)) for f in ori_ids + tuning}
        zuordnung = {o: [] for o in ori_ids}
        zu = zu or {}
        for f in tuning:
            if zu.get(f) in ori_ids:   # vom Admin festgelegt: "gehoert zu Original ..."
                zuordnung[zu[f]].append(f)
                continue
            bester = max(ori_ids, key=lambda o: aehnlichkeit(abdruck[f], abdruck[o]))
            if aehnlichkeit(abdruck[f], abdruck[bester]) < AEHNLICH:
                raise Abgelehnt(f"{dateien[f]['name']} passt zu keinem der markierten Originale. "
                                "Bitte in eine andere Gruppe verschieben oder auf „Ignorieren“ stellen.")
            zuordnung[bester].append(f)
        for o in ori_ids:
            n = sicherer_name(namen_ori.get(o) or (name if len(ori_ids) == 1 else ""))
            if n == "unbenannt":
                raise Abgelehnt(f"Bitte einen Namen für das Fahrzeug mit Original {dateien[o]['name']} eingeben.")
            if n in fahrzeuge:
                raise Abgelehnt(f"Der Name „{n}“ ist zweimal vergeben. Jedes Fahrzeug braucht einen eigenen Namen.")
            inhalt = lesen(o)
            frei = freier_archivname(n, inhalt)   # Name schon mit anderem Original belegt -> _2, _3 ...
            while frei in fahrzeuge:
                frei = freier_archivname(f"{frei}_x", inhalt)
            fahrzeuge[frei] = (inhalt, zuordnung[o])
    elif tuning:   # Original liegt schon im Archiv (nur Tuning-Files in der Gruppe)
        n = sicherer_name(name or "")
        e = next((e for e in oneclick.lade_index()["eintraege"] if e["name"] == n), None)
        if e is None:
            raise Abgelehnt("Kein Original markiert. Entweder eine Datei als Original wählen oder als Name "
                            "einen vorhandenen Archiv-Eintrag angeben, zu dem diese Tuning-Files gehören.")
        fahrzeuge[n] = (oneclick.archiv_datei(e).read_bytes(), tuning)

    # Pruefen, bevor irgendetwas gespeichert wird
    plan = []
    for n, (ori, ids) in fahrzeuge.items():
        mods = {}
        for f in ids:
            r, d = rolle[f], lesen(f)
            if r in mods:
                raise Abgelehnt(f"„{namen[r]}“ ist bei „{n}“ zweimal ausgewählt ({dateien[f]['name']}). "
                                "Gehören die Files zu verschiedenen Autos: jedes Original als „Original“ markieren und "
                                "bei den Tuning-Files unter „gehört zu“ das richtige Original wählen.")
            if len(d) != len(ori):
                raise Abgelehnt(f"{dateien[f]['name']}: andere Dateigröße als das Original.")
            if d == ori:
                raise Abgelehnt(f"{dateien[f]['name']}: ist identisch mit dem Original.")
            mods[r] = d
        plan.append((n, ori, mods))

    meldungen = []
    for n, ori, mods in plan:
        with index_sperre:
            meldungen += archiv_meldungen(archiv_speichern(n, ori, mods, index=index))
    with eingang_sperre:   # erledigte Dateien (auch ignorierte) aus dem Stapel entfernen
        stapel = lade_stapel(sid)
        stapel["dateien"] = [d for d in stapel["dateien"] if d["id"] not in dateien]
        for f in dateien:
            (ordner / f"{f}.bin").unlink(missing_ok=True)
        stapel_sichern(stapel)
    return meldungen or ["Nichts übernommen – alle Dateien standen auf „Ignorieren“."]


def auto_plan(g: dict):
    """Kann die Gruppe ohne Raten zugeordnet werden? -> (rollen, name, namen_ori) oder Begruendung (str)."""
    rollen, namen_ori = {}, {}
    ori_sicher = g["ori_id"] and g["ori_grund"] in ("archiv", "name", "mitte")
    for d in g["dateien"]:
        if d["vorschlag"] == "ignorieren":
            rollen[d["id"]] = "ignorieren"
        elif d["id"] == g["ori_id"] and ori_sicher:
            rollen[d["id"]] = oneclick.ORIGINAL
            namen_ori[d["id"]] = g["name"]
        elif d["loesung_name"]:
            rollen[d["id"]] = d["loesung_name"].replace("+", ",")
        elif d["id"] == g["ori_id"] or (not g["ori_id"] and len(g["dateien"]) <= 2 and not g["archiv"]):
            return "Original nicht sicher erkennbar"
        else:
            return "Lösung nicht aus dem Dateinamen erkennbar"
    if oneclick.ORIGINAL not in rollen.values() and any(r != "ignorieren" for r in rollen.values()) and not g["archiv"]:
        return "Original nicht sicher erkennbar"
    return rollen, g["name"], namen_ori


def freier_archivname(name: str, ori: bytes = None) -> str:
    """Name, unter dem nichts anderes liegt (sonst _2, _3 ...). Gleiches Original = gleicher Eintrag."""
    basis, n = name, 2
    while (oneclick.ARCHIV / name).exists():
        vorhanden, _ = oneclick.klassifiziere([p.name for p in (oneclick.ARCHIV / name).iterdir() if p.is_file()])
        if ori is not None and vorhanden and (oneclick.ARCHIV / name / vorhanden).read_bytes() == ori:
            break
        name, n = f"{basis}_{n}", n + 1
    return name


def stapel_sichern(stapel: dict):
    """Speichern; ein leerer Stapel wird komplett geloescht."""
    ordner = EINGANG / stapel["id"]
    if stapel["dateien"]:
        json_speichern(ordner / "stapel.json", stapel)
    else:
        shutil.rmtree(ordner, ignore_errors=True)


def importiere_zip(stream, alles_sortieren: bool = False, quelle: str = "ZIP") -> list:
    """ZIP ins Archiv. Was sich nicht automatisch zuordnen laesst (oder alles, wenn alles_sortieren),
    landet unter Archiv -> Sortieren, wo der Admin Original / Stage 1 / ... selbst festlegt."""
    meldungen, ok, ergaenzt, doppelt, abgas = [], 0, 0, 0, 0
    zum_sortieren = []   # (Dateiname, ZipInfo) -> spaeter Ergebnis von eingang_anlegen
    with zipfile.ZipFile(stream) as z:
        gruppen = {}
        for info in z.infolist():
            pfad = PurePosixPath(info.filename.replace("\\", "/"))
            if info.is_dir() or any(t.startswith(".") or t == "__MACOSX" for t in pfad.parts):
                continue
            if not oneclick.ist_ecu_datei(pfad.name) or info.file_size > 32 * 1024 * 1024:
                continue
            if oneclick.abgas_datei(pfad.name):
                abgas += 1
                continue
            ordner = str(pfad.parent)
            schluessel = ordner if ordner not in ("", ".") else flache_gruppe(pfad.name)
            gruppen.setdefault(schluessel, []).append(info)

        for schluessel, infos in sorted(gruppen.items()):
            namen = {PurePosixPath(i.filename).name: i for i in infos}
            ori_name, optionen = oneclick.klassifiziere(list(namen))
            if alles_sortieren or not ori_name:
                zum_sortieren += [(PurePosixPath(i.filename).name, i) for i in infos]
                continue
            ori = z.read(namen[ori_name])
            passend = {opt: z.read(namen[n]) for opt, n in optionen.items()}
            passend = {opt: d for opt, d in passend.items() if len(d) == len(ori)}
            if optionen and not passend:
                meldungen.append(f"Übersprungen: {schluessel} (Dateigrößen passen nicht zusammen)")
                continue
            basis = sicherer_name(PurePosixPath(schluessel).name)
            with index_sperre:
                if sha(ori) not in archiv_kennt()[0]:   # gleicher Name, anderes Original -> neuer Name
                    name, nr = basis, 2
                    while (oneclick.ARCHIV / name).exists():
                        name, nr = f"{basis}_{nr}", nr + 1
                else:
                    name = basis
                erg = archiv_speichern(name, ori, passend, ersetzen=False)
            if erg["neu"]:
                ok += 1
            elif erg["gespeichert"]:
                ergaenzt += 1
            else:
                doppelt += 1
            if not erg["neu"] or erg["anderswo"]:
                meldungen += [x for x in archiv_meldungen(erg, schluessel) if "nichts geändert" not in x]
        if zum_sortieren:   # noch im with-Block: Dateien werden einzeln aus dem ZIP gelesen
            zum_sortieren = eingang_anlegen([(n, lambda i=i: z.read(i)) for n, i in zum_sortieren], quelle)
    with index_sperre:
        oneclick.baue_index()
    if abgas:
        meldungen.append(f"{abgas} Datei(en) mit Abschaltung der Abgasreinigung im Namen (DPF, AGR/EGR, AdBlue/SCR, NOx, "
                         "Lambda, Kat …) wurden nicht übernommen.")
    if zum_sortieren:
        erg = zum_sortieren
        meldungen.insert(0, f"{erg['dateien']} Datei(en) in {erg['gruppen']} Gruppe(n) warten unter „Sortieren“ darauf, "
                            "dass du Original, Stage 1 usw. zuordnest."
                            + (f" {erg['bekannt']} davon sind schon im Archiv." if erg["bekannt"] else ""))
        if alles_sortieren:
            return meldungen
    zeile = f"{ok} Fahrzeug(e) neu ins Archiv übernommen."
    if ergaenzt:
        zeile += f" {ergaenzt} vorhandene(s) ergänzt."
    if doppelt:
        zeile += f" {doppelt} waren schon komplett im Archiv und wurden übersprungen."
    return [zeile] + meldungen


@app.route("/admin/eigenes-file", methods=["GET", "POST"])
@admin_noetig
def eigenes_file():
    """Admin laedt selbst ein File hoch und bekommt die Treffer aus dem Archiv kostenlos -
    ohne Auftrag, ohne Zahlung, ohne Telegram."""
    if request.method == "GET":
        return render_template("eigenes.html", e=None)
    datei = request.files.get("datei")
    if not datei or not datei.filename:
        flash("Bitte ein File auswählen.")
        return redirect(url_for("eigenes_file"))
    daten = datei.read()
    if len(daten) < 1024:
        flash("Die Datei ist zu klein für ein ECU-File.")
        return redirect(url_for("eigenes_file"))
    jetzt = time.time()
    if EIGENE.exists():   # alte Vorgaenge (> 24 h) wegraeumen
        for alt in EIGENE.iterdir():
            if alt.is_dir() and jetzt - alt.stat().st_mtime > 86400:
                shutil.rmtree(alt, ignore_errors=True)
    info, loesungen = oneclick.finde_loesungen(daten, bool(lade_config().get("nur_identisch")))
    eid = uuid.uuid4().hex
    ordner = EIGENE / eid
    ordner.mkdir(parents=True)
    (ordner / "ori.bin").write_bytes(daten)
    for opt, l in loesungen.items():
        (ordner / f"loesung_{opt}.bin").write_bytes(l["daten"])
    e = {"id": eid, "datei": PurePosixPath(datei.filename.replace("\\", "/")).name[:150] or "datei.bin",
         "ecu": ", ".join(info["ecu"]) or "?", "software": ", ".join(oneclick.software_nummern(info)) or "?",
         "angebot": {opt: {"quelle": l["quelle"], "art": l["art"]}
                     for opt, l in sorted(loesungen.items(), key=lambda t: oneclick.reihen_index(t[0]))}}
    json_speichern(ordner / "info.json", e)
    return render_template("eigenes.html", e=e, namen=option_namen())


@app.route("/admin/eigenes-file/<eid>", methods=["POST"])
@admin_noetig
def eigenes_file_download(eid):
    if not re.fullmatch(r"[0-9a-f]{32}", eid) or not (EIGENE / eid / "info.json").exists():
        flash("Das File ist nicht mehr da (älter als 24 Stunden). Bitte nochmal hochladen.")
        return redirect(url_for("eigenes_file"))
    ordner = EIGENE / eid
    e = json.loads((ordner / "info.json").read_text())
    auswahl = [o for o in e["angebot"] if o in request.form.getlist("option")]
    if not auswahl:
        flash("Bitte mindestens eine Lösung auswählen.")
        return render_template("eigenes.html", e=e, namen=option_namen())
    if oneclick.ORIGINAL in auswahl and len(auswahl) > 1:
        flash(f"„{oneclick.original_name()}“ kann nicht mit anderen Lösungen kombiniert werden.")
        return render_template("eigenes.html", e=e, namen=option_namen())
    if len(auswahl) == 1:
        daten = (ordner / f"loesung_{auswahl[0]}.bin").read_bytes()
    else:
        daten = oneclick.kombiniere((ordner / "ori.bin").read_bytes(),
                                    [(ordner / f"loesung_{o}.bin").read_bytes() for o in auswahl])
        if daten is None:
            flash("Diese Kombination geht nicht, weil sich die Lösungen überschneiden. Bitte anders wählen.")
            return render_template("eigenes.html", e=e, namen=option_namen())
    # Erst ablegen, dann per GET-Link ausliefern: die Mac-Admin-App laedt Downloads ohne Formulardaten nach
    (ordner / "ergebnis.bin").write_bytes(daten)
    json_speichern(ordner / "ergebnis.json", {"name": f"{Path(e['datei']).stem}_{'+'.join(auswahl)}.bin"})
    return redirect(download_url("eigenes_file_ergebnis", eid=eid))


@app.route("/admin/eigenes-file/<eid>/ergebnis")
@admin_noetig
def eigenes_file_ergebnis(eid):
    ordner = EIGENE / eid
    if not re.fullmatch(r"[0-9a-f]{32}", eid) or not (ordner / "ergebnis.bin").exists():
        abort(404)
    name = json.loads((ordner / "ergebnis.json").read_text())["name"]
    return send_file(ordner / "ergebnis.bin", as_attachment=True, mimetype="application/octet-stream", download_name=name)


@app.route("/admin/archiv")
@admin_noetig
def admin_archiv():
    status = dict(neuaufbau)
    if not neuaufbau["laeuft"]:
        neuaufbau["text"] = ""   # Ergebnis nur einmal anzeigen
    eintraege = oneclick.lade_index()["eintraege"]
    zaehler = {}
    for e in eintraege:
        zaehler.setdefault(e.get("ori_sha256"), []).append(e["name"])
    doppelt = {n: [x for x in namen if x != n] for namen in zaehler.values() if len(namen) > 1 for n in namen}
    return render_template("archiv.html", eintraege=eintraege, doppelt=doppelt, preise=preise(), mappacks=oneclick.mit_mappack(),
                           zahlung=zahlung_aktiv(), euro=euro,
                           eigene=oneclick.eigene_optionen(), archiv_optionen=oneclick.optionen(),
                           standard_namen={**oneclick.STANDARD_OPTIONEN, oneclick.ORIGINAL: oneclick.ORIGINAL_NAME,
                                           oneclick.MAPPACK: oneclick.MAPPACK_NAME},
                           entfernt=oneclick.entfernte(),
                           sicherungen=sicherungen(), neuaufbau=status)


@app.route("/admin/loesungen", methods=["POST"])
@admin_noetig
def loesungen_verwalten():
    if request.form.get("aktion") == "preise":
        neu, fehler = {}, []
        for key in [*oneclick.optionen(), oneclick.ORIGINAL, oneclick.MAPPACK]:
            wert = request.form.get(f"preis_{key}", "").strip()
            if wert:
                try:
                    neu[key] = cent_aus(wert)
                except ValueError as e:
                    fehler.append(f"{option_namen()[key]}: {e}")
        namen = {key: request.form[f"name_{key}"] for key in [*oneclick.optionen(), oneclick.ORIGINAL, oneclick.MAPPACK]
                 if f"name_{key}" in request.form}
        if fehler:
            for f in fehler:
                flash(f"Nicht gespeichert – {f}")
            return redirect(url_for("admin_archiv") + "#preise")
        try:
            with index_sperre:
                umbenannt = oneclick.namen_speichern(namen)
        except ValueError as e:
            flash(f"Nicht gespeichert – {e}")
            return redirect(url_for("admin_archiv") + "#preise")
        speichere_config({"preise": neu})
        flash("Gespeichert – Kunden sehen die Preise unter „Preise“ (spätestens nach 15 Sekunden)."
              + (f" {umbenannt} Name(n) geändert." if umbenannt else ""))
        return redirect(url_for("admin_archiv") + "#preise")
    try:
        with index_sperre:
            key = request.form.get("key", "")
            if request.form.get("aktion") == "loeschen" and key in oneclick.STANDARD_OPTIONEN:
                name = option_namen()[key]
                noch = oneclick.option_entfernen(key)
                flash(f"„{name}“ entfernt – Kunden bekommen es nicht mehr angeboten."
                      + (f" {noch} Fahrzeug(e) im Archiv haben noch Files dafür; die bleiben gespeichert." if noch else "")
                      + " Du kannst es unten jederzeit zurückholen.")
            elif request.form.get("aktion") == "zurueck":
                oneclick.option_zurueck(key)
                flash(f"„{option_namen()[key]}“ wird wieder angeboten.")
            elif request.form.get("aktion") == "loeschen":
                name = oneclick.eigene_optionen().get(key, "")
                oneclick.option_loeschen(key)
                flash(f"Lösung „{name}“ gelöscht.")
            else:
                key = oneclick.option_anlegen(request.form.get("name", ""))
                flash(f"Lösung „{oneclick.optionen()[key]}“ angelegt. Du kannst sie jetzt bei Fahrzeugen hochladen.")
    except ValueError as e:
        flash(str(e))
    return redirect(url_for("admin_archiv"))


def auto_name(ori: bytes, dateiname: str) -> str:
    """Archivname ohne Eingabe: ECU + Software-/Teilenummer, sonst der Dateiname."""
    info = oneclick.erkenne(ori)
    teile = info["ecu"][:1] + oneclick.software_nummern(info)[:1]
    if not teile:
        stamm = Path(dateiname or "").stem
        for muster in [oneclick.MUSTER_ORI, re.compile(r"orginal|serie|stock")]:
            stamm = muster.sub(" ", stamm.lower()) if muster.search(stamm.lower()) else stamm
        teile = [stamm]
    return sicherer_name("_".join(teile))


@app.route("/admin/archiv/neu", methods=["POST"])
@admin_noetig
def archiv_neu():
    """Ein Fahrzeug ohne ZIP anlegen, oder einem vorhandenen weitere Optionen hinzufuegen."""
    eingabe = request.form.get("name", "").strip()
    datei = request.files.get("ori")
    if not datei or not datei.filename:
        flash("Bitte das Original auswählen.")
        return redirect(url_for("admin_archiv"))
    ori = datei.read()
    if not eingabe:   # Name ist optional: vorhandenes Fahrzeug weiter nutzen oder aus ECU/Software bilden
        eingabe = archiv_kennt()[0].get(sha(ori)) or freier_archivname(auto_name(ori, datei.filename), ori)
    namen = option_namen()
    mods = {opt: request.files[opt].read() for opt in oneclick.optionen()
            if request.files.get(opt) and request.files[opt].filename}
    fehler = [f"{namen[opt]}: andere Dateigröße als das Original." if len(d) != len(ori)
              else f"{namen[opt]}: ist identisch mit dem Original." for opt, d in mods.items()
              if len(d) != len(ori) or d == ori]
    mp, mp_daten = request.files.get("mappack"), None
    if mp and mp.filename:   # Map Pack (WinOLS, .json) gleich mit
        mp_daten = mp.read()
        try:
            mappack_pruefen(mp.filename, mp_daten)
        except ValueError as e:
            fehler.append(f"{option_namen()[oneclick.MAPPACK]}: {e}")
    if fehler:
        for f in fehler:
            flash(f"Nicht gespeichert – {f}")
        return redirect(url_for("admin_archiv"))

    try:
        with index_sperre:
            erg = archiv_speichern(sicherer_name(eingabe), ori, mods)
            mp_meldung = mappack_zum_eintrag(erg["name"], mp_daten) if mp_daten is not None else ""
    except Abgelehnt as e:
        flash(str(e))
        return redirect(url_for("admin_archiv"))
    meldungen = archiv_meldungen(erg)
    if mp_meldung:
        meldungen = [m for m in meldungen if not m.endswith("nichts geändert.")] + [mp_meldung]
    for m in meldungen:
        flash(m)
    return redirect(url_for("admin_archiv"))


def mappack_zum_eintrag(name: str, daten: bytes) -> str:
    """Map Pack beim Archiv-Eintrag ablegen (beim Hochladen von Original + Tuning). Ueberschreibt nie."""
    pfad = oneclick.mappack_pfad(name)
    if pfad.is_file() and pfad.read_bytes() == daten:
        return f"„{name}“: Map Pack schon genau so vorhanden – übersprungen."
    try:
        oneclick.mappack_speichern(name, daten)
        return f"„{name}“: Map Pack (WinOLS) gespeichert."
    except ValueError as e:
        return f"Map Pack nicht gespeichert – {e}"


@app.route("/admin/archiv/kennt", methods=["POST"])
@admin_noetig
def archiv_kennt_api():
    """Fuer den Hinweis direkt nach der Dateiauswahl: sind diese Files schon im Archiv?"""
    oris, mods = archiv_kennt()
    namen = option_namen()
    eintraege = {e["name"]: e for e in oneclick.lade_index()["eintraege"]}
    antwort = {"ori": None, "mods": {}}
    name = oris.get(request.form.get("ori", ""))
    if name:
        antwort["ori"] = {"name": name, "optionen": [namen[o] for o in oneclick.optionen()
                                                     if o in eintraege[name]["optionen"]]}
    for s in request.form.get("mods", "").split(",")[:50]:
        if s in mods:
            n, o = mods[s]
            antwort["mods"][s] = {"name": n, "option": namen[o]}
    return jsonify(antwort)


@app.route("/admin/archiv/import", methods=["POST"])
@admin_noetig
def archiv_import():
    datei = request.files.get("zip")
    if not datei or not datei.filename.lower().endswith(".zip"):
        flash("Bitte eine ZIP-Datei auswählen.")
        return redirect(url_for("admin_archiv"))
    try:
        meldungen = importiere_zip(datei.stream, request.form.get("sortieren") == "1", datei.filename)
    except zipfile.BadZipFile:
        meldungen = ["Die Datei ist keine gültige ZIP-Datei."]
    for m in meldungen[:30]:
        flash(m)
    if len(meldungen) > 30:
        flash(f"… und {len(meldungen) - 30} weitere Meldungen.")
    return redirect(url_for("sortieren") if eingang_anzahl() else url_for("admin_archiv"))


@app.route("/admin/sortieren")
@admin_noetig
def sortieren():
    stapel, ausgeblendet = [], 0
    for s in alle_stapel():
        ausgeblendet += sum(1 for d in s["dateien"] if not sichtbar(d))
        gids = sorted({d["gruppe"] for d in s["dateien"] if sichtbar(d)})
        if not gids:
            continue
        gruppen = [gruppe_auswerten(s, gid) for gid in gids]
        for gr in gruppen:
            plan = auto_plan(gr)
            gr["auto"] = plan if isinstance(plan, str) else "kann automatisch übernommen werden"
        stapel.append({**s, "gruppen": gruppen, "sichtbar": sum(1 for d in s["dateien"] if sichtbar(d))})
    return render_template("sortieren.html", stapel=stapel, ausgeblendet=ausgeblendet, archiv_optionen=oneclick.optionen(),
                           archiv_namen=[e["name"] for e in oneclick.lade_index()["eintraege"]])


@app.route("/admin/sortieren/abgas-loeschen", methods=["POST"])
@admin_noetig
def abgas_loeschen():
    """Die ausgeblendeten Abgas-Files endgueltig loeschen (nur auf Knopfdruck)."""
    weg = 0
    with eingang_sperre:
        for s in alle_stapel():
            raus = [d for d in s["dateien"] if not sichtbar(d)]
            for d in raus:
                (EINGANG / s["id"] / f"{d['id']}.bin").unlink(missing_ok=True)
            if raus:
                s["dateien"] = [d for d in s["dateien"] if sichtbar(d)]
                stapel_sichern(s)
                weg += len(raus)
    flash(f"{weg} ausgeblendete Datei(en) gelöscht.")
    return redirect(url_for("sortieren"))


@app.route("/admin/sortieren/automatisch", methods=["POST"])
@admin_noetig
def sortieren_automatisch():
    """Alle Gruppen uebernehmen, die sich ohne Raten zuordnen lassen. Der Rest bleibt fuer den Admin."""
    gruppen = fahrzeuge = 0
    offen = {}
    for s in alle_stapel():
        for gid in sorted({d["gruppe"] for d in s["dateien"] if sichtbar(d)}):
            try:
                stapel = lade_stapel(s["id"])
            except Exception:
                continue
            if not any(d["gruppe"] == gid for d in stapel["dateien"]):
                continue
            g = gruppe_auswerten(stapel, gid)
            plan = auto_plan(g)
            if isinstance(plan, str):
                offen[plan] = offen.get(plan, 0) + 1
                continue
            rollen, name, namen_ori = plan
            ori_id = next((f for f, r in rollen.items() if r == oneclick.ORIGINAL), None)
            ori = (EINGANG / s["id"] / f"{ori_id}.bin").read_bytes() if ori_id else None
            if ori_id:
                namen_ori[ori_id] = freier_archivname(sicherer_name(name), ori)
            try:
                meldungen = gruppe_uebernehmen(s["id"], gid, name, rollen, namen_ori, index=False)
                gruppen += 1
                fahrzeuge += sum(1 for m in meldungen if "angelegt" in m or "ergänzt" in m)
            except Abgelehnt as e:
                offen[f"Prüfung: {e}"[:90]] = offen.get(f"Prüfung: {e}"[:90], 0) + 1
    with index_sperre:
        oneclick.baue_index()
    flash(f"Automatisch erledigt: {gruppen} Gruppe(n), {fahrzeuge} Fahrzeug(e) neu angelegt oder ergänzt "
          "(Gruppen nur mit schon vorhandenen Files wurden aufgeräumt).")
    if offen:
        flash(f"{sum(offen.values())} Gruppe(n) brauchen dich: " +
              ", ".join(f"{n}× {grund}" for grund, n in sorted(offen.items(), key=lambda x: -x[1])) + ".")
    return redirect(url_for("sortieren"))


@app.route("/admin/sortieren/<sid>/<int:gid>", methods=["POST"])
@admin_noetig
def sortieren_gruppe(sid, gid):
    aktion = request.form.get("aktion", "")
    anker = url_for("sortieren")
    if aktion == "uebernehmen":
        rollen = {k[6:]: v for k, v in request.form.items() if k.startswith("rolle_")}
        namen_ori = {k[5:]: v for k, v in request.form.items() if k.startswith("name_")}
        zu = {k[3:]: v for k, v in request.form.items() if k.startswith("zu_") and v}
        try:
            for m in gruppe_uebernehmen(sid, gid, request.form.get("name", ""), rollen, namen_ori, zu=zu):
                flash(m)
        except Abgelehnt as e:
            flash(f"Gruppe {gid}: {e}")
            anker += f"#g-{sid}-{gid}"
    elif aktion in ("verschieben", "verwerfen"):
        with eingang_sperre:
            stapel = lade_stapel(sid)
            if aktion == "verwerfen":
                weg = {d["id"] for d in stapel["dateien"] if d["gruppe"] == gid}
                stapel["dateien"] = [d for d in stapel["dateien"] if d["id"] not in weg]
                for f in weg:
                    (EINGANG / sid / f"{f}.bin").unlink(missing_ok=True)
                flash(f"Gruppe {gid} verworfen ({len(weg)} Datei(en) gelöscht).")
            else:
                neue = max((d["gruppe"] for d in stapel["dateien"]), default=0) + 1
                for d in stapel["dateien"]:
                    ziel = request.form.get(f"ziel_{d['id']}", "")
                    if d["gruppe"] == gid and ziel and ziel != str(gid):
                        d["gruppe"] = neue if ziel == "neu" else int(ziel) if ziel.isdigit() else d["gruppe"]
                anker += f"#g-{sid}-{gid}"
            stapel_sichern(stapel)
    return redirect(anker)


@app.route("/admin/sortieren/<sid>/datei/<fid>")
@admin_noetig
def sortieren_datei(sid, fid):
    stapel = lade_stapel(sid)
    d = next((d for d in stapel["dateien"] if d["id"] == fid), None)
    if d is None:
        abort(404)
    return send_file(EINGANG / sid / f"{fid}.bin", as_attachment=True, download_name=d["name"])


@app.route("/admin/sortieren/<sid>/verwerfen", methods=["POST"])
@admin_noetig
def stapel_verwerfen(sid):
    lade_stapel(sid)
    shutil.rmtree(EINGANG / sid, ignore_errors=True)
    flash("Stapel verworfen, alle Dateien darin gelöscht.")
    return redirect(url_for("sortieren"))


def archiv_eintrag(name: str) -> dict:
    """Index-Eintrag eines Archiv-Fahrzeugs (404, wenn es ihn nicht gibt)."""
    e = next((x for x in oneclick.lade_index()["eintraege"] if x["name"] == name), None)
    if e is None or name != sicherer_name(name):
        abort(404)
    pfad = oneclick.archiv_datei(e)
    if pfad.parent.resolve() != (oneclick.ARCHIV / name).resolve() or not pfad.is_file():
        abort(404)
    return e


@app.route("/admin/archiv/<name>/original")
@admin_noetig
def archiv_original(name):
    """Original zum Pruefen herunterladen (z. B. in WinOLS oeffnen). Die Datei im Archiv bleibt unveraendert."""
    pfad = oneclick.archiv_datei(archiv_eintrag(name))
    return send_file(pfad, as_attachment=True, download_name=f"{name}_ORI{pfad.suffix or '.bin'}", max_age=0)


KENNUNG_TEXT = re.compile(rb"[\x20-\x7e]{6,80}")
KENNUNG_WICHTIG = re.compile(r"EDC|MED|MEV|ME7|ME9|MG1|MD1|SIMOS|SID\d|PCR|DCM|DCU|EMS\d|IAW|MJD|DELCO|E98|E8[0-9]|BOSCH|SIEMENS|CONTI|"
                             r"DELPHI|DENSO|MARELLI|VDO|\b0261\d|\b0281\d|\b1037\d|10SW\d|\b0[0-9][A-Z]9[0-9]{2}", re.I)


@app.route("/admin/archiv/<name>/kennungen")
@admin_noetig
def archiv_kennungen(name):
    """Lesbare Kennungen aus dem Original (Steuergeraet, Hardware-, Softwarenummer) - zum Pruefen ohne WinOLS."""
    e = archiv_eintrag(name)
    daten = oneclick.archiv_datei(e).read_bytes()
    wichtig, weitere = kennungen_lesen(daten)
    mp = oneclick.mappack_pfad(name)
    mp_info = {"kb": max(1, round(mp.stat().st_size / 1024)),
               "zeit": datetime.fromtimestamp(mp.stat().st_mtime).strftime("%d.%m.%Y %H:%M")} if mp.is_file() else None
    return render_template("kennungen.html", titel=f"Kennungen: {name}", e=e, wichtig=wichtig, weitere=weitere, groesse=len(daten),
                           mp_info=mp_info)


@app.route("/admin/archiv/<name>/mappack")
@admin_noetig
def archiv_mappack(name):
    """Map Pack eines Archiv-Eintrags herunterladen (nur lesen)."""
    archiv_eintrag(name)
    pfad = oneclick.mappack_pfad(name)
    if not pfad.is_file():
        abort(404)
    return send_file(pfad, as_attachment=True, download_name=f"{name}_MapPack.json", mimetype="application/octet-stream", max_age=0)


@app.route("/admin/archiv/<name>/mappack/hochladen", methods=["POST"])
@admin_noetig
def archiv_mappack_hochladen(name):
    """Map Pack (.json) zum Original im Archiv legen - ein vorhandenes wird nie ueberschrieben."""
    archiv_eintrag(name)
    datei = request.files.get("datei")
    try:
        if not datei or not datei.filename:
            raise ValueError("Bitte die .json-Datei auswählen.")
        daten = datei.read()
        mappack_pruefen(datei.filename, daten)
        with index_sperre:
            oneclick.mappack_speichern(name, daten)
        flash(f"Map Pack bei „{name}“ gespeichert. Kommt eine Map-Pack-Anfrage mit diesem Original, kannst du es mit einem Klick schicken.")
    except ValueError as e:
        flash(str(e))
    return redirect(url_for("archiv_kennungen", name=name) + "#mappack")


@app.route("/admin/archiv/<name>/mappack/loeschen", methods=["POST"])
@admin_noetig
def archiv_mappack_loeschen(name):
    """Map Pack eines Eintrags loeschen - nur auf ausdruecklichen Knopfdruck (mit Rueckfrage im Browser).
    Original und Tuning-Files bleiben."""
    archiv_eintrag(name)
    pfad = oneclick.mappack_pfad(name)
    if pfad.is_file():
        pfad.unlink()
        flash(f"Map Pack bei „{name}“ gelöscht. Original und Tuning-Files sind noch da.")
    return redirect(url_for("archiv_kennungen", name=name) + "#mappack")


def kennungen_lesen(daten: bytes) -> tuple:
    """Lesbare Kennungen in einem File: (typische Steuergeraete-Kennungen, weitere Texte), je [(adresse, text)]."""
    gesehen, wichtig, weitere = set(), [], []
    for m in KENNUNG_TEXT.finditer(daten):
        t = m.group().decode("ascii").strip()
        if t in gesehen or not kennung_lesbar(t):
            continue
        gesehen.add(t)
        (wichtig if KENNUNG_WICHTIG.search(t) else weitere).append((m.start(), t))
        if len(wichtig) + len(weitere) >= 500:
            break
    return wichtig, weitere


def kennung_lesbar(t: str) -> bool:
    """Sieht der Text wie eine Kennung aus (Steuergeraet, Teile-/Softwarenummer, Datum ...) und nicht wie Zeichensalat
    aus Programmcode? Mindestens 7 Zeichen, mindestens 2 Ziffern, fast nur Buchstaben/Ziffern/Trennzeichen,
    und nicht wild gemischt gross/klein ohne Leerzeichen (typisch fuer zufaellige Bytes)."""
    if len(t) < 7 or len(set(t)) < 4 or sum(c.isdigit() for c in t) < 2:
        return False
    gut = sum(c.isalnum() or c in " ._-/+:" for c in t)
    if gut < len(t) - (len(t) // 12):
        return False
    if re.search(r"[a-z]", t) and re.search(r"[A-Z]", t) and not re.search(r"[A-Za-z]{4}", t):
        return False   # gross/klein wild gemischt ohne ein echtes Wort
    if " " not in t and re.search(r"[a-z]", t) and re.search(r"[A-Z]", t):
        return False
    return True


@app.route("/admin/archiv/<name>/loeschen", methods=["POST"])
@admin_noetig
def archiv_loeschen(name):
    ziel = oneclick.ARCHIV / name
    if name != sicherer_name(name) or not ziel.is_dir():
        abort(404)
    shutil.rmtree(ziel)
    with index_sperre:
        oneclick.baue_index()
    flash(f"'{name}' aus dem Archiv gelöscht.")
    return redirect(url_for("admin_archiv"))


@app.route("/admin/archiv.zip")
@admin_noetig
def archiv_backup():
    tmp = BASE / ".archiv_backup.zip"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(oneclick.ARCHIV.rglob("*")):
            rel = p.relative_to(oneclick.ARCHIV)
            if p.is_file() and not any(t.startswith(".") for t in rel.parts):
                z.write(p, str(rel))
    return send_file(tmp, as_attachment=True,
                     download_name=f"tuning-archiv_{datetime.now():%Y-%m-%d}.zip")


# ---------------------------------------------------------------------------
# Admin: ganzes Archiv leeren oder komplett neu sortieren (mit Sicherung)
# ---------------------------------------------------------------------------

neuaufbau = {"laeuft": False, "text": ""}


def sicherungen() -> list:
    if not SICHERUNGEN.exists():
        return []
    liste = []
    for p in sorted(SICHERUNGEN.iterdir(), reverse=True):
        if p.is_dir() and re.fullmatch(r"archiv_\d{8}-\d{6}", p.name):
            liste.append({"name": p.name, "fahrzeuge": sum(1 for x in p.iterdir() if x.is_dir()),
                          "zeit": datetime.strptime(p.name[7:], "%Y%m%d-%H%M%S").strftime("%d.%m.%Y %H:%M")})
    return liste


def archiv_wegsichern() -> Path:
    """Aktuelles Archiv in einen Sicherungsordner verschieben (sofort, ohne Kopie) und leer neu anlegen."""
    SICHERUNGEN.mkdir(parents=True, exist_ok=True)
    ziel = SICHERUNGEN / f"archiv_{datetime.now():%Y%m%d-%H%M%S}"
    while ziel.exists():
        time.sleep(1)
        ziel = SICHERUNGEN / f"archiv_{datetime.now():%Y%m%d-%H%M%S}"
    if oneclick.ARCHIV.exists():
        oneclick.ARCHIV.replace(ziel)
    else:
        ziel.mkdir()
    oneclick.ARCHIV.mkdir(parents=True, exist_ok=True)
    oneclick.baue_index()
    return ziel


def zum_sortieren_aus(quelle: Path) -> int:
    """Alle Files einer Sicherung als Stapel unter "Sortieren" ablegen (Fahrzeugname bleibt im Dateinamen).
    Die Sicherung selbst bleibt unveraendert liegen."""
    fahrzeuge = sorted(p for p in quelle.iterdir() if p.is_dir() and not p.name.startswith("."))
    paket, anzahl, teil = [], 0, 1

    def ablegen():
        nonlocal paket, teil
        if paket:
            eingang_anlegen(paket, f"Archiv neu sortieren ({teil})")
            paket, teil = [], teil + 1

    for ordner in fahrzeuge:
        dateien = sorted(p for p in ordner.iterdir() if p.is_file() and not p.name.startswith(".")
                         and p.name != oneclick.MAPPACK_DATEI)   # Map Packs bleiben in der Sicherung, nie als Original/Stage sortieren
        if len(paket) + len(dateien) > 2500:   # ein Fahrzeug nie auf zwei Stapel verteilen
            ablegen()
        paket += [(f"{ordner.name}__{d.name}", d.read_bytes) for d in dateien]
        anzahl += len(dateien)
    ablegen()
    return anzahl


def archiv_neu_aufbauen(aktion: str):
    try:
        with index_sperre:
            ziel = archiv_wegsichern()
        if aktion == "sortieren":
            neuaufbau["text"] = "Files werden zum Sortieren vorbereitet …"
            with eingang_sperre:
                n = zum_sortieren_aus(ziel)
            neuaufbau["text"] = (f"Fertig: Archiv geleert, {n} Files liegen unter „Sortieren“. "
                                 f"Sicherung: {ziel.name}")
        else:
            neuaufbau["text"] = f"Fertig: Archiv geleert. Sicherung: {ziel.name}"
    except Exception as e:   # Hintergrund darf nie sterben
        neuaufbau["text"] = f"Fehler: {e}"
        print(f"Neuaufbau-Fehler: {e}", file=sys.stderr)
    finally:
        neuaufbau["laeuft"] = False


@app.route("/admin/archiv/alles", methods=["POST"])
@admin_noetig
def archiv_alles():
    aktion = request.form.get("aktion")
    if aktion not in ("sortieren", "loeschen"):
        abort(400)
    if request.form.get("bestaetigung", "").strip().upper() != "ALLES":
        flash("Nicht ausgeführt – bitte zur Bestätigung ALLES eintippen.")
        return redirect(url_for("admin_archiv") + "#alles")
    if neuaufbau["laeuft"]:
        flash("Läuft schon – bitte warten.")
        return redirect(url_for("admin_archiv"))
    neuaufbau.update(laeuft=True, text="Archiv wird gesichert …")
    threading.Thread(target=archiv_neu_aufbauen, args=(aktion,), daemon=True).start()
    time.sleep(1.5)   # kleine Archive sind dann meist schon fertig
    return redirect(url_for("admin_archiv"))


@app.route("/admin/sicherung/<name>", methods=["POST"])
@admin_noetig
def sicherung_aktion(name):
    quelle = SICHERUNGEN / name
    if not re.fullmatch(r"archiv_\d{8}-\d{6}", name) or not quelle.is_dir():
        abort(404)
    if neuaufbau["laeuft"]:
        flash("Bitte warten, bis der Neuaufbau fertig ist.")
    elif request.form.get("aktion") == "loeschen":
        shutil.rmtree(quelle, ignore_errors=True)
        flash("Sicherung gelöscht.")
    elif request.form.get("aktion") == "zurueck":
        with index_sperre:
            if any(p.is_dir() for p in oneclick.ARCHIV.iterdir()):
                archiv_wegsichern()   # aktuellen Stand nicht verlieren
                time.sleep(1)
            shutil.rmtree(oneclick.ARCHIV, ignore_errors=True)
            quelle.replace(oneclick.ARCHIV)
            oneclick.baue_index()
        flash("Sicherung zurückgeholt – das Archiv ist wieder auf diesem Stand.")
    else:
        abort(400)
    return redirect(url_for("admin_archiv") + "#alles")


# ---------------------------------------------------------------------------
# Admin: Update von GitHub
# ---------------------------------------------------------------------------

def git(*args, ordner: Path = None, timeout: int = 60) -> str:
    erg = subprocess.run(["git", "-C", str(ordner or BASE), *args], capture_output=True, text=True, timeout=timeout)
    if erg.returncode != 0:
        raise RuntimeError(erg.stderr.strip() or erg.stdout.strip() or "git-Fehler")
    return erg.stdout.strip()


def version(ordner: Path = None) -> dict:
    """Installierte Version (ohne Netzwerk)."""
    if not ((ordner or BASE) / ".git").exists():
        return {}
    stand = git("log", "-1", "--format=%h|%cd|%s", "--date=format:%d.%m.%Y %H:%M", ordner=ordner)
    kurz, datum, titel = stand.split("|", 2)
    return {"kurz": kurz, "datum": datum, "titel": titel}


def update_pruefen(ordner: Path = None) -> list:
    """Holt den Stand von GitHub und liefert die neuen Aenderungen (leer = aktuell)."""
    zweig = git("rev-parse", "--abbrev-ref", "HEAD", ordner=ordner)
    git("fetch", "-q", "origin", zweig, ordner=ordner)
    neu = git("log", f"HEAD..origin/{zweig}", "--format=%cd|%s", "--date=format:%d.%m.%Y", ordner=ordner)
    return [zeile.split("|", 1) for zeile in neu.splitlines() if zeile]


# Daten auf dem Server (Archiv mit Original-/Stage-Files usw.). Sie sind nie im Repository; ein Update darf sie
# unter keinen Umstaenden anfassen. Loeschen nur, wenn der Admin es selbst im Admin-Bereich ausloest.
# "videos": Ordner des frueheren Video-Bereichs (wieder ausgebaut) - bleibt geschuetzt, falls dort noch etwas liegt.
GESCHUETZTE_DATEN = ("archiv", "auftraege", "eingang", "eigene", "sicherungen", "tickets", "videos", "config.json", "benutzer.json",
                     "index.json", "optionen.json", "loesung_namen.json", "installationen.json", "downloads.json",
                     "kunden.json", "umsatz.json", "shop.json", "bestellungen.json", ".secret_key")


def update_installieren(ordner: Path = None):
    """Neue Version uebernehmen. Daten (Archiv, Auftraege, Einstellungen) sind nicht im Repository."""
    zweig = git("rev-parse", "--abbrev-ref", "HEAD", ordner=ordner)
    git("fetch", "-q", "origin", zweig, ordner=ordner)
    # Sicherung: "reset --hard" laesst nicht verwaltete Dateien in Ruhe. Waere aber eine Datendatei je ins Repository
    # geraten (jetzt oder in der neuen Version), koennte das Update sie ueberschreiben oder loeschen -> dann abbrechen.
    verwaltet = (git("ls-files", "--", *GESCHUETZTE_DATEN, ordner=ordner) + "\n"
                 + git("ls-tree", "-r", "--name-only", f"origin/{zweig}", "--", *GESCHUETZTE_DATEN, ordner=ordner)).split()
    if verwaltet:
        raise RuntimeError("Update abgebrochen, damit keine Daten auf dem Server verloren gehen: "
                           f"{', '.join(sorted(set(verwaltet))[:5])} liegt im Repository. Bitte melden.")
    git("reset", "-q", "--hard", f"origin/{zweig}", ordner=ordner)
    erg = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                          str((ordner or BASE) / "requirements.txt")], capture_output=True, text=True, timeout=300)
    if erg.returncode != 0:
        raise RuntimeError(f"Pakete konnten nicht installiert werden: {erg.stderr.strip()[-300:]}")


def als_dienst() -> bool:
    # systemd setzt INVOCATION_ID und startet das Programm nach dem Beenden neu (Restart=always)
    return bool(os.environ.get("INVOCATION_ID"))


def neustarten():
    time.sleep(1.5)   # Antwort an den Browser noch rausschicken
    os._exit(0)


# ---------------------------------------------------------------------------
# Admin: Einstellungen
# ---------------------------------------------------------------------------

@app.route("/admin/einstellungen", methods=["GET", "POST"])
@admin_noetig
def einstellungen():
    if request.method == "POST":
        aktion = request.form.get("aktion")
        if aktion == "speichern":
            try:
                tage = max(0, int(request.form.get("aufbewahrung_tage", "90") or 0))
            except ValueError:
                tage = 90
            speichere_config({
                "firmenname": request.form.get("firmenname", "").strip()[:60],
                "impressum": request.form.get("impressum", "").strip()[:20000],
                "agb": request.form.get("agb", "").strip()[:50000],
                "widerruf": request.form.get("widerruf", "").strip()[:20000],
                "haftung": request.form.get("haftung", "").strip()[:20000],
                "datenschutz": request.form.get("datenschutz", "").strip()[:50000],
                "basis_url": request.form.get("basis_url", "").strip(),
                "telegram_token": request.form.get("telegram_token", "").strip(),
                "telegram_chat_id": request.form.get("telegram_chat_id", "").strip(),
                "aufbewahrung_tage": tage,
                "nur_identisch": request.form.get("nur_identisch") == "1",
                "support_whatsapp": re.sub(r"[^0-9]", "", request.form.get("support_whatsapp", ""))[:20],
            })
            flash("Gespeichert.")
        elif aktion == "stripe":
            aenderung = {}
            schluessel = request.form.get("stripe_key", "").strip()
            geheim = request.form.get("stripe_webhook_secret", "").strip()
            if schluessel and not schluessel.startswith(("sk_live_", "sk_test_", "rk_live_", "rk_test_")):
                flash("Der Stripe-Schlüssel muss mit sk_live_ oder sk_test_ (bzw. rk_…) anfangen.")
            elif geheim and not geheim.startswith("whsec_"):
                flash("Das Webhook-Geheimnis muss mit whsec_ anfangen.")
            else:
                if schluessel:
                    aenderung["stripe_key"] = schluessel
                if geheim:
                    aenderung["stripe_webhook_secret"] = geheim
                speichere_config(aenderung)
                flash("Stripe gespeichert. Jetzt „Stripe testen“ drücken." if aenderung else "Nichts geändert.")
        elif aktion == "evc":
            nutzer = re.sub(r"\s+", "", request.form.get("evc_nutzer", ""))
            apiid = request.form.get("evc_apiid", "").strip()
            kennwort = request.form.get("evc_passwort", "").strip()
            if nutzer and not nutzer.isdigit():
                flash("Die EVC-Kontonummer besteht nur aus Ziffern.")
            else:
                aenderung = {"evc_auto": request.form.get("evc_auto") == "1"}
                if nutzer:
                    aenderung["evc_nutzer"] = nutzer
                if apiid:
                    aenderung["evc_apiid"] = apiid[:60]
                if kennwort:
                    aenderung["evc_passwort"] = kennwort[:200]
                speichere_config(aenderung)
                flash("EVC gespeichert. Jetzt „Verbindung testen“ drücken." if evc_zugang() else
                      "Gespeichert – für das automatische Buchen fehlen noch API-ID, EVC-Kontonummer oder API-Kennwort.")
        elif aktion == "evc_test":
            try:
                wert, meldung = evc_wert("checkevccustomer", customer="33333")
                liste, _ = evc_wert("listcustomers")
                anzahl = len(liste) if isinstance(liste, list) else 0
                flash(f"✓ Verbindung zu EVC klappt (Testkunde 33333: {meldung or ('gefunden' if wert else wert)}). "
                      f"Du hast {anzahl} persönliche Kunden bei EVC.")
            except EvcFehler as e:
                flash(f"EVC sagt: {e} – bitte EVC-Kontonummer und API-Kennwort prüfen.")
            except RuntimeError as e:
                flash(f"EVC-Test fehlgeschlagen: {e}")
        elif aktion == "evc_aus":
            cfg = lade_config()
            for k in ("evc_apiid", "evc_nutzer", "evc_passwort", "evc_auto"):
                cfg.pop(k, None)
            json_speichern(CONFIG_DATEI, cfg)
            flash("EVC-Zugang entfernt – Credits buchst du jetzt wieder von Hand.")
        elif aktion == "stripe_test":
            try:
                stripe_anfrage("GET", "/balance")
                modus = "TESTMODUS (keine echten Zahlungen)" if "_test_" in lade_config().get("stripe_key", "") else "LIVE"
                flash(f"Verbindung zu Stripe klappt – {modus}.")
            except RuntimeError as e:
                flash(f"Stripe-Test fehlgeschlagen: {e}")
        elif aktion == "stripe_aus":
            cfg = lade_config()
            cfg.pop("stripe_key", None)
            cfg.pop("stripe_webhook_secret", None)
            json_speichern(CONFIG_DATEI, cfg)
            flash("Stripe entfernt – Bezahlen ist aus, Downloads sind wieder ohne Zahlung möglich.")
        elif aktion == "mail":
            host = request.form.get("smtp_host", "").strip().lower()
            absender = request.form.get("smtp_absender", "").strip().lower()
            try:
                port = int(request.form.get("smtp_port", "") or 587)
            except ValueError:
                port = 0
            if not re.fullmatch(r"[a-z0-9.-]{3,200}", host):
                flash("Bitte den Postausgangsserver eintragen, z. B. smtp.strato.de.")
            elif port not in (25, 465, 587, 2525):
                flash("Port bitte 465 (SSL) oder 587 (STARTTLS).")
            elif not KONTO_EMAIL.fullmatch(absender):
                flash("Bitte eine gültige Absender-Adresse eintragen.")
            else:
                aenderung = {"smtp_host": host, "smtp_port": port, "smtp_absender": absender,
                             "smtp_benutzer": request.form.get("smtp_benutzer", "").strip() or absender}
                if request.form.get("smtp_passwort", ""):
                    aenderung["smtp_passwort"] = request.form["smtp_passwort"]
                speichere_config(aenderung)
                flash("E-Mail-Einstellungen gespeichert. Jetzt „Test-E-Mail senden“ drücken.")
        elif aktion == "mail_test":
            an = request.form.get("test_an", "").strip() or lade_config().get("smtp_absender", "")
            try:
                mail_senden(an, f"Test von {PROGRAMM_NAME}",
                            "Hallo,\n\ndas ist eine Test-E-Mail. Der E-Mail-Versand an deine Kunden funktioniert.",
                            titel="Alles eingerichtet ✓", box="E-Mail-Versand aktiv", box_unter=f"Absender: {lade_config().get('smtp_absender', '')}")
                flash(f"Test-E-Mail an {an} gesendet. Bitte auch im Spam-Ordner nachsehen.")
            except RuntimeError as e:
                flash(str(e))
        elif aktion == "mail_aus":
            cfg = lade_config()
            for k in ("smtp_host", "smtp_port", "smtp_benutzer", "smtp_passwort", "smtp_absender"):
                cfg.pop(k, None)
            json_speichern(CONFIG_DATEI, cfg)
            flash("E-Mail-Versand ist aus.")
        elif aktion == "chat":
            speichere_config({"telegram_chat_id": request.form.get("chat_id", "")})
            flash("Chat übernommen. Jetzt „Telegram testen“ drücken.")
        elif aktion == "test":
            cfg = lade_config()
            ok = telegram_api("sendMessage", {"chat_id": cfg.get("telegram_chat_id"),
                                              "text": f"✅ {cfg.get('firmenname') or PROGRAMM_NAME} ist verbunden."})
            flash("Testnachricht gesendet." if ok and ok.get("ok")
                  else "Senden fehlgeschlagen. Token und Chat-ID prüfen.")
        elif aktion == "aufraeumen":
            flash(f"{aufraeumen()} alte Aufträge gelöscht.")
        elif aktion == "update_pruefen":
            try:
                session["update_liste"] = update_pruefen()
                if not session["update_liste"]:
                    flash("Du hast schon die neueste Version.")
            except Exception as e:
                flash(f"Update-Prüfung fehlgeschlagen: {e}")
        elif aktion == "update":
            try:
                update_installieren()
            except Exception as e:
                flash(f"Update fehlgeschlagen: {e}")
                return redirect(url_for("einstellungen"))
            session.pop("update_liste", None)
            if als_dienst():
                threading.Thread(target=neustarten, daemon=True).start()
                return render_template("neustart.html")
            flash("Update installiert. Bitte den Server neu starten, damit es aktiv wird.")
        elif aktion in ("2fa_start", "2fa_bestaetigen", "2fa_aus", "2fa_ersatz"):
            benutzer = lade_benutzer()
            ich = benutzer.get(session["benutzer"])
            if aktion == "2fa_start":
                session["zfa_neu"] = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
            elif aktion == "2fa_bestaetigen":
                geheim = session.get("zfa_neu", "")
                z = totp_pruefen(geheim, request.form.get("code", ""))
                if not geheim or z is None:
                    flash("Der Code stimmt nicht. Bitte den aktuellen Code aus der App eingeben (er wechselt alle 30 Sekunden).")
                else:
                    codes = ersatz_neu()
                    ich.update(totp=geheim, totp_zuletzt=z, ersatz=[ersatz_hash(c) for c in codes])
                    json_speichern(BENUTZER_DATEI, benutzer)
                    session.pop("zfa_neu", None)
                    session["ersatz_anzeigen"] = codes
                    flash("Zwei-Faktor-Anmeldung ist aktiv. Bitte die Ersatzcodes jetzt aufschreiben oder ausdrucken.")
            elif not check_password_hash(ich["pw"], request.form.get("pw", "")) or not zweiter_faktor_ok(ich, request.form.get("code", "")):
                flash("Passwort oder Code stimmt nicht.")
            elif aktion == "2fa_aus":
                for k in ("totp", "totp_zuletzt", "ersatz", "geraete"):
                    ich.pop(k, None)
                json_speichern(BENUTZER_DATEI, benutzer)
                flash("Zwei-Faktor-Anmeldung ist aus.")
            else:
                codes = ersatz_neu()
                ich["ersatz"] = [ersatz_hash(c) for c in codes]
                json_speichern(BENUTZER_DATEI, benutzer)
                session["ersatz_anzeigen"] = codes
                flash("Neue Ersatzcodes erzeugt – die alten gelten nicht mehr.")
            return redirect(url_for("einstellungen") + "#zfa")
        elif aktion == "geraete_aus":
            benutzer = lade_benutzer()
            benutzer.get(session["benutzer"], {}).pop("geraete", None)
            json_speichern(BENUTZER_DATEI, benutzer)
            flash("Alle gemerkten Geräte sind abgemeldet. Die Mac-App fragt beim nächsten Start wieder nach Passwort und Code.")
        elif aktion == "passwort":
            benutzer = lade_benutzer()
            ich = benutzer.get(session["benutzer"])
            neu = request.form.get("neu", "")
            if not ich or not check_password_hash(ich["pw"], request.form.get("alt", "")):
                flash("Das aktuelle Passwort stimmt nicht.")
            elif len(neu) < 8:
                flash("Das neue Passwort muss mindestens 8 Zeichen haben.")
            elif neu != request.form.get("neu2", ""):
                flash("Die beiden neuen Passwörter sind nicht gleich.")
            else:
                ich["pw"] = generate_password_hash(neu)
                ich.pop("geraete", None)   # gemerkte Geraete muessen sich neu anmelden
                json_speichern(BENUTZER_DATEI, benutzer)
                flash("Passwort geändert.")
        return redirect(url_for("einstellungen"))
    try:
        v = version()
    except Exception:
        v = {}
    ich = lade_benutzer().get(session["benutzer"], {})
    zfa_neu = session.get("zfa_neu") if not ich.get("totp") else None
    uri = (f"otpauth://totp/{urllib.parse.quote(PROGRAMM_NAME + ':' + session['benutzer'])}?secret={zfa_neu}"
           f"&issuer={urllib.parse.quote(PROGRAMM_NAME)}&digits=6&period=30") if zfa_neu else ""
    return render_template("einstellungen.html", homepage_status=homepage_status, cfg=lade_config(), chats=dict(telegram_chats), standard_whatsapp=STANDARD_WHATSAPP,
                           rechtliches=RECHTLICHES, zfa_aktiv=bool(ich.get("totp")), zfa_ersatz_rest=len(ich.get("ersatz", [])), geraete=len(aktive_geraete(ich)),
                           zfa_neu=zfa_neu, zfa_qr=qr_svg(uri) if uri else None,
                           zfa_geheim=" ".join(zfa_neu[i:i + 4] for i in range(0, len(zfa_neu), 4)) if zfa_neu else "",
                           ersatz_anzeigen=session.pop("ersatz_anzeigen", None),
                           version=v, update_liste=session.get("update_liste"))


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

TEMPLATES = {
"basis.html": """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{% if titel is defined and titel %}{{ titel }} | {{ programm_name }}{% else %}{{ firma }}{% endif %}</title>
<meta name="theme-color" content="#0e0e0f">
{% if session.admin or (request.endpoint or '') in ('login', 'login_code') %}<link rel="manifest" href="/admin.webmanifest">
<link rel="apple-touch-icon" href="/icons/admin-180.png?v=3">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="OC Admin">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">{% endif %}
<link rel="icon" href="/favicon.ico?v=3" sizes="16x16 32x32 48x48 64x64 256x256" type="image/x-icon">
<link rel="icon" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTIiIGZpbGw9IiNlMzIzMWIiLz48ZyBmaWxsPSJub25lIiBzdHJva2U9IiNmZmYiIHN0cm9rZS13aWR0aD0iMy40IiBzdHJva2UtbGluZWNhcD0icm91bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiPjxyZWN0IHg9IjE4IiB5PSIxOCIgd2lkdGg9IjI4IiBoZWlnaHQ9IjI4IiByeD0iMy41Ii8+PHBhdGggZD0iTTI1LjUgMTh2LTYuNU0zMiAxOHYtNi41TTM4LjUgMTh2LTYuNU0yNS41IDQ2djYuNU0zMiA0NnY2LjVNMzguNSA0NnY2LjVNMTggMjUuNWgtNi41TTE4IDMyaC02LjVNMTggMzguNWgtNi41TTQ2IDI1LjVoNi41TTQ2IDMyaDYuNU00NiAzOC41aDYuNSIvPjwvZz48cGF0aCBkPSJNMzQuNiAyMi41IDI2LjQgMzMuNmg1LjZsLTEuOSA3LjkgOC4zLTExLjNoLTUuN3oiIGZpbGw9IiNmZmYiLz48L3N2Zz4=">
<style>
:root{--bg:#000;--glas:rgba(255,255,255,.045);--glas2:rgba(255,255,255,.075);--rand:rgba(255,255,255,.09);
--rand2:rgba(255,255,255,.16);--text:#f5f5f7;--leise:#a1a1a6;--akzent:#ff375f;--akzent2:#ff9f0a;
--ok:#30d158;--warn:#ffd60a;--blau:#0a84ff;--verlauf:linear-gradient(135deg,var(--akzent),var(--akzent2));--breite:1100px}
@media (min-width:1500px){:root{--breite:1280px}}
@media (min-width:1900px){:root{--breite:1480px}}
/* Groesse passt sich dem Monitor an: bis 2900 Bildpunkte Breite (z. B. 27"/2560) normale Groesse und mehr Platz,
   erst bei sehr hoher Aufloesung ohne Skalierung (4K auf 100 %) leicht vergroessern */
@media (min-width:2900px){html{zoom:1.12}}
@media (min-width:3400px){html{zoom:1.25}}
@media (min-width:3800px){html{zoom:1.35}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;color-scheme:dark;overflow-x:hidden;overscroll-behavior-x:none}
body{overflow-x:hidden;overflow-x:clip;overscroll-behavior-x:none;max-width:100vw}
input[type=file]{font-family:inherit;font-size:12.5px;color:var(--leise)}
input[type=file]::file-selector-button{font:inherit;font-weight:600;color:var(--text);background:rgba(255,255,255,.1);
border:1px solid var(--rand2);border-radius:980px;padding:6px 14px;margin-right:10px;cursor:pointer;transition:background .2s}
input[type=file]::file-selector-button:hover{background:rgba(255,255,255,.18)}
body{margin:0;min-height:100vh;background:var(--bg);color:var(--text);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display","Helvetica Neue",system-ui,"Segoe UI",Roboto,sans-serif;
-webkit-font-smoothing:antialiased;letter-spacing:-.01em;
background-image:radial-gradient(900px 500px at 15% -10%,rgba(255,55,95,.16),transparent 60%),
radial-gradient(800px 500px at 100% 0%,rgba(10,132,255,.13),transparent 60%),
radial-gradient(700px 600px at 50% 120%,rgba(255,159,10,.07),transparent 60%);background-attachment:fixed}
::selection{background:rgba(255,55,95,.35)}
a{color:var(--text)}
header{position:sticky;top:0;z-index:10;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
padding:12px max(16px,calc((100% - var(--breite))/2));background:rgba(0,0,0,.6);
-webkit-backdrop-filter:saturate(180%) blur(20px);backdrop-filter:saturate(180%) blur(20px);border-bottom:1px solid var(--rand)}
.logo{font-weight:700;font-size:19px;letter-spacing:-.02em}
.logo span{background:var(--verlauf);-webkit-background-clip:text;background-clip:text;color:transparent}
nav{display:flex;flex-wrap:wrap;gap:4px 20px}nav a{color:var(--leise);text-decoration:none;font-size:13.5px;transition:color .2s}nav a:hover{color:var(--text)}
main{max-width:calc(var(--breite) + 32px);margin:0 auto;padding:36px 16px}
.karte{background:var(--glas);border:1px solid var(--rand);border-radius:22px;padding:28px;margin-bottom:22px;
-webkit-backdrop-filter:blur(30px);backdrop-filter:blur(30px);box-shadow:0 1px 0 rgba(255,255,255,.05) inset,0 20px 60px rgba(0,0,0,.35)}
h1{font-size:30px;line-height:1.15;font-weight:700;letter-spacing:-.03em;margin:0 0 18px;overflow-wrap:anywhere}
h2{font-size:19px;font-weight:600;letter-spacing:-.02em;margin:0 0 14px}
.hero{text-align:center;padding:34px 0 30px}
.hero h1{font-size:clamp(38px,7vw,64px);letter-spacing:-.045em;margin:0 0 14px}
.hero h1 span{background:var(--verlauf);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{font-size:clamp(16px,2.2vw,21px);color:var(--leise);max-width:620px;margin:0 auto}
.btn{display:inline-block;background:var(--verlauf);color:#fff;border:0;border-radius:980px;padding:12px 26px;
font-family:inherit;font-weight:600;font-size:15px;line-height:1.2;letter-spacing:-.01em;cursor:pointer;text-decoration:none;
box-shadow:0 8px 30px rgba(255,55,95,.35);transition:transform .15s,box-shadow .2s,opacity .2s}
.btn:hover{transform:translateY(-1px);box-shadow:0 12px 36px rgba(255,55,95,.45)}.btn:active{transform:scale(.98)}
.btn:disabled{opacity:.6;cursor:default;transform:none}
.btn.grau{background:var(--glas2);border:1px solid var(--rand2);box-shadow:none}.btn.grau:hover{background:rgba(255,255,255,.12)}
.btn.gruen{background:linear-gradient(135deg,#30d158,#0fb5a3);box-shadow:0 8px 30px rgba(48,209,88,.3)}
.btn.klein{padding:7px 14px;font-size:13px;box-shadow:none}
input[type=text],input[type=password],input[type=number],input[type=email],input[type=search],textarea{width:100%;box-sizing:border-box;font-family:inherit;padding:12px 14px;border-radius:12px;
border:1px solid var(--rand);background:rgba(255,255,255,.06);color:var(--text);font-size:15px;margin-bottom:12px;transition:border-color .2s,box-shadow .2s}
input:focus,textarea:focus{outline:none;border-color:var(--blau);box-shadow:0 0 0 4px rgba(10,132,255,.25)}
input::placeholder,textarea::placeholder{color:#6e6e73}
.ecu-pruefen{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}.ecu-pruefen .btn{display:inline-flex;align-items:center;gap:5px;padding:5px 10px;font-size:12.5px}
.ecu-pruefen svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.ecu-form{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}.ecu-form input[type=text]{width:auto;flex:1;min-width:150px;max-width:260px;margin:0;padding:8px 12px;font-size:14px}
input[type=checkbox]{accent-color:var(--akzent);width:18px;height:18px}
.drop{position:relative;display:block;border-radius:20px;padding:48px 24px;text-align:center;color:var(--leise);cursor:pointer;margin-bottom:20px;
background:rgba(255,255,255,.03);border:1.5px dashed var(--rand2);transition:all .25s}
.drop::before{content:"↑";font-weight:700;display:block;margin:0 auto 12px;width:56px;height:56px;line-height:56px;border-radius:50%;font-size:22px;color:#fff;
background:var(--verlauf);box-shadow:0 10px 30px rgba(255,55,95,.4)}
.drop.aktiv,.drop:hover{border-color:var(--akzent);background:rgba(255,55,95,.06);color:var(--text);box-shadow:0 0 0 6px rgba(255,55,95,.08)}
.drop input{display:none}.drop b{color:var(--text);font-size:17px;font-weight:600}
.optionen{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;margin-bottom:20px}
.optionen label{border:1px solid var(--rand);border-radius:16px;padding:18px 14px;cursor:pointer;text-align:center;font-weight:600;
background:rgba(255,255,255,.03);transition:all .2s}
.optionen label:hover{border-color:var(--rand2);transform:translateY(-1px)}
.optionen input{display:none}
.optionen label:has(input:checked){border-color:transparent;background:linear-gradient(var(--bg),var(--bg)) padding-box,var(--verlauf) border-box;
border:1.5px solid transparent;box-shadow:0 10px 30px rgba(255,55,95,.25)}
.optionen input:checked+span{background:var(--verlauf);-webkit-background-clip:text;background-clip:text;color:transparent}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px 10px;white-space:nowrap;border-bottom:1px solid var(--rand);font-size:14px}
th{color:var(--leise);font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}tr:last-child td{border-bottom:0}
.tabelle{overflow-x:auto}
tr>th:first-child+td{white-space:normal;overflow-wrap:anywhere}
/* Listen: lange Dateinamen umbrechen statt die Knoepfe aus dem Bild zu schieben */
.liste-tab td{white-space:normal}
.liste-tab td a{overflow-wrap:anywhere;word-break:break-word}
.liste-tab td:first-child,.liste-tab td:last-child,.liste-tab .status{white-space:nowrap}
td a{overflow-wrap:anywhere}
.status{display:inline-block;padding:3px 11px;border-radius:99px;font-size:12.5px;font-weight:600}
.s-FREIGEGEBEN,.a-AUTOMATISCH{background:rgba(48,209,88,.15);color:var(--ok)}
.s-ENTWURF{background:rgba(10,132,255,.16);color:#64b5ff}
.s-WARTET{background:rgba(255,214,10,.13);color:var(--warn)}
.s-ABGELEHNT,.a-MANUELL{background:rgba(255,55,95,.15);color:#ff6482}
.meldung{background:rgba(10,132,255,.12);border:1px solid rgba(10,132,255,.35);padding:12px 16px;border-radius:14px;margin-bottom:20px;
-webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px)}
.leise{color:var(--leise)}
pre{background:rgba(0,0,0,.4);border:1px solid var(--rand);border-radius:12px;padding:12px;overflow-x:auto;font-size:12.5px;max-height:360px}
.raster{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px}
.zahl{font-size:42px;font-weight:700;letter-spacing:-.04em;background:linear-gradient(180deg,#fff,#a1a1a6);
-webkit-background-clip:text;background-clip:text;color:transparent}
.hinweis{font-size:13px;color:var(--leise);margin-top:12px}
.warten{display:flex;align-items:center;gap:16px;padding:18px;border-radius:16px;background:rgba(255,214,10,.07);border:1px solid rgba(255,214,10,.25)}
.kreis{width:24px;height:24px;border:3px solid rgba(255,214,10,.25);border-top-color:var(--warn);border-radius:50%;animation:dreh .9s linear infinite;flex:none}
@keyframes dreh{to{transform:rotate(360deg)}}
@keyframes rein{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
main>*{animation:rein .5s ease both}main>*:nth-child(2){animation-delay:.06s}main>*:nth-child(3){animation-delay:.12s}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
.inline{display:inline}
label.feld{display:block;font-size:13px;color:var(--leise);margin-bottom:6px}
code{background:rgba(255,255,255,.08);border-radius:7px;padding:2px 7px;font:12.5px ui-monospace,"SF Mono",Menlo,Consolas,monospace;word-break:break-all}
ol li{margin-bottom:8px}
textarea{min-height:140px;resize:vertical}
.dateien{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin-bottom:18px}
label.datei{display:flex;flex-direction:column;gap:8px;border:1px dashed var(--rand2);border-radius:16px;padding:14px;cursor:pointer;font-size:14px;font-weight:600;
min-width:0;background:rgba(255,255,255,.03);transition:all .2s}
label.datei.pflicht{border-color:rgba(255,55,95,.55)}
label.datei.gewaehlt{border-style:solid;border-color:var(--ok);background:rgba(48,209,88,.08)}
label.datei input{font-size:12px;color:var(--leise);max-width:100%}
footer{max-width:calc(var(--breite) + 32px);margin:0 auto;padding:10px 16px 40px;font-size:12.5px;color:#6e6e73}
footer{display:flex;flex-wrap:wrap;gap:6px 18px}footer a{color:#6e6e73;text-decoration:none}footer a:hover{color:var(--text)}
@media (max-width:600px){.karte{padding:20px;border-radius:18px}main{padding:22px 14px}h1{font-size:25px}.hero{padding:16px 0 20px}}
/* Handy: Menue in einer Zeile (wischbar), Kacheln 2x2, Listen als Karten mit Beschriftung */
@media (max-width:720px){
header{flex-direction:column;align-items:stretch;gap:6px;padding:10px 14px}
header>*{min-width:0;max-width:100%}
nav{flex-wrap:nowrap;overflow-x:auto;gap:14px;padding-bottom:2px;scrollbar-width:none}nav::-webkit-scrollbar{display:none}
nav a{white-space:nowrap;font-size:13.5px;padding:4px 0}
.raster{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.raster .karte{padding:16px;margin:0}.zahl{font-size:32px}
.liste-tab,.liste-tab tbody,.liste-tab tr,.liste-tab td{display:block;width:100%}
.liste-tab tr:first-child{display:none}
.liste-tab tr{border:1px solid var(--rand);border-radius:14px;padding:6px 12px;margin-bottom:10px;background:rgba(255,255,255,.025)}
.liste-tab td{display:flex;justify-content:space-between;align-items:center;gap:14px;white-space:normal;text-align:right;
padding:8px 0;border-bottom:1px solid var(--rand);overflow-wrap:anywhere}
.liste-tab tr td:last-child{border-bottom:0}
.liste-tab td::before{content:attr(data-label);flex:none;color:var(--leise);font-size:11.5px;text-transform:uppercase;letter-spacing:.04em;text-align:left}
.liste-tab td[data-label=""]::before{display:none}
.liste-tab td .status,.liste-tab td .btn{flex:none;white-space:nowrap}
.liste-tab td:has(.rollen){display:block;text-align:left}
.liste-tab td:has(.rollen)::before{display:block;margin-bottom:8px}
.rollen{max-width:none!important}
.liste-tab td[data-label=""]{justify-content:flex-end;flex-wrap:wrap}
.tabelle{overflow:visible}
table:not(.liste-tab) th{white-space:normal;padding-left:0}
}

/* ===================== Standard-Design: schlicht, ohne Effekte ===================== */
:root{--bg:#0f1115;--glas:#171a21;--glas2:#1e222b;--rand:#2a2f3a;--rand2:#3a4150;--text:#e8ecf4;--leise:#9aa3b5;
--akzent:#2f7bff;--akzent2:#2f7bff;--blau:#2f7bff;--ok:#22c55e;--warn:#f5b301;--verlauf:linear-gradient(#2f7bff,#2f7bff)}
body{background:var(--bg);background-image:none}
::selection{background:rgba(47,123,255,.35)}
header{background:#14171d;-webkit-backdrop-filter:none;backdrop-filter:none}
.logo span{background:none;-webkit-background-clip:initial;background-clip:initial;color:var(--text)}
nav a.an{color:var(--text);font-weight:600}
.karte{background:var(--glas);-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:none;border-radius:12px}
.btn{border-radius:8px;box-shadow:none}.btn:hover{transform:none;box-shadow:none;background:#2a6de6}
.btn.grau{background:var(--glas2)}.btn.grau:hover{background:#252a34}
.btn.gruen{background:#1f9d55;box-shadow:none}.btn.gruen:hover{background:#1b8a4b}
.drop::before{box-shadow:none}
.drop.aktiv,.drop:hover{box-shadow:none;background:rgba(47,123,255,.06);border-color:#2f7bff}
.optionen label:has(input:checked){background:rgba(47,123,255,.12);border:1.5px solid #2f7bff;box-shadow:none}
.optionen input:checked+span{background:none;color:var(--text)}
.zahl{background:none;color:var(--text);-webkit-background-clip:initial;background-clip:initial;white-space:nowrap;font-size:clamp(26px,2.4vw,38px)}
.hero h1 span{background:none;color:#5aa0ff}
input:focus,textarea:focus{border-color:#2f7bff;box-shadow:0 0 0 3px rgba(47,123,255,.2)}
main>*{animation:none}
.programm-leiste{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:14px;padding:10px max(16px,calc((100% - var(--breite))/2));
background:#101217;border-bottom:1px solid var(--rand)}
.programm-leiste .leise{font-size:13px}
.programm-leiste~header{display:none}

/* ===== OneClick Admin (Mac-App): Design wie das Kundenprogramm ===== */
@font-face{font-family:Mont;src:url(/fonts/montserrat-latin-500-normal.woff2)format("woff2");font-weight:500}
@font-face{font-family:Mont;src:url(/fonts/montserrat-latin-600-normal.woff2)format("woff2");font-weight:600}
@font-face{font-family:Mont;src:url(/fonts/montserrat-latin-700-normal.woff2)format("woff2");font-weight:700}
@font-face{font-family:Mont;src:url(/fonts/montserrat-latin-800-normal.woff2)format("woff2");font-weight:800}
@font-face{font-family:Orb;src:url(/fonts/orbitron-latin-900-normal.woff2)format("woff2");font-weight:900}
@font-face{font-family:MonoX;src:url(/fonts/jetbrains-mono-latin-400-normal.woff2)format("woff2");font-weight:400}
body.aa{--aa-bg:#060b18;--aa-karte:#111827;--aa-karte2:#161f33;--aa-rand:rgba(110,150,255,.16);--aa-blau:#2f7bff;--aa-blau2:#5b9bff;
  --aa-text:#e8eefc;--aa-leise:#8d9bb8;margin:0;min-height:100vh;display:grid;grid-template-columns:268px minmax(0,1fr);grid-template-rows:1fr auto;
  font-family:Mont,system-ui,sans-serif;color:var(--aa-text);
  background:radial-gradient(900px 600px at 85% -10%,rgba(47,123,255,.18),transparent 60%),radial-gradient(700px 500px at -10% 110%,rgba(47,123,255,.12),transparent 60%),var(--aa-bg)}
body.aa>header{display:none}
body.aa.ohne-leiste{display:block}
.aa-leiste{grid-row:1/3;position:sticky;top:0;height:100vh;box-sizing:border-box;display:flex;flex-direction:column;gap:6px;padding:22px 16px;
  background:linear-gradient(180deg,rgba(17,24,39,.96),rgba(10,15,28,.96));border-right:1px solid var(--aa-rand)}
.aa-marke{display:flex;align-items:center;gap:12px;padding:6px 10px 22px;margin-bottom:8px;border-bottom:1px solid var(--aa-rand)}
.aa-marke img{width:40px;height:40px;filter:drop-shadow(0 0 14px rgba(80,150,255,.55))}
.aa-marke b{font-family:Orb;font-weight:900;font-size:16px;letter-spacing:.4px;line-height:1.15;background:linear-gradient(90deg,#fff,#9fc4ff);-webkit-background-clip:text;color:transparent}
.aa-marke span{display:block;font-size:11px;letter-spacing:3px;color:var(--aa-blau2);font-weight:700}
body.aa .aa-leiste a{display:flex;align-items:center;gap:12px;padding:12px 14px;border-radius:12px;color:#c9d5ee;text-decoration:none;font-weight:600;font-size:15px;
  border:1px solid transparent;transition:background .15s,border-color .15s,color .15s}
.aa-leiste a svg{width:20px;height:20px;flex:none;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round;opacity:.9}
body.aa .aa-leiste a:hover{background:rgba(47,123,255,.1);color:#fff}
body.aa .aa-leiste a.an{background:linear-gradient(90deg,rgba(47,123,255,.28),rgba(47,123,255,.08));border-color:rgba(91,155,255,.55);color:#fff;box-shadow:0 0 22px rgba(47,123,255,.18) inset}
.aa-leiste a i{margin-left:auto;font-style:normal;font-size:12px;font-weight:800;min-width:22px;height:22px;display:grid;place-items:center;border-radius:11px;background:var(--aa-blau);color:#fff;padding:0 6px}
.aa-leiste .aa-unten{margin-top:auto;border-top:1px solid var(--aa-rand);padding-top:12px}
body.aa main{max-width:1240px;width:100%;box-sizing:border-box;margin:0 auto;padding:30px 34px 10px}
body.aa footer{grid-column:2;max-width:1240px;margin:0 auto;padding:10px 34px 24px;width:100%;box-sizing:border-box;border:0}
body.aa footer a{color:#5f6f90}
body.aa .karte{background:linear-gradient(180deg,var(--aa-karte2),var(--aa-karte));border:1px solid var(--aa-rand);border-radius:18px;
  box-shadow:0 18px 40px rgba(0,0,0,.28)}
body.aa h1,body.aa h2{color:#fff;letter-spacing:.2px}
body.aa h2{font-weight:800}
body.aa .leise,body.aa .hinweis{color:var(--aa-leise)}
body.aa .hinweis{background:rgba(47,123,255,.06);border:1px solid var(--aa-rand);border-radius:12px;padding:10px 14px}
body.admin-app #benachrichtigung{display:none}
body.aa a{color:var(--aa-blau2)}
body.aa .zahl{font-family:Mont;font-weight:800;color:#fff}
body.aa .raster>.karte{position:relative;overflow:hidden}
body.aa .raster>.karte::after{content:"";position:absolute;left:0;right:0;top:0;height:3px;background:linear-gradient(90deg,var(--aa-blau),#8fc0ff)}
body.aa input:not([type=checkbox]):not([type=radio]):not([type=file]),body.aa textarea,body.aa select{
  background:#0b1222;border:1px solid rgba(110,150,255,.22);color:var(--aa-text);border-radius:12px;font-family:inherit}
body.aa input:focus,body.aa textarea:focus,body.aa select:focus{outline:none;border-color:var(--aa-blau2);box-shadow:0 0 0 3px rgba(47,123,255,.22)}
body.aa .btn{background:linear-gradient(180deg,#3d86ff,#1d5fe6);border:1px solid #6ea2ff;color:#fff;border-radius:12px;font-family:inherit;font-weight:700;
  box-shadow:0 8px 22px rgba(29,95,230,.35)}
body.aa .btn:hover{filter:brightness(1.08)}
body.aa .btn.grau{background:#18213a;border-color:rgba(110,150,255,.25);color:#dce6fb;box-shadow:none}
body.aa .btn.gruen{background:linear-gradient(180deg,#2fd35a,#1f9c43);border-color:#5fe38a;box-shadow:0 8px 22px rgba(47,211,90,.25)}
body.aa table th{color:var(--aa-leise);font-weight:700;border-color:var(--aa-rand)}
body.aa table td{border-color:rgba(110,150,255,.1)}
body.aa table tr:hover td{background:rgba(47,123,255,.05)}
body.aa .meldung{background:rgba(47,123,255,.14);border:1px solid rgba(91,155,255,.5);border-radius:12px;color:#fff}
body.aa code{font-family:MonoX,ui-monospace,monospace;background:rgba(47,123,255,.12);border-radius:6px}
body.aa label.datei,body.aa .drop{border-color:rgba(110,150,255,.3);border-radius:14px;background:rgba(11,18,34,.6)}
.aa-login{min-height:100vh;display:grid;place-items:center}
.aa-login-logo{display:flex;flex-direction:column;align-items:center;gap:10px;margin-bottom:22px}
.aa-login-logo img{width:72px;height:72px;filter:drop-shadow(0 0 26px rgba(80,150,255,.65))}
.aa-login-logo b{font-family:Orb;font-weight:900;font-size:22px;background:linear-gradient(90deg,#fff,#9fc4ff);-webkit-background-clip:text;color:transparent}

/* ===================== MARKE (Admin, Anmeldung, Rechtstexte): GH-MAPPING rot / weiss / schwarz ===================== */
@font-face{font-family:"Archivo";font-style:normal;font-weight:400 900;font-stretch:100% 125%;font-display:swap;src:url(/fonts/archivo.woff) format("woff")}
@font-face{font-family:"Plex Mono";font-style:normal;font-weight:400 500;font-display:swap;src:url(/fonts/plex-mono.woff) format("woff")}
body.aa{--m-bg:#0e0e0f;--m-f1:#141416;--m-f2:#1a1a1d;--m-f3:#232327;--m-linie:#2a2a2f;--m-linie2:#3a3a40;--m-linie3:#5a5a61;
  --m-text:#ecebe7;--m-grau:#9a9893;--m-grau2:#6e6c67;--m-rot:#e3231b;--m-rot2:#c21c15;--m-ok:#3fb26b;--m-warn:#e0a63a;
  --m-sans:"Archivo",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--m-mono:"Plex Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--m-weich:cubic-bezier(.22,.61,.36,1);
  --p-leise:var(--m-grau);--p-linie:var(--m-linie);--p-linie2:var(--m-linie2);--p-verlauf:var(--m-rot);--p-feder:var(--m-weich);
  --p-gruen:var(--m-ok);--p-orange:var(--m-warn);--p-rot:var(--m-rot);--p-blau:var(--m-rot);--p-blau2:#ff6a5f;--p-cyan:var(--m-text);--p-violett:var(--m-rot);
  --aa-bg:var(--m-bg);--aa-karte:var(--m-f1);--aa-karte2:var(--m-f1);--aa-rand:var(--m-linie);--aa-blau:var(--m-rot);--aa-blau2:#ff6a5f;--aa-text:var(--m-text);--aa-leise:var(--m-grau);
  --bg:var(--m-bg);--glas:var(--m-f1);--glas2:var(--m-f2);--rand:var(--m-linie);--rand2:var(--m-linie2);--text:var(--m-text);--leise:var(--m-grau);
  --akzent:var(--m-rot);--akzent2:var(--m-rot);--blau:var(--m-rot);--ok:var(--m-ok);--warn:var(--m-warn);--verlauf:var(--m-rot);
  font-family:var(--m-sans);letter-spacing:0;color:var(--m-text);background:var(--m-bg);background-image:none;isolation:isolate}
body.aa::before{content:none}
body.aa ::selection{background:var(--m-rot);color:#fff}
body.aa :focus-visible{outline:2px solid var(--m-rot);outline-offset:2px}
/* Kopfzeile (Browser schmal und Seiten ohne Anmeldung) */
body.aa.ohne-leiste:not(.admin-app)>header{display:flex}
body.aa.ohne-leiste:not(.admin-app)>.programm-leiste~header{display:none}   /* Rechtstexte im Kunden-Programm: nur die Zurueck-Leiste */
body.aa .programm-leiste,body.aa>header{background:var(--m-bg);border-bottom:1px solid var(--m-linie);-webkit-backdrop-filter:none;backdrop-filter:none}
body.aa>header .logo{font-family:var(--m-sans);font-weight:800;font-stretch:118%;font-size:16px;letter-spacing:.02em;text-transform:uppercase;color:#fff}
body.aa>header .logo span{background:none;-webkit-background-clip:border-box;background-clip:border-box;color:#fff;-webkit-text-fill-color:currentColor}
body.aa>header nav a{color:var(--m-grau)}body.aa>header nav a:hover,body.aa>header nav a.an{color:#fff}
body.aa>header nav a.an{box-shadow:inset 0 -2px 0 var(--m-rot)}
/* Seitenleiste */
.aa-leiste{background:var(--m-f1)!important;border-right:1px solid var(--m-linie)!important;-webkit-backdrop-filter:none;backdrop-filter:none}
.aa-leiste::after{content:none}
.aa-marke{border-bottom-color:var(--m-linie)!important}
.aa-marke img{width:36px;height:36px;filter:none!important}
.aa-marke b{font-family:var(--m-sans);font-weight:800;font-stretch:118%;font-size:16px;letter-spacing:.02em;text-transform:uppercase;
  background:none;-webkit-background-clip:border-box;background-clip:border-box;color:#fff;-webkit-text-fill-color:currentColor}
.aa-marke span{font-family:var(--m-mono);font-size:10.5px;font-weight:500;letter-spacing:.22em;color:var(--m-rot)}
body.aa .aa-leiste a{position:relative;padding:10px 12px;gap:12px;font-size:14px;font-weight:600;color:#c9c7c2;border:0;border-radius:3px;
  transform:none!important;transition:background .2s,color .2s}
body.aa .aa-leiste a svg{width:20px;height:20px;padding:0;border:0;border-radius:0;background:none;color:var(--m-grau);opacity:1;box-shadow:none}
body.aa .aa-leiste a:hover{background:var(--m-f2);color:#fff}
body.aa .aa-leiste a:hover svg{background:none;color:var(--m-text)}
body.aa .aa-leiste a.an{background:var(--m-f3);color:#fff;box-shadow:none}
body.aa .aa-leiste a.an svg{background:none;color:var(--m-rot);box-shadow:none}
body.aa .aa-leiste a.an::before{content:"";position:absolute;left:0;top:9px;bottom:9px;width:2px;border-radius:0;background:var(--m-rot);box-shadow:none}
.aa-leiste a i{background:var(--m-rot)!important;box-shadow:none;border-radius:3px}
/* Karten: flach, feine Linie */
body.aa .karte{background:var(--m-f1);border:1px solid var(--m-linie);border-radius:6px;-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:none}
body.aa h1{font-family:var(--m-sans);font-weight:800;font-stretch:112%;letter-spacing:-.005em;color:#fff;text-shadow:none}
body.aa h2{font-family:var(--m-sans);font-weight:700;letter-spacing:0;color:#fff}
body.aa .karte>h2:first-child{display:flex;align-items:center;gap:10px}
body.aa .karte>h2:first-child::before{content:"";flex:none;width:3px;height:16px;border-radius:0;background:var(--m-rot);box-shadow:none}
body.aa a{color:var(--m-text)}
body.aa main a:not(.btn){text-decoration-color:var(--m-linie3);text-underline-offset:2px}
body.aa .leise,body.aa .hinweis{color:var(--m-grau)}
body.aa main>*{animation:m-auf .38s var(--m-weich) both}body.aa main>*:nth-child(2){animation-delay:.04s}body.aa main>*:nth-child(3){animation-delay:.08s}body.aa main>*:nth-child(4){animation-delay:.12s}
@keyframes m-auf{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
/* Kennzahlen */
body.aa .raster>.karte::after{display:none}
body.aa .kpi{--k:236,235,231;position:relative;overflow:hidden;background:var(--m-f1);border:1px solid var(--m-linie);transition:border-color .2s}
body.aa .kpi.orange{--k:224,166,58}body.aa .kpi.lila{--k:227,35,27}body.aa .kpi.gruen{--k:63,178,107}body.aa .kpi.cyan{--k:236,235,231}
body.aa .kpi:hover{transform:none;box-shadow:none;border-color:var(--m-linie2)}
.kpi-ico{display:grid;place-items:center;width:40px;height:40px;border-radius:4px;margin-bottom:14px;background:var(--m-f2);border:1px solid var(--m-linie);color:rgb(var(--k));box-shadow:none}
.kpi-ico svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
body.aa .kpi>.leise{font-family:var(--m-mono);text-transform:uppercase;letter-spacing:.1em;font-size:10.5px;font-weight:500}
body.aa .zahl,body.aa .kpi .zahl{font-family:var(--m-sans);font-weight:800;font-stretch:112%;font-variant-numeric:tabular-nums;letter-spacing:0;
  background:none;-webkit-background-clip:border-box;background-clip:border-box;color:#fff;-webkit-text-fill-color:currentColor}
/* Tabellen */
body.aa .tabelle{border-radius:4px;border:1px solid var(--m-linie);background:transparent}
body.aa table th{background:var(--m-f2);color:var(--m-grau);font-family:var(--m-mono);font-size:10.5px;font-weight:500;letter-spacing:.1em;padding:11px 14px}
body.aa table td{padding:12px 14px;border-color:var(--m-linie)}
body.aa table tr:hover td{background:#18181b}
body.aa code{font-family:var(--m-mono);background:var(--m-f2);border:1px solid var(--m-linie);border-radius:3px;color:var(--m-text)}
body.aa pre{font-family:var(--m-mono);background:#0b0b0c;border:1px solid var(--m-linie);border-radius:4px}
body.aa .status{border-radius:3px;border:1px solid currentColor;padding:3px 9px;background:transparent!important;font-family:var(--m-mono);font-size:10.5px;font-weight:500;
  letter-spacing:.06em;text-transform:uppercase;box-shadow:none}
body.aa .status::before{content:"";display:inline-block;width:5px;height:5px;border-radius:50%;background:currentColor;margin-right:7px;vertical-align:1px;box-shadow:none}
body.aa .s-FREIGEGEBEN,body.aa .a-AUTOMATISCH{color:var(--m-ok)}body.aa .s-WARTET{color:var(--m-warn)}body.aa .s-ENTWURF{color:var(--m-grau)}
body.aa .s-ABGELEHNT,body.aa .a-MANUELL{color:#ff6a5f}
/* Knoepfe */
body.aa .btn{border-radius:3px;background:var(--m-rot);border:1px solid var(--m-rot);color:#fff;font-family:var(--m-sans);font-weight:700;letter-spacing:0;
  box-shadow:none;filter:none;transform:none;transition:background .15s,border-color .15s,color .15s}
body.aa .btn:hover{background:var(--m-rot2);border-color:var(--m-rot2);transform:none;box-shadow:none;filter:none}
body.aa .btn:active{transform:translateY(1px)}
body.aa .btn.grau{background:transparent;border:1px solid var(--m-linie2);color:var(--m-text);box-shadow:none}
body.aa .btn.grau:hover{background:var(--m-f2);border-color:var(--m-linie3);box-shadow:none}
body.aa .btn.gruen{background:var(--m-text);border-color:var(--m-text);color:var(--m-bg);box-shadow:none}
body.aa .btn.gruen:hover{background:#fff;border-color:#fff}
/* Eingaben und Dateien */
body.aa input:not([type=checkbox]):not([type=radio]):not([type=file]),body.aa textarea,body.aa select{background:#0f0f11;border:1px solid var(--m-linie2);border-radius:3px;color:var(--m-text)}
body.aa input:not([type=checkbox]):not([type=radio]):not([type=file]):focus,body.aa textarea:focus,body.aa select:focus{outline:none;border-color:var(--m-rot);box-shadow:0 0 0 3px rgba(227,35,27,.16)}
body.aa input::placeholder,body.aa textarea::placeholder{color:var(--m-grau2)}
body.aa input[type=checkbox],body.aa input[type=radio]{accent-color:var(--m-rot)}
body.aa input[type=file]{color:var(--m-grau)}
body.aa input[type=file]::file-selector-button{background:transparent;border:1px solid var(--m-linie2);color:var(--m-text);border-radius:3px;padding:7px 13px;font-weight:600;margin-right:12px;box-shadow:none}
body.aa input[type=file]::file-selector-button:hover{background:var(--m-f3);filter:none}
body.aa label.datei{border:1px dashed var(--m-linie3);background:#111113;border-radius:4px;box-shadow:none;transition:border-color .2s,background-color .2s}
body.aa label.datei:hover{border-color:#8a8882;background:#131315;box-shadow:none}
body.aa label.datei.pflicht{border-color:rgba(227,35,27,.6)}
body.aa label.datei.gewaehlt{border-style:solid;border-color:var(--m-text);background:#18181b;box-shadow:none}
body.aa .drop{border:1px dashed var(--m-linie3);border-radius:6px;background:#111113;box-shadow:none}
body.aa .drop::before{border-radius:4px;box-shadow:none}
body.aa .drop.aktiv,body.aa .drop:hover{border-color:var(--m-rot);background:#170f0f;box-shadow:none}
/* Meldungen, Hinweise, Chat */
body.aa .meldung{background:var(--m-f1);border:1px solid var(--m-linie2);border-left:2px solid var(--m-rot);border-radius:3px;color:#fff;box-shadow:none;-webkit-backdrop-filter:none;backdrop-filter:none}
body.aa .hinweis{background:transparent;border:1px solid var(--m-linie);border-radius:3px}
body.aa .nachricht{border-radius:10px 10px 10px 3px;background:var(--m-f2);border:1px solid var(--m-linie);box-shadow:none}
body.aa .nachricht.admin{border-radius:10px 10px 3px 10px;background:#2a1513;border-color:#5a2420}
body.aa .nachricht .anhang{background:var(--m-f3);border-color:var(--m-linie2);border-radius:4px;color:#fff}
body.aa .warten{background:transparent;border:1px solid var(--m-linie2);border-radius:4px}
body.aa .kreis{border-color:var(--m-linie2);border-top-color:var(--m-rot)}
/* Umsatz */
body.aa .u-kachel{border-radius:6px;border:1px solid var(--m-linie);background:var(--m-f1)}
body.aa .u-kachel span{font-family:var(--m-mono);text-transform:uppercase;letter-spacing:.1em;font-size:10.5px;font-weight:500}
body.aa .u-kachel b{font-family:var(--m-sans);font-weight:800;font-stretch:112%;font-variant-numeric:tabular-nums;background:none;-webkit-background-clip:border-box;background-clip:border-box;
  color:#fff;-webkit-text-fill-color:currentColor}
body.aa .u-balken{background:var(--m-rot);box-shadow:none}
body.aa .u-band i{background:var(--m-rot);box-shadow:none}
body.aa .u-linie{border-color:var(--m-linie)}
/* Anmeldung: feines Raster wie auf der Homepage */
body.aa.ohne-leiste{background:linear-gradient(rgba(255,255,255,.028) 1px,transparent 1px) 0 0/64px 64px,linear-gradient(90deg,rgba(255,255,255,.028) 1px,transparent 1px) 0 0/64px 64px,var(--m-bg)}
.aa-login-logo img{width:56px;height:56px;filter:none!important}
.aa-login-logo b{font-family:var(--m-sans);font-weight:800;font-stretch:118%;font-size:20px;letter-spacing:.02em;text-transform:uppercase;
  background:none;-webkit-background-clip:border-box;background-clip:border-box;color:#fff;-webkit-text-fill-color:currentColor}
body.aa.ohne-leiste main{max-width:1100px}
body.aa.ohne-leiste footer{justify-content:center}
body.aa footer,body.aa footer a{color:var(--m-grau2)}body.aa footer a:hover{color:#fff}
/* Browser, schmale Fenster/Handy: Menue oben statt Seitenleiste */
@media (max-width:999px){body.aa.aa-browser{display:block}body.aa.aa-browser .aa-leiste{display:none}body.aa.aa-browser>header{display:flex}
  body.aa.aa-browser main{padding:22px 14px}}
@media (max-width:720px){body.aa .liste-tab tr{border-color:var(--m-linie);background:var(--m-f1);border-radius:4px}}
/* grosse Monitore: mehr Platz fuer Tabellen statt alles groesser */
@media (min-width:1900px){body.aa main,body.aa footer{max-width:1560px}}
@media (min-width:2400px){body.aa main,body.aa footer{max-width:1840px}}
@media (prefers-reduced-motion:reduce){body.aa main>*{animation:none}}
/* Handy (auch als App auf dem iPhone): Menue unten wie bei einer App, oben Platz fuer die Statusleiste */
.aa-tabs,.aa-blatt{display:none}
@media (max-width:760px){
  body.aa>header{padding-top:calc(10px + env(safe-area-inset-top));padding-left:max(14px,env(safe-area-inset-left));padding-right:max(14px,env(safe-area-inset-right))}
  body.aa.mit-tabs>header nav{display:none}
  body.aa.mit-tabs footer{padding-bottom:calc(86px + env(safe-area-inset-bottom))}
  body.aa.mit-tabs .aa-tabs{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:40;height:calc(62px + env(safe-area-inset-bottom));
    padding:0 max(4px,env(safe-area-inset-right)) env(safe-area-inset-bottom) max(4px,env(safe-area-inset-left));
    background:rgba(14,14,15,.94);-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);
    border-top:1px solid #2a2a2f;box-shadow:none}
  body.aa input:not([type=checkbox]):not([type=radio]):not([type=file]),body.aa textarea,body.aa select{font-size:16px}   /* iPhone zoomt sonst beim Tippen */
}
.aa-tabs a,.aa-tabs button{position:relative;flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;
  padding:6px 0 4px;background:none;border:0;color:#6e6c67;font:inherit;font-size:10.5px;font-weight:600;text-decoration:none;cursor:pointer;
  -webkit-tap-highlight-color:transparent;touch-action:manipulation}
.aa-tabs svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.aa-tabs .an{color:#fff}
.aa-tabs .an svg{color:#e3231b}
.aa-tabs .an::before{content:"";position:absolute;top:-1px;left:34%;right:34%;height:2px;border-radius:0;background:#e3231b}
.aa-tabs i,.aa-blatt i.zahl-i{position:absolute;top:4px;left:calc(50% + 6px);min-width:18px;height:18px;padding:0 5px;box-sizing:border-box;border-radius:9px;
  background:#e3231b;color:#fff;font-style:normal;font-size:10.5px;font-weight:700;line-height:18px;text-align:center;box-shadow:0 0 0 2px #0e0e0f}
.aa-blatt:not([hidden]){display:flex;position:fixed;inset:0;z-index:60;align-items:flex-end;justify-content:center;background:rgba(8,8,9,.6);
  -webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
.aa-blatt-karte{width:min(560px,100%);max-height:86vh;overflow:auto;box-sizing:border-box;padding:10px 18px calc(18px + env(safe-area-inset-bottom));border-radius:14px 14px 0 0;
  background:#141416;border:1px solid #3a3a40;border-bottom:0;box-shadow:0 -24px 60px -20px rgba(0,0,0,.9);
  animation:aa-hoch .32s var(--p-feder) both}
@keyframes aa-hoch{from{transform:translateY(40px);opacity:.4}}
.aa-griff{display:block;width:40px;height:4px;margin:0 auto 10px;border-radius:2px;background:#5a5a61}
.aa-blatt-karte a{display:flex;align-items:center;gap:14px;padding:14px 4px;border-bottom:1px solid #2a2a2f;color:#ecebe7;font-size:15.5px;font-weight:600;text-decoration:none}
.aa-blatt-karte a:last-child{border-bottom:0}
.aa-blatt-karte a svg{width:22px;height:22px;flex:none;fill:none;stroke:#9a9893;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.aa-blatt-karte a.rot{color:#ff6a5f}.aa-blatt-karte a.rot svg{stroke:#ff6a5f}
.aa-blatt-karte a b{margin-left:auto;min-width:22px;height:22px;padding:0 7px;box-sizing:border-box;border-radius:11px;background:#e3231b;color:#fff;font-size:12px;line-height:22px;text-align:center}
.merken-wahl{display:flex;align-items:center;gap:10px;margin:2px 0 12px;font-size:14px;color:var(--p-leise,#a1a1a6)}
.merken-wahl[hidden]{display:none}
.merken-wahl input{width:20px;height:20px;margin:0;flex:none}
@media (prefers-reduced-motion:reduce){.aa-blatt-karte{animation:none}}
</style></head><body class="aa{{ ' admin-app' if admin_app else ' aa-browser' }}{{ '' if session.admin else ' ohne-leiste' }}{{ ' mit-tabs' if session.admin else '' }}">
{% if im_programm and not session.admin %}<div class="programm-leiste pywebview-drag-region"><a class="btn klein" href="/" id="zurueck-programm">← Zurück zum Programm</a>
<span class="leise">{{ programm_name }}</span></div>
<script>document.addEventListener('keydown',function(e){if(e.key==='Escape')location.href='/';});
document.getElementById('zurueck-programm').addEventListener('mousedown',function(e){e.stopPropagation();});</script>{% endif %}
{% if session.admin %}{% set ep = request.endpoint or '' %}
<aside class="aa-leiste">
<div class="aa-marke"><img src="/favicon.svg" alt=""><div><b>OneClick</b><span>ADMIN</span></div></div>
<a href="{{ url_for('admin') }}"{{ ' class=an' if ep in ('admin','auftrag_ansicht','auftrag_suche') }}><svg viewBox="0 0 24 24"><rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/></svg>Aufträge</a>
<a href="{{ url_for('admin_tickets') }}"{{ ' class=an' if ep in ('admin_tickets','admin_ticket') }}><svg viewBox="0 0 24 24"><path d="M4 14v-2a8 8 0 0 1 16 0v2"/><rect x="3" y="13" width="4" height="6" rx="1.5"/><rect x="17" y="13" width="4" height="6" rx="1.5"/></svg>Tickets{% if tickets_offen %}<i>{{ tickets_offen }}</i>{% endif %}</a>
<a href="{{ url_for('admin_kunden') }}"{{ ' class=an' if ep == 'admin_kunden' }}><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18.5 14.3c1.8.8 3 2.8 3 5.7"/></svg>Kunden</a>
<a href="{{ url_for('admin_shop') }}"{{ ' class=an' if ep == 'admin_shop' }}><svg viewBox="0 0 24 24"><path d="M3 4h2l2.4 11.2a1.5 1.5 0 0 0 1.5 1.2h8.6a1.5 1.5 0 0 0 1.5-1.1L21 8H6.2"/><circle cx="9.5" cy="20" r="1.3"/><circle cx="17" cy="20" r="1.3"/></svg>WinOLS-Credits{% if shop_offen %}<i>{{ shop_offen }}</i>{% endif %}</a>
<a href="{{ url_for('admin_rundmail') }}"{{ ' class=an' if ep == 'admin_rundmail' }}><svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3.5 7 8.5 6 8.5-6"/></svg>Rundmail</a>
<a href="{{ url_for('admin_umsatz') }}"{{ ' class=an' if ep == 'admin_umsatz' }}><svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>Umsatz</a>
<a href="{{ url_for('admin_archiv') }}"{{ ' class=an' if ep == 'admin_archiv' }}><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="5" rx="1.5"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4"/></svg>Archiv</a>
<a href="{{ url_for('admin_archiv') }}#preise"><svg viewBox="0 0 24 24"><path d="M20.6 13.4 13.4 20.6a2 2 0 0 1-2.8 0L3 13V3h10l7.6 7.6a2 2 0 0 1 0 2.8z"/><circle cx="7.5" cy="7.5" r="1.5"/></svg>Preise</a>
{% if zu_sortieren %}<a href="{{ url_for('sortieren') }}"{{ ' class=an' if ep == 'sortieren' }}><svg viewBox="0 0 24 24"><path d="M4 6h16M7 12h10M10 18h4"/></svg>Sortieren<i>{{ zu_sortieren }}</i></a>{% endif %}
<a href="{{ url_for('eigenes_file') }}"{{ ' class=an' if ep.startswith('eigenes_file') }}><svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M12 12v6M9 15l3 3 3-3"/></svg>Eigenes File</a>
<a href="{{ url_for('einstellungen') }}"{{ ' class=an' if ep == 'einstellungen' }}><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>Einstellungen</a>
<div class="aa-unten"><a href="{{ url_for('logout') }}"><svg viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg>Abmelden</a></div>
</aside>
<nav class="aa-tabs" aria-label="Menü">
<a href="{{ url_for('admin') }}"{{ ' class=an' if ep in ('admin','auftrag_ansicht','auftrag_suche') }}><svg viewBox="0 0 24 24"><rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/></svg><span>Aufträge</span></a>
<a href="{{ url_for('admin_tickets') }}"{{ ' class=an' if ep in ('admin_tickets','admin_ticket') }}><svg viewBox="0 0 24 24"><path d="M4 14v-2a8 8 0 0 1 16 0v2"/><rect x="3" y="13" width="4" height="6" rx="1.5"/><rect x="17" y="13" width="4" height="6" rx="1.5"/></svg><span>Tickets</span>{% if tickets_offen %}<i>{{ tickets_offen }}</i>{% endif %}</a>
<a href="{{ url_for('admin_kunden') }}"{{ ' class=an' if ep == 'admin_kunden' }}><svg viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18.5 14.3c1.8.8 3 2.8 3 5.7"/></svg><span>Kunden</span></a>
<a href="{{ url_for('admin_umsatz') }}"{{ ' class=an' if ep == 'admin_umsatz' }}><svg viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg><span>Umsatz</span></a>
<button type="button" id="aa-mehr"{{ ' class=an' if ep in ('admin_archiv','sortieren','einstellungen','admin_rundmail','admin_shop') or ep.startswith('eigenes_file') }}><svg viewBox="0 0 24 24"><circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/></svg><span>Mehr</span>{% if zu_sortieren %}<i>{{ zu_sortieren }}</i>{% endif %}</button>
</nav>
<div class="aa-blatt" id="aa-blatt" hidden><div class="aa-blatt-karte" role="dialog" aria-modal="true" aria-label="Mehr"><span class="aa-griff"></span>
<a href="{{ url_for('admin_shop') }}"><svg viewBox="0 0 24 24"><path d="M3 4h2l2.4 11.2a1.5 1.5 0 0 0 1.5 1.2h8.6a1.5 1.5 0 0 0 1.5-1.1L21 8H6.2"/><circle cx="9.5" cy="20" r="1.3"/><circle cx="17" cy="20" r="1.3"/></svg>WinOLS-Credits{% if shop_offen %}<b>{{ shop_offen }}</b>{% endif %}</a>
<a href="{{ url_for('admin_rundmail') }}"><svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3.5 7 8.5 6 8.5-6"/></svg>Rundmail an alle</a>
<a href="{{ url_for('admin_archiv') }}"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="5" rx="1.5"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4"/></svg>Archiv</a>
<a href="{{ url_for('admin_archiv') }}#preise"><svg viewBox="0 0 24 24"><path d="M20.6 13.4 13.4 20.6a2 2 0 0 1-2.8 0L3 13V3h10l7.6 7.6a2 2 0 0 1 0 2.8z"/><circle cx="7.5" cy="7.5" r="1.5"/></svg>Preise</a>
{% if zu_sortieren %}<a href="{{ url_for('sortieren') }}"><svg viewBox="0 0 24 24"><path d="M4 6h16M7 12h10M10 18h4"/></svg>Sortieren<b>{{ zu_sortieren }}</b></a>{% endif %}
<a href="{{ url_for('eigenes_file') }}"><svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M12 12v6M9 15l3 3 3-3"/></svg>Eigenes File</a>
<a href="{{ url_for('einstellungen') }}"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"/></svg>Einstellungen</a>
<a href="{{ url_for('start') }}" target="_blank" rel="noopener"><svg viewBox="0 0 24 24"><path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>Kundenseite ansehen</a>
<a href="{{ url_for('logout') }}" class="rot"><svg viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg>Abmelden</a>
</div></div>
<script>(function(){var k=document.getElementById('aa-mehr'),b=document.getElementById('aa-blatt');
k.addEventListener('click',function(){b.hidden=false;});
b.addEventListener('click',function(e){if(e.target===b||e.target.closest('a'))b.hidden=true;});})();</script>{% endif %}
<header><div class="logo">{% set w = firma.split(' ', 1) %}<span>{{ w[0] }}</span>{% if w|length > 1 %} {{ w[1] }}{% endif %}</div>
{% set ep = request.endpoint or '' %}<nav>{% if session.admin %}<a href="{{ url_for('start') }}">Startseite</a>
<a href="{{ url_for('admin') }}"{{ ' class=an' if ep in ('admin','auftrag_ansicht') }}>Aufträge</a>
<a href="{{ url_for('admin_tickets') }}"{{ ' class=an' if ep in ('admin_tickets','admin_ticket') }}>Tickets{% if tickets_offen %} ({{ tickets_offen }}){% endif %}</a>
<a href="{{ url_for('admin_kunden') }}"{{ ' class=an' if ep == 'admin_kunden' }}>Kunden</a>
<a href="{{ url_for('admin_shop') }}"{{ ' class=an' if ep == 'admin_shop' }}>WinOLS-Credits{% if shop_offen %} ({{ shop_offen }}){% endif %}</a>
<a href="{{ url_for('admin_rundmail') }}"{{ ' class=an' if ep == 'admin_rundmail' }}>Rundmail</a>
<a href="{{ url_for('admin_umsatz') }}"{{ ' class=an' if ep == 'admin_umsatz' }}>Umsatz</a>
<a href="{{ url_for('admin_archiv') }}"{{ ' class=an' if ep == 'admin_archiv' }}>Archiv</a>
<a href="{{ url_for('admin_archiv') }}#preise">Preise</a>
<a href="{{ url_for('eigenes_file') }}"{{ ' class=an' if ep.startswith('eigenes_file') }}>Eigenes File</a>
{% if zu_sortieren %}<a href="{{ url_for('sortieren') }}"{{ ' class=an' if ep == 'sortieren' }}>Sortieren ({{ zu_sortieren }})</a>{% endif %}
<a href="{{ url_for('einstellungen') }}"{{ ' class=an' if ep == 'einstellungen' }}>Einstellungen</a>
<a href="{{ url_for('logout') }}">Abmelden</a>{% endif %}</nav></header>
<main>
{% for m in get_flashed_messages() %}<div class="meldung">{{ m }}</div>{% endfor %}
{% block inhalt %}{% endblock %}
</main>
<footer><a href="{{ url_for('impressum') }}">Impressum</a><a href="{{ url_for('datenschutz') }}">Datenschutz</a><a href="{{ url_for('agb') }}">AGB</a><a href="{{ url_for('widerruf') }}">Widerruf</a><a href="{{ url_for('haftung') }}">Haftung</a></footer>
<script>
// Tabellen mit Kopfzeile = Listen: am Handy als Karten, jede Zelle bekommt ihre Spaltenueberschrift
document.querySelectorAll('table').forEach(function(t){
  var kopf=t.rows[0]; if(!kopf||kopf.cells.length<2) return;
  for(var i=0;i<kopf.cells.length;i++) if(kopf.cells[i].tagName!=='TH') return;
  t.classList.add('liste-tab');
  for(var r=1;r<t.rows.length;r++) for(var c=0;c<t.rows[r].cells.length;c++)
    t.rows[r].cells[c].setAttribute('data-label',(kopf.cells[c]||{}).textContent||'');
});
// Mac-Admin-App: WebKit gibt hineingezogene Dateien nicht immer an die Seite weiter (wie im Kunden-Programm).
// Darum hier fuer ALLE Datei-Felder: erst selbst einlesen, sonst die Datei ueber die App aus der Drag-Ablage holen.
(function(){
  if(navigator.userAgent.indexOf('OneClickAdmin/')<0) return;   // im normalen Browser klappt Ziehen von selbst
  function feld(ziel){
    if(!ziel||!ziel.closest) return null;
    if(ziel.matches('input[type=file]')) return ziel;
    var box=ziel.closest('label,.drop,form');
    var f=box&&box.querySelectorAll('input[type=file]');
    return f&&f.length===1?f[0]:null;   // nur eindeutig: genau ein Datei-Feld
  }
  async function holen(e){
    var f=e.dataTransfer&&e.dataTransfer.files&&e.dataTransfer.files[0];   // vor jedem await lesen
    if(f){ try{ var b=await f.arrayBuffer(); if(b.byteLength) return new File([b],f.name,{type:f.type}); }catch(x){} }
    var api=window.pywebview&&window.pywebview.api;
    if(api&&api.gezogene_datei){
      try{
        var d=await api.gezogene_datei();
        if(d&&d.fehler){ alert(d.fehler); return 'fehler'; }
        if(d&&d.daten){ var roh=atob(d.daten),u=new Uint8Array(roh.length); for(var i=0;i<roh.length;i++) u[i]=roh.charCodeAt(i); return new File([u],d.name); }
      }catch(x){}
    }
    return null;
  }
  document.addEventListener('dragover',function(e){ if(feld(e.target)) e.preventDefault(); },true);
  document.addEventListener('drop',async function(e){
    var input=feld(e.target); if(!input) return;
    e.preventDefault(); e.stopPropagation();
    document.querySelectorAll('.drop.aktiv,label.aktiv').forEach(function(x){x.classList.remove('aktiv');});
    var f=await holen(e);
    if(f==='fehler') return;
    if(!f){ alert('Die Datei wurde nicht übernommen. Bitte nochmal ziehen oder auf das Feld klicken und die Datei auswählen.'); return; }
    var dt=new DataTransfer(); dt.items.add(f); input.files=dt.files;
    input.dispatchEvent(new Event('change',{bubbles:true}));
  },true);
})();
</script>
</body></html>""",

"neustart.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Update wird installiert …</h1>
<div class="warten"><div class="kreis"></div><div><b>Die Seite startet neu.</b><br>
<span class="leise">Das dauert nur ein paar Sekunden, danach geht es automatisch weiter.</span></div></div></div>
<script>
setTimeout(function warte(){fetch('{{ url_for('login') }}',{cache:'no-store'})
  .then(r=>{if(r.ok)location.href='{{ url_for('einstellungen') }}';else setTimeout(warte,1500)})
  .catch(()=>setTimeout(warte,1500))},4000);
</script>
{% endblock %}""",

"kennungen.html": """{% extends "basis.html" %}{% block inhalt %}
{% if not e %}<div class="karte"><h1 style="overflow-wrap:anywhere">{{ a.datei }}</h1>
<p class="leise" style="margin-top:-6px">File des Kunden{% if a.option %} · {{ optionen[a.option] }}{% endif %} · {{ (groesse / 1024)|round|int }} KB ·
erkannt: Steuergerät <b>{{ ecu_text(a) }}</b> · Software <b>{{ a.software or '?' }}</b></p>
<div class="ecu-pruefen" style="margin:14px 0 18px"><a class="btn klein" href="{{ download_url('original', aid=a.id) }}"><svg viewBox="0 0 24 24"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>Original herunterladen</a>
<a class="btn grau klein" href="{{ url_for('auftrag_ansicht', aid=a.id) }}">← Zurück zur Anfrage</a></div>
{% else %}<div class="karte"><h1 style="overflow-wrap:anywhere">{{ e.name }}</h1>
<p class="leise" style="margin-top:-6px">Original im Archiv · {{ (groesse / 1024)|round|int }} KB · erkannt: Steuergerät <b>{{ e.ecu|join(', ') or '?' }}</b>
· Software <b>{{ (e.bosch_sw + e.vag_teilenr + (e.conti_nr or []))|join(', ') or '?' }}</b></p>
<div class="ecu-pruefen" style="margin:14px 0 18px"><a class="btn klein" href="{{ download_url('archiv_original', name=e.name) }}"><svg viewBox="0 0 24 24"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>Original herunterladen</a>
<a class="btn grau klein" href="{{ url_for('admin_archiv') }}">← Zurück zum Archiv</a></div>
<h2>Steuergerät zuordnen</h2>
<form method="post" action="{{ url_for('ecu_zuordnen') }}" class="ecu-form" style="margin-bottom:22px">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="archiv" value="{{ e.name }}">
<input type="text" name="ecu" value="{{ e.ecu|join(', ') if e.ecu_gemerkt else '' }}" placeholder="z. B. Delco E98" maxlength="40" list="ecu-namen" aria-label="Steuergerät zuordnen">
<button class="btn grau klein">Speichern</button></form>
<datalist id="ecu-namen">{% for n in ecu_namen() %}<option value="{{ n }}">{% endfor %}</datalist>{% endif %}
<h2>Kennungen im File</h2>
<p class="leise" style="margin-top:-6px;font-size:13.5px">Lesbare Texte aus dem Original, in denen Buchstaben und Ziffern vorkommen – hier stehen meist Steuergerät,
Hardware- und Softwarenummer. Oben stehen typische Steuergeräte-Kennungen. Die Datei wird dabei nicht verändert.</p>
<input type="search" id="k-suche" placeholder="Suchen, z. B. EDC, MED, E98, 0281 …" style="max-width:380px">
<h3 style="margin:18px 0 8px">Typische Steuergeräte-Kennungen</h3>
{% if wichtig %}<div class="tabelle"><table class="kennungen"><tr><th>Adresse</th><th>Text</th></tr>
{% for o, t in wichtig %}<tr class=wichtig><td><code>0x{{ '%06X'|format(o) }}</code></td><td>{{ t }}</td></tr>{% endfor %}</table></div>
{% else %}<p class="leise">Keine typische Kennung gefunden (z. B. EDC, MED, SIMOS, 0281…, 1037…) – schau in die weiteren Texte unten oder öffne das Original in WinOLS.</p>{% endif %}
<h3 style="margin:22px 0 8px">Weitere Texte mit Ziffern <span class="leise" style="font-weight:400;font-size:13px">({{ weitere|length }})</span></h3>
{% if weitere %}<div class="tabelle"><table class="kennungen"><tr><th>Adresse</th><th>Text</th></tr>
{% for o, t in weitere %}<tr><td><code>0x{{ '%06X'|format(o) }}</code></td><td>{{ t }}</td></tr>{% endfor %}</table></div>
{% else %}<p class="leise">Keine weiteren lesbaren Texte.</p>{% endif %}</div>
<style>.kennungen td{white-space:normal;overflow-wrap:anywhere;font-family:var(--m-mono,monospace);font-size:12.5px;color:var(--m-grau,#9a9893)}
.kennungen td:first-child{width:110px;white-space:nowrap}.kennungen tr.wichtig td{color:#fff}.kennungen tr.wichtig td:last-child{box-shadow:inset 2px 0 0 var(--m-rot,#e3231b)}</style>
<script>(function(){var s=document.getElementById('k-suche');if(!s)return;s.addEventListener('input',function(){var q=s.value.trim().toLowerCase();
document.querySelectorAll('.kennungen tr').forEach(function(r,i){if(i)r.hidden=q&&r.textContent.toLowerCase().indexOf(q)<0;});});})();</script>
{% if e %}<div class="karte" id="mappack"><h2>{{ optionen[mappack] }}</h2>
{% if mp_info %}<p>✓ Hier liegt ein Map Pack · {{ mp_info.kb }} KB · gespeichert am {{ mp_info.zeit }}</p>
<div class="ecu-pruefen" style="margin:12px 0 14px"><a class="btn klein" href="{{ download_url('archiv_mappack', name=e.name) }}"><svg viewBox="0 0 24 24"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>Map Pack herunterladen</a>
<form method="post" action="{{ url_for('archiv_mappack_loeschen', name=e.name) }}" class="inline" onsubmit="return confirm('Map Pack bei „{{ e.name }}“ wirklich löschen? Original und Tuning-Files bleiben.')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn grau klein">Map Pack löschen</button></form></div>
<p class="leise" style="font-size:13.5px">Kommt eine Map-Pack-Anfrage mit diesem Original (oder derselben Softwarenummer), siehst du das in der Anfrage
und kannst es nach dem Prüfen mit einem Klick schicken. Zum Ersetzen erst löschen, dann das neue hochladen.</p>
{% else %}<p class="leise" style="margin-top:-6px">Noch kein Map Pack. Lade hier die .json aus WinOLS zu diesem Original hoch – kommt später eine
Map-Pack-Anfrage mit diesem File (oder derselben Softwarenummer), kannst du es nach dem Prüfen mit einem Klick schicken.</p>
<form method="post" action="{{ url_for('archiv_mappack_hochladen', name=e.name) }}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><p><input type="file" name="datei" accept=".json,application/json"></p>
<button class="btn">Map Pack hochladen</button></form>{% endif %}</div>{% endif %}
{% endblock %}""",

"text.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>{{ titel }}</h1>
{% if text %}<div class="rechtstext" style="white-space:pre-line">{{ text|rechtstext }}</div>
<style>.rechtstext h3{font-size:17px;margin:14px 0 2px;white-space:normal}.rechtstext a{overflow-wrap:anywhere}</style>
{% else %}<p class="leise">Noch nicht eingetragen.{% if session.admin %} → Einstellungen{% endif %}</p>{% endif %}</div>
{% endblock %}""",

"login.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="aa-login-logo" style="margin-top:70px"><img src="/favicon.svg" alt=""><b>OneClick Admin</b></div>
<div class="karte" style="max-width:380px;margin:40px auto">
<h1>Admin-Anmeldung</h1>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}">
<input type="text" name="name" placeholder="Benutzername" autocomplete="username" autocapitalize="none" autofocus>
<input type="password" name="pw" placeholder="Passwort" autocomplete="current-password">
<label class="merken-wahl" id="merken-wahl" hidden><input type="checkbox" name="merken" value="1"> Auf diesem Gerät angemeldet bleiben (30 Tage)</label>
<button class="btn" style="width:100%">Anmelden</button></form></div>
<script>
// Handy/Tablet (z. B. Admin-App auf dem iPhone): "angemeldet bleiben" anbieten - als App vom Home-Bildschirm schon angehakt
(function(){
  var touch=matchMedia('(pointer:coarse)').matches||navigator.maxTouchPoints>1;
  if(!touch||navigator.userAgent.indexOf('OneClickAdmin/')>=0) return;   // Mac-App bleibt ohnehin angemeldet
  var l=document.getElementById('merken-wahl'); l.hidden=false;
  if(navigator.standalone||matchMedia('(display-mode: standalone)').matches) l.querySelector('input').checked=true;
})();
</script>
{% endblock %}""",

"login_code.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="aa-login-logo" style="margin-top:70px"><img src="/favicon.svg" alt=""><b>OneClick Admin</b></div>
<div class="karte" style="max-width:380px;margin:40px auto">
<h1>Bestätigungscode</h1>
<p class="leise">Öffne deine Authenticator-App und gib den 6-stelligen Code für OneClick Solutions ein.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}">
<input type="text" name="code" placeholder="123456" inputmode="numeric" autocomplete="one-time-code" maxlength="9" autofocus
 style="font-size:24px;letter-spacing:6px;text-align:center">
<button class="btn" style="width:100%">Bestätigen</button></form>
<p class="leise" style="font-size:13px;margin-top:12px">Handy nicht da? Einen deiner Ersatzcodes eingeben (z. B. a1b2-c3d4).</p>
<p style="font-size:13px"><a href="{{ url_for('login') }}">← Zurück zur Anmeldung</a></p></div>
{% endblock %}""",

"auftrag.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte">
<h1>{% if a.typ == 'anfrage' %}📩 Anfrage: {% endif %}{% if a.option %}{{ optionen[a.option] }} · {% endif %}{{ a.datei }}</h1>
<p><span class="status s-{{ a.status }}">{{ status_text[a.status] }}</span>
<span class="leise">&nbsp; {{ a.zeit[:16].replace('T',' ') }}</span></p>
<table><tr><th>Auftrags-Nr.</th><td><code>{{ a.id[:8] }}</code> <span class="leise">(steht in WhatsApp-Nachrichten des Kunden)</span></td></tr>
{% if a.typ == 'anfrage' %}{% for feld, titel, _ in fahrzeug_felder %}<tr><th>{{ titel }}</th><td>{{ a.fahrzeug.get(feld) or '–' }}</td></tr>{% endfor %}
<tr><th>Gewünscht</th><td><b>{{ optionen[a.option] }}</b></td></tr>
{% if a.nachricht %}<tr><th>Nachricht</th><td style="white-space:pre-wrap">{{ a.nachricht }}</td></tr>{% endif %}{% endif %}
<tr><th>ECU</th><td>{{ ecu_text(a) }}{% if a.ecu_gemerkt %} <span class="leise" style="font-size:13px">(von dir zugeordnet)</span>{% endif %}
{% if a.ecu in (None, '', '?') or a.ecu_gemerkt %}<form method="post" action="{{ url_for('ecu_zuordnen') }}" class="ecu-form">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="auftrag" value="{{ a.id }}">
<input type="text" name="ecu" value="{{ a.ecu if a.ecu_gemerkt else (a.ecu_kunde or '') }}" placeholder="Steuergerät, z. B. Delco E98" maxlength="40" list="ecu-namen" aria-label="Steuergerät zuordnen">
<button class="btn grau klein">{{ 'Ändern' if a.ecu_gemerkt else 'Zuordnen & merken' }}</button></form>
<datalist id="ecu-namen">{% for n in ecu_namen() %}<option value="{{ n }}">{% endfor %}</datalist>{% endif %}</td></tr><tr><th>Software</th><td>{{ a.software }}</td></tr>
<tr><th>Kunde</th><td>{% if a.konto %}<a href="{{ url_for('admin_kunden') }}#k-{{ a.konto }}"><b>{{ konto_name(a.konto) }}</b></a>{% else %}<span class="leise">ohne Konto (von vor der Anmeldung)</span>{% endif %}</td></tr>
<tr><th>Kontakt</th><td>{% if a.konto %}<b>{{ konto_name(a.konto) }}</b>{% if a.kunde and a.kunde != '–' %}<br><span class="leise">{{ a.kunde }}</span>{% endif %}{% else %}{{ a.kunde }}{% endif %}</td></tr>
{% if a.art and a.typ != 'anfrage' %}<tr><th>Treffer</th><td>{% if a.art == 'softwarenummer' %}<span class="status s-WARTET">Prüfen</span>{% else %}<span class="status a-AUTOMATISCH">100 %</span>{% endif %} {{ art_text.get(a.art, a.art) }}</td></tr>{% endif %}
{% if a.typ != 'anfrage' %}<tr><th>Quelle</th><td>{{ a.quelle or '–' }}</td></tr>{% endif %}
{% if zahlung or a.bezahlt %}<tr><th>Preis</th><td>{{ euro(a.preis or 0) if a.preis else 'kostenlos' }}</td></tr>
<tr><th>Zahlung</th><td>{% if a.bezahlt %}<span class="status s-FREIGEGEBEN">bezahlt</span> {{ euro(a.betrag or 0) }} am {{ a.bezahlt_am[:16].replace('T',' ') }}
{% if a.zahlung_id %}<a class="leise" href="https://dashboard.stripe.com/{{ 'test/' if '_test_' in (stripe_key or '') }}payments/{{ a.zahlung_id }}" target="_blank" rel="noopener">bei Stripe ansehen</a>{% endif %}
{% elif a.status == 'FREIGEGEBEN' and a.preis %}<span class="status s-WARTET">offen</span> – der Kunde kann jetzt bezahlen
{% elif a.status == 'WARTET' and a.preis %}<span class="leise">nach der Freigabe</span>{% else %}–{% endif %}</td></tr>{% endif %}
{% if a.entschieden %}<tr><th>Entschieden</th><td>{{ a.entschieden[:16].replace('T',' ') }} von {{ a.entschieden_von }}</td></tr>{% endif %}
</table><br>

{% if a.status == 'ENTWURF' %}
<p class="leise">Der Kunde hat das File geprüft, aber noch keinen Auftrag abgeschickt.</p>
{% elif a.status == 'ABGELEHNT' and a.grund %}
<p>Grund der Ablehnung (sieht der Kunde): {{ a.grund }}</p>
{% endif %}
</div>

{% if session.admin and a.status != 'ENTWURF' %}
<div class="karte" id="chat"><h2>💬 Chat mit dem Kunden</h2>
{% if chat %}<p class="leise" style="margin-top:-6px">{{ chat.nachrichten|length }} Nachricht(en) ·
{% set letzte = chat.nachrichten[-1] %}zuletzt {{ 'vom Kunden' if letzte.von == 'kunde' else 'von dir' }} am {{ letzte.zeit[8:10] }}.{{ letzte.zeit[5:7] }}. {{ letzte.zeit[11:16] }}
{% if chat.status == 'OFFEN' %} · <span class="status s-WARTET">Kunde hat geantwortet</span>{% endif %}</p>
<p><a class="btn" href="{{ url_for('admin_ticket', tid=chat.id) }}">Chat öffnen</a></p>
{% else %}<p class="leise" style="margin-top:-6px">Noch Fragen vor der Freigabe? Schreib dem Kunden – die Nachricht erscheint sofort in seinem Programm,
seine Antwort kommt hier an (und per Telegram).</p>
<form method="post" action="{{ url_for('admin_rueckfrage', aid=a.id) }}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<textarea name="text" rows="3" maxlength="5000" placeholder="z. B. Ist am Auto schon eine Downpipe verbaut? Welches Getriebe hat das Fahrzeug?"></textarea>
<p class="leise" style="margin:8px 0">Datei anhängen (optional): <input type="file" name="datei"></p>
<button class="btn">Rückfrage senden</button></form>{% endif %}
</div>
{% endif %}

{% if session.admin and a.typ == 'anfrage' and a.status == 'WARTET' %}
{% set mp = a.option == mappack %}
<div class="karte"><h2>{{ 'Map-Pack-Anfrage' if mp else 'Anfrage bearbeiten' }}</h2>
{% if mp %}<p class="leise" style="margin-top:-6px">1. File ansehen · 2. Anfrage annehmen oder ablehnen · 3. Fertiges Map Pack (.json) hochladen –
der Kunde bekommt bei jedem Schritt Bescheid.{% if zahlung %} Preis: <b>{{ euro(a.preis) }}</b> (fester Map-Pack-Preis).{% endif %}</p>
{% else %}<p class="leise" style="margin-top:-6px">1. Original herunterladen und bearbeiten · 2. Fertiges File hier hochladen –
der Kunde bekommt es sofort automatisch auf der Seite angezeigt.</p>{% endif %}
<p style="display:flex;gap:10px;flex-wrap:wrap"><a class="btn" href="{{ download_url('original', aid=a.id) }}">⬇ Original herunterladen</a>
{% if mp %}<a class="btn grau" href="{{ url_for('auftrag_kennungen', aid=a.id) }}">🔍 File prüfen (Kennungen)</a>{% endif %}</p>
{% if mp and mp_archiv %}<div class="mp-archiv"><p style="margin:0 0 6px"><b>📦 Im Archiv liegt ein passendes Map Pack:</b> „{{ mp_archiv.name }}“ –
{% if mp_archiv.art == 'identisch' %}genau dasselbe Original.{% else %}<span class="status s-WARTET">Prüfen</span> gleiche Softwarenummer, aber ein anderes File – bitte vorher ansehen.{% endif %}</p>
<p style="margin:0 0 12px"><a href="{{ download_url('archiv_mappack', name=mp_archiv.name) }}">Map Pack herunterladen und ansehen</a> ·
<a href="{{ url_for('archiv_kennungen', name=mp_archiv.name) }}">Eintrag im Archiv</a></p>
<form method="post" action="{{ url_for('mappack_aus_archiv', aid=a.id) }}">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="name" value="{{ mp_archiv.name }}">
{% if not a.angenommen %}<input type="hidden" name="annehmen" value="1"><button class="btn gruen">✓ Annehmen &amp; Map Pack aus dem Archiv schicken</button>
{% else %}<button class="btn gruen">Map Pack aus dem Archiv schicken</button>{% endif %}</form></div>
<style>.mp-archiv{margin-top:18px;padding:14px 16px;border:1px solid var(--m-linie,#2a2a2f);border-left:2px solid var(--m-rot,#e3231b);border-radius:4px;background:var(--m-f2,#1a1a1d)}</style>{% endif %}
{% if mp and not a.angenommen %}
<form method="post" action="{{ url_for('anfrage_annehmen', aid=a.id) }}" style="margin-top:18px">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<p>{% if mp_archiv %}<b>Oder nur annehmen</b> und ein anderes Map Pack hochladen.{% else %}<b>Passt das File?</b> Dann nimm die Anfrage an – erst danach kannst du das Map Pack hochladen.{% endif %} Sonst unten ablehnen.</p>
<button class="btn gruen">✓ Anfrage annehmen</button></form>
{% else %}{% if mp %}<p class="leise" style="margin-top:14px">✓ Angenommen am {{ a.angenommen[8:10] }}.{{ a.angenommen[5:7] }}. um {{ a.angenommen[11:16] }} Uhr – der Kunde weiß Bescheid.</p>{% endif %}
<form method="post" action="{{ url_for('fertig_hochladen', aid=a.id) }}" enctype="multipart/form-data" style="margin-top:18px">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
{% if a.option == mappack %}<p><b>Fertiges Map Pack</b> (.json, aus WinOLS exportiert) · Fahrzeug: <b>Auto (PKW)</b>, vom Kunden bestätigt ·
nur Original-File akzeptiert</p>
<p><input type="file" name="datei" accept=".json,application/json"></p>
{% if mp_ziel and mp_ziel_hat %}<p class="leise">Bei „{{ mp_ziel }}“ im Archiv liegt schon ein Map Pack – es wird nicht überschrieben.</p>
{% elif mp_ziel %}<label style="display:flex;gap:8px;align-items:center;margin:4px 0 10px"><input type="checkbox" name="mappack_archiv" value="1" checked style="width:auto;margin:0">
Auch im Archiv bei „{{ mp_ziel }}“ speichern (gleiches Original)</label>
{% else %}<input type="text" name="mappack_name" placeholder="Archivname, z. B. golf7_20tdi_03L906018JL (leer = nicht ins Archiv)">{% endif %}
<div class="hinweis">Der Kunde bekommt es als <code>GH-MAPPING_…_MapPack.json</code>. Im Archiv liegt es neben dem Original – kommt später
jemand mit demselben File, kannst du es nach dem Prüfen mit einem Klick schicken.</div>
{% else %}<p><b>Fertiges File</b> (gleiche Größe wie das Original, Checksumme macht das Flash-Tool)</p>
<p><input type="file" name="datei"></p>
<input type="text" name="archiv_name" placeholder="Archivname, z. B. golf7_20tdi_03L906018JL (leer = nicht ins Archiv)">
<div class="hinweis">Mit Archivname landet das Paar im Archiv – der nächste Kunde mit diesem File bekommt es dann sofort automatisch
(nur bei einer einzelnen Lösung, nicht bei Kombinationen).</div>{% endif %}
{% if zahlung and not mp %}<label class="feld" style="margin-top:12px">Preis in € (bezahlt der Kunde, bevor er herunterladen kann)</label>
<input type="text" name="preis" inputmode="decimal" value="{{ '%.2f'|format((a.preis or 0) / 100)|replace('.', ',') }}">{% endif %}
<button class="btn gruen" style="margin-top:10px">Hochladen &amp; an Kunden schicken</button></form>{% endif %}
<form method="post" action="{{ url_for('admin_entscheiden', aid=a.id) }}" style="margin-top:26px">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="nein">
<p><b>Oder ablehnen</b></p>
<input type="text" name="grund" placeholder="Grund (sieht der Kunde), z. B. Software nicht unterstützt">
<button class="btn grau">✕ Anfrage ablehnen</button></form>
</div>
{% elif session.admin and a.status != 'ENTWURF' %}
<div class="karte"><h2>Admin</h2>
<p><a href="{{ download_url('original', aid=a.id) }}">Original herunterladen</a>
{% if hat_file %} · <a href="{{ download_url('download', aid=a.id) }}">Erstelltes File herunterladen (zum Prüfen)</a>{% endif %}</p>
{% if a.status == 'WARTET' %}
<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px">
<form method="post" action="{{ url_for('admin_entscheiden', aid=a.id) }}" class="inline" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="ok">
{% if zahlung %}<label class="leise" style="display:flex;gap:8px;align-items:center;font-size:14px">Preis
<input type="text" name="preis" inputmode="decimal" value="{{ '%.2f'|format((a.preis or 0) / 100)|replace('.', ',') }}" style="width:110px;margin:0"> €</label>{% endif %}
<button class="btn gruen">✓ Bestätigen</button></form>
</div>
<form method="post" action="{{ url_for('admin_entscheiden', aid=a.id) }}" style="margin-bottom:22px">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="nein">
<input type="text" name="grund" placeholder="Grund für die Ablehnung (optional, sieht der Kunde)">
<button class="btn">✕ Ablehnen</button></form>
<form method="post" action="{{ url_for('fertig_hochladen', aid=a.id) }}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<p><b>Oder stattdessen eigenes File hochladen und freigeben</b> (ohne Checksumme ist ok)</p>
<p><input type="file" name="datei"></p>
<input type="text" name="archiv_name" placeholder="Archivname, z. B. golf7_20tdi_03L906018JL (leer = nicht ins Archiv)">
{% if zahlung %}<label class="feld">Preis in € für diesen Auftrag</label>
<input type="text" name="preis" inputmode="decimal" value="{{ '%.2f'|format((a.preis or 0) / 100)|replace('.', ',') }}">{% endif %}
<button class="btn grau">Hochladen &amp; freigeben</button></form>
{% endif %}
</div>
{% endif %}
{% endblock %}""",

"admin.html": """{% extends "basis.html" %}{% block inhalt %}
{% if shop_offen %}<a class="karte shop-hinweis" href="{{ url_for('admin_shop') }}#erledigen"><b>🛒 {{ shop_offen }} Credit-Bestellung{{ 'en' if shop_offen > 1 }} bezahlt</b>
<span class="leise">Bitte die WinOLS-Credits buchen und als erledigt markieren →</span></a>
<style>.shop-hinweis{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;text-decoration:none;color:inherit;border-left:2px solid var(--m-warn,#e0a63a)}</style>{% endif %}
<div class="raster" style="margin-bottom:22px">
<div class="karte kpi orange"><span class="kpi-ico"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg></span><div class="leise">Warten auf Freigabe</div><div class="zahl">{{ wartend|rejectattr('typ', 'equalto', 'anfrage')|list|length }}</div></div>
<div class="karte kpi lila"><span class="kpi-ico"><svg viewBox="0 0 24 24"><path d="M4 7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v2a2 2 0 0 0 0 4v2a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2a2 2 0 0 0 0-4z"/><path d="M12 9v4M10 11h4"/></svg></span><div class="leise">Offene Anfragen</div><div class="zahl">{{ wartend|selectattr('typ', 'equalto', 'anfrage')|list|length }}</div></div>
<div class="karte kpi gruen"><span class="kpi-ico"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span><div class="leise">Freigegeben</div><div class="zahl">{{ freigegeben }}</div></div>
{% if zahlung %}<div class="karte kpi cyan"><span class="kpi-ico"><svg viewBox="0 0 24 24"><path d="M17 6.5A7 7 0 1 0 17 17.5"/><path d="M4 10h9M4 14h9"/></svg></span><div class="leise">Bezahlt (gesamt)</div><div class="zahl" style="font-size:32px">{{ euro(bezahlt) }}</div></div>{% endif %}
<div class="karte kpi"><span class="kpi-ico"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="5" rx="1.5"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4"/></svg></span><div class="leise">Files im Archiv</div><div class="zahl">{{ archiv }}</div>
{% if index_neubau %}<p class="leise" style="font-size:12.5px;margin:4px 0 0">⏳ Wird nach dem Update im Hintergrund neu eingelesen …</p>{% endif %}
<form method="post" action="{{ url_for('index_neu') }}"><input type="hidden" name="csrf" value="{{ session.csrf }}">
<button class="btn grau klein" style="margin-top:6px">Neu einlesen</button></form></div>
</div>
<div class="karte"><h2>Warten auf Freigabe</h2>
<p class="hinweis" style="margin-top:-6px">Telegram: {{ 'aktiv' if telegram else 'nicht eingerichtet' }} ·
Diese Seite meldet neue Aufträge mit Ton. <a href="#" id="benachrichtigung">Browser-Benachrichtigungen erlauben</a></p>
{% if wartend %}<div class="tabelle"><table><tr><th>Datum</th><th>Kontakt</th><th>Datei</th><th>Option</th><th>ECU</th><th>Treffer</th><th></th></tr>
{% for a in wartend %}<tr><td>{{ a.zeit[8:10] }}.{{ a.zeit[5:7] }}. {{ a.zeit[11:16] }}</td><td>{% if a.konto %}<b>{{ konto_name(a.konto) }}</b>{% if a.kunde and a.kunde != '–' %}<br><span class="leise">{{ a.kunde }}</span>{% endif %}{% else %}{{ a.kunde }}{% endif %}</td>
<td><a href="{{ url_for('auftrag_ansicht', aid=a.id) }}">{{ a.datei }}</a></td><td>{{ optionen[a.option] }}</td>
<td>{{ ecu_text(a) }}</td><td class="leise">{% if a.typ == 'anfrage' %}<span class="status s-WARTET">📩 Anfrage</span>{% if a.angenommen %} <span class="status s-FREIGEGEBEN">✓ angenommen</span>{% endif %}
{{ a.fahrzeug.marke }} {{ a.fahrzeug.modell }}{% else %}{{ art_text.get(a.art, a.art) }}{% endif %}</td>
<td>{% if a.typ == 'anfrage' %}<a class="btn klein" href="{{ url_for('auftrag_ansicht', aid=a.id) }}">Bearbeiten</a>{% else %}<form method="post" action="{{ url_for('admin_entscheiden', aid=a.id) }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="ok">
<input type="hidden" name="zurueck" value="{{ url_for('admin') }}"><button class="btn gruen klein">✓ Bestätigen</button></form>
<form method="post" action="{{ url_for('admin_entscheiden', aid=a.id) }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="nein">
<input type="hidden" name="zurueck" value="{{ url_for('admin') }}"><button class="btn klein">✕ Ablehnen</button></form>{% endif %}
<a class="btn grau klein" href="{{ url_for('auftrag_ansicht', aid=a.id) }}#chat" title="Rückfrage an den Kunden">💬{{ ' Chat' if a.ticket else ' Frage' }}</a></td></tr>
{% endfor %}</table></div>{% else %}<p class="leise">Nichts offen.</p>{% endif %}</div>
<div class="karte"><h2>Alle Aufträge</h2>
<form method="get" action="{{ url_for('auftrag_suche') }}" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px">
<input type="text" name="q" placeholder="Auftrags-Nr. aus WhatsApp, z. B. 3f9a1c2e" style="flex:1;min-width:200px;margin:0" autocomplete="off">
<button class="btn grau">Suchen</button></form>
<div class="tabelle"><table><tr><th>Datum</th><th>Kontakt</th><th>Datei</th><th>Option</th><th>Quelle</th><th>Status</th>{% if zahlung %}<th>Zahlung</th>{% endif %}</tr>
{% for a in alle %}<tr><td>{{ a.zeit[:16].replace('T',' ') }}</td><td>{% if a.konto %}<b>{{ konto_name(a.konto) }}</b>{% if a.kunde and a.kunde != '–' %}<br><span class="leise">{{ a.kunde }}</span>{% endif %}{% else %}{{ a.kunde }}{% endif %}</td>
<td><a href="{{ url_for('auftrag_ansicht', aid=a.id) }}">{{ a.datei }}</a></td><td>{{ optionen[a.option] }}</td>
<td class="leise">{% if a.typ == 'anfrage' %}📩 Anfrage{% else %}{{ a.quelle or '–' }}{% endif %}</td>
<td><span class="status s-{{ a.status }}">{{ status_text[a.status] }}</span></td>
{% if zahlung %}<td>{% if a.bezahlt %}<span class="status s-FREIGEGEBEN">{{ euro(a.betrag or 0) }} ✓</span>
{% elif a.preis and a.status == 'FREIGEGEBEN' %}<span class="status s-WARTET">{{ euro(a.preis) }} offen</span>
{% elif a.preis and a.status == 'WARTET' %}<span class="leise">{{ euro(a.preis) }}</span>{% else %}–{% endif %}</td>{% endif %}</tr>
{% endfor %}</table></div></div>
<script>
let bekannt=new Set({{ wartend|map(attribute='id')|list|tojson }});
document.getElementById('benachrichtigung').onclick=e=>{e.preventDefault();if(window.Notification)Notification.requestPermission()};
function ton(){try{const c=new AudioContext(),o=c.createOscillator(),g=c.createGain();o.connect(g);g.connect(c.destination);
o.frequency.value=880;g.gain.value=.2;o.start();setTimeout(()=>{o.frequency.value=1175},150);setTimeout(()=>o.stop(),350)}catch(e){}}
setInterval(()=>fetch('{{ url_for('admin_wartend') }}').then(r=>r.json()).then(j=>{
  const neu=j.ids.filter(i=>!bekannt.has(i));
  if(neu.length){ton();if(window.pywebview&&pywebview.api&&pywebview.api.melden)pywebview.api.melden('Neuer Tuning-Auftrag',neu.length+' Auftrag/Aufträge warten auf Freigabe');
    else if(window.Notification&&Notification.permission==='granted')new Notification('Neuer Tuning-Auftrag',{body:neu.length+' Auftrag/Aufträge warten auf Freigabe'});
    setTimeout(()=>location.reload(),600)}
  else if(j.ids.length!==bekannt.size)location.reload();
}).catch(()=>{}),8000);
</script>
{% endblock %}""",

"archiv.html": """{% extends "basis.html" %}{% block inhalt %}
{% if neuaufbau.laeuft or neuaufbau.text %}<div class="karte" style="border-color:rgba(10,132,255,.45)"><h2>{{ '⏳ Läuft …' if neuaufbau.laeuft else 'Archiv' }}</h2>
<p style="margin:0">{{ neuaufbau.text }}</p>{% if neuaufbau.laeuft %}<p class="leise">Die Seite lädt sich alle 5 Sekunden neu.</p>
<script>setTimeout(()=>location.reload(),5000)</script>{% endif %}</div>{% endif %}
{% if zu_sortieren %}<div class="karte" style="border-color:rgba(255,214,10,.4)"><h2>{{ zu_sortieren }} Datei(en) warten aufs Sortieren</h2>
<p class="leise" style="margin-top:-6px">Lege fest, was Original, Stage 1 usw. ist – dann kommen sie ins Archiv.</p>
<a class="btn" href="{{ url_for('sortieren') }}">Jetzt sortieren</a></div>{% endif %}
<div class="karte"><h1>Neues Fahrzeug hinzufügen</h1>
<p class="leise">Je mehr Original/Tuning-Paare im Archiv liegen, desto mehr Kunden bekommen sofort einen Treffer.</p>
<form method="post" action="{{ url_for('archiv_neu') }}" enctype="multipart/form-data" id="nf">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<label class="feld">Name <span class="leise">(freiwillig)</span> – leer lassen, dann wird er aus Steuergerät und Softwarenummer gebildet (z. B. EDC17C46_03L906018JL).
Ist das Original schon im Archiv, wird automatisch dort ergänzt.</label>
<input type="text" name="name" list="namen" autocomplete="off">
<datalist id="namen">{% for e in eintraege %}<option value="{{ e.name }}">{% endfor %}</datalist>
<div class="dateien">
<label class="datei pflicht"><span>Original *</span><input type="file" name="ori"></label>
{% for key, titel in archiv_optionen.items() %}<label class="datei"><span>{{ titel }}</span><input type="file" name="{{ key }}"></label>{% endfor %}
<label class="datei"><span>{{ optionen[mappack] }}</span><input type="file" name="mappack" accept=".json,application/json"></label>
</div>
<div id="kennt" class="hinweis" style="display:none;padding:12px 14px;border-radius:12px;border:1px solid;line-height:1.6;border-color:rgba(255,159,10,.5);background:rgba(255,159,10,.08);color:#ffd28a"></div>
<button class="btn" id="nlos">Speichern</button>
<div class="hinweis">Original und die vorhandenen Tuning-Files auswählen, die übrigen Felder leer lassen. Alle Files müssen gleich groß sein (gleiche Leseart).
Nur ein Original ohne Tuning-File geht auch: Dann bekommen Kunden mit einem fremden Tuning-File derselben Software „Original (Rückrüsten)“ angeboten.
Das Map Pack (WinOLS) als .json kannst du gleich mit hochladen – es liegt dann neben dem Original und lässt sich bei Map-Pack-Anfragen mit einem Klick schicken.</div>
</form></div>

<div class="karte"><h2>Viele Fahrzeuge auf einmal (ZIP)</h2>
<form method="post" action="{{ url_for('archiv_import') }}" enctype="multipart/form-data" id="zf">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<label class="drop" id="drop"><input type="file" name="zip" id="zip" accept=".zip">
<div id="dropText"><b>ZIP-Datei mit euren Files hierher ziehen</b><br>oder klicken zum Auswählen</div></label>
<button class="btn" id="los">ZIP importieren</button>
<a class="btn grau" href="{{ download_url('archiv_backup') }}">Archiv als ZIP herunterladen (Backup)</a>
<label style="display:flex;gap:10px;align-items:flex-start;margin-top:16px;cursor:pointer">
<input type="checkbox" name="sortieren" value="1" style="margin-top:3px">
<span><b>Alle Dateien selbst zuordnen</b><br><span class="leise" style="font-size:13px">Für ZIPs mit losen Dateien ohne Ordner und ohne
„ori“/„stage1“ im Namen: Die Seite sortiert ähnliche Files in Gruppen, du legst unter „Sortieren“ fest, was Original, Stage 1 usw. ist.</span></span></label>
</form>
<div class="hinweis"><b>So soll die ZIP aussehen:</b> pro Fahrzeug ein Ordner mit Original und Tuning-File, z. B.
<code>Golf7_2.0TDI/Golf7_ORI.bin</code> + <code>Golf7_2.0TDI/Golf7_Stage1.bin</code>.
Erkannt werden Namen mit „ori/original“ bzw. „stage1/st1/stage2/vmax/startstop/pops/launch“.
Liegen genau zwei Dateien im Ordner, gilt die nicht-Original-Datei als Stage 1.
Ohne Ordner geht auch: <code>Golf7_ORI.bin</code> + <code>Golf7_Stage1.bin</code> (gleicher Namensanfang).</div>
</div>
<div class="karte"><h2>Lösungen</h2>
<p class="leise" style="margin-top:-6px">Diese Lösungen kannst du bei Fahrzeugen hochladen. Kunden sehen nur die, die es für ihr File gibt.</p>
<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px">
{% for key, name in archiv_optionen.items() %}
<span class="status s-ENTWURF" style="display:inline-flex;align-items:center;gap:8px">{{ name }}
{% if archiv_optionen|length > 1 %}<form method="post" action="{{ url_for('loesungen_verwalten') }}" class="inline" onsubmit="return confirm('Lösung „{{ name }}“ {{ 'löschen' if key in eigene else 'entfernen? Kunden bekommen sie dann nicht mehr angeboten – du kannst sie jederzeit zurückholen.' }}')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="loeschen"><input type="hidden" name="key" value="{{ key }}">
<button title="{{ 'Löschen' if key in eigene else 'Entfernen' }}" style="background:none;border:0;color:inherit;cursor:pointer;font-size:15px;padding:0">✕</button></form>{% endif %}</span>
{% endfor %}</div>
{% if entfernt %}<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:-6px 0 16px"><span class="leise" style="font-size:14px">Entfernt:</span>
{% for key in entfernt %}<form method="post" action="{{ url_for('loesungen_verwalten') }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="zurueck"><input type="hidden" name="key" value="{{ key }}">
<button class="btn klein grau" title="Wieder anbieten">↺ {{ optionen[key] }}</button></form>{% endfor %}</div>{% endif %}
<form method="post" action="{{ url_for('loesungen_verwalten') }}" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-start">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="neu">
<input type="text" name="name" placeholder="Neue Lösung, z. B. Drallklappen" maxlength="40" style="flex:1;min-width:220px">
<button class="btn grau">Lösung anlegen</button></form>
<form method="post" action="{{ url_for('loesungen_verwalten') }}" id="preise" style="margin-top:22px">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="preise">
<h2 style="margin-top:8px">Name und Preis</h2>
<p class="leise" style="margin-top:-6px">So heißen die Lösungen für deine Kunden. Namen kannst du jederzeit ändern – Archiv und alte Aufträge bleiben erhalten.
Leeres Namensfeld = Standardname.</p>
{% if not zahlung %}<p class="leise" style="margin-top:-6px">Bezahlen ist noch aus. Erst unter Einstellungen → Stripe den Schlüssel eintragen,
dann gelten diese Preise.</p>{% endif %}
<div class="dateien">
{% for key, titel in archiv_optionen.items() %}<label class="datei" style="cursor:default"><span>{{ titel }}</span>
<small class="leise">Name für Kunden</small>
<input type="text" name="name_{{ key }}" value="{{ titel }}" maxlength="40" placeholder="{{ standard_namen.get(key, titel) }}" aria-label="Name" style="margin:0">
<small class="leise">Preis in €</small>
<input type="text" name="preis_{{ key }}" inputmode="decimal" placeholder="Preis in €" value="{{ '%.2f'|format(preise[key] / 100)|replace('.', ',') if key in preise else '' }}" style="margin:0">
{% if zahlung and key not in preise %}<span class="status s-ABGELEHNT" style="align-self:flex-start">kein Preis = kostenlos</span>{% endif %}</label>{% endfor %}
<label class="datei" style="cursor:default"><span>{{ optionen[original] }}</span>
<small class="leise">Name für Kunden</small>
<input type="text" name="name_{{ original }}" value="{{ optionen[original] }}" maxlength="40" placeholder="{{ standard_namen[original] }}" aria-label="Name" style="margin:0">
<small class="leise">Preis in €</small>
<input type="text" name="preis_{{ original }}" inputmode="decimal" placeholder="Preis in €" value="{{ '%.2f'|format(preise[original] / 100)|replace('.', ',') if original in preise else '' }}" style="margin:0">
{% if zahlung and original not in preise %}<span class="status s-ABGELEHNT" style="align-self:flex-start">kein Preis = kostenlos</span>{% endif %}</label>
<label class="datei" style="cursor:default"><span>{{ optionen[mappack] }} <span class="leise" style="font-weight:400">· nur Anfrage, nur Autos, nur Original-File · Standard 17,50 €</span></span>
<small class="leise">Name für Kunden</small>
<input type="text" name="name_{{ mappack }}" value="{{ optionen[mappack] }}" maxlength="40" placeholder="{{ standard_namen[mappack] }}" aria-label="Name" style="margin:0">
<small class="leise">Preis in €</small>
<input type="text" name="preis_{{ mappack }}" inputmode="decimal" placeholder="Preis in €" value="{{ '%.2f'|format(preise[mappack] / 100)|replace('.', ',') if mappack in preise else '' }}" style="margin:0">
{% if zahlung and mappack not in preise %}<span class="status s-ABGELEHNT" style="align-self:flex-start">kein Preis = kostenlos</span>{% endif %}</label>
</div>
<button class="btn">Namen und Preise speichern</button>
<div class="hinweis">Bei mehreren Lösungen werden die Preise addiert. Files aus dem Archiv kaufen Kunden sofort; Anfragen bezahlen sie nach deiner Freigabe.
Für einzelne Aufträge kannst du den Preis beim Freigeben ändern.</div></form>
<div class="hinweis">„{{ optionen[original] }}“ gibt es automatisch: Lädt ein Kunde ein getuntes File hoch, das zu einem Tuning-File im Archiv passt, kann er das Original bekommen.
Beim ZIP-Import erkennt die Seite eigene Lösungen am Dateinamen, z. B. <code>Golf7_Drallklappen.bin</code>.
Abschaltungen der Abgasreinigung (DPF, AGR, AdBlue/SCR, Kat, Lambda) werden nicht unterstützt.</div></div>

<div class="karte"><h2>{{ eintraege|length }} Einträge</h2>
{% if doppelt %}<p class="leise">Mit „doppelt“ markierte Einträge haben dasselbe Original. Am besten die Lösungen in einem Eintrag sammeln
(dort hochladen) und den anderen löschen.</p>{% endif %}
{% if eintraege %}<div class="tabelle"><table><tr><th>Name</th><th>ECU</th><th>Software</th><th>Optionen</th><th>Größe</th><th></th></tr>
{% for e in eintraege %}<tr><td>{{ e.name }}{% if e.name in doppelt %}
<span class="status s-WARTET" title="Gleiches Original wie: {{ doppelt[e.name]|join(', ') }}">doppelt: {{ doppelt[e.name]|join(', ') }}</span>{% endif %}</td><td>{{ e.ecu|join(', ') or '?' }}
{% if not e.ecu or e.ecu_gemerkt %}<form method="post" action="{{ url_for('ecu_zuordnen') }}" class="ecu-form">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="archiv" value="{{ e.name }}">
<input type="text" name="ecu" value="{{ e.ecu|join(', ') if e.ecu_gemerkt else '' }}" placeholder="z. B. Delco E98" maxlength="40" list="ecu-namen" aria-label="Steuergerät zuordnen" style="min-width:110px">
<button class="btn grau klein" title="Steuergerät zuordnen und für Files mit dieser Software merken">✓</button></form>{% endif %}
<div class="ecu-pruefen"><a class="btn grau klein" href="{{ download_url('archiv_original', name=e.name) }}" title="Original herunterladen, z. B. zum Prüfen in WinOLS" aria-label="Original herunterladen"><svg viewBox="0 0 24 24"><path d="M12 4v11M7 10l5 5 5-5M5 20h14"/></svg>Original</a>
<a class="btn grau klein" href="{{ url_for('archiv_kennungen', name=e.name) }}" title="Kennungen im File ansehen (Steuergerät, Hardware-, Softwarenummer)" aria-label="Kennungen ansehen"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg>Prüfen</a>
<a class="btn {{ '' if e.name in mappacks else 'grau ' }}klein" href="{{ url_for('archiv_kennungen', name=e.name) }}#mappack" title="{{ 'Map Pack ansehen' if e.name in mappacks else 'Map Pack (WinOLS, .json) zu diesem Original hochladen' }}"><svg viewBox="0 0 24 24"><path d="M12 3 3 7.5l9 4.5 9-4.5zM3 12l9 4.5 9-4.5M3 16.5l9 4.5 9-4.5"/></svg>{{ 'Map Pack ✓' if e.name in mappacks else 'Map Pack' }}</a></div></td>
<td>{{ (e.bosch_sw + e.vag_teilenr + (e.conti_nr or []))|join(', ') or '?' }}</td>
<td>{% for o in e.optionen %}{{ optionen[o] }}{{ ', ' if not loop.last }}{% else %}<span class="leise">nur Original</span>{% endfor %}
{% if e.name in mappacks %}<br><span class="status s-FREIGEGEBEN" style="margin-top:4px">{{ optionen[mappack] }}</span>{% endif %}</td>
<td>{{ (e.groesse / 1024)|round|int }} KB</td>
<td><form method="post" action="{{ url_for('archiv_loeschen', name=e.name) }}" class="inline" onsubmit="return confirm('{{ e.name }} wirklich löschen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn grau klein">Löschen</button></form></td></tr>
{% endfor %}</table></div>{% else %}<p class="leise">Noch leer.</p>{% endif %}
<datalist id="ecu-namen">{% for n in ecu_namen() %}<option value="{{ n }}">{% endfor %}</datalist></div>
{% set gemerkt = ecu_gruppen() %}<div class="karte" id="ecu"><h2>Steuergeräte von Hand zugeordnet</h2>
<p class="leise" style="margin-top:-6px">Erkennt OneClick ein Steuergerät nicht selbst, ordnest du es beim Auftrag oder oben in der Tabelle zu.
Gemerkt wird es über die Software-/Teilenummern im File – jedes weitere File mit diesen Nummern wird dann automatisch so erkannt, auch beim Kunden.</p>
{% if gemerkt %}<div class="tabelle"><table><tr><th>Steuergerät</th><th>Nummern im File</th><th></th></tr>
{% for name, nummern in gemerkt.items() %}<tr><td><b>{{ name }}</b></td><td style="overflow-wrap:anywhere">{{ nummern|join(', ') }}</td>
<td><form method="post" action="{{ url_for('ecu_zuordnen') }}" class="inline" onsubmit="return confirm('Zuordnung „{{ name }}“ vergessen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="vergessen" value="{{ name }}">
<button class="btn grau klein">Vergessen</button></form></td></tr>{% endfor %}</table></div>
{% else %}<p class="leise">Noch keine.</p>{% endif %}</div>
<script>
const d=document.getElementById('drop'),i=document.getElementById('zip'),t=document.getElementById('dropText');
const zeig=()=>{if(i.files.length)t.innerHTML='<b>'+i.files[0].name+'</b><br>'+(i.files[0].size/1048576).toFixed(1)+' MB'};
i.addEventListener('change',zeig);
['dragover','dragenter'].forEach(e=>d.addEventListener(e,ev=>{ev.preventDefault();d.classList.add('aktiv')}));
['dragleave','drop'].forEach(e=>d.addEventListener(e,()=>d.classList.remove('aktiv')));
d.addEventListener('drop',ev=>{ev.preventDefault();i.files=ev.dataTransfer.files;zeig()});
document.getElementById('zf').addEventListener('submit',()=>{const b=document.getElementById('los');b.textContent='Wird hochgeladen … (kann dauern)';b.disabled=true});
document.getElementById('nf').addEventListener('submit',()=>{const b=document.getElementById('nlos');b.textContent='Wird gespeichert …';b.disabled=true});
document.querySelectorAll('label.datei input[type=file]').forEach(x=>x.addEventListener('change',()=>{
  x.parentElement.classList.toggle('gewaehlt',!!(x.files&&x.files.length)); kennt();}));
// Schon im Archiv? Fingerabdruck (SHA-256) im Browser berechnen, nur der wird an den Server geschickt
const hash=async f=>[...new Uint8Array(await crypto.subtle.digest('SHA-256',await f.arrayBuffer()))].map(b=>b.toString(16).padStart(2,'0')).join('');
async function kennt(){
  const box=document.getElementById('kennt'); if(!window.crypto||!crypto.subtle) return;
  const felder=[...document.querySelectorAll('#nf input[type=file]')].filter(x=>x.files.length);
  if(!felder.length){box.style.display='none';return}
  const sh={}; for(const x of felder) sh[x.name]=await hash(x.files[0]);
  const titel=x=>x.closest('label').querySelector('span').textContent.replace(' *','');
  const fd=new FormData(); fd.append('csrf','{{ session.csrf }}'); fd.append('ori',sh.ori||'');
  fd.append('mods',felder.filter(x=>x.name!=='ori'&&x.name!=='mappack').map(x=>sh[x.name]).join(','));
  let a; try{a=await (await fetch('{{ url_for('archiv_kennt_api') }}',{method:'POST',body:fd})).json()}catch(e){return}
  const z=[], esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  if(a.ori){z.push(`⚠️ Dieses Original ist schon im Archiv als <b>${esc(a.ori.name)}</b> (${esc(a.ori.optionen.join(', ')||'nur Original')}). `+
    'Beim Speichern wird dort ergänzt – es entsteht kein doppeltes Fahrzeug.');
    const n=document.querySelector('#nf input[name=name]'); n.value=a.ori.name;}
  for(const x of felder){const m=x.name!=='ori'&&x.name!=='mappack'&&a.mods[sh[x.name]];
    if(m) z.push(`⚠️ ${esc(titel(x))}: genau dieses File liegt schon bei <b>${esc(m.name)}</b> (${esc(m.option)}).`);}
  box.innerHTML=z.join('<br>'); box.style.display=z.length?'block':'none';
}
</script>
<div class="karte" id="alles" style="border-color:rgba(255,69,58,.4)"><h2>Ganzes Archiv</h2>
<p class="leise" style="margin-top:-6px">Vorher wird automatisch eine Sicherung angelegt – du kannst sie unten jederzeit zurückholen.</p>
<form method="post" action="{{ url_for('archiv_alles') }}" onsubmit="return confirm(this.aktion.value==='sortieren' ? 'Wirklich ALLE Fahrzeuge aus dem Archiv nehmen und zum Sortieren legen?' : 'Wirklich das GANZE Archiv leeren?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<label style="display:flex;gap:10px;align-items:flex-start;margin:8px 0;cursor:pointer"><input type="radio" name="aktion" value="sortieren" checked style="margin-top:4px">
<span><b>Alles neu sortieren</b><br><span class="leise" style="font-size:13px">Archiv wird geleert, alle Files kommen unter „Sortieren“ – nichts neu hochladen.
Der Fahrzeugname bleibt im Dateinamen, damit die automatische Zuordnung hilft.</span></span></label>
<label style="display:flex;gap:10px;align-items:flex-start;margin:8px 0;cursor:pointer"><input type="radio" name="aktion" value="loeschen" style="margin-top:4px">
<span><b>Alles löschen</b><br><span class="leise" style="font-size:13px">Archiv wird komplett geleert (die Sicherung bleibt).</span></span></label>
<label class="feld">Zur Bestätigung <b>ALLES</b> eintippen</label>
<input type="text" name="bestaetigung" autocomplete="off" style="max-width:220px">
<button class="btn" style="background:#b8170f;border-color:#b8170f"{{ ' disabled' if neuaufbau.laeuft }}>Ausführen</button>
</form>
{% if sicherungen %}<h3 style="margin-top:22px">Sicherungen</h3>
<table class="liste-tab"><tr><th>Stand</th><th>Fahrzeuge</th><th></th></tr>
{% for s in sicherungen %}<tr><td>{{ s.zeit }}</td><td>{{ s.fahrzeuge }}</td><td style="white-space:nowrap">
<form method="post" action="{{ url_for('sicherung_aktion', name=s.name) }}" class="inline" onsubmit="return confirm('Archiv auf den Stand vom {{ s.zeit }} zurücksetzen? Der aktuelle Stand wird vorher gesichert.')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="zurueck"><button class="btn grau">Zurückholen</button></form>
<form method="post" action="{{ url_for('sicherung_aktion', name=s.name) }}" class="inline" onsubmit="return confirm('Sicherung vom {{ s.zeit }} endgültig löschen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="loeschen"><button class="btn grau">Löschen</button></form>
</td></tr>{% endfor %}</table>
<p class="leise" style="font-size:13px">Sicherungen brauchen Speicherplatz auf dem Server. Wenn alles neu sortiert ist und passt, kannst du alte löschen.</p>{% endif %}
</div>
{% endblock %}""",

"eigenes.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Eigenes File</h1>
<p class="leise">Für dich selbst: File hochladen, passende Lösung aus dem Archiv wählen und kostenlos herunterladen.
Es wird kein Auftrag angelegt, nichts bezahlt und keine Nachricht verschickt.</p>
<form method="post" action="{{ url_for('eigenes_file') }}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<label class="drop"><input type="file" name="datei" required onchange="this.form.submit()">
<div><b>File hierher ziehen</b><br>oder klicken zum Auswählen</div></label>
</form></div>
{% if e %}<div class="karte"><h2 style="overflow-wrap:anywhere">{{ e.datei }}</h2>
<p class="leise" style="margin-top:-6px">ECU: {{ e.ecu }} · Software: {{ e.software }}</p>
{% if e.angebot %}<form method="post" action="{{ url_for('eigenes_file_download', eid=e.id) }}">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
{% for opt, a in e.angebot.items() %}<label style="display:flex;gap:10px;align-items:flex-start;margin:10px 0;cursor:pointer">
<input type="checkbox" name="option" value="{{ opt }}" style="margin-top:3px"{{ ' checked' if loop.length == 1 }}>
<span><b>{{ namen[opt] }}</b><br><span class="leise" style="font-size:13px;overflow-wrap:anywhere">aus {{ a.quelle }} · {{ a.art }}</span></span></label>{% endfor %}
<button class="btn">Kostenlos herunterladen</button>
<div class="hinweis">Mehrere Häkchen = Lösungen werden in einem File kombiniert (wie beim Kunden). Das File bleibt 24 Stunden hier.</div>
</form>{% else %}<p>Für dieses File gibt es im Archiv noch keine passende Lösung.</p>{% endif %}
</div>{% endif %}
{% endblock %}""",
"werbung.html": """<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OneClick Solutions – Chiptuning-Files sofort laden | im Browser &amp; als iPhone-App</title>
<meta name="description" content="Chiptuning-Files direkt im Browser bestellen: Original laden, Lösung wählen, über Stripe bezahlen und sofort herunterladen. Auf PC, Mac und iPhone – nichts zu installieren, ohne Abo.">
<link rel="canonical" href="{{ basis }}/info">
<meta name="robots" content="index, follow, max-image-preview:large">
<meta property="og:type" content="website"><meta property="og:site_name" content="{{ firma }}"><meta property="og:locale" content="de_DE">
<meta property="og:url" content="{{ basis }}/info"><meta property="og:title" content="OneClick Solutions – Chiptuning-Files mit einem Klick">
<meta property="og:description" content="Original laden, Lösung wählen, sofort herunterladen. Direkt im Browser – auf PC, Mac und iPhone, ohne Abo.">
<meta property="og:image" content="{{ basis }}/bilder/og-oneclick.png?v=3"><meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta property="og:image:alt" content="OneClick Solutions – Chiptuning-Files im Browser">
<meta name="twitter:card" content="summary_large_image"><meta name="twitter:image" content="{{ basis }}/bilder/og-oneclick.png?v=3">
<script type="application/ld+json">{{ jsonld|safe }}</script>
<meta name="theme-color" content="#0e0e0f">
<link rel="icon" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTIiIGZpbGw9IiNlMzIzMWIiLz48ZyBmaWxsPSJub25lIiBzdHJva2U9IiNmZmYiIHN0cm9rZS13aWR0aD0iMy40IiBzdHJva2UtbGluZWNhcD0icm91bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiPjxyZWN0IHg9IjE4IiB5PSIxOCIgd2lkdGg9IjI4IiBoZWlnaHQ9IjI4IiByeD0iMy41Ii8+PHBhdGggZD0iTTI1LjUgMTh2LTYuNU0zMiAxOHYtNi41TTM4LjUgMTh2LTYuNU0yNS41IDQ2djYuNU0zMiA0NnY2LjVNMzguNSA0NnY2LjVNMTggMjUuNWgtNi41TTE4IDMyaC02LjVNMTggMzguNWgtNi41TTQ2IDI1LjVoNi41TTQ2IDMyaDYuNU00NiAzOC41aDYuNSIvPjwvZz48cGF0aCBkPSJNMzQuNiAyMi41IDI2LjQgMzMuNmg1LjZsLTEuOSA3LjkgOC4zLTExLjNoLTUuN3oiIGZpbGw9IiNmZmYiLz48L3N2Zz4=">
<link rel="alternate icon" href="/favicon.ico?v=3">
<style>
@font-face{font-family:"Montserrat";font-weight:500;font-display:swap;src:url(/fonts/montserrat-latin-500-normal.woff2) format("woff2")}
@font-face{font-family:"Montserrat";font-weight:600;font-display:swap;src:url(/fonts/montserrat-latin-600-normal.woff2) format("woff2")}
@font-face{font-family:"Montserrat";font-weight:700;font-display:swap;src:url(/fonts/montserrat-latin-700-normal.woff2) format("woff2")}
@font-face{font-family:"Montserrat";font-weight:800;font-display:swap;src:url(/fonts/montserrat-latin-800-normal.woff2) format("woff2")}
:root{--bg:#0d0f14;--karte:#161920;--rand:#262b36;--text:#e8ecf4;--leise:#8b93a5;--blau:#2f7bff;--blau2:#5aa0ff;--gruen:#22c55e}
*{box-sizing:border-box}html{scroll-behavior:smooth;overflow-x:hidden}
body{margin:0;background:var(--bg);color:var(--text);font:500 16px/1.6 Montserrat,system-ui,"Segoe UI",sans-serif;overflow-x:hidden;
 background-image:radial-gradient(1000px 600px at 80% -10%,rgba(47,123,255,.16),transparent 60%),radial-gradient(800px 500px at 0% 30%,rgba(47,123,255,.07),transparent 60%)}
a{color:inherit}
.breit{max-width:1180px;margin:0 auto;padding:0 20px}
nav{position:sticky;top:0;z-index:10;background:rgba(13,15,20,.82);backdrop-filter:blur(14px);border-bottom:1px solid #1f232c}
nav .breit{display:flex;align-items:center;gap:22px;height:66px}
.marke{display:flex;align-items:center;gap:10px;font-weight:800;font-size:17px;text-decoration:none;padding:6px 14px 6px 8px;border:1px solid rgba(47,123,255,.4);
 border-radius:11px;background:linear-gradient(180deg,#151b29,#10131c);box-shadow:0 0 22px rgba(47,123,255,.16)}
.marke svg{width:30px;height:30px}
nav .links{display:flex;gap:22px;margin-left:auto;font-weight:600;font-size:14.5px}
nav .links a{text-decoration:none;color:#c9d1df}nav .links a:hover{color:#fff}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:10px;border-radius:11px;padding:13px 24px;font:inherit;font-weight:700;font-size:15px;color:#fff;text-decoration:none;
 background:linear-gradient(180deg,#3b86ff,#1f5fe0);border:1px solid #4d92ff;box-shadow:0 8px 26px rgba(47,123,255,.35);transition:transform .2s,box-shadow .2s}
.btn:hover{transform:translateY(-2px);box-shadow:0 12px 34px rgba(47,123,255,.5)}
.btn.klein{padding:9px 16px;font-size:14px}
.btn.grau{background:#1b1f28;border-color:var(--rand);box-shadow:none}.btn.grau:hover{border-color:#3a4357}
.btn svg,.f svg,.schritt svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;flex:none}
.held{padding:70px 0 40px;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:48px;align-items:center}
.kicker{display:inline-flex;gap:8px;align-items:center;padding:6px 12px;border-radius:999px;border:1px solid rgba(47,123,255,.45);background:rgba(47,123,255,.1);
 color:var(--blau2);font-size:12.5px;font-weight:800;letter-spacing:.06em}
.kicker i{width:7px;height:7px;border-radius:50%;background:var(--gruen);box-shadow:0 0 8px var(--gruen)}
h1{font-size:clamp(34px,5vw,58px);line-height:1.08;margin:18px 0 18px;font-weight:800;letter-spacing:-.02em}
h1 span{background:linear-gradient(90deg,#5aa0ff,#2f7bff);-webkit-background-clip:text;background-clip:text;color:transparent}
.held p{color:#b7c0d1;font-size:17.5px;max-width:540px;margin:0 0 28px}
.knoepfe{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.klein-info{margin-top:14px;font-size:13px;color:var(--leise)}
.handy-hinweis{display:none;padding:14px 16px;border-radius:12px;border:1px solid rgba(255,194,61,.35);background:rgba(255,194,61,.08);color:#ffd88a;font-size:14.5px}
.fenster{border-radius:14px;overflow:hidden;border:1px solid #2a3040;box-shadow:0 40px 100px rgba(0,0,0,.6),0 0 60px rgba(47,123,255,.18);transform:perspective(1400px) rotateY(-6deg) rotateX(2deg)}
.fenster img{display:block;width:100%;height:auto}
section{padding:60px 0}
h2{font-size:clamp(26px,3.4vw,38px);margin:0 0 10px;font-weight:800;letter-spacing:-.01em}
.unter{color:var(--leise);margin:0 0 34px;max-width:620px}
.raster{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}
.f{padding:22px;border-radius:14px;background:var(--karte);border:1px solid var(--rand);transition:border-color .2s,transform .2s}
.f:hover{border-color:rgba(47,123,255,.6);transform:translateY(-3px)}
.f .ic{width:44px;height:44px;border-radius:11px;display:grid;place-items:center;background:linear-gradient(180deg,#3b86ff,#1f5fe0);box-shadow:0 6px 18px rgba(47,123,255,.35);margin-bottom:14px}
.f .ic svg{stroke:#fff}
.sonder{margin-top:16px;padding:24px 26px;border-radius:14px;border:1px solid rgba(47,123,255,.45);background:linear-gradient(135deg,rgba(47,123,255,.16),rgba(47,123,255,.03));display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:10px 28px;align-items:center}
.sonder b{display:block;font-size:20px;margin:6px 0}.sonder span{color:var(--leise,#9aa3b2)}.sonder .marke{display:inline-block;width:auto;padding:4px 10px;border-radius:99px;border:1px solid rgba(110,164,255,.4);background:rgba(47,123,255,.12);font-size:12px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:#6ea4ff}
.sonder ul{list-style:none;margin:0;padding:0;display:flex;flex-wrap:wrap;gap:8px}.sonder li{padding:7px 12px;border-radius:99px;border:1px solid var(--rand);background:var(--karte);font-weight:600;font-size:14px}
.sonder small{grid-column:1/-1;color:var(--leise,#9aa3b2);font-size:12.5px}
@media(max-width:760px){.sonder{grid-template-columns:1fr;padding:20px}}
.f b{display:block;font-size:17px;margin-bottom:6px}.f span{color:var(--leise);font-size:14.5px}
.bilder{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}
.bilder figure{margin:0}.bilder img{width:100%;height:auto;display:block;border-radius:12px;border:1px solid var(--rand);box-shadow:0 18px 50px rgba(0,0,0,.5)}
.bilder figcaption{margin-top:10px;color:var(--leise);font-size:14px}
.schritte{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;counter-reset:s}
.schritt{padding:22px;border-radius:14px;background:var(--karte);border:1px solid var(--rand);position:relative}
.schritt::before{counter-increment:s;content:counter(s);position:absolute;top:18px;right:18px;font-size:34px;font-weight:800;color:rgba(90,160,255,.18)}
.schritt b{display:block;margin:10px 0 6px}.schritt span{color:var(--leise);font-size:14.5px}
.schritt svg{color:var(--blau2);width:26px;height:26px}
.hinweis{margin-top:22px;padding:16px 18px;border-radius:12px;border:1px solid rgba(255,194,61,.35);background:rgba(255,194,61,.07);color:#ffd88a;font-size:14.5px}
.hinweis b{color:#ffc23d}
.faq details{border:1px solid var(--rand);background:var(--karte);border-radius:12px;padding:16px 18px;margin-bottom:10px}
.faq summary{cursor:pointer;font-weight:700}.faq summary h3{display:inline;font:inherit;margin:0}.faq p{color:var(--leise);margin:10px 0 0}
.cta{text-align:center;padding:50px 24px;border-radius:18px;border:1px solid rgba(47,123,255,.45);
 background:radial-gradient(600px 240px at 50% 0%,rgba(47,123,255,.22),transparent 70%),var(--karte)}
.cta p{color:var(--leise);margin:0 0 24px}
footer{border-top:1px solid #1f232c;padding:26px 0 40px;color:var(--leise);font-size:13.5px}
footer .breit{display:flex;flex-wrap:wrap;gap:10px 22px;align-items:center}footer a{color:var(--leise);text-decoration:none}footer a:hover{color:#fff}
footer .rechts{margin-left:auto;display:flex;gap:16px;flex-wrap:wrap}
@media (max-width:980px){.held{grid-template-columns:1fr;padding-top:40px}.fenster{transform:none}.raster,.bilder{grid-template-columns:1fr 1fr}.schritte{grid-template-columns:1fr 1fr}nav .links{display:none}}
@media (max-width:620px){.raster,.bilder,.schritte{grid-template-columns:1fr}footer .rechts{margin-left:0}}
</style>
<style>
/* MARKE: GH-MAPPING rot / weiss / schwarz, ruhig und flach (wie die Homepage) */
@font-face{font-family:"Archivo";font-style:normal;font-weight:400 900;font-stretch:100% 125%;font-display:swap;src:url(/fonts/archivo.woff) format("woff")}
@font-face{font-family:"Plex Mono";font-style:normal;font-weight:400 500;font-display:swap;src:url(/fonts/plex-mono.woff) format("woff")}
:root{--bg:#0e0e0f;--karte:#141416;--rand:#2a2a2f;--text:#ecebe7;--leise:#9a9893;--blau:#e3231b;--blau2:#ff6a5f;--gruen:#3fb26b;--rot:#e3231b;
 --mono:"Plex Mono",ui-monospace,Menlo,Consolas,monospace}
body{font:400 16.5px/1.6 "Archivo",system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);background-image:none;-webkit-font-smoothing:antialiased}
::selection{background:#e3231b;color:#fff}
:focus-visible{outline:2px solid #e3231b;outline-offset:2px}
nav{background:rgba(14,14,15,.92);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);border-bottom:1px solid var(--rand)}
nav .marke{padding:0;border:0;border-radius:0;background:none;box-shadow:none;font-weight:800;font-stretch:118%;font-size:15px;letter-spacing:.02em;text-transform:uppercase}
nav .links a{color:#c4c2bd}
.btn{border-radius:3px;background:#e3231b;border:1px solid #e3231b;box-shadow:none;transition:background .15s,border-color .15s}
.btn:hover{transform:none;box-shadow:none;background:#c21c15;border-color:#c21c15}
.btn.grau{background:transparent;border-color:#4a4a50}.btn.grau:hover{background:#1a1a1d;border-color:#8a8882}
.kicker{padding:0;border:0;border-radius:0;background:none;color:var(--leise);font-family:var(--mono);font-weight:500;font-size:12.5px;letter-spacing:.1em;gap:12px}
.kicker i{width:28px;height:2px;border-radius:0;background:#e3231b;box-shadow:none}
h1{font-weight:800;font-stretch:118%;text-transform:uppercase;letter-spacing:-.01em;line-height:1;font-size:clamp(34px,4.4vw,58px)}
h1 span{background:none;-webkit-background-clip:border-box;background-clip:border-box;color:#e3231b;-webkit-text-fill-color:currentColor}
.held p{color:#c4c2bd}
.handy-hinweis{border-radius:3px;border:1px solid var(--rand);border-left:2px solid #e3231b;background:var(--karte);color:#c4c2bd}
.fenster{border-radius:6px;border:1px solid #3a3a40;box-shadow:0 40px 90px -30px rgba(0,0,0,.85);transform:none}
h2{font-weight:800;font-stretch:112%;letter-spacing:-.005em}
.f{border-radius:6px;background:var(--karte);border:1px solid var(--rand)}.f:hover{border-color:#3a3a40;transform:none}
.f .ic{border-radius:4px;background:#e3231b;box-shadow:none}
.sonder{border-radius:6px;border:1px solid var(--rand);border-left:2px solid #e3231b;background:var(--karte)}
.sonder .marke{display:inline-block;padding:4px 10px;border:1px solid #3a3a40;border-radius:3px;background:transparent;box-shadow:none;
 font-family:var(--mono);font-size:11px;font-weight:500;font-stretch:100%;letter-spacing:.08em;text-transform:uppercase;color:var(--leise)}
.sonder li{border-radius:3px;border:1px solid var(--rand);background:#1a1a1d}
.bilder img{border-radius:4px;border:1px solid var(--rand);box-shadow:none}
.bilder figcaption{font-family:var(--mono);font-size:12.5px;letter-spacing:.02em}
.schritt{border-radius:6px;background:var(--karte);border:1px solid var(--rand)}
.schritt::before{content:counter(s,decimal-leading-zero);top:20px;right:20px;font-family:var(--mono);font-weight:500;font-size:13px;color:#e3231b}
.schritt svg{color:#e3231b}
.hinweis{border-radius:3px;border:1px solid var(--rand);border-left:2px solid #e3231b;background:transparent;color:#c4c2bd}.hinweis b{color:#fff}
.faq details{border-radius:4px;background:var(--karte);border:1px solid var(--rand)}
.faq summary::marker{color:#e3231b}
.cta{border-radius:6px;border:1px solid var(--rand);background:linear-gradient(rgba(255,255,255,.028) 1px,transparent 1px) 0 0/48px 48px,linear-gradient(90deg,rgba(255,255,255,.028) 1px,transparent 1px) 0 0/48px 48px,var(--karte)}
footer{border-top:1px solid var(--rand)}
</style>
</head><body>
<nav><div class="breit"><a class="marke" href="/info"><svg class="logo" aria-hidden="true" viewBox="0 0 64 64"><rect width="64" height="64" rx="12" fill="#e3231b"/><g fill="none" stroke="#fff" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"><rect x="18" y="18" width="28" height="28" rx="3.5"/><path d="M25.5 18v-6.5M32 18v-6.5M38.5 18v-6.5M25.5 46v6.5M32 46v6.5M38.5 46v6.5M18 25.5h-6.5M18 32h-6.5M18 38.5h-6.5M46 25.5h6.5M46 32h6.5M46 38.5h6.5"/></g><path d="M34.6 22.5 26.4 33.6h5.6l-1.9 7.9 8.3-11.3h-5.7z" fill="#fff"/></svg><span>{{ firma }}</span></a>
<div class="links"><a href="#funktionen">Funktionen</a><a href="#ablauf">So geht's</a><a href="#faq">FAQ</a></div>
<a class="btn klein" href="/">Anmelden</a></div></nav>
<header class="breit held">
 <div>
  <span class="kicker"><i></i>IM BROWSER · KOSTENLOS · AUCH ALS IPHONE-APP</span>
  <h1>Dein Chiptuning-File <span>mit einem Klick.</span></h1>
  <p>Original laden, Lösung wählen, sofort bezahlen und herunterladen – alles direkt im Browser, nichts zu installieren.
  <b>Kein Abo:</b> du zahlst nur für das File, das du wirklich brauchst.</p>
  <div class="knoepfe"><a class="btn" href="/"><svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg> <span>Jetzt starten</span></a><a class="btn grau" href="#ablauf">So funktioniert's</a></div>
  <div class="handy-hinweis">Auf dem iPhone: oben auf „Jetzt starten“ tippen, anmelden und in Safari über <b>Teilen → „Zum Home-Bildschirm“</b> als App ablegen.</div>
  <div class="klein-info">Läuft in jedem aktuellen Browser – Windows, Mac, iPhone, iPad und Android · nichts zu installieren, immer die neueste Version</div>
 </div>
 <div class="fenster"><img src="/bilder/programm-auswahl.webp?v=3" width="1440" height="900" alt="OneClick Solutions: Lösungen für ein ECU-File wählen"></div>
</header>
<section id="funktionen"><div class="breit">
 <h2>Alles, was du für dein File brauchst</h2><p class="unter">Eine Seite, ein klarer Ablauf – vom Original bis zum fertigen File.</p>
 <div class="raster">
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M13 3 5 14h6l-1 7 8-11h-6z"/></svg></div><b>Sofort-Check</b><span>Original laden – OneClick erkennt Steuergerät und Software und zeigt sofort, welche Lösungen es gibt.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M17 6.5A7 7 0 1 0 17 17.5"/><path d="M4 10h9M4 14h9"/></svg></div><b>Einzeln kaufen, kein Abo</b><span>Keine Monatsgebühr, keine Credits. Du bezahlst nur das File, das du bestellst.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M12 3 5 6v6c0 4 3 7 7 9 4-2 7-5 7-9V6z"/><path d="m9 12 2 2 4-4"/></svg></div><b>Geprüfte Files, sofort</b><span>Alles im Archiv haben wir selbst erstellt und geprüft – darum kaufst und lädst du es ohne Wartezeit.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><rect x="3" y="6" width="18" height="13" rx="2"/><path d="M3 10h18M7 15h4"/></svg></div><b>Sicher bezahlen</b><span>Bezahlung über Stripe mit Karte, Apple Pay, PayPal und mehr. Die Rechnung kommt per E-Mail.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M4 7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v2a2 2 0 0 0 0 4v2a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2a2 2 0 0 0 0-4z"/><path d="M12 9v4M10 11h4"/></svg></div><b>Anfrage, wenn nichts passt</b><span>Fahrzeugdaten eintragen, Anfrage senden – wir erstellen dein File und du bekommst Bescheid.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v4h4"/></svg></div><b>Original wiederherstellen</b><span>Getuntes File laden – liegt das Original bei uns, bekommst du es zum Rückrüsten angeboten.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M4 14v-2a8 8 0 0 1 16 0v2"/><rect x="3" y="13" width="4" height="6" rx="1.5"/><rect x="17" y="13" width="4" height="6" rx="1.5"/><path d="M19 19a3 3 0 0 1-3 3h-3"/></svg></div><b>Support per Ticket</b><span>Problem mit einem File? Ticket öffnen, Logs oder Screenshots anhängen – wir antworten direkt dort und schicken dir das angepasste File in den Chat.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><rect x="7" y="2" width="10" height="20" rx="2.5"/><path d="M11 18h2"/></svg></div><b>Auch als iPhone-App</b><span>In Safari über „Teilen → Zum Home-Bildschirm“ ablegen – mit eigenem Symbol und Menü unten, wie eine richtige App.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/></svg></div><b>Dein Konto – auf jedem Gerät</b><span>Einmal mit E-Mail registrieren. Aufträge und Tickets hängen an deinem Konto – am PC, Mac und iPhone. Passwort vergessen? Code per E-Mail.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/></svg></div><b>E-Mail, wenn's fertig ist</b><span>Ist dein angefragtes File fertig oder antwortet der Support, bekommst du eine E-Mail – du musst nicht ständig nachschauen.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><path d="M3 12V4h8l10 10-8 8z"/><circle cx="7.5" cy="8.5" r="1.5"/></svg></div><b>Preise immer aktuell</b><span>Im Reiter „Preise“ siehst du vorher, was jede Lösung kostet – immer aktuell.</span></div>
  <div class="f"><div class="ic"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg></div><b>Deutsch &amp; English</b><span>OneClick gibt es auf Deutsch und Englisch – oben rechts mit einem Klick umschalten.</span></div>
 </div>
 <div class="sonder"><div><span class="marke">Neu · Auf Anfrage</span><b>VAG Sonderfunktionen</b>
  <span>2-Step / Launch Control, Antilag und No-Lift-Shift für Bosch ME7 – und Mapswitch für VAG. Anfrage einfach per Ticket unter „Support“: Thema „Sonderfunktion“, Original-File anhängen, fertig.</span></div>
  <ul><li>2-Step / Launch</li><li>Antilag</li><li>No-Lift-Shift</li><li>Mapswitch</li></ul>
  <small>Für den Motorsport – nicht für den öffentlichen Straßenverkehr.</small></div>
</div></section>
<section><div class="breit">
 <h2>So sieht's aus</h2><p class="unter">Dunkel, klar, schnell – gemacht für die Arbeit in der Werkstatt.</p>
 <div class="bilder">
  <figure><img src="/bilder/programm-laden.webp?v=3" width="1440" height="900" loading="lazy" alt="File laden"><figcaption>File laden – einfach hineinziehen</figcaption></figure>
  <figure><img src="/bilder/programm-bezahlen.webp?v=3" width="1440" height="900" loading="lazy" alt="Bezahlen"><figcaption>Sofort bezahlen – sicher über Stripe</figcaption></figure>
  <figure><img src="/bilder/programm-auftraege.webp?v=3" width="1440" height="900" loading="lazy" alt="Meine Aufträge"><figcaption>Meine Aufträge – Status, Bezahlung, Download</figcaption></figure>
  <figure><img src="/bilder/programm-support.webp?v=3" width="1440" height="900" loading="lazy" alt="Support-Ticket"><figcaption>Support – Tickets mit Files direkt im Chat</figcaption></figure>
  <figure><img src="/bilder/programm-anfrage.webp?v=3" width="1440" height="900" loading="lazy" alt="Anfrage stellen"><figcaption>Anfrage – wenn noch nichts im Archiv liegt</figcaption></figure>
  <figure><img src="/bilder/programm-pruefung.webp?v=3" width="1440" height="900" loading="lazy" alt="Sofort-Prüfung mit Hexdump und Kennfeld-Suche"><figcaption>Sofort-Prüfung – Steuergerät, Software und Kennfelder in Sekunden</figcaption></figure>
 </div></div></section>
<section id="ablauf"><div class="breit">
 <h2>In vier Schritten zum File</h2><p class="unter">Einmal mit E-Mail registrieren, dann bleibst du angemeldet – auf jedem Gerät.</p>
 <div class="schritte">
  <div class="schritt"><svg viewBox="0 0 24 24"><path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19h14"/></svg><b>Seite öffnen</b><span>OneClick im Browser öffnen und einmal mit E-Mail registrieren – nichts zu installieren.</span></div>
  <div class="schritt"><svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg><b>Original laden</b><span>Dein gelesenes Original-File hineinziehen oder auswählen.</span></div>
  <div class="schritt"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg><b>Lösung wählen</b><span>Eine oder mehrere Lösungen anschalten und auf „Jetzt kaufen“ klicken.</span></div>
  <div class="schritt"><svg viewBox="0 0 24 24"><path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19h14"/></svg><b>Bezahlen &amp; laden</b><span>Sofort bezahlen und das File herunterladen. Anfragen nach unserer Freigabe.</span></div>
 </div>
 <div class="hinweis"><b>Auf dem iPhone:</b> OneClick in Safari öffnen, anmelden und unten auf <b>Teilen → „Zum Home-Bildschirm“</b> tippen –
 dann hast du OneClick als App mit eigenem Symbol. Fertige Files sicherst du dort über „Teilen“ in „Dateien“ oder schickst sie per AirDrop an deinen Laptop.</div>
</div></section>
<section id="faq" class="faq"><div class="breit">
 <h2>Häufige Fragen</h2><p class="unter">Noch etwas offen? Schreib uns einfach.</p>
 {% for q, a in faq %}<details{{ ' open' if loop.first }}><summary><h3>{{ q }}</h3></summary><p>{{ a }}</p></details>
 {% endfor %}
</div></section>
<section><div class="breit"><div class="cta">
 <h2>Bereit für dein nächstes File?</h2><p>Anmelden, Original rein, fertig.</p>
 <a class="btn" href="/"><svg viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg> <span>Jetzt starten – kostenlos</span></a>
 {% if whatsapp %}<p style="margin:18px 0 0"><a class="btn grau" href="https://wa.me/{{ whatsapp }}" target="_blank" rel="noopener">Fragen? Per WhatsApp schreiben</a></p>{% endif %}
</div></div></section>
<footer><div class="breit"><span>© {{ jahr }} {{ firma }} · ein Service von <a href="https://gh-mapping.de/">GH-MAPPING</a>, Dierdorf</span>
 <span class="rechts"><a href="/impressum">Impressum</a><a href="/datenschutz">Datenschutz</a><a href="/agb">AGB</a><a href="/widerruf">Widerruf</a><a href="/haftung">Haftung</a><a href="/login">Admin</a></span></div></footer>
<script>
if(/iPhone|iPad|iPod|Android|Mobile/i.test(navigator.userAgent)){document.querySelectorAll('.pc').forEach(function(e){e.style.display='none'});
 document.querySelectorAll('.handy-hinweis').forEach(function(e){e.style.display='block'});}
</script>
</body></html>""",
"umsatz.html": """{% extends "basis.html" %}{% block inhalt %}
{% macro eur(c) %}{{ '{:,}'.format(c // 100).replace(',', '.') }} €{% endmacro %}
<style>
.u-kacheln{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-top:6px}
.u-kachel{padding:16px 18px;border-radius:12px;background:var(--glas2,rgba(255,255,255,.04));border:1px solid var(--rand)}
.u-kachel span{display:block;font-size:13px;color:var(--leise)}
.u-kachel b{display:block;font-size:26px;letter-spacing:-.02em;margin:4px 0 2px;white-space:nowrap}
.u-kachel small{font-size:12.5px;color:var(--leise)}
.u-diagramm{position:relative;height:240px;margin:18px 0 8px 56px}
.u-linie{position:absolute;left:0;right:0;border-top:1px solid var(--rand)}
.u-linie span{position:absolute;right:calc(100% + 8px);top:-9px;font-size:12px;color:var(--leise);white-space:nowrap}
.u-spalten{position:absolute;inset:0;display:grid;grid-template-columns:repeat(12,1fr)}
.u-spalte{position:relative;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;cursor:default;outline:none}
.u-balken{width:min(24px,60%);border-radius:4px 4px 0 0;background:var(--blau,#2f7bff);min-height:0;transition:filter .15s}
.u-spalte:hover .u-balken,.u-spalte:focus .u-balken{filter:brightness(1.3)}
.u-monat{position:absolute;top:calc(100% + 8px);font-size:12px;color:var(--leise);white-space:nowrap}
.u-wert{font-size:12.5px;font-weight:700;margin-bottom:4px;white-space:nowrap}
.u-tip{position:absolute;bottom:calc(var(--h) + 10px);left:50%;transform:translateX(-50%);z-index:2;padding:8px 11px;border-radius:9px;
  background:#0b0d12;border:1px solid var(--rand2,#3a4150);font-size:12.5px;white-space:nowrap;pointer-events:none;opacity:0;transition:opacity .12s;box-shadow:0 8px 24px rgba(0,0,0,.4)}
.u-tip b{display:block;font-size:14px}
.u-spalte:hover .u-tip,.u-spalte:focus .u-tip{opacity:1}
.u-unten{height:30px}
.u-zwei{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:22px}
.u-zeile{display:grid;grid-template-columns:minmax(90px,38%) 1fr;gap:12px;align-items:center;margin:10px 0}
.u-zeile .u-name{font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.u-band{display:flex;align-items:center;gap:8px;min-width:0}
.u-band i{height:14px;border-radius:0 4px 4px 0;background:var(--blau,#2f7bff);flex:none}
.u-band span{font-size:13px;color:var(--leise);white-space:nowrap}
details.u-tabelle{margin-top:14px}details.u-tabelle summary{cursor:pointer;color:var(--leise);font-size:13.5px}
@media(max-width:600px){.u-monat{font-size:10.5px;transform:rotate(-40deg);transform-origin:top center;top:calc(100% + 12px)}.u-diagramm{margin-left:44px}}
</style>
<div class="karte"><h1>Umsatz</h1>
<p class="leise" style="margin-top:-8px">Bezahlte Files über Stripe in den letzten 12 Monaten. Die Zahlen bleiben erhalten, auch wenn alte Aufträge automatisch gelöscht werden.</p>
{% if not zahlung and not u.summe %}<div class="hinweis">Bezahlen ist noch aus – sobald Stripe eingerichtet ist und Kunden bezahlen, erscheint hier der Umsatz.</div>{% endif %}
<div class="u-kacheln">
<div class="u-kachel"><span>Dieser Monat</span><b>{{ euro(u.monat.umsatz) }}</b>
<small>{% if u.veraenderung is not none %}{{ '▲' if u.veraenderung >= 0 else '▼' }} {{ u.veraenderung|abs }} % ggü. {{ u.vormonat.lang }}{% else %}{{ u.monat.anzahl }} File(s){% endif %}</small></div>
<div class="u-kachel"><span>Letzte 12 Monate</span><b>{{ euro(u.summe) }}</b><small>{{ u.anzahl }} bezahlte File(s)</small></div>
<div class="u-kachel"><span>Ø pro File</span><b>{{ euro(u.schnitt) if u.anzahl else '–' }}</b><small>über 12 Monate</small></div>
<div class="u-kachel"><span>Kunden</span><b>{{ u.kunden_gesamt }}</b><small>{{ u.kunden_neu }} neu in diesem Monat</small></div>
</div></div>

<div class="karte"><h2>Umsatz pro Monat</h2>
{% if u.summe %}
<div class="u-diagramm" role="img" aria-label="Umsatz pro Monat, letzte 12 Monate. Werte in der Tabelle darunter.">
{% for l in u.linien %}<div class="u-linie" style="top:{{ 100 - l * 100 / u.achse_max }}%"><span>{{ eur(l) }}</span></div>{% endfor %}
<div class="u-linie" style="top:100%"><span>0 €</span></div>
<div class="u-spalten">{% for m in u.monate %}{% set h = (m.umsatz * 100 / u.achse_max) if u.achse_max else 0 %}
<div class="u-spalte" tabindex="0" style="--h:{{ h }}%">{% if loop.last and m.umsatz %}<span class="u-wert">{{ eur(m.umsatz) }}</span>{% endif %}
<div class="u-balken" style="height:{{ h }}%"></div>
<div class="u-tip"><b>{{ euro(m.umsatz) }}</b>{{ m.lang }} · {{ m.anzahl }} File(s)</div>
<span class="u-monat">{{ m.name }}</span></div>{% endfor %}</div>
</div><div class="u-unten"></div>
<details class="u-tabelle"><summary>Als Tabelle anzeigen</summary><table><tr><th>Monat</th><th>Umsatz</th><th>Files</th></tr>
{% for m in u.monate|reverse %}<tr><td>{{ m.lang }}</td><td>{{ euro(m.umsatz) }}</td><td>{{ m.anzahl }}</td></tr>{% endfor %}</table></details>
{% else %}<p class="leise">Noch keine Zahlungen in den letzten 12 Monaten.</p>{% endif %}
</div>

<div class="u-zwei">
<div class="karte"><h2>Meistverkaufte Lösungen</h2>
{% if u.loesungen %}{% set top = u.loesungen[0][1].umsatz or 1 %}
{% for name, w in u.loesungen %}<div class="u-zeile"><span class="u-name" title="{{ name }}">{{ name }}</span>
<div class="u-band"><i style="width:calc((100% - 120px) * {{ w.umsatz / top }})"></i><span>{{ euro(w.umsatz) }} · {{ w.anzahl }}×</span></div></div>{% endfor %}
{% else %}<p class="leise">Noch keine Verkäufe.</p>{% endif %}</div>
<div class="karte"><h2>Beste Kunden</h2>
{% if u.kunden %}<div class="tabelle"><table><tr><th>Kunde</th><th>Files</th><th>Umsatz</th></tr>
{% for name, w in u.kunden %}<tr><td>{% if '@' in name %}<a href="mailto:{{ name }}">{{ name }}</a>{% else %}<span class="leise">{{ name }}</span>{% endif %}</td><td>{{ w.anzahl }}</td><td><b>{{ euro(w.umsatz) }}</b></td></tr>{% endfor %}</table></div>
{% else %}<p class="leise">Noch keine Verkäufe.</p>{% endif %}</div>
</div>
{% endblock %}""",

"kunden.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Kunden</h1>
<p class="leise" style="margin-top:-8px">Kundenkonten der Kundenseite. Kunden registrieren sich selbst mit E-Mail-Adresse und Passwort;
Aufträge, Anfragen und Tickets hängen am Konto. Passwörter siehst du nie – du kannst sie nur neu vergeben.</p>
{% if neues_passwort %}<div class="hinweis" style="border-color:#2fd35a"><b>Neues Passwort für „{{ neues_passwort.name }}“:</b>
<code style="font-size:18px;user-select:all;margin-left:6px">{{ neues_passwort.pw }}</code><br>
Gib es dem Kunden (z. B. per WhatsApp). Es wird nur jetzt angezeigt. Er ist auf allen Geräten abgemeldet und meldet sich damit neu an.</div>{% endif %}
{% if kunden %}<p><b>{{ kunden|length }}</b> Konto/Konten · <input type="search" id="kunden-suche" placeholder="Kunde suchen …" style="max-width:260px;margin:0 0 0 10px;display:inline-block"></p>
<div class="tabelle"><table id="kunden-tabelle"><tr><th>E-Mail-Adresse</th><th>Registriert</th><th>Zuletzt aktiv</th><th>Aufträge</th><th>Bezahlt</th><th>Status</th><th>Aktionen</th></tr>
{% for k in kunden %}<tr id="k-{{ k.id }}" data-name="{{ k.name|lower }}"><td><b><a href="mailto:{{ k.name }}">{{ k.name }}</a></b></td>
<td>{{ k.seit[8:10] }}.{{ k.seit[5:7] }}.{{ k.seit[:4] }}</td>
<td>{% if k.zuletzt %}{{ k.zuletzt[8:10] }}.{{ k.zuletzt[5:7] }}.{{ k.zuletzt[:4] }}{% else %}–{% endif %}</td>
<td>{{ k.auftraege }}</td><td>{{ euro(k.umsatz) if k.umsatz else '–' }}</td>
<td>{% if k.gesperrt %}<span class="status s-ABGELEHNT">Gesperrt</span>{% else %}<span class="status s-FREIGEGEBEN">Aktiv</span>{% endif %}</td>
<td><form method="post" class="inline" style="display:inline-flex;gap:6px;flex-wrap:wrap"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="konto" value="{{ k.id }}">
<button class="btn klein grau" name="aktion" value="passwort" onclick="return confirm('Neues Passwort für „{{ k.name }}“ erzeugen? Das alte gilt dann nicht mehr.')">Neues Passwort</button>
{% if k.gesperrt %}<button class="btn klein grau" name="aktion" value="entsperren">Entsperren</button>
{% else %}<button class="btn klein grau" name="aktion" value="sperren" onclick="return confirm('„{{ k.name }}“ sperren? Der Kunde wird überall abgemeldet.')">Sperren</button>{% endif %}
<button class="btn klein grau" name="aktion" value="loeschen" onclick="return confirm('Konto „{{ k.name }}“ endgültig löschen? Aufträge und Tickets bleiben im Admin erhalten.')">Löschen</button></form></td></tr>{% endfor %}</table></div>
<script>(function(){var s=document.getElementById('kunden-suche');s.addEventListener('input',function(){var q=s.value.trim().toLowerCase();
document.querySelectorAll('#kunden-tabelle tr[data-name]').forEach(function(r){r.style.display=!q||r.dataset.name.indexOf(q)>=0?'':'none';});});})();</script>
{% else %}<p class="leise">Noch keine Kunden registriert. Sobald sich jemand registriert, erscheint er hier (und du bekommst eine Telegram-Meldung).</p>{% endif %}
</div>
{% endblock %}""",

"shop.html": """{% extends "basis.html" %}{% block inhalt %}
{% set kl = {'OFFEN': 'ENTWURF', 'BEZAHLT': 'WARTET', 'ERLEDIGT': 'FREIGEGEBEN', 'STORNIERT': 'ABGELEHNT'} %}
{% macro datum(z) %}{{ z[8:10] }}.{{ z[5:7] }}.{{ z[:4] }} · {{ z[11:16] }}{% endmacro %}
{% macro produktform(p) %}<form method="post" action="{{ url_for('admin_shop') }}" class="sp-form">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="produkt"><input type="hidden" name="id" value="{{ p.id if p else '' }}">
<div class="sp-raster">
<label><span>Anzahl Credits *</span><input type="number" name="credits" min="1" max="1000000" value="{{ p.credits if p else '' }}" placeholder="z. B. 50" required></label>
<label><span>Preis in € *</span><input type="text" name="preis" inputmode="decimal" value="{{ '%.2f'|format(p.preis / 100)|replace('.', ',') if p else '' }}" placeholder="z. B. 49,00" required></label>
<label><span>Höchstmenge pro Bestellung</span><input type="number" name="max_menge" min="1" max="50" value="{{ p.max_menge if p else 10 }}"></label>
<label class="sp-breit"><span>Name <i class="leise">(leer = „50 WinOLS-Credits“)</i></span><input type="text" name="name" maxlength="60" value="{{ p.name if p else '' }}" placeholder="z. B. 50 WinOLS-Credits"></label>
<label class="sp-breit"><span>Beschreibung <i class="leise">(optional, sieht der Kunde)</i></span><textarea name="beschreibung" rows="2" maxlength="500" placeholder="z. B. Beliebtestes Paket – reicht für etwa 5 Projekte.">{{ p.beschreibung if p else '' }}</textarea></label>
</div>
<div class="sp-haken"><label><input type="checkbox" name="aktiv" value="1"{{ ' checked' if not p or p.aktiv }}> Im Portal anzeigen</label>
<span class="leise" style="font-size:13px">Die WinOLS-Kundennummer muss der Kunde immer angeben.</span></div>
<button class="btn{{ ' grau' if p }}">{{ 'Änderungen speichern' if p else '+ Credit-Paket anlegen' }}</button></form>{% endmacro %}

<div class="karte"><h1>WinOLS-Credits</h1>
<p class="leise" style="margin-top:-8px">Hier verkaufst du als WinOLS-Reseller Credits. Kunden kaufen im Portal unter „WinOLS Credits“ ein Paket und geben ihre
WinOLS-Kundennummer an{% if zahlung %}, bezahlt wird direkt über Stripe (Rechnung kommt per E-Mail){% endif %}.
{% if evc_auto %}Nach der Zahlung werden die Credits automatisch über EVC gebucht – klappt das einmal nicht, steht die Bestellung unten unter „Zu erledigen“.
{% else %}Danach buchst du die Credits auf ihre Kundennummer und markierst die Bestellung hier als erledigt.{% endif %}
Der Kunde bekommt eine E-Mail und kann in WinOLS Projekte bei dir kaufen.</p>
{% if not zahlung %}<div class="meldung">Die Online-Bezahlung ist noch nicht eingerichtet. Kunden können trotzdem bestellen – du meldest dich dann
mit den Zahlungsdaten und verbuchst die Zahlung hier von Hand. Für die Bezahlung per Karte, Apple Pay, PayPal …:
<a href="{{ url_for('einstellungen') }}#stripe">Einstellungen → Bezahlen mit Stripe</a>.</div>{% endif %}
<p style="margin:12px 0 0">Automatisch buchen über EVC: {% if evc_auto %}<span class="status s-FREIGEGEBEN">an</span> – nach der Zahlung
landen die Credits sofort auf dem WinOLS-Konto des Kunden.{% elif evc_zugang %}<span class="status s-ENTWURF">aus</span> – EVC-Zugang ist eingetragen,
automatisches Buchen aber ausgeschaltet.{% else %}<span class="status s-ENTWURF">aus</span> – du buchst von Hand.{% endif %}
<a href="{{ url_for('einstellungen') }}#evc">Einstellungen →</a></p>
<div class="sp-kpi"><a href="#erledigen"><b>{{ zu_erledigen|length }}</b><span>zu erledigen</span></a>
<a href="#unbezahlt"><b>{{ unbezahlt|length }}</b><span>Bezahlung offen</span></a>
<a href="#produkte"><b>{{ produkte|selectattr('aktiv')|list|length }}</b><span>Pakete im Portal</span></a></div></div>

<div class="karte" id="erledigen"><h2>Zu erledigen</h2>
{% for b in zu_erledigen %}<div class="sb">
<div class="sb-kopf"><b>{{ b.credits_gesamt }} Credits buchen</b><span class="status s-WARTET">Bezahlt</span>
<span class="leise">{{ b.menge }} × {{ b.produkt_name }} · {{ euro(b.betrag) }} · {{ datum(b.bezahlt_am or b.zeit) }} · Nr. {{ b.id[:8]|upper }}</span></div>
<table class="sb-daten"><tr><th>Kunde</th><td>{% if b.konto and not b.konto.startswith('gelöscht:') %}<a href="{{ url_for('admin_kunden') }}#k-{{ b.konto }}"><b>{{ konto_name(b.konto) }}</b></a>{% else %}<span class="leise">gelöschtes Konto</span>{% endif %}</td></tr>
<tr><th>{{ b.angabe_titel }}</th><td>{% if b.angabe %}<code class="sb-angabe">{{ b.angabe }}</code> <button type="button" class="btn grau klein sb-kopieren" data-text="{{ b.angabe }}">Kopieren</button>{% else %}<span class="leise">nicht angegeben</span>{% endif %}</td></tr>
{% if b.nachricht %}<tr><th>Nachricht</th><td style="white-space:pre-wrap">{{ b.nachricht }}</td></tr>{% endif %}
<tr><th>Zahlung</th><td class="leise">{{ b.zahlung_id }}</td></tr>
{% set e = b.evc or {} %}{% set unklar = e.status == 'unklar' or (e.status == 'laeuft' and e.zeit < evc_alt) %}
{% if e.status %}<tr><th>EVC</th><td>{% if e.status == 'laeuft' and not unklar %}<span class="status s-WARTET">wird gerade gebucht …</span>
{% elif unklar %}<span class="status s-ABGELEHNT">Antwort unklar</span> {{ e.meldung }} – bitte bei EVC nachsehen, ob die Credits gebucht sind
{% elif e.status == 'fehler' %}<span class="status s-ABGELEHNT">nicht gebucht</span> {{ e.meldung }}{% if evc_auto %} · wird alle 10 Minuten erneut versucht ({{ e.versuche }}×){% endif %}
{% endif %}</td></tr>{% endif %}</table>
{% if evc_zugang %}<div class="sb-evc">
{% if unklar %}<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_verlauf">
<button class="btn grau klein">Bei EVC nachsehen</button></form>
<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_nochmal">
<label class="sb-haken" style="display:inline-flex;margin:0 8px 0 0"><input type="checkbox" name="geprueft" value="1"> bei EVC geprüft: noch nicht gebucht</label>
<button class="btn klein">Nochmal über EVC buchen</button></form>
{% elif e.status != 'laeuft' %}<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline"
onsubmit="return confirm('Jetzt {{ b.credits_gesamt }} Credits über EVC auf Kundennummer {{ b.angabe }} buchen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_buchen">
<button class="btn klein">Jetzt über EVC buchen</button></form>
<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_verlauf">
<button class="btn grau klein">Bei EVC nachsehen</button></form>{% endif %}
</div>{% endif %}
<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="erledigt">
<label class="feld">{% if evc_zugang %}Von Hand gebucht? {% endif %}Nachricht an den Kunden <span class="leise">(kommt per E-Mail und steht bei seiner Bestellung)</span></label>
<textarea name="lieferung" rows="2" maxlength="1000">{{ vorschlag(b) }}</textarea>
<button class="btn gruen">✓ Erledigt – Kunde benachrichtigen</button></form>
<details class="sb-storno"><summary>Stornieren …</summary>
<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" onsubmit="return confirm('Bestellung wirklich stornieren?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="storno">
<input type="text" name="grund" maxlength="300" placeholder="Grund (sieht der Kunde), z. B. WinOLS-Kundennummer nicht gefunden">
<label class="sb-haken"><input type="checkbox" name="erstattet" value="1"> Das Geld ist erstattet (bei Stripe unter Zahlungen → „Erstatten“)</label>
<button class="btn grau klein">Bestellung stornieren</button></form></details>
</div>{% else %}<p class="leise">Nichts zu tun – alle bezahlten Bestellungen sind erledigt.</p>{% endfor %}</div>

<div class="karte" id="unbezahlt"><h2>Bezahlung offen</h2>
<p class="leise" style="margin-top:-6px">Bestellungen, die noch nicht bezahlt sind – z. B. Bezahlseite abgebrochen{{ ' oder ohne Online-Bezahlung' if not zahlung }}.
Kommt das Geld anders (Überweisung, bar), verbuchst du es hier von Hand.</p>
{% if unbezahlt %}<div class="tabelle"><table><tr><th>Datum</th><th>Kunde</th><th>Produkt</th><th>Summe</th><th>Angabe</th><th></th></tr>
{% for b in unbezahlt %}<tr><td>{{ datum(b.zeit) }}</td><td>{{ konto_name(b.konto) if b.konto and not b.konto.startswith('gelöscht:') else 'gelöschtes Konto' }}</td>
<td>{{ b.menge }} × {{ b.produkt_name }} <span class="leise">({{ b.credits_gesamt }} Credits)</span></td><td style="white-space:nowrap">{{ euro(b.summe) }}</td><td><code>{{ b.angabe or '–' }}</code></td>
<td style="white-space:nowrap"><form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline" onsubmit="return confirm('Zahlung über {{ euro(b.summe) }} wirklich erhalten?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="bezahlt"><button class="btn klein">Zahlung erhalten</button></form>
<form method="post" action="{{ url_for('admin_shop_bestellung', bid=b.id) }}" class="inline" onsubmit="return confirm('Bestellung stornieren?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="storno"><button class="btn grau klein">Stornieren</button></form></td></tr>{% endfor %}
</table></div>{% else %}<p class="leise">Keine offenen Zahlungen.</p>{% endif %}</div>

<div class="karte" id="produkte"><h2>Credit-Pakete</h2>
<p class="leise" style="margin-top:-6px">Was Kunden im Portal kaufen können. Preise sind Endpreise (Kleinunternehmer, § 19 UStG). Ausgeblendete Pakete
sehen Kunden nicht; Löschen ändert nichts an bestehenden Bestellungen.</p>
{% if produkte %}<div class="sp-liste">{% for p in produkte %}<details class="sp-zeile">
<summary><b>{{ p.name }}</b><span class="leise">{{ p.credits }} Credits</span><span class="sp-preis">{{ euro(p.preis) }}</span>
{% if p.aktiv %}<span class="status s-FREIGEGEBEN">im Portal</span>{% else %}<span class="status s-ENTWURF">ausgeblendet</span>{% endif %}
<span class="sp-pfeil">Bearbeiten</span></summary>
<div class="sp-inhalt">{{ produktform(p) }}
<div class="sp-aktionen">{% for a, t in [('hoch', '↑ nach oben'), ('runter', '↓ nach unten')] %}<form method="post" action="{{ url_for('admin_shop') }}" class="inline">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="{{ a }}"><input type="hidden" name="id" value="{{ p.id }}">
<button class="btn grau klein"{{ ' disabled' if (a == 'hoch' and loop.first and produkte[0].id == p.id) or (a == 'runter' and produkte[-1].id == p.id) }}>{{ t }}</button></form>{% endfor %}
<form method="post" action="{{ url_for('admin_shop') }}" class="inline" onsubmit="return confirm('Paket „{{ p.name }}“ löschen? Bestehende Bestellungen bleiben.')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="loeschen"><input type="hidden" name="id" value="{{ p.id }}">
<button class="btn grau klein">Löschen</button></form></div></div></details>{% endfor %}</div>{% endif %}
<details class="sp-neu"{{ ' open' if not produkte }}><summary class="btn">+ Neues Credit-Paket</summary><div class="sp-inhalt">{{ produktform(None) }}</div></details></div>

<div class="karte"><h2>Erledigt &amp; storniert</h2>
{% if fertig %}<div class="tabelle"><table><tr><th>Datum</th><th>Kunde</th><th>Produkt</th><th>Summe</th><th>Status</th><th>Angabe</th></tr>
{% for b in fertig %}<tr><td>{{ datum(b.erledigt_am or b.storniert_am or b.zeit) }}</td>
<td>{{ konto_name(b.konto) if b.konto and not b.konto.startswith('gelöscht:') else 'gelöschtes Konto' }}</td>
<td>{{ b.menge }} × {{ b.produkt_name }} <span class="leise">({{ b.credits_gesamt }} Credits)</span></td><td style="white-space:nowrap">{{ euro(b.summe) }}</td>
<td><span class="status s-{{ kl[b.status] }}" title="{{ b.lieferung or b.grund }}">{{ status_text[b.status] }}</span>{% if (b.evc or {}).status == 'gebucht' %}
<span class="leise" style="font-size:12px">automatisch</span>{% endif %}</td><td><code>{{ b.angabe or '–' }}</code></td></tr>{% endfor %}
</table></div>{% else %}<p class="leise">Noch keine.</p>{% endif %}</div>
<style>
.sp-kpi{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:16px}
.sp-kpi a{display:flex;flex-direction:column;gap:2px;padding:14px 16px;border:1px solid var(--m-linie,#2a2a2f);border-radius:6px;text-decoration:none;color:inherit;background:var(--m-f2,#1a1a1d)}
.sp-kpi b{font-size:30px;font-weight:800;line-height:1.1}.sp-kpi span{font-size:12.5px;color:var(--m-grau,#9a9893);text-transform:uppercase;letter-spacing:.06em}
.sb{padding:16px 18px;margin-bottom:14px;border:1px solid var(--m-linie,#2a2a2f);border-left:2px solid var(--m-warn,#e0a63a);border-radius:6px;background:var(--m-f2,#1a1a1d)}
.sb-kopf{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px}.sb-kopf b{font-size:17px}
.sb-daten{margin:0 0 12px}.sb-daten th{width:190px}.sb-angabe{font-size:15px;color:#fff}
.sb textarea{min-height:60px}.sb-storno{margin-top:12px}.sb-storno summary{cursor:pointer;color:var(--m-grau,#9a9893);font-size:13.5px}
.sb-haken{display:flex;gap:8px;align-items:center;margin:4px 0 10px;font-size:13.5px}.sb-haken input{width:auto;margin:0}
.sb-evc{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 14px}
.sp-liste{display:flex;flex-direction:column;gap:8px;margin-bottom:16px}
.sp-zeile{border:1px solid var(--m-linie,#2a2a2f);border-radius:6px;background:var(--m-f2,#1a1a1d)}
.sp-zeile summary{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:12px 16px;cursor:pointer;list-style:none}
.sp-zeile summary::-webkit-details-marker{display:none}.sp-preis{font-weight:700;margin-left:auto}
.sp-pfeil{font-size:12.5px;color:var(--m-grau,#9a9893)}.sp-zeile[open] .sp-pfeil{color:var(--m-rot,#e3231b)}
.sp-inhalt{padding:4px 16px 16px}.sp-neu summary{list-style:none;display:inline-flex}.sp-neu summary::-webkit-details-marker{display:none}
.sp-neu[open] summary{margin-bottom:12px}
.sp-raster{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px 14px}.sp-raster label{display:flex;flex-direction:column;gap:4px;font-size:13.5px}
.sp-raster input,.sp-raster select,.sp-raster textarea{margin:0}.sp-breit{grid-column:1/-1}
.sp-haken{display:flex;flex-wrap:wrap;gap:18px;margin:12px 0}.sp-haken label{display:flex;gap:8px;align-items:center;font-size:14px;cursor:pointer}
.sp-haken input{width:auto;margin:0}.sp-aktionen{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;padding-top:12px;border-top:1px solid var(--m-linie,#2a2a2f)}
@media (max-width:700px){.sp-raster{grid-template-columns:1fr}.sp-kpi{grid-template-columns:1fr 1fr 1fr}.sp-kpi b{font-size:24px}.sb-daten th{width:auto}}
</style>
<script>document.querySelectorAll('.sb-kopieren').forEach(function(k){k.addEventListener('click',function(){
navigator.clipboard&&navigator.clipboard.writeText(k.dataset.text).then(function(){k.textContent='Kopiert ✓';setTimeout(function(){k.textContent='Kopieren';},1800);});});});</script>
{% endblock %}""",

"rundmail.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Rundmail an alle Kunden</h1>
<p class="leise" style="margin-top:-8px">Geht an <b>{{ anzahl }}</b> Kundenkonto/Kundenkonten (gesperrte nicht). Jeder bekommt die E-Mail einzeln –
niemand sieht die Adressen der anderen. Sie sieht aus wie die automatischen E-Mails von OneClick; Gruß und Firmenname kommen automatisch dazu.</p>
{% if not mail_bereit %}<div class="meldung">Der E-Mail-Versand ist noch nicht eingerichtet. Trag ihn zuerst unter
<a href="{{ url_for('einstellungen') }}">Einstellungen → E-Mail-Versand</a> ein.</div>{% endif %}
{% if lauf.start %}<div class="rm-stand" id="stand" data-laeuft="{{ 1 if lauf.laeuft else 0 }}">
<div class="rm-stand-kopf"><b id="rm-titel">{% if lauf.laeuft %}Wird verschickt …{% elif lauf.abgebrochen %}Abgebrochen{% else %}Fertig verschickt{% endif %}</b>
<span class="leise">„{{ lauf.betreff }}“</span></div>
<div class="rm-balken"><i id="rm-balken" style="width:{{ (100 * ((lauf.gesendet or 0) + (lauf.anzahl_fehler or 0)) / (lauf.gesamt or 1))|round|int }}%"></i></div>
<p class="leise" id="rm-zahl"><b>{{ lauf.gesendet or 0 }}</b> von {{ lauf.gesamt }} verschickt{% if lauf.anzahl_fehler %} · {{ lauf.anzahl_fehler }} nicht zustellbar{% endif %}</p>
<ul class="rm-fehler" id="rm-fehler">{% for x in lauf.fehler or [] %}<li>{{ x }}</li>{% endfor %}</ul>
{% if lauf.abgebrochen %}<p class="leise">Die ersten E-Mails gingen nicht raus – bitte unter Einstellungen den E-Mail-Versand prüfen (Testmail).</p>{% endif %}
</div>{% endif %}
</div>

<form method="post" class="rm-raster" id="rm-form" autocomplete="off">
<input type="hidden" name="csrf" value="{{ session.csrf }}">
<div class="karte rm-links"><h2>E-Mail schreiben</h2>
<div class="rm-vorlagen"><span class="leise">Vorlage:</span>
<button type="button" class="btn grau klein" data-vorlage="support_aus">Support fällt heute aus</button>
<button type="button" class="btn grau klein" data-vorlage="support_da">Support wieder da</button>
<button type="button" class="btn grau klein" data-vorlage="wartung">Wartung</button></div>
<label class="feld" for="rm-betreff">Betreff *</label>
<input type="text" id="rm-betreff" name="betreff" value="{{ f.betreff }}" maxlength="150" placeholder="z. B. Support heute nicht erreichbar">
<label class="feld" for="rm-titel-feld">Überschrift in der E-Mail <span class="leise">(leer = Betreff)</span></label>
<input type="text" id="rm-titel-feld" name="titel" value="{{ f.titel }}" maxlength="150" placeholder="z. B. Heute kein Support">
<label class="feld" for="rm-text">Text * <span class="leise">(Leerzeile = neuer Absatz)</span></label>
<textarea id="rm-text" name="text" rows="10" maxlength="5000" placeholder="Hallo, …">{{ f.text }}</textarea>
<label class="feld" for="rm-box">Hervorgehobener Hinweis <span class="leise">(optional, steht im Kasten)</span></label>
<input type="text" id="rm-box" name="box" value="{{ f.box }}" maxlength="200" placeholder="z. B. Support am Freitag geschlossen">
<input type="text" name="box_unter" value="{{ f.box_unter }}" maxlength="200" placeholder="Zeile darunter (optional), z. B. Ab morgen sind wir wieder da." aria-label="Zeile unter dem Hinweis">
<p class="leise" style="font-size:12.5px;margin:4px 0 0">Nur für Infos rund um OneClick (z. B. Support, Wartung, Änderungen). Für Werbung brauchst du die Einwilligung der Kunden.</p>

<h2 style="margin-top:22px">1. Testmail an dich</h2>
<div class="rm-zeile"><input type="email" name="test_an" value="{{ test_an }}" maxlength="254" placeholder="deine@adresse.de" aria-label="Testmail an">
<button class="btn grau" name="aktion" value="test">Testmail senden</button></div>

<h2 style="margin-top:22px">2. An alle senden</h2>
<label class="rm-check"><input type="checkbox" name="bestaetigt" value="1"> <span>Ja, diese E-Mail soll an alle <b>{{ anzahl }}</b> Kunden gehen.</span></label>
<button class="btn" name="aktion" value="senden" id="rm-senden" {{ 'disabled' if lauf.laeuft or not anzahl }}
  onclick="return confirm('Rundmail jetzt an alle {{ anzahl }} Kunden schicken? Das lässt sich nicht zurückholen.')">An alle {{ anzahl }} Kunden senden</button>
</div>
<div class="karte rm-rechts"><h2>Vorschau</h2>
<p class="leise" style="margin-top:-6px;font-size:13px">So sieht die E-Mail beim Kunden aus (aktualisiert sich beim Schreiben).</p>
<iframe id="rm-vorschau" title="Vorschau der E-Mail" sandbox></iframe></div>
</form>

{% if verlauf %}<div class="karte"><h2>Zuletzt verschickt</h2><div class="tabelle"><table><tr><th>Datum</th><th>Betreff</th><th>Verschickt</th><th>Nicht zustellbar</th></tr>
{% for v in verlauf %}<tr><td>{{ (v.start or '')[8:10] }}.{{ (v.start or '')[5:7] }}.{{ (v.start or '')[:4] }} {{ (v.start or '')[11:16] }}</td><td>{{ v.betreff }}</td>
<td>{{ v.gesendet }} von {{ v.gesamt }}{% if v.abgebrochen %} <span class="status s-ABGELEHNT">abgebrochen</span>{% endif %}</td><td>{{ v.anzahl_fehler or 0 }}</td></tr>{% endfor %}</table></div></div>{% endif %}

<style>
.rm-raster{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:22px;align-items:start}
.rm-raster>.karte{margin-bottom:22px}
.rm-rechts{position:sticky;top:16px}
#rm-vorschau{display:block;width:100%;height:clamp(520px,72vh,820px);border:1px solid var(--m-linie,#2a2a2f);border-radius:4px;background:#efeeeb}
.rm-vorlagen{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 16px}
.rm-zeile{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.rm-zeile input{flex:1;min-width:200px;margin:0!important}
.rm-check{display:flex;gap:10px;align-items:flex-start;margin:0 0 12px;cursor:pointer}.rm-check input{margin-top:2px;flex:none}
.rm-stand{margin-top:16px;padding:14px 16px;border:1px solid var(--m-linie,#2a2a2f);border-left:2px solid var(--m-rot,#e3231b);border-radius:4px}
.rm-stand-kopf{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;margin-bottom:10px}
.rm-balken{height:4px;background:var(--m-linie,#2a2a2f);overflow:hidden}.rm-balken i{display:block;height:100%;background:var(--m-rot,#e3231b);transition:width .4s}
#rm-zahl{margin:8px 0 0}.rm-fehler{margin:6px 0 0;padding-left:18px;font-size:12.5px;color:#ff6a5f}.rm-fehler:empty{display:none}
@media (max-width:1100px){.rm-raster{grid-template-columns:minmax(0,1fr)}.rm-rechts{position:static}#rm-vorschau{height:560px}}
</style>
<script>
(function(){
  var form=document.getElementById('rm-form'), rahmen=document.getElementById('rm-vorschau'), warte=null;
  var heute={{ heute|tojson }};
  var vorlagen={
    support_aus:{betreff:'Support heute nicht erreichbar', titel:'Heute kein Support', box:'Support am '+heute+' nicht erreichbar',
      box_unter:'Ab morgen sind wir wieder wie gewohnt für dich da.',
      text:`Hallo,

heute ist unser Support leider nicht erreichbar. Tickets und Nachrichten, die heute eingehen, beantworten wir ab morgen so schnell wie möglich.

OneClick Solutions läuft ganz normal weiter: Files aus dem Archiv kannst du wie gewohnt laden, bezahlen und sofort herunterladen.

Danke für dein Verständnis!`},
    support_da:{betreff:'Support wieder erreichbar', titel:'Wir sind wieder da', box:'Support wieder erreichbar', box_unter:'',
      text:`Hallo,

unser Support ist ab sofort wieder für dich da. Offene Tickets beantworten wir jetzt der Reihe nach.

Danke für deine Geduld!`},
    wartung:{betreff:'Kurze Wartung bei OneClick Solutions', titel:'Kurze Wartung', box:'Wartung am '+heute, box_unter:'Uhrzeit: von … bis … Uhr',
      text:`Hallo,

wir machen OneClick Solutions noch besser und führen dafür eine kurze Wartung durch. In dieser Zeit ist die Seite kurz nicht erreichbar.

Danach geht alles wie gewohnt weiter – deine Aufträge und Tickets bleiben natürlich erhalten.

Danke für dein Verständnis!`}
  };
  function vorschau(){
    var d=new FormData(form); d.set('aktion','vorschau');
    fetch(form.action||location.pathname,{method:'POST',body:d,credentials:'same-origin'}).then(function(r){return r.ok?r.text():''})
      .then(function(h){if(h)rahmen.srcdoc=h;}).catch(function(){});
  }
  function spaeter(){clearTimeout(warte);warte=setTimeout(vorschau,350);}
  form.addEventListener('input',spaeter);
  document.querySelectorAll('[data-vorlage]').forEach(function(k){k.addEventListener('click',function(){
    var v=vorlagen[k.dataset.vorlage];
    if((form.betreff.value||form.text.value)&&!confirm('Vorlage einsetzen? Dein bisheriger Text wird ersetzt.'))return;
    ['betreff','titel','text','box','box_unter'].forEach(function(n){form[n].value=v[n];}); vorschau();});});
  vorschau();
  // Fortschritt beim Verschicken
  var stand=document.getElementById('stand');
  if(stand&&stand.dataset.laeuft==='1'){(function abfragen(){fetch('{{ url_for('admin_rundmail_stand') }}',{cache:'no-store',credentials:'same-origin'})
    .then(function(r){return r.json()}).then(function(s){
      var fertig=(s.gesendet||0)+(s.anzahl_fehler||0);
      document.getElementById('rm-balken').style.width=Math.round(100*fertig/(s.gesamt||1))+'%';
      document.getElementById('rm-zahl').innerHTML='<b>'+(s.gesendet||0)+'</b> von '+s.gesamt+' verschickt'+(s.anzahl_fehler?' · '+s.anzahl_fehler+' nicht zustellbar':'');
      var ul=document.getElementById('rm-fehler'); ul.innerHTML=''; (s.fehler||[]).forEach(function(x){var li=document.createElement('li');li.textContent=x;ul.appendChild(li);});
      if(s.laeuft) setTimeout(abfragen,1500); else location.reload();
    }).catch(function(){setTimeout(abfragen,3000);});})();}
})();
</script>
{% endblock %}
""",

"tickets.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Support-Tickets</h1>
<p class="leise" style="margin-top:-8px">Kunden schreiben über ihr Konto auf der Kundenseite. Deine Antwort sehen sie dort, und sie bekommen Bescheid.</p>
{% if tickets %}<div class="tabelle"><table><tr><th>Nr.</th><th>Kunde</th><th>Thema</th><th>Letzte Nachricht</th><th>Auftrag</th><th>Status</th><th></th></tr>
{% for t in tickets %}{% set n = t.nachrichten[-1] %}<tr><td><code>#{{ t.kurz }}</code></td><td>{{ konto_name(t.konto) if t.konto else '–' }}</td><td>{{ t.thema_text }}</td>
<td><span class="leise">{{ 'Kunde' if n.von == 'kunde' else 'Du' }}, {{ n.zeit[8:10] }}.{{ n.zeit[5:7] }}. {{ n.zeit[11:16] }}:</span> {{ n.text[:80] }}{{ '…' if n.text|length > 80 }}</td>
<td>{% if t.auftrag %}<a href="{{ url_for('auftrag_ansicht', aid=t.auftrag) }}">{{ t.datei or t.auftrag[:8] }}</a>{% else %}–{% endif %}</td>
<td><span class="status {{ {'OFFEN':'s-WARTET','BEANTWORTET':'s-FREIGEGEBEN','GESCHLOSSEN':'s-ENTWURF'}[t.status] }}">{{ t.status_text }}</span></td>
<td><a class="btn klein" href="{{ url_for('admin_ticket', tid=t.id) }}">Öffnen</a></td></tr>{% endfor %}</table></div>
{% else %}<p class="leise">Noch keine Tickets.</p>{% endif %}</div>
<script>
// Liste aktualisiert sich selbst, sobald ein Ticket oder eine Nachricht dazukommt
(function(){var alt=null;function pruefen(){fetch('{{ url_for('admin_tickets_stand') }}',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
  var neu=JSON.stringify(d.stand); if(alt!==null&&neu!==alt) location.reload(); alt=neu;}).catch(function(){});}
pruefen(); setInterval(pruefen,8000);})();
</script>
{% endblock %}""",

"ticket.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><p style="margin:0 0 6px"><a href="{{ url_for('admin_tickets') }}">← Alle Tickets</a></p>
<h1>Ticket #{{ t.kurz }} · {{ t.thema_text }}</h1>
<p class="leise" style="margin-top:-8px">Status: <span class="status {{ {'OFFEN':'s-WARTET','BEANTWORTET':'s-FREIGEGEBEN','GESCHLOSSEN':'s-ENTWURF'}[t.status] }}">{{ t.status_text }}</span>
{% if t.konto %} · Kunde: <a href="{{ url_for('admin_kunden') }}#k-{{ t.konto }}"><b>{{ konto_name(t.konto) }}</b></a>{% endif %}
{% if t.kontakt %} · Kontakt: {{ t.kontakt }}{% endif %}
{% if auftrag %} · Auftrag: <a href="{{ url_for('auftrag_ansicht', aid=auftrag.id) }}">{{ auftrag.datei }}</a> ({{ auftrag.option or '–' }}, ECU {{ ecu_text(auftrag) }}, #{{ auftrag.id[:8] }}){% endif %}</p>
<div class="verlauf" id="verlauf" data-anzahl="{{ t.nachrichten|length }}">{% for n in t.nachrichten %}<div class="nachricht {{ n.von }}"><span class="leise">{{ 'Kunde' if n.von == 'kunde' else 'Du' }} · {{ n.zeit[8:10] }}.{{ n.zeit[5:7] }}.{{ n.zeit[:4] }} {{ n.zeit[11:16] }}</span>
<div>{{ n.text }}</div>{% if n.datei %}<a class="anhang" href="{{ download_url('admin_ticket_datei', tid=t.id, fid=n.datei.id) }}">📎 {{ n.datei.name }} · {{ [1, (n.datei.groesse / 1024)|round|int]|max }} KB</a>{% endif %}</div>{% endfor %}</div>
<form method="post" enctype="multipart/form-data" id="antwort-form" style="margin-top:18px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="antworten">
<label class="feld">Antwort an den Kunden</label><textarea name="text" id="antwort-text"></textarea>
<label class="drop" id="anhang-drop" style="padding:22px 18px;margin-bottom:14px"><input type="file" name="datei" id="anhang-datei">
<div id="anhang-text"><b>Neues File hierher ziehen</b><br>oder klicken – der Kunde lädt es direkt im Chat herunter</div></label>
<button class="btn">Antwort senden</button></form>
<form method="post" class="inline" style="display:block;margin-top:12px"><input type="hidden" name="csrf" value="{{ session.csrf }}">
{% if t.status == 'GESCHLOSSEN' %}<input type="hidden" name="aktion" value="oeffnen"><button class="btn grau">Wieder öffnen</button>
{% else %}<input type="hidden" name="aktion" value="schliessen"><button class="btn grau">Ticket schließen</button>{% endif %}</form>
</div>
<script>
// Neue Nachrichten automatisch nachladen (alle 5 s), ohne die angefangene Antwort zu verlieren
(function(){
  var v=document.getElementById('verlauf'), url='{{ url_for('admin_ticket_daten', tid=t.id) }}';
  function zeit(z){return z.slice(8,10)+'.'+z.slice(5,7)+'.'+z.slice(0,4)+' '+z.slice(11,16);}
  function holen(){
    if(document.hidden) return;
    fetch(url,{cache:'no-store'}).then(function(r){return r.ok?r.json():null}).then(function(t){
      if(!t||t.nachrichten.length<=+v.dataset.anzahl) return;
      t.nachrichten.slice(+v.dataset.anzahl).forEach(function(n){
        var d=document.createElement('div'); d.className='nachricht '+n.von+' neu';
        var k=document.createElement('span'); k.className='leise'; k.textContent=(n.von==='kunde'?'Kunde':'Du')+' · '+zeit(n.zeit);
        var x=document.createElement('div'); x.textContent=n.text; d.appendChild(k); d.appendChild(x);
        if(n.datei){var a=document.createElement('a'); a.className='anhang'; a.href=url.replace(/[/]daten$/,'/datei/'+n.datei.id); a.textContent='📎 '+n.datei.name; d.appendChild(a);}
        v.appendChild(d);
      });
      v.dataset.anzahl=t.nachrichten.length;
      var st=document.querySelector('.status'); if(st&&t.status==='OFFEN'){st.textContent='Offen';st.className='status s-WARTET';}
      if(window.pywebview&&pywebview.api&&pywebview.api.melden) pywebview.api.melden('Neue Nachricht im Ticket #'+t.kurz,'Der Kunde hat geantwortet.');
      else if(window.Notification&&Notification.permission==='granted'&&document.visibilityState!=='visible') new Notification('Neue Nachricht im Ticket #'+t.kurz);
    }).catch(function(){});
  }
  setInterval(holen,5000);
})();
</script>
<script>
// Datei hineinziehen: ganzes Antwort-Feld ist Ablage; Name wird angezeigt
(function(){
  var f=document.getElementById('antwort-form'), inp=document.getElementById('anhang-datei'), feld=document.getElementById('anhang-drop'), txt=document.getElementById('anhang-text');
  function zeigen(){ if(inp.files.length){ var d=inp.files[0]; txt.innerHTML='<b></b><br>wird mit der Antwort gesendet · '+Math.round(d.size/1024)+' KB'; txt.querySelector('b').textContent='📎 '+d.name; feld.classList.add('aktiv'); } }
  inp.addEventListener('change',zeigen);
  ['dragenter','dragover'].forEach(function(e){f.addEventListener(e,function(ev){ev.preventDefault();feld.classList.add('aktiv');});});
  f.addEventListener('dragleave',function(ev){if(!f.contains(ev.relatedTarget))feld.classList.remove('aktiv');});
  f.addEventListener('drop',function(ev){ev.preventDefault(); if(ev.dataTransfer.files.length){inp.files=ev.dataTransfer.files; zeigen();}});
  f.addEventListener('submit',function(ev){ if(!document.getElementById('antwort-text').value.trim()&&!inp.files.length){ev.preventDefault();alert('Bitte eine Antwort eintippen oder eine Datei anhängen.');}});
})();
</script>
<style>.nachricht.neu{animation:neu 1.4s ease-out}
.nachricht .anhang{display:inline-block;margin-top:8px;padding:6px 12px;border-radius:8px;background:rgba(47,123,255,.18);border:1px solid rgba(47,123,255,.45);text-decoration:none;font-weight:600}@keyframes neu{from{box-shadow:0 0 0 2px #2f7bff}}
.verlauf{display:flex;flex-direction:column;gap:10px;margin-top:16px}.nachricht{max-width:78%;padding:10px 14px;border-radius:10px;background:var(--glas2);border:1px solid var(--rand)}
.nachricht div{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:4px}.nachricht.admin{align-self:flex-end;background:rgba(47,123,255,.14);border-color:rgba(47,123,255,.4)}</style>
{% endblock %}""",

"sortieren.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Sortieren</h1>
<p class="leise" style="margin-top:-6px">Ähnliche Files (gleiche Größe, weitgehend gleicher Inhalt) sind schon zu Gruppen zusammengefasst –
meist ein Fahrzeug pro Gruppe. Wähle pro Datei, was sie ist, gib dem Fahrzeug einen Namen und übernimm es ins Archiv.
„Abweichung“ zeigt, wie viel sich eine Datei vom vorgeschlagenen Original unterscheidet (Tuning-Files meist unter 20 %, fremde Files fast 100 %).</p>
{% if ausgeblendet %}<p class="meldung" style="margin:0 0 14px">{{ ausgeblendet }} Datei(en) mit Abschaltung der Abgasreinigung im Namen
(DPF, AdBlue, EGR, NOx, Lambda …) sind ausgeblendet – sie werden nicht übernommen und liegen nur noch auf dem Server.
<form method="post" action="{{ url_for('abgas_loeschen') }}" class="inline" onsubmit="return confirm('Diese ausgeblendeten Dateien endgültig löschen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn grau klein" style="margin-left:6px">Endgültig löschen</button></form></p>{% endif %}
{% if not stapel %}<p>Gerade gibt es nichts zu sortieren. Neue Dateien kommen über Archiv → ZIP-Import.</p>
{% else %}<form method="post" action="{{ url_for('sortieren_automatisch') }}" style="margin-top:14px"
 onsubmit="var b=this.querySelector('button');b.textContent='Läuft … (bei vielen Dateien bis zu ein paar Minuten)';b.disabled=true">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn gruen">Automatisch zuordnen</button></form>
<p class="hinweis">Übernimmt alle Gruppen, bei denen nichts geraten werden muss: Original schon im Archiv, „ori“ im Namen oder eindeutig
am Inhalt erkennbar – und die Lösung steht im Dateinamen (z. B. stage1, pops, vmax, eigene Lösungen). Dateien, die schon im Archiv sind,
werden aufgeräumt. Alles andere bleibt hier stehen, mit dem Grund dazu.</p>{% endif %}</div>
{% for s in stapel %}
<div class="karte" style="padding-bottom:12px"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
<h2 style="margin:0">{{ s.quelle }} <span class="leise" style="font-weight:400;font-size:14px">· {{ s.zeit[:16].replace('T', ' ') }} · {{ s.sichtbar }} Dateien in {{ s.gruppen|length }} Gruppen</span></h2>
<form method="post" action="{{ url_for('stapel_verwerfen', sid=s.id) }}" class="inline" onsubmit="return confirm('Alle Dateien dieses Stapels löschen?')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><button class="btn grau klein">Ganzen Stapel verwerfen</button></form></div></div>
{% for g in s.gruppen %}
<div class="karte" id="g-{{ s.id }}-{{ g.id }}">
<form method="post" action="{{ url_for('sortieren_gruppe', sid=s.id, gid=g.id) }}">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="uebernehmen">
<h2>Gruppe {{ g.id }} {% if g.auto.startswith('kann') %}<span class="status s-FREIGEGEBEN" style="font-size:12px;vertical-align:3px">automatisch möglich</span>
{% else %}<span class="status s-WARTET" style="font-size:12px;vertical-align:3px" title="Warum nicht automatisch">{{ g.auto }}</span>{% endif %}
<span class="leise" style="font-weight:400;font-size:14px">· {{ g.dateien|rejectattr('abgas')|list|length }} Datei(en) · {{ (g.groesse / 1024)|round|int }} KB · ECU {{ g.ecu }} · Software {{ g.software }}</span></h2>
{% if g.archiv %}<p class="meldung" style="margin-top:0">Passt zum Archiv-Eintrag <b>{{ g.archiv }}</b>. Ohne eigenes Original in der Gruppe
werden die Tuning-Files dort ergänzt.</p>{% endif %}
<label class="feld">Name, wenn kein Original in der Gruppe ist (dann werden die Tuning-Files bei diesem Archiv-Eintrag ergänzt)</label>
<input type="text" name="name" value="{{ g.name }}" list="archivnamen" autocomplete="off">
<p class="hinweis" style="margin-top:-4px">Pro Datei auswählen, was sie ist – <b>auch mehreres</b> (z. B. Stage 1 + Pops &amp; Bangs in einem File).
Sind es <b>mehrere Autos</b>: jedes Original als „Original“ markieren und benennen. Bei den Tuning-Files erscheint dann
„gehört zu“ – dort das richtige Original wählen (oder auf „automatisch“ lassen, dann nimmt die Seite das ähnlichste).</p>
<div class="tabelle"><table><tr><th>Datei</th><th>ECU / Software</th><th>Abweichung</th><th>Was ist das?</th><th>Gruppe</th></tr>
{% for d in g.dateien if not d.abgas %}<tr><td><a href="{{ download_url('sortieren_datei', sid=s.id, fid=d.id) }}" title="Zum Prüfen herunterladen">{{ d.name }}</a>
{% if d.bekannt %}<br><span class="status s-ENTWURF">schon im Archiv: {{ d.bekannt }}</span>{% endif %}
{% if d.abgas %}<br><span class="status s-ABGELEHNT">Abgasreinigung – wird nicht übernommen</span>{% endif %}</td>
<td class="leise">{{ d.ecu }}<br>{{ d.software }}</td>
<td>{% if d.abweichung is none %}{% if d.vorschlag == original %}<span class="status s-FREIGEGEBEN">Original?</span>{% else %}–{% endif %}{% else %}{{ d.abweichung|string|replace('.', ',') }} %{% endif %}</td>
<td>{% if d.abgas %}<input type="hidden" name="rolle_{{ d.id }}" value="ignorieren"><span class="leise">Ignoriert</span>
{% else %}<div class="rollen" data-feld="rolle_{{ d.id }}">
<input type="hidden" name="rolle_{{ d.id }}" value="{{ d.vorschlag }}">
<button type="button" class="chip ori" data-w="{{ original }}">Original</button>
{% for key, titel in archiv_optionen.items() %}<button type="button" class="chip" data-w="{{ key }}">{{ titel }}</button>{% endfor %}
<button type="button" class="chip weg" data-w="ignorieren">Ignorieren</button>
<input type="text" class="ori-name" name="name_{{ d.id }}" placeholder="Name dieses Fahrzeugs"
 value="{{ g.name if d.vorschlag == original else d.name_vorschlag }}" autocomplete="off" list="archivnamen">
<label class="zu-wahl">gehört zu <select name="zu_{{ d.id }}" class="zu" data-datei="{{ d.name }}"><option value="">automatisch (ähnlichstes Original)</option></select></label></div>{% endif %}</td>
<td><select name="ziel_{{ d.id }}" class="ziel" title="In eine andere Gruppe verschieben">
{% for g2 in s.gruppen %}<option value="{{ g2.id }}" {{ 'selected' if g2.id == g.id }}>{{ g2.id }}</option>{% endfor %}<option value="neu">neue Gruppe</option></select></td></tr>
{% endfor %}</table></div>
<div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:16px">
<button class="btn">Ins Archiv übernehmen</button>
<button class="btn grau" name="aktion" value="verwerfen" onclick="return confirm('Diese Gruppe löschen? Die Dateien werden nicht übernommen.')">Gruppe verwerfen</button></div>
</form></div>
{% endfor %}{% endfor %}
<datalist id="archivnamen">{% for n in archiv_namen %}<option value="{{ n }}">{% endfor %}</datalist>
<style>select{font:inherit;color:var(--text);background:rgba(255,255,255,.06);border:1px solid var(--rand);border-radius:10px;padding:8px 10px;max-width:100%}
select option{background:#1c1c1e}
.rollen{display:flex;flex-wrap:wrap;gap:6px;max-width:520px}
.rollen .chip{font:inherit;font-size:12.5px;font-weight:600;padding:5px 11px;border-radius:99px;cursor:pointer;color:var(--leise);
background:rgba(255,255,255,.05);border:1px solid var(--rand2);transition:all .15s}
.rollen .chip:hover{color:var(--text);border-color:var(--leise)}
.rollen .chip.an{color:#fff;background:var(--verlauf);border-color:transparent}
.rollen .chip.ori.an{background:linear-gradient(135deg,#30d158,#0fb5a3)}
.rollen .chip.weg.an{background:#48484a}
.rollen .ori-name{display:none;margin:4px 0 0;flex-basis:100%;padding:8px 12px;font-size:14px}
.rollen.ist-ori .ori-name{display:block}
.rollen .zu-wahl{display:none;flex-basis:100%;margin-top:4px;font-size:13px;color:var(--leise);align-items:center;gap:8px}
.rollen.zeige-zu .zu-wahl{display:flex}
.rollen .zu-wahl select{flex:1;min-width:0;font-size:13px;padding:6px 8px}
td:has(.rollen){white-space:normal}</style>
<script>
// Gruppe aendern = sofort verschieben
document.querySelectorAll('select.ziel').forEach(function(s){s.addEventListener('change',function(){
  var f=s.form; f.querySelector('input[name=aktion]').value='verschieben'; f.submit();});});
// Auswahl pro Datei: Original ODER Ignorieren ODER eine/mehrere Loesungen (z. B. Stage 1 + Pops & Bangs)
document.querySelectorAll('.rollen').forEach(function(box){
  var feld=box.querySelector('input[type=hidden]'), chips=box.querySelectorAll('.chip');
  function malen(){
    var werte=feld.value?feld.value.split(','):[];
    chips.forEach(function(c){c.classList.toggle('an',werte.indexOf(c.dataset.w)>=0);});
    box.classList.toggle('ist-ori',werte[0]==='{{ original }}');
  }
  chips.forEach(function(c){c.addEventListener('click',function(){
    var w=c.dataset.w, werte=feld.value?feld.value.split(','):[];
    if(w==='{{ original }}'||w==='ignorieren') werte=(werte.length===1&&werte[0]===w)?[]:[w];
    else{
      werte=werte.filter(function(x){return x!=='{{ original }}'&&x!=='ignorieren';});
      var i=werte.indexOf(w); if(i>=0) werte.splice(i,1); else werte.push(w);
    }
    feld.value=werte.join(','); malen(); zuAuffrischen(box.closest('form'));
  });});
  malen();
});
// "gehört zu": bei 2+ Originalen in einer Gruppe kann jedes Tuning-File seinem Original zugewiesen werden
function zuAuffrischen(form){
  var boxen=[].slice.call(form.querySelectorAll('.rollen'));
  var oris=boxen.filter(function(b){return b.classList.contains('ist-ori');}).map(function(b){
    var fid=b.dataset.feld.slice(6), n=b.querySelector('.ori-name');
    return {fid:fid, name:(n&&n.value)||fid};});
  boxen.forEach(function(b){
    var feld=b.querySelector('input[type=hidden]'), sel=b.querySelector('select.zu');
    if(!sel) return;
    var tuning=feld.value && feld.value!=='{{ original }}' && feld.value!=='ignorieren';
    b.classList.toggle('zeige-zu', tuning && oris.length>=2);
    var alt=sel.value; sel.length=1;
    oris.forEach(function(o){var op=document.createElement('option');op.value=o.fid;op.textContent=o.name;sel.appendChild(op);});
    sel.value=oris.some(function(o){return o.fid===alt;})?alt:'';
  });
}
document.querySelectorAll('form[action*="/admin/sortieren/"]').forEach(function(f){
  if(!f.querySelector('.rollen')) return;
  zuAuffrischen(f);
  f.querySelectorAll('.ori-name').forEach(function(i){i.addEventListener('input',function(){zuAuffrischen(f);});});
});
</script>
{% endblock %}""",

"einstellungen.html": """{% extends "basis.html" %}{% block inhalt %}
<div class="karte"><h1>Einstellungen</h1>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="speichern">
<label class="feld">Firmenname (oben links im Admin-Bereich und im Browser-Tab)</label>
<input type="text" name="firmenname" value="{{ cfg.firmenname or '' }}" placeholder="OneClick Solutions">
<label class="feld">Adresse der Seite (hierhin schickt Stripe die Kunden nach dem Bezahlen zurück; steht auch in den E-Mails an Kunden)</label>
<input type="text" name="basis_url" value="{{ cfg.basis_url or '' }}" placeholder="https://files.deine-firma.de">
<label class="feld">Telegram-Bot-Token (von @BotFather)</label>
<input type="password" name="telegram_token" value="{{ cfg.telegram_token or '' }}" placeholder="123456789:ABC…" autocomplete="off">
<label class="feld">Telegram-Chat-ID</label>
<input type="text" name="telegram_chat_id" value="{{ cfg.telegram_chat_id or '' }}" placeholder="wird unten automatisch gefunden">
<label class="feld">WhatsApp-Nummer für den Knopf „Fragen? Per WhatsApp schreiben“ auf der Infoseite (mit Ländervorwahl, z. B. 4915568540674; leer = Knopf aus). Auf der Kundenseite läuft der Support über Tickets.</label>
<input type="text" name="support_whatsapp" inputmode="numeric" value="{{ cfg.get('support_whatsapp', standard_whatsapp) }}" placeholder="4915568540674">
<label class="feld">Erledigte Kundenaufträge automatisch löschen nach … Tagen (0 = nie). Das Archiv bleibt immer erhalten.</label>
<input type="number" name="aufbewahrung_tage" min="0" value="{{ cfg.get('aufbewahrung_tage', 90) }}">
<label style="display:flex;gap:10px;align-items:flex-start;margin:4px 0 16px;cursor:pointer">
<input type="checkbox" name="nur_identisch" value="1" {{ 'checked' if cfg.nur_identisch }} style="margin-top:4px">
<span><b>Nur komplett identische Originale</b><br><span class="leise" style="font-size:13px">Aus: Treffer auch, wenn das File an allen Stellen,
die euer Tuning ändert, exakt gleich ist (z. B. andere Fahrgestellnummer). An: nur wenn das ganze File Byte für Byte gleich ist.</span></span></label>
<div class="hinweis" style="margin:4px 0 12px"><b>Rechtstexte:</b> Feld leer lassen = mitgelieferter Standardtext (passt zu dieser Seite
und wird bei Updates aktuell gehalten). Nur ausfüllen, wenn du einen eigenen Text (z. B. vom Anwalt) verwenden willst.
Ansehen: {% for art, titel in rechtliches.items() %}<a href="{{ url_for(art) }}" target="_blank">{{ titel }}</a>{{ ' · ' if not loop.last }}{% endfor %}</div>
<label class="feld">Impressum</label>
<textarea name="impressum" placeholder="leer = Standardtext">{{ cfg.impressum or '' }}</textarea>
<label class="feld">Datenschutzerklärung</label>
<textarea name="datenschutz" placeholder="leer = Standardtext">{{ cfg.datenschutz or '' }}</textarea>
<label class="feld">AGB</label>
<textarea name="agb" placeholder="leer = Standardtext">{{ cfg.agb or '' }}</textarea>
<label class="feld">Widerrufsbelehrung (mit Muster-Widerrufsformular)</label>
<textarea name="widerruf" placeholder="leer = Standardtext">{{ cfg.widerruf or '' }}</textarea>
<label class="feld">Hinweise zu Einsatz und Haftung</label>
<textarea name="haftung" placeholder="leer = Standardtext">{{ cfg.haftung or '' }}</textarea>
<button class="btn">Speichern</button></form></div>

<div class="karte" id="stripe"><h2>Bezahlen mit Stripe</h2>
<p class="leise" style="margin-top:-6px">Status: {% if cfg.stripe_key %}<span class="status s-FREIGEGEBEN">aktiv{{ ' – Testmodus' if '_test_' in cfg.stripe_key }}</span>
{% else %}<span class="status s-ENTWURF">aus</span> – ohne Schlüssel können Kunden nach der Freigabe kostenlos herunterladen{% endif %}</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="stripe">
<label class="feld">Geheimer Schlüssel (Stripe → Entwickler → API-Schlüssel, fängt mit sk_live_ an; zum Ausprobieren sk_test_)</label>
<input type="password" name="stripe_key" autocomplete="off" placeholder="{{ 'gespeichert ✓ – leer lassen zum Behalten' if cfg.stripe_key else 'sk_live_…' }}">
<label class="feld">Webhook-Geheimnis (whsec_…, siehe Schritt 2)</label>
<input type="password" name="stripe_webhook_secret" autocomplete="off" placeholder="{{ 'gespeichert ✓ – leer lassen zum Behalten' if cfg.stripe_webhook_secret else 'whsec_…' }}">
<button class="btn">Speichern</button></form>
<ol style="margin-top:18px">
<li>In Stripe: <b>Entwickler → API-Schlüssel</b> → „Geheimer Schlüssel“ kopieren und oben eintragen.</li>
<li>In Stripe: <b>Entwickler → Webhooks → Endpunkt hinzufügen</b>: URL <code>{{ (cfg.basis_url or 'https://deine-seite.de').rstrip('/') }}/stripe/webhook</code>,
Ereignisse <code>checkout.session.completed</code> und <code>checkout.session.async_payment_succeeded</code> → „Signaturgeheimnis“ (whsec_…) oben eintragen.</li>
<li>Unter <b>Einstellungen → Zahlungsmethoden</b> in Stripe auswählen, was Kunden nutzen dürfen (Karte, Apple Pay, PayPal, Klarna …).</li>
<li>Unter Archiv → <b>Preise</b> die Preise eintragen.</li>
</ol>
<form method="post" class="inline"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="stripe_test">
<button class="btn gruen">Stripe testen</button></form>
{% if cfg.stripe_key %}<form method="post" class="inline" onsubmit="return confirm('Stripe wirklich entfernen? Danach ist Bezahlen aus.')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="stripe_aus">
<button class="btn grau">Stripe entfernen</button></form>{% endif %}
<div class="hinweis">Die Schlüssel werden nur hier auf deinem Server gespeichert und nicht angezeigt. Bitte nirgendwo sonst weitergeben.
Ablauf: Kunde bestellt → du gibst frei → Kunde bezahlt bei Stripe → Download wird automatisch freigeschaltet. Stripe schickt dem Kunden eine Rechnung per E-Mail.</div></div>

<div class="karte" id="evc"><h2>WinOLS-Credits automatisch buchen (EVC)</h2>
<p class="leise" style="margin-top:-6px">Status: {% if cfg.evc_apiid and cfg.evc_nutzer and cfg.evc_passwort %}{% if cfg.evc_auto %}<span class="status s-FREIGEGEBEN">an</span> –
nach der Zahlung bucht der Server die Credits sofort über die EVC-Reseller-API{% else %}<span class="status s-ENTWURF">Zugang eingetragen, automatisch aus</span>{% endif %}
{% else %}<span class="status s-ENTWURF">aus</span> – du buchst die Credits von Hand bei EVC{% endif %}</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc">
<label class="feld">API-ID (steht in der EVC-API-Dokumentation unter „apiid“)</label>
<input type="password" name="evc_apiid" autocomplete="off" placeholder="{{ 'gespeichert ✓ – leer lassen zum Behalten' if cfg.evc_apiid else 'apiid aus der Dokumentation' }}">
<label class="feld">Deine EVC-Kontonummer (username)</label>
<input type="text" name="evc_nutzer" value="{{ cfg.evc_nutzer or '' }}" inputmode="numeric" autocomplete="off" placeholder="z. B. 123456" style="max-width:220px">
<label class="feld">API-Kennwort (nicht dein evc.de-Passwort)</label>
<input type="password" name="evc_passwort" autocomplete="off" placeholder="{{ 'gespeichert ✓ – leer lassen zum Behalten' if cfg.evc_passwort else 'API-Kennwort' }}">
<label style="display:flex;gap:10px;align-items:center;margin:14px 0;cursor:pointer"><input type="checkbox" name="evc_auto" value="1"{{ ' checked' if cfg.evc_auto }} style="width:auto;margin:0">
<span><b>Credits nach der Zahlung automatisch buchen</b></span></label>
<button class="btn">Speichern</button></form>
<form method="post" class="inline" style="margin-top:12px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_test">
<button class="btn gruen">Verbindung testen</button></form>
{% if cfg.evc_apiid or cfg.evc_passwort %}<form method="post" class="inline" onsubmit="return confirm('EVC-Zugang wirklich entfernen? Danach buchst du wieder von Hand.')">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="evc_aus">
<button class="btn grau">EVC-Zugang entfernen</button></form>{% endif %}
<div class="hinweis">Die Daten findest du bei evc.de → Konto → Reseller → <b>Webshop Integration (API)</b>. Das API-Kennwort wird nur hier
auf deinem Server gespeichert und nie angezeigt. Hast du es schon einmal irgendwo gezeigt (z. B. in einem Screenshot), erzeuge dort
ein neues und trag es hier ein. Der Test fragt nur den EVC-Testkunden 33333 ab und bucht nichts.
Ablauf: Kunde gibt seine WinOLS-Kundennummer ein → die Seite prüft sie bei EVC (neue Kunden bekommen von EVC einmal eine Bestätigungs-E-Mail)
→ Kunde bezahlt → die Credits werden sofort gebucht, der Kunde bekommt eine E-Mail. Klappt das Buchen nicht, bekommst du eine Telegram-Nachricht.</div></div>

<div class="karte" id="mail"><h2>E-Mails an Kunden</h2>
<p class="leise" style="margin-top:-6px">Status: {% if cfg.smtp_host and cfg.smtp_absender %}<span class="status s-FREIGEGEBEN">aktiv</span> – Absender {{ cfg.smtp_absender }}
{% else %}<span class="status s-ENTWURF">aus</span> – ohne Postfach gibt es kein „Passwort vergessen“ und keine Benachrichtigungen per E-Mail{% endif %}</p>
<p>Damit verschickt der Server: den <b>Code bei „Passwort vergessen“</b>, die Meldung <b>„Dein File ist fertig“</b> (bzw. abgelehnt)
und einen Hinweis, wenn du einem Kunden im Support <b>antwortest</b>.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="mail">
<label class="feld">Postausgangsserver (SMTP)</label>
<input type="text" name="smtp_host" value="{{ cfg.smtp_host or '' }}" placeholder="smtp.strato.de" autocomplete="off">
<label class="feld">Port</label>
<input type="text" name="smtp_port" value="{{ cfg.smtp_port or 465 }}" inputmode="numeric" style="max-width:120px">
<label class="feld">Absender-Adresse (so sehen Kunden die E-Mail)</label>
<input type="email" name="smtp_absender" value="{{ cfg.smtp_absender or '' }}" placeholder="z. B. info@deine-domain.de" autocomplete="off">
<label class="feld">Benutzername am Postfach (meist dieselbe Adresse – leer = Absender-Adresse)</label>
<input type="text" name="smtp_benutzer" value="{{ cfg.smtp_benutzer or '' }}" autocomplete="off">
<label class="feld">Passwort des Postfachs</label>
<input type="password" name="smtp_passwort" autocomplete="new-password" placeholder="{{ 'gespeichert ✓ – leer lassen zum Behalten' if cfg.smtp_passwort else 'Passwort' }}">
<button class="btn">Speichern</button></form>
<form method="post" style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-start;margin-top:14px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="mail_test">
<input type="email" name="test_an" placeholder="Test an (leer = an die Absender-Adresse)" style="flex:1;min-width:240px;margin:0">
<button class="btn gruen">Test-E-Mail senden</button></form>
{% if cfg.smtp_host %}<form method="post" class="inline" onsubmit="return confirm('E-Mail-Versand ausschalten?')"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="mail_aus">
<button class="btn grau">E-Mail-Versand ausschalten</button></form>{% endif %}
<div class="hinweis"><b>Empfohlen: ein E-Mail-Postfach bei STRATO</b> (Server in Deutschland, Vertrag zur Auftragsverarbeitung hast du schon):
Server <code>smtp.strato.de</code>, Port <code>465</code>, Benutzer = die E-Mail-Adresse, Passwort des Postfachs.<br>
<b>Gmail geht auch:</b> Server <code>smtp.gmail.com</code>, Port <code>587</code>. Statt deines normalen Passworts brauchst du ein
<b>App-Passwort</b> (Google-Konto → Sicherheit → Bestätigung in zwei Schritten → App-Passwörter). Dann verarbeitet Google die E-Mails (USA) –
das steht dann automatisch so in der Datenschutzerklärung.<br>Das Passwort wird nur hier auf deinem Server gespeichert und nie angezeigt.</div></div>

<div class="karte"><h2>Telegram einrichten</h2>
<ol>
<li>In Telegram <b>@BotFather</b> öffnen → <code>/newbot</code> → Namen vergeben → Token oben eintragen → Speichern.</li>
<li>Deinem neuen Bot in Telegram irgendetwas schreiben, z. B. „hallo“. (Für mehrere Leute: Bot in eine Gruppe holen und dort schreiben.)</li>
<li>Diese Seite neu laden. Der Chat erscheint hier, dann auf „Übernehmen“ klicken:</li>
</ol>
{% if chats %}{% for cid, name in chats.items() %}
<form method="post" class="inline"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="chat">
<input type="hidden" name="chat_id" value="{{ cid }}"><button class="btn grau klein">{{ name }} ({{ cid }}) übernehmen</button></form>
{% endfor %}{% else %}<p class="leise">Noch keine Nachricht an den Bot gesehen{{ '' if cfg.telegram_token else ' (erst Token eintragen)' }}.</p>{% endif %}
<form method="post" style="margin-top:16px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="test">
<button class="btn gruen">Telegram testen</button></form></div>

<div class="karte"><h2>Update</h2>
{% if version %}<p>Installiert: <b>{{ version.datum }}</b> <span class="leise">– {{ version.titel }} ({{ version.kurz }})</span></p>
{% if update_liste %}<div class="meldung"><b>{{ update_liste|length }} neue Änderung(en) verfügbar:</b>
<ul style="margin:6px 0 0;padding-left:20px">{% for datum, titel in update_liste %}<li>{{ titel }} <span class="leise">({{ datum }})</span></li>{% endfor %}</ul></div>
<form method="post" class="inline" onsubmit="this.querySelector('button').textContent='Wird installiert …';this.querySelector('button').disabled=true">
<input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="update">
<button class="btn gruen">Update installieren</button></form>
{% endif %}
<form method="post" class="inline"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="update_pruefen">
<button class="btn grau">Nach Updates suchen</button></form>
<div class="hinweis">Archiv, Aufträge und Einstellungen bleiben beim Update erhalten. Die Seite ist dabei ein paar Sekunden nicht erreichbar.</div>
<p class="leise" style="margin-top:10px">Homepage gh-mapping.de auf diesem Server: <b>{{ homepage_status.text }}</b>{% if homepage_status.zeit %} <span class="leise">(geprüft {{ homepage_status.zeit }})</span>{% endif %}</p>
{% else %}<p class="leise">Updates per Knopf gibt es nur auf dem Server (Installation über das Installations-Skript).</p>{% endif %}
</div>

<div class="karte" id="geraete"><h2>Angemeldet bleiben (Mac-App und iPhone)</h2>
<p>Die Mac-App „OneClick Admin“ bleibt nach dem Anmelden <b>30 Tage</b> angemeldet – kein Passwort und Code bei jedem Start.
Auf dem iPhone geht das auch: beim Anmelden „Auf diesem Gerät angemeldet bleiben“ anhaken.
„Abmelden“ beendet das sofort für dieses Gerät.</p>
<p class="leise">Gemerkte Geräte: <b>{{ geraete }}</b>. Passwort ändern oder Zwei-Faktor ausschalten meldet ebenfalls alle ab.</p>
<form method="post" class="inline"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="geraete_aus">
<button class="btn grau" onclick="return confirm('Alle gemerkten Geräte abmelden?')"{% if not geraete %} disabled{% endif %}>Alle Geräte abmelden</button></form></div>

<div class="karte" id="zfa"><h2>Zwei-Faktor-Anmeldung</h2>
{% if ersatz_anzeigen %}<div class="hinweis" style="border-color:#2fd35a"><b>Deine Ersatzcodes</b> – jeder funktioniert genau einmal, falls das Handy weg ist.
Jetzt aufschreiben oder ausdrucken, sie werden nicht nochmal angezeigt:
<div style="display:grid;grid-template-columns:repeat(4,max-content);gap:8px 22px;margin:10px 0;font:600 17px ui-monospace,monospace">
{% for c in ersatz_anzeigen %}<span>{{ c }}</span>{% endfor %}</div>
<button type="button" class="btn grau klein" onclick="window.print()">Drucken</button></div>{% endif %}
{% if zfa_aktiv %}
<p><span class="status s-FREIGEGEBEN">Aktiv</span> &nbsp;Beim Anmelden wird nach dem Passwort ein Code aus deiner Authenticator-App abgefragt.
<span class="leise">Noch {{ zfa_ersatz_rest }} Ersatzcode(s) übrig.</span></p>
<form method="post" style="max-width:420px;margin-top:12px"><input type="hidden" name="csrf" value="{{ session.csrf }}">
<input type="password" name="pw" placeholder="Passwort" autocomplete="current-password">
<input type="text" name="code" placeholder="Code aus der App (oder Ersatzcode)" inputmode="numeric" autocomplete="one-time-code">
<div style="display:flex;gap:10px;flex-wrap:wrap"><button class="btn grau" name="aktion" value="2fa_ersatz">Neue Ersatzcodes</button>
<button class="btn" name="aktion" value="2fa_aus" onclick="return confirm('Zwei-Faktor-Anmeldung wirklich ausschalten?')">Ausschalten</button></div></form>
{% elif zfa_neu %}
<p><b>1.</b> Authenticator-App öffnen (z. B. Google Authenticator, Microsoft Authenticator) → „+“ → QR-Code scannen:</p>
{% if zfa_qr %}<div style="background:#fff;display:inline-block;padding:8px;border-radius:12px;margin:6px 0 10px" id="zfa-qr">{{ zfa_qr|safe }}</div>{% endif %}
<p class="leise">Oder Schlüssel von Hand eingeben: <code style="font-size:16px;user-select:all">{{ zfa_geheim }}</code></p>
<p style="margin-top:12px"><b>2.</b> Den 6-stelligen Code aus der App eingeben:</p>
<form method="post" style="max-width:420px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="2fa_bestaetigen">
<input type="text" name="code" placeholder="123456" inputmode="numeric" autocomplete="one-time-code" maxlength="7" autofocus>
<button class="btn gruen">Aktivieren</button></form>
{% else %}
<p class="leise">Schützt den Admin-Bereich zusätzlich: Selbst wer dein Passwort kennt, kommt ohne dein Handy nicht rein.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="2fa_start">
<button class="btn">Einrichten</button></form>
{% endif %}
<div class="hinweis">Notfall (Handy und Ersatzcodes weg): auf dem Server <code>cd /opt/oneclick/app &amp;&amp; sudo -u oneclick ../venv/bin/python app.py 2fa-aus {{ session.benutzer }}</code> ausführen.</div>
</div>

<div class="karte"><h2>Passwort ändern</h2>
<form method="post" style="max-width:420px"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="passwort">
<input type="password" name="alt" placeholder="Aktuelles Passwort" autocomplete="current-password">
<input type="password" name="neu" placeholder="Neues Passwort (mind. 8 Zeichen)" autocomplete="new-password">
<input type="password" name="neu2" placeholder="Neues Passwort wiederholen" autocomplete="new-password">
<button class="btn grau">Passwort ändern</button></form></div>

<div class="karte"><h2>Aufräumen</h2>
<p class="leise">Läuft automatisch alle 6 Stunden. Wartende Aufträge werden nie gelöscht.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ session.csrf }}"><input type="hidden" name="aktion" value="aufraeumen">
<button class="btn grau">Jetzt aufräumen</button></form></div>
{% endblock %}""",

}
app.jinja_loader = DictLoader(TEMPLATES)


@app.context_processor
def globale():
    return {"optionen": option_namen(), "status_text": STATUS_TEXT, "art_text": ART_TEXT, "original": oneclick.ORIGINAL,
            "mappack": oneclick.MAPPACK,
            "firma": lade_config().get("firmenname") or PROGRAMM_NAME,
            "im_programm": ist_programm(), "programm_name": PROGRAMM_NAME, "ecu_text": ecu_text, "admin_app": ist_admin_app(),
            "zu_sortieren": eingang_anzahl() if session.get("admin") else 0,
            "tickets_offen": sum(1 for t in alle_tickets() if t["status"] == "OFFEN") if session.get("admin") else 0,
            "shop_offen": sum(1 for b in lade_bestellungen() if b.get("status") == "BEZAHLT") if session.get("admin") else 0}


# ---------------------------------------------------------------------------
# Kommandozeile
# ---------------------------------------------------------------------------

def admin_anlegen(name: str):
    pw = getpass.getpass(f"Passwort für {name}: ")
    if len(pw) < 8:
        sys.exit("Passwort muss mindestens 8 Zeichen haben.")
    benutzer = lade_benutzer()
    benutzer[name] = {"pw": generate_password_hash(pw), "rolle": "admin"}
    json_speichern(BENUTZER_DATEI, benutzer)
    print(f"Admin '{name}' gespeichert.")


def telegram_id():
    antwort = telegram_api("getUpdates", {"timeout": 0})
    if not antwort or not antwort.get("ok"):
        sys.exit("Kein Zugriff. Stimmt telegram_token in config.json?")
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("title") or u["message"]["chat"].get("first_name")
             for u in antwort["result"] if "message" in u}
    if not chats:
        sys.exit("Keine Nachricht gefunden. Schreib dem Bot zuerst irgendwas in Telegram und starte das hier nochmal.")
    for cid, name in chats.items():
        print(f"Chat-ID {cid}  ({name})")
    print('-> in config.json bei "telegram_chat_id" eintragen.')


# ---------------------------------------------------------------------------
# Homepage gh-mapping.de: liegt in homepage/seite und wird von Caddy ausgeliefert.
# Damit dafuer kein SSH-Zugang noetig ist, meldet der Server sie selbst ueber die
# lokale Caddy-Steuerung (nur auf dem Server selbst erreichbar) an - beim Start und
# danach alle 5 Minuten (Caddy vergisst das bei einem eigenen Neustart).
HOMEPAGE_CADDY = Path(__file__).resolve().parent / "homepage" / "homepage.caddy"
CADDY_API = "http://localhost:2019"
homepage_status = {"text": "noch nicht geprüft"}


def _caddy(methode, pfad, daten=None):
    req = urllib.request.Request(CADDY_API + pfad, method=methode,
                                 data=None if daten is None else json.dumps(daten).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        inhalt = r.read()
    return json.loads(inhalt) if inhalt.strip() else None


def _hosts_in(routen):
    gefunden = set()
    for r in routen or []:
        for m in r.get("match") or []:
            gefunden.update(m.get("host") or [])
    return gefunden


def homepage_anmelden():
    """Traegt die Homepage in den laufenden Caddy ein, falls sie dort fehlt. Gibt den Status als Text zurueck."""
    if not HOMEPAGE_CADDY.exists() or not shutil.which("caddy"):
        return "kein Caddy auf diesem Rechner"
    try:
        server = _caddy("GET", "/config/apps/http/servers") or {}
    except (urllib.error.URLError, OSError, ValueError):
        return "Caddy-Steuerung nicht erreichbar"
    name = next((n for n, s in server.items() if ":443" in (s.get("listen") or [])), None)
    if not name:
        return "kein HTTPS-Server in Caddy gefunden"
    if "gh-mapping.de" in _hosts_in(server[name].get("routes")):
        return "aktiv"
    erg = subprocess.run(["caddy", "adapt", "--config", str(HOMEPAGE_CADDY), "--adapter", "caddyfile"],
                         capture_output=True, text=True, timeout=30)
    if erg.returncode != 0:
        return "Fehler in homepage.caddy: " + erg.stderr.strip()[-200:]
    neu = next(iter(json.loads(erg.stdout)["apps"]["http"]["servers"].values()))
    # Caddy (Benutzer caddy) muss die Dateien lesen koennen
    seite = HOMEPAGE_CADDY.parent / "seite"
    for ordner in (seite.parent.parent.parent, seite.parent.parent, seite.parent):
        try:
            os.chmod(ordner, os.stat(ordner).st_mode | 0o001)
        except OSError:
            pass
    for wurzel, ordner, dateien in os.walk(seite):
        for n in ordner:
            os.chmod(os.path.join(wurzel, n), 0o755)
        for n in dateien:
            os.chmod(os.path.join(wurzel, n), 0o644)
    basis = f"/config/apps/http/servers/{name}"
    try:
        _caddy("POST", basis + "/routes/...", neu["routes"])
        fehler = (neu.get("errors") or {}).get("routes") or []
        if fehler:
            if server[name].get("errors"):
                _caddy("POST", basis + "/errors/routes/...", fehler)
            else:
                _caddy("PUT", basis + "/errors", {"routes": fehler})
    except urllib.error.HTTPError as e:
        return f"Caddy hat abgelehnt: {e.read().decode(errors='replace')[:200]}"
    except (urllib.error.URLError, OSError) as e:
        return f"Caddy-Fehler: {e}"
    print("Homepage gh-mapping.de bei Caddy angemeldet.")
    return "aktiv (gerade angemeldet)"


def homepage_schleife():
    while True:
        try:
            homepage_status["text"] = homepage_anmelden()
        except Exception as e:  # nie den Server stoeren
            homepage_status["text"] = f"Fehler: {e}"
        homepage_status["zeit"] = datetime.now().strftime("%d.%m. %H:%M")
        time.sleep(300)


def einmalige_anpassungen():
    """Aenderungen, die genau einmal beim Server-Start passieren sollen (danach entscheidet der Admin)."""
    erledigt = lade_config().get("erledigt", [])
    if "stage2_entfernt" not in erledigt:   # Wunsch: Stage 2 nicht mehr anbieten (im Admin zurueckholbar)
        try:
            oneclick.option_entfernen("stage2")
        except (ValueError, OSError) as e:
            print("Stage 2 entfernen:", e)
        speichere_config({"erledigt": [*erledigt, "stage2_entfernt"]})


if __name__ == "__main__":
    befehl = sys.argv[1] if len(sys.argv) > 1 else ""
    if befehl == "admin" and len(sys.argv) >= 3:
        admin_anlegen(sys.argv[2])
    elif befehl == "2fa-aus" and len(sys.argv) >= 3:
        benutzer = lade_benutzer()
        if sys.argv[2] in benutzer:
            for k in ("totp", "totp_zuletzt", "ersatz", "geraete"):
                benutzer[sys.argv[2]].pop(k, None)
            json_speichern(BENUTZER_DATEI, benutzer)
            print(f"Zwei-Faktor-Anmeldung für {sys.argv[2]} ist aus. Bitte danach neu einrichten.")
        else:
            print("Benutzer nicht gefunden:", ", ".join(benutzer))
    elif befehl == "telegram-id":
        telegram_id()
    elif befehl == "telegram-test":
        cfg = lade_config()
        ok = telegram_api("sendMessage", {"chat_id": cfg.get("telegram_chat_id"), "text": f"✅ {PROGRAMM_NAME} ist verbunden."})
        print("Gesendet." if ok and ok.get("ok") else f"Fehler: {ok}")
    else:
        AUFTRAEGE.mkdir(exist_ok=True)
        einmalige_anpassungen()
        threading.Thread(target=telegram_schleife, daemon=True).start()
        threading.Thread(target=hintergrund, daemon=True).start()
        threading.Thread(target=evc_schleife, daemon=True).start()
        threading.Thread(target=homepage_schleife, daemon=True).start()
        threading.Thread(target=oneclick.lade_index, daemon=True).start()   # nach einem Update gleich im Hintergrund neu einlesen
        host = os.environ.get("ONECLICK_HOST", "0.0.0.0")
        app.config["SESSION_COOKIE_SECURE"] = lade_config().get("basis_url", "").startswith("https://")
        try:
            from waitress import serve
            print(f"Server läuft auf http://{host}:5000")
            serve(app, host=host, port=5000, max_request_body_size=4 * 1024 * 1024 * 1024,
                  trusted_proxy="127.0.0.1", trusted_proxy_headers="x-forwarded-proto x-forwarded-for x-forwarded-host")
        except ImportError:
            app.run(host="0.0.0.0", port=5000)
