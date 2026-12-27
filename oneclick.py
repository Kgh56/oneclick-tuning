#!/usr/bin/env python3
"""
OneClick Tuning - Kern

Sucht zu einem Kunden-Original einen 100-%-Treffer im Archiv von ORI/Tuning-Paaren:
  - identisch: das Original ist Byte fuer Byte gleich, oder
  - gleiche Stellen: gleiche Groesse und an jeder Stelle, die das Tuning aendert
    (plus 16 Bytes davor/danach), exakt gleich - an derselben Adresse, ohne Suche.
Es gibt keine Uebertragung auf "aehnliche" Softwarestaende.

Archiv-Aufbau (ein Ordner pro Fahrzeug/Softwarestand):
    archiv/
      golf7_20tdi_03L906018JL/
        ori.bin
        stage1.bin
        startstopp.bin      (optional, weitere Optionen)

Die Dateinamen duerfen auch anders lauten (z. B. "Golf7_ORI.bin" und "Golf7_Stage1.bin"),
siehe klassifiziere(). Liegen genau zwei Dateien im Ordner und eine ist das Original,
gilt die andere als Stage 1.

Befehle:
    python oneclick.py index                       Archiv einlesen
    python oneclick.py info    <datei.bin>         Datei erkennen (ECU, Softwarenummern)
    python oneclick.py pruefen <datei.bin> [--ausgabe ordner] [--nur-identisch]
    python oneclick.py lernen  <ori.bin> <mod.bin> --name <ordner> [-o stage1]

Hinweis: Checksummen werden NICHT korrigiert -> Flash-Tool / WinOLS.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

# Schutz fuer index.json: Neu-Einlesen und Aenderungen nie gleichzeitig (RLock: app.py haelt sie auch selbst)
INDEX_SPERRE = threading.RLock()
_neubau_sperre = threading.Lock()

BASE = Path(__file__).resolve().parent
ARCHIV = BASE / "archiv"
INDEX_DATEI = BASE / "index.json"
OPTIONEN_DATEI = BASE / "optionen.json"   # selbst angelegte Loesungen (z. B. Drallklappen)
NAMEN_DATEI = BASE / "loesung_namen.json"  # eigene Anzeigenamen fuer feste Loesungen und "Original"

# Feste Loesungen (Dateiname im Archivordner = <schluessel>.bin)
STANDARD_OPTIONEN = {
    "stage1": "Stage 1",
    "stage2": "Stage 2",
    "startstopp": "Start/Stopp aus",
    "vmax": "Vmax offen",
    "popsbangs": "Pops & Bangs",
    "launch": "Launch Control",
}
# Rueckruesten: Kunde laedt ein getuntes File hoch und bekommt das Original zurueck
ORIGINAL = "original"
ORIGINAL_NAME = "Original (Rückrüsten)"
# Map Pack fuer WinOLS (.json mit den Kennfeld-Beschreibungen) - nur auf Anfrage und nur fuer Autos, nie aus dem Archiv
MAPPACK = "mappack"
MAPPACK_NAME = "Map Pack (WinOLS)"
INDEX_VERSION = 8   # 8: Continental-Nummern (conti_nr) im Index
MAX_ABWEICHUNG = 0.05   # Rueckruesten ueber Softwarenummer: hoechstens 5 % der Bytes duerfen abweichen

# Abschaltungen der Abgasreinigung werden nicht unterstuetzt
# Abschaltungen der Abgasreinigung werden nicht unterstuetzt. Erkannt wird nur, was wirklich gemeint ist:
#  - eindeutige Bauteile der Abgasreinigung als eigenes Wort (DPF, AGR, AdBlue ...), auch "dpfoff", "egr_off"
#  - mehrdeutige Begriffe (Lambda, O2, Kat) NUR zusammen mit "off/aus/delete/entfernen ..."
#    -> "Lambda Volllast", "Kaltstart", "Knox", "agressiv", "Katalog" werden nicht mehr blockiert.
_AUS = r"(?:off|aus|delete|del|removal|remove|entfern\w*|deaktiv\w*|disable\w*|abschalt\w*|stilllegung|l(?:ö|oe)sch\w*|kill|weg|ohne|bypass|sim|emu)"
_EINDEUTIG = re.compile(
    r"(?<![a-z0-9])(?:no|ohne)?(?:dpf|fap|opf|gpf|egr|agr|scr|nox|adblue|ad[\s_-]?blue|ureas?|harnstoff\w*|partikelfilter\w*|abgasr(?:ü|ue)ckf\w*)"
    r"(?:[\s_-]?" + _AUS + r")?(?![a-z0-9])")
_MEHRDEUTIG = re.compile(r"(?<![a-z0-9])(?:lambda\w*|o2|kat|katalysator\w*|cat)(?:[\s_-]?" + _AUS + r")?(?![a-z0-9])")
_AUS_WORT = re.compile(r"(?<![a-z0-9])" + _AUS + r"(?![a-z0-9])|(?:lambda|o2|kat|cat|katalysator)" + _AUS + r"(?![a-z0-9])")


def abgas_abschaltung(text: str) -> bool:
    """True, wenn der Name eine Abschaltung der Abgasreinigung meint."""
    t = (text or "").lower().replace("&", " ")
    if _EINDEUTIG.search(t):
        return True
    return bool(_MEHRDEUTIG.search(t) and _AUS_WORT.search(t))


class _Gesperrt:   # alte Schnittstelle (GESPERRT.search) bleibt erhalten
    @staticmethod
    def search(text):
        return abgas_abschaltung(text)


GESPERRT = _Gesperrt()

MERGE_LUECKE = 8      # Aenderungen mit kleinerem Abstand werden zu einem Block zusammengefasst
KONTEXT = 16          # Bytes vor/nach jeder Aenderung, die zusaetzlich identisch sein muessen

# Steuergeraete-Bezeichnungen, wie sie im File stehen (oft mit "_", z. B. "EDC17_C46", "MED17_5_2")
ECU_MUSTER = re.compile(
    rb"(?<![A-Z0-9])("
    rb"EDC1[5-7][_ ]?(?:[A-Z]{1,3}\d{1,2}|[A-Z]{1,2}\+?)"         # Bosch Diesel: EDC15C2, EDC15P+, EDC15VM+, EDC16U31, EDC17C46, EDC17CP14
    rb"|(?:MEVD|MEV|MED|ME)[_ ]?(?:7|9|17)(?:[._]\d{1,2}){1,3}"   # Bosch Benzin: ME7.5, MED9.1, MED17.5.2, MEVD17.2.9
    rb"|M[GD]1[_ ]?[A-Z]{2}\d{3}"                                # Bosch MG1CS011, MD1CS004
    rb"|SID[_ ]?\d{3}|SIMOS[_ ]?\d{1,2}(?:[._]\d{1,2}){0,2}|PCR[_ ]?2[._]1|EMS[_ ]?\d{4}"   # Siemens/Continental
    rb"|DC[MU][_ ]?\d{1,2}[._]\d{1,2}"                           # Delphi DCM3.5, DCM6.2
    rb"|IAW[_ ]?\d{1,2}[A-Z]{1,3}|MJD[_ ]?\d[A-Z0-9]{1,4}"       # Magneti Marelli
    rb")(?![A-Z0-9])"
)
# Bosch-Softwarenummer: klassisch "1037xxxxxx", bei neueren Steuergeraeten (z. B. EDC17CP57) "10SWxxxxxx"
BOSCH_SW = re.compile(rb"(?<!\d)1037\d{6}(?!\d)|(?<![A-Za-z0-9])10SW\d{6}(?!\d)")
BOSCH_HW = re.compile(rb"(?<!\d)02[68]1\d{6}(?!\d)")
# VAG-Teilenummern von Steuergeraeten: xxx 906/907/927 xxx (z. B. 03L906018JL, 8V0906259, 0AM927769)
VAG_TEILENR = re.compile(rb"(?<![A-Z0-9])[0-9][A-Z0-9]{2}9(?:06|07|27)\d{3}[A-Z]{0,3}(?![A-Z0-9])")
# Continental / Vitesco: Kennungen wie "A2C118827000005" oder "A3C0351190001" (Software- und Hardware-Stand)
CONTI_NR = re.compile(rb"(?<![A-Za-z0-9])A[23]C\d{8,12}(?!\d)")


def ecu_name(roh: str) -> str:
    """Einheitliche Schreibweise: 'EDC17_C46' -> 'EDC17C46', 'MED17_5_2' -> 'MED17.5.2'."""
    roh = roh.replace(" ", "")
    if roh.startswith(("EDC", "MG1", "MD1", "SID", "EMS", "IAW", "MJD")):
        return roh.replace("_", "")
    return roh.replace("_", ".")


# ---------------------------------------------------------------------------
# Erkennung
# ---------------------------------------------------------------------------

# Steuergeraete, die der Admin von Hand zugeordnet hat: {Software-/Teilenummer: ECU-Name}.
# app.py setzt hier eine Funktion ein (gespeichert in config.json); ohne app gibt es keine Zuordnungen.
ECU_ZUORDNUNG = lambda: {}   # noqa: E731


def erkenne(daten: bytes) -> dict:
    def finde(muster):
        return sorted({m.decode("ascii", "ignore") for m in muster.findall(daten)})

    info = {
        "groesse": len(daten),
        "sha256": hashlib.sha256(daten).hexdigest(),
        "ecu": sorted({ecu_name(m.decode("ascii", "ignore")) for m in ECU_MUSTER.findall(daten)}),
        "bosch_sw": finde(BOSCH_SW),
        "bosch_hw": finde(BOSCH_HW),
        "vag_teilenr": finde(VAG_TEILENR),
        "conti_nr": finde(CONTI_NR),
    }
    if not info["ecu"]:   # selbst nicht erkannt -> von Hand zugeordnetes Steuergeraet (ueber die Nummern im File)
        name = gemerkte_ecu(merk_schluessel(info))
        if name:
            info["ecu"], info["ecu_gemerkt"] = [name], True
    return info


def software_nummern(info: dict) -> list:
    """Alle lesbaren Software-/Teilenummern eines Files (fuer Anzeige und Vergleich)."""
    return info.get("bosch_sw", []) + info.get("vag_teilenr", []) + info.get("conti_nr", [])


def merk_schluessel(info: dict) -> list:
    """Woran ein von Hand zugeordnetes Steuergeraet gemerkt wird: die Software-/Teilenummern im File - und wenn
    keine lesbar sind, das File selbst (Pruefsumme, Schluessel "sha256:..."), damit die Zuordnung nicht verloren geht."""
    nummern = software_nummern(info)
    sha = info.get("sha256") or info.get("ori_sha256")
    return nummern or ([f"sha256:{sha}"] if sha else [])


def gemerkte_ecu(nummern: list) -> str:
    """Von Hand zugeordnetes Steuergeraet fuer eine der Nummern, sonst ''."""
    zuordnung = ECU_ZUORDNUNG() or {}
    return next((zuordnung[n] for n in nummern if zuordnung.get(n)), "")


def ecu_im_index_nachtragen() -> int:
    """Nach einer Zuordnung: Index-Eintraege ohne erkannte ECU (oder mit gemerkter) aktualisieren.
    Liest nur den Index, keine Archiv-Dateien. Rueckgabe: Anzahl geaenderter Eintraege."""
    with INDEX_SPERRE:
        return _ecu_im_index_nachtragen()


def _ecu_im_index_nachtragen() -> int:
    index = lade_index()
    geaendert = 0
    for e in index["eintraege"]:
        if e.get("ecu") and not e.get("ecu_gemerkt"):
            continue   # selbst erkannt -> bleibt
        name = gemerkte_ecu(merk_schluessel(e))
        neu = ([name], True) if name else ([], False)
        if (e.get("ecu") or [], bool(e.get("ecu_gemerkt"))) != neu:
            e["ecu"] = neu[0]
            e.pop("ecu_gemerkt", None)
            if neu[1]:
                e["ecu_gemerkt"] = True
            geaendert += 1
    if geaendert:
        index_schreiben(index)
    return geaendert


# ---------------------------------------------------------------------------
# Unterschiede ORI -> MOD und 100-%-Pruefung
# ---------------------------------------------------------------------------

def finde_bloecke(ori: bytes, mod: bytes) -> list:
    """Zusammenhaengende geaenderte Bereiche als [offset, laenge]."""
    if len(ori) != len(mod):
        raise ValueError("ORI und MOD haben unterschiedliche Groessen")
    bloecke = []
    start = ende = None
    schritt = 4096
    for basis in range(0, len(ori), schritt):
        if ori[basis:basis + schritt] == mod[basis:basis + schritt]:
            continue   # schnell ueber unveraenderte Bereiche springen
        for i in range(basis, min(basis + schritt, len(ori))):
            if ori[i] != mod[i]:
                if start is None:
                    start = i
                elif i - ende > MERGE_LUECKE:
                    bloecke.append([start, ende - start + 1])
                    start = i
                ende = i
    if start is not None:
        bloecke.append([start, ende - start + 1])
    return bloecke


def gleiche_stellen(neu: bytes, ori: bytes, mod: bytes, bloecke: list):
    """Ergebnis-File, wenn NEU an jeder geaenderten Stelle (plus Umgebung) exakt dem ORI gleicht.

    Gleiche Dateigroesse, gleiche Adressen, keine Suche. Sonst None.
    """
    if len(neu) != len(ori) or not bloecke:
        return None
    for off, laenge in bloecke:
        von, bis = max(0, off - KONTEXT), off + laenge + KONTEXT
        if neu[von:bis] != ori[von:bis]:
            return None
    ergebnis = bytearray(neu)
    for off, laenge in bloecke:
        ergebnis[off:off + laenge] = mod[off:off + laenge]
    return bytes(ergebnis)


def finde_loesungen(neu: bytes, nur_identisch: bool = False) -> tuple:
    """Alle Optionen, fuer die es einen 100-%-Treffer im Archiv gibt.

    Zusaetzlich ORIGINAL, wenn NEU ein getuntes File aus dem Archiv ist (Rueckruesten).
    Rueckgabe: (info, {option: {"daten": bytes, "quelle": name, "art": "identisch" | "gleiche Stellen"}})
    """
    info = erkenne(neu)

    def nummern_passen(e: dict) -> bool:
        # Sind Softwarenummern bzw. Teilenummern in beiden Files lesbar, muessen sie uebereinstimmen
        for feld in ("bosch_sw", "vag_teilenr", "conti_nr"):
            a, b = set(info[feld]), set(e.get(feld, []))
            if a and b and a != b:
                return False
        return True

    angeboten = optionen()   # entfernte Loesungen werden nicht mehr angeboten (Files bleiben im Archiv)
    kandidaten = [e for e in lade_index()["eintraege"] if e["groesse"] == len(neu)]
    kandidaten.sort(key=lambda e: e["sha256"] != info["sha256"])   # identische zuerst
    loesungen = {}
    for e in kandidaten:
        identisch = e["sha256"] == info["sha256"]
        if not identisch and (nur_identisch or not nummern_passen(e)):
            continue
        offen = [o for o in e["optionen"] if o not in loesungen and all(t in angeboten for t in o.split("+"))]
        if not offen:
            continue
        ori = None if identisch else archiv_datei(e).read_bytes()
        for opt in offen:
            mod = archiv_datei(e, opt).read_bytes()
            daten = mod if identisch else gleiche_stellen(neu, ori, mod, e["optionen"][opt]["bloecke"])
            if daten is not None:
                loesungen[opt] = {"daten": daten, "quelle": e["name"],
                                  "art": "identisch" if identisch else "gleiche Stellen"}

    # Rueckruesten: passt NEU zu einem Tuning-File im Archiv? Dann gibt es das Original.
    # Gleiche Regeln, nur mit vertauschten Rollen (Tuning-File <-> Original).
    treffer = [(e, opt, d) for e in kandidaten for opt, d in e["optionen"].items()]
    treffer.sort(key=lambda t: t[2].get("sha256") != info["sha256"])   # identische zuerst
    for e, opt, d in treffer:
        identisch = d.get("sha256") == info["sha256"]
        if not identisch and (nur_identisch or not nummern_passen(e)):
            continue
        ori = archiv_datei(e).read_bytes()
        daten = ori if identisch else gleiche_stellen(neu, archiv_datei(e, opt).read_bytes(), ori, d["bloecke"])
        if daten is not None:
            loesungen[ORIGINAL] = {"daten": daten, "quelle": e["name"],
                                   "art": "identisch" if identisch else "gleiche Stellen"}
            break

    # Rueckruesten ueber die Softwarenummer: fremdes Tuning-File, im Archiv liegt (nur) das Original.
    # Kein Byte-fuer-Byte-Nachweis moeglich -> eigene Art, der Admin prueft vor der Freigabe.
    # Kennung: Bosch-Softwarenummer, sonst die Continental-Nummern (A2C.../A3C...).
    kennung = "bosch_sw" if info["bosch_sw"] else "conti_nr" if info["conti_nr"] else None
    if ORIGINAL not in loesungen and not nur_identisch and kennung:
        for e in kandidaten:
            if e["sha256"] == info["sha256"] or set(e.get(kennung, [])) != set(info[kennung]):
                continue
            if not nummern_passen(e) or (info["bosch_hw"] and e["bosch_hw"] and set(info["bosch_hw"]) != set(e["bosch_hw"])):
                continue
            ori = archiv_datei(e).read_bytes()
            if abweichende_bytes(neu, ori, int(len(ori) * MAX_ABWEICHUNG)) is not None:
                loesungen[ORIGINAL] = {"daten": ori, "quelle": e["name"], "art": "softwarenummer"}
                break
    return info, loesungen


def abweichende_bytes(a: bytes, b: bytes, grenze: int):
    """Anzahl unterschiedlicher Bytes (gleiche Laenge), oder None sobald mehr als grenze."""
    anzahl, schritt = 0, 4096
    for basis in range(0, len(a), schritt):
        x, y = a[basis:basis + schritt], b[basis:basis + schritt]
        if x != y:
            anzahl += sum(1 for p, q in zip(x, y) if p != q)
            if anzahl > grenze:
                return None
    return anzahl


def kombiniere(basis: bytes, dateien: list):
    """Mehrere fertige Files (gleiche Basis) zu einem zusammenfuehren.

    Uebernimmt jede Aenderung gegenueber der Basis. Aendern zwei Files dasselbe Byte
    unterschiedlich, ist die Kombination nicht sicher -> None.
    """
    ergebnis = bytearray(basis)
    gesetzt = bytearray(len(basis))
    for daten in dateien:
        if len(daten) != len(basis):
            return None
        for off, laenge in finde_bloecke(basis, daten):
            for i in range(off, off + laenge):
                if daten[i] != basis[i]:
                    if gesetzt[i] and ergebnis[i] != daten[i]:
                        return None
                    ergebnis[i] = daten[i]
                    gesetzt[i] = 1
    return bytes(ergebnis)


# ---------------------------------------------------------------------------
# Archiv / Index
# ---------------------------------------------------------------------------

ENDUNGEN = {".bin", ".ori", ".mod", ".org", ""}
MUSTER_ORI = re.compile(r"(^|[^a-z])(ori|orig|original|org)([^a-z]|$)")
MUSTER_OPTION = {
    "stage1": re.compile(r"stage[\s_-]*1|(^|[^a-z])st(g|age)?[\s_-]*1([^0-9]|$)|stufe[\s_-]*1"),
    "stage2": re.compile(r"stage[\s_-]*2|(^|[^a-z])st(g|age)?[\s_-]*2([^0-9]|$)|stufe[\s_-]*2"),
    "startstopp": re.compile(r"start[\s_-]*stop"),
    "vmax": re.compile(r"vmax|v[\s_-]max"),
    "popsbangs": re.compile(r"pops|bang|crackle|burble"),
    "launch": re.compile(r"launch"),
}


def schluessel(name: str) -> str:
    """'Drallklappen aus' -> 'drallklappenaus' (fuer Dateinamen und Vergleiche)."""
    name = name.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        name = name.replace(a, b)
    return re.sub(r"[^a-z0-9]", "", name)


def eigene_optionen() -> dict:
    return json.loads(OPTIONEN_DATEI.read_text()) if OPTIONEN_DATEI.exists() else {}


def _json_schreiben(pfad: Path, daten: dict):
    tmp = pfad.with_suffix(".tmp")
    tmp.write_text(json.dumps(daten, indent=2, ensure_ascii=False))
    tmp.replace(pfad)


def namen_aenderungen() -> dict:
    """Vom Admin geaenderte Namen fester Loesungen: {schluessel: name}."""
    try:
        return json.loads(NAMEN_DATEI.read_text()) if NAMEN_DATEI.exists() else {}
    except (OSError, ValueError):
        return {}


def alle_optionen() -> dict:
    """Alle bekannten Loesungen inkl. entfernter fester: {schluessel: Anzeigename}. Fuer Dateinamen-Erkennung
    und Anzeige alter Auftraege. Der Schluessel bleibt immer gleich, nur der Name laesst sich aendern."""
    alle = {**STANDARD_OPTIONEN, **eigene_optionen()}
    for key, name in namen_aenderungen().items():
        if key in STANDARD_OPTIONEN and isinstance(name, str) and name:
            alle[key] = name
    return alle


def entfernte() -> list:
    """Feste Loesungen, die der Admin entfernt hat (werden nicht mehr angeboten)."""
    aus = namen_aenderungen().get("_entfernt", [])
    return [k for k in aus if k in STANDARD_OPTIONEN] if isinstance(aus, list) else []


def optionen() -> dict:
    """Angebotene Loesungen: {schluessel: Anzeigename}, feste zuerst."""
    aus = set(entfernte())
    return {k: v for k, v in alle_optionen().items() if k not in aus}


def option_entfernen(key: str) -> int:
    """Feste Loesung nicht mehr anbieten (Files im Archiv bleiben). Rueckgabe: Fahrzeuge, die sie noch haben."""
    if key not in STANDARD_OPTIONEN:
        raise ValueError("Diese Lösung kann so nicht entfernt werden.")
    if len(optionen()) <= 1:
        raise ValueError("Mindestens eine Lösung muss bleiben.")
    aenderungen = namen_aenderungen()
    aenderungen["_entfernt"] = sorted(set(entfernte()) | {key})
    _json_schreiben(NAMEN_DATEI, aenderungen)
    return sum(1 for e in lade_index()["eintraege"] if any(key in o.split("+") for o in e["optionen"]))


def option_zurueck(key: str):
    aenderungen = namen_aenderungen()
    aenderungen["_entfernt"] = [k for k in entfernte() if k != key]
    _json_schreiben(NAMEN_DATEI, aenderungen)


def original_name() -> str:
    return namen_aenderungen().get(ORIGINAL) or ORIGINAL_NAME


def mappack_name() -> str:
    return namen_aenderungen().get(MAPPACK) or MAPPACK_NAME


def namen_speichern(neu: dict) -> int:
    """Anzeigenamen aendern: {schluessel: neuer name}. Leer = Standardname (bei festen Loesungen).
    Rueckgabe: Anzahl geaenderter Namen. Wirft ValueError bei ungueltigen Namen."""
    eigene, aenderungen = eigene_optionen(), namen_aenderungen()
    standard = {**STANDARD_OPTIONEN, ORIGINAL: ORIGINAL_NAME, MAPPACK: MAPPACK_NAME}
    vorher = {**optionen(), ORIGINAL: original_name(), MAPPACK: mappack_name()}
    ergebnis = dict(vorher)
    for key, name in neu.items():
        if key not in vorher:
            continue
        name = " ".join(str(name or "").split())[:40]
        if not name:
            if key in eigene:
                raise ValueError(f"„{vorher[key]}“: Der Name darf nicht leer sein.")
            name = standard[key]
        if abgas_abschaltung(name):
            raise ValueError(f"„{name}“: Lösungen, die die Abgasreinigung abschalten, werden nicht unterstützt.")
        ergebnis[key] = name
    gesehen = {}
    for key, name in ergebnis.items():
        if name.casefold() in gesehen:
            raise ValueError(f"Der Name „{name}“ kommt doppelt vor. Bitte jeder Lösung einen eigenen Namen geben.")
        gesehen[name.casefold()] = key
    geaendert, eigene_neu = 0, False
    for key, name in ergebnis.items():
        if name == vorher[key]:
            continue
        geaendert += 1
        if key in eigene:
            eigene[key], eigene_neu = name, True
        elif name == standard[key]:
            aenderungen.pop(key, None)
        else:
            aenderungen[key] = name
    if eigene_neu:
        _json_schreiben(OPTIONEN_DATEI, eigene)
    if geaendert:
        _json_schreiben(NAMEN_DATEI, aenderungen)
    return geaendert


def option_anlegen(name: str) -> str:
    name = " ".join(name.split())[:40]
    key = schluessel(name)[:30]
    if not key:
        raise ValueError("Bitte einen Namen eingeben.")
    if abgas_abschaltung(name):
        raise ValueError("Lösungen, die die Abgasreinigung abschalten (DPF, AGR, AdBlue/SCR, Kat, Lambda …), "
                         "werden nicht unterstützt.")
    if key in ("ori", ORIGINAL, MAPPACK) or MUSTER_ORI.search(key) or key in alle_optionen():
        raise ValueError(f"„{name}“ gibt es schon oder der Name ist nicht erlaubt.")
    eigene = eigene_optionen()
    eigene[key] = name
    tmp = OPTIONEN_DATEI.with_suffix(".tmp")
    tmp.write_text(json.dumps(eigene, indent=2, ensure_ascii=False))
    tmp.replace(OPTIONEN_DATEI)
    return key


def kombi_schluessel(teile) -> str:
    """{'popsbangs', 'stage1'} -> 'stage1+popsbangs' (Reihenfolge wie bei den Loesungen)."""
    reihenfolge = list(alle_optionen())
    teile = set(teile)
    return "+".join(k for k in reihenfolge if k in teile)


def abgas_datei(name: str) -> bool:
    """Nennt der Dateiname eine Abschaltung der Abgasreinigung (DPF, AGR/EGR, AdBlue/SCR, NOx, Lambda, Kat ...)?
    Solche Files werden nicht ins Archiv uebernommen."""
    return abgas_abschaltung(Path(name).stem)


def loesung_aus_name(name: str):
    """Loesung(en), die der Dateiname eindeutig nennt: 'Golf_stage1_pops.bin' -> 'stage1+popsbangs', sonst None.
    Raet nicht: ohne Hinweis im Namen kommt None zurueck."""
    stamm = Path(name).stem.lower()
    alle = alle_optionen()
    teile = stamm.split("+")
    if len(teile) > 1 and all(x in alle for x in teile):
        return kombi_schluessel(teile)
    if stamm in alle:
        return stamm
    treffer = {k for k in eigene_optionen() if k in schluessel(stamm)}
    treffer |= {k for k, n in alle.items() if len(schluessel(n)) >= 4 and schluessel(n) in schluessel(stamm)}   # auch umbenannte
    treffer |= {opt for opt, muster in MUSTER_OPTION.items() if muster.search(stamm)}
    return kombi_schluessel(treffer) if treffer else None


def reihen_index(key: str) -> float:
    """Sortierung fuer Angebote: Kombinationen direkt hinter ihrer ersten Loesung, Original ans Ende."""
    reihenfolge = [*alle_optionen(), ORIGINAL, MAPPACK]
    erste = key.split("+")[0]
    return (reihenfolge.index(erste) if erste in reihenfolge else len(reihenfolge)) + (0.5 if "+" in key else 0)


def option_loeschen(key: str):
    eigene = eigene_optionen()
    if key not in eigene:
        raise ValueError("Feste Lösungen können nicht gelöscht werden.")
    benutzt = [e["name"] for e in lade_index()["eintraege"] if any(key in o.split("+") for o in e["optionen"])]
    if benutzt:
        raise ValueError(f"„{eigene[key]}“ wird noch im Archiv benutzt ({', '.join(benutzt[:5])}). "
                         "Erst dort die Fahrzeuge löschen.")
    del eigene[key]
    tmp = OPTIONEN_DATEI.with_suffix(".tmp")
    tmp.write_text(json.dumps(eigene, indent=2, ensure_ascii=False))
    tmp.replace(OPTIONEN_DATEI)


def ist_ecu_datei(name: str) -> bool:
    # Versteckte Dateien, Temp- und Konfliktdateien ignorieren
    if name.startswith(".") or name.startswith("~") or ".sync-conflict" in name:
        return False
    return Path(name).suffix.lower() in ENDUNGEN


def klassifiziere(namen: list) -> tuple:
    """Ordnet Dateinamen zu: (ori-Name oder None, {option: name})."""
    namen = [n for n in namen if ist_ecu_datei(n)]
    ori = next((n for n in namen if Path(n).stem.lower() == "ori"), None) \
        or next((n for n in namen if MUSTER_ORI.search(Path(n).stem.lower())), None) \
        or next((n for n in namen if Path(n).suffix.lower() in (".ori", ".org")), None)
    # Eigene Loesungen zuerst pruefen (spezifischer, z. B. "Stage 1 Plus")
    eigene = sorted(eigene_optionen(), key=len, reverse=True)
    gefunden = {}
    for n in namen:
        if n == ori:
            continue
        stamm = Path(n).stem.lower()
        teile = stamm.split("+")
        if len(teile) > 1 and all(x in alle_optionen() for x in teile):   # kombiniertes File, z. B. stage1+popsbangs.bin
            gefunden[kombi_schluessel(teile)] = n
            continue
        key = next((k for k in eigene if k in schluessel(stamm) and k not in gefunden), None)
        if key is None:
            key = next((opt for opt, muster in MUSTER_OPTION.items()
                        if (stamm == opt or muster.search(stamm)) and opt not in gefunden), None)
        if key:
            gefunden[key] = n
    rest = [n for n in namen if n != ori and n not in gefunden.values()]
    if ori and not gefunden and len(rest) == 1:
        gefunden["stage1"] = rest[0]
    return ori, gefunden


def archiv_datei(eintrag: dict, option: str = None) -> Path:
    """Pfad der ORI- (option=None) oder Options-Datei eines Index-Eintrags."""
    name = eintrag["ori_datei"] if option is None else eintrag["optionen"][option]["datei"]
    return ARCHIV / eintrag["name"] / name


def baue_index() -> dict:
    """Archiv einlesen (nur lesen) und index.json schreiben. Immer nur einer gleichzeitig."""
    with INDEX_SPERRE:
        eintraege = []
        if not ARCHIV.exists():
            ARCHIV.mkdir(parents=True)
        for ordner in sorted(p for p in ARCHIV.iterdir() if p.is_dir() and not p.name.startswith(".")):
            ori_name, gefunden = klassifiziere([p.name for p in ordner.iterdir() if p.is_file()])
            if not ori_name:
                print(f"  ! {ordner.name}: kein Original erkannt, uebersprungen")
                continue
            ori = (ordner / ori_name).read_bytes()
            optionen = {}
            for opt, name in gefunden.items():
                mod = (ordner / name).read_bytes()
                if len(mod) != len(ori):
                    print(f"  ! {ordner.name}/{name}: andere Groesse als {ori_name}, uebersprungen")
                    continue
                bloecke = finde_bloecke(ori, mod)
                if not bloecke:
                    print(f"  ! {ordner.name}/{name}: identisch mit dem Original, uebersprungen")
                    continue
                optionen[opt] = {"datei": name, "bloecke": bloecke, "sha256": hashlib.sha256(mod).hexdigest()}
            info = erkenne(ori)   # ohne Tuning-File: nur Original (fuer Rueckruesten ueber Softwarenummer)
            eintraege.append({"name": ordner.name, "ori_datei": ori_name, "ori_sha256": hashlib.sha256(ori).hexdigest(),
                              **info, "optionen": optionen})
            print(f"  + {ordner.name}: {', '.join(optionen) or 'nur Original'} | ECU {', '.join(info['ecu']) or '?'}")

        index = {"version": INDEX_VERSION, "eintraege": eintraege, "zeit": time.time()}
        index_schreiben(index)
    print(f"{len(eintraege)} Eintraege im Index.")
    return index


def index_schreiben(index: dict):
    """Erst komplett in eine eigene Temp-Datei, dann in einem Schritt austauschen (nie halb geschrieben)."""
    tmp = INDEX_DATEI.with_name(f".{INDEX_DATEI.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False))
    tmp.replace(INDEX_DATEI)


_neubau = {"laeuft": False}


def index_neubau_laeuft() -> bool:
    return _neubau["laeuft"]


def index_im_hintergrund_neu():
    """Nach einem Update (neue INDEX_VERSION): Archiv EINMAL im Hintergrund neu einlesen (nur lesend).
    Bis dahin arbeitet der Server mit dem bisherigen Index weiter - kein Aufruf wartet darauf."""
    with _neubau_sperre:
        if _neubau["laeuft"]:
            return
        _neubau["laeuft"] = True

    def lauf():
        try:
            baue_index()
        except Exception as e:   # z. B. eine unlesbare Datei: alter Index bleibt, naechster Aufruf versucht es erneut
            print(f"Index neu einlesen fehlgeschlagen: {e}", file=sys.stderr)
        finally:
            _neubau["laeuft"] = False
    threading.Thread(target=lauf, daemon=True, name="index-neu").start()


def lade_index() -> dict:
    try:
        index = json.loads(INDEX_DATEI.read_text())
    except (OSError, ValueError):   # noch kein Index: jetzt bauen (gleichzeitige Aufrufe warten auf den einen)
        with INDEX_SPERRE:
            if INDEX_DATEI.exists():
                return json.loads(INDEX_DATEI.read_text())
            return baue_index()
    if index.get("version") != INDEX_VERSION:   # nach einem Update: im Hintergrund neu einlesen
        index_im_hintergrund_neu()
    return index


def lerne(ori: bytes, mod: bytes, name: str, option: str = "stage1") -> Path:
    """Neues ORI/Mod-Paar ins Archiv aufnehmen und Index neu bauen."""
    if option not in optionen():
        raise ValueError(f"Unbekannte Option '{option}'. Erlaubt: {', '.join(optionen())}")
    if len(ori) != len(mod):
        raise ValueError("ORI und Mod-Datei haben unterschiedliche Groessen")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise ValueError("Name darf nur Buchstaben, Ziffern, . _ - enthalten")
    ziel = ARCHIV / name
    ziel.mkdir(parents=True, exist_ok=True)
    (ziel / "ori.bin").write_bytes(ori)
    (ziel / f"{option}.bin").write_bytes(mod)
    baue_index()
    return ziel


# ---------------------------------------------------------------------------
# Map Packs (WinOLS, .json) im Archiv - liegen als mappack.json neben dem Original
# ---------------------------------------------------------------------------

MAPPACK_DATEI = "mappack.json"


def mappack_pfad(name: str) -> Path:
    return ARCHIV / name / MAPPACK_DATEI


def mit_mappack() -> set:
    """Namen der Archiv-Eintraege, bei denen ein Map Pack liegt (nur lesen)."""
    if not ARCHIV.exists():
        return set()
    return {p.parent.name for p in ARCHIV.glob(f"*/{MAPPACK_DATEI}") if p.is_file()}


def identisches_original(daten: bytes):
    """Name des Archiv-Eintrags mit genau diesem Original (oder None)."""
    sha = hashlib.sha256(daten).hexdigest()
    return next((e["name"] for e in lade_index()["eintraege"] if e["sha256"] == sha), None)


def mappack_treffer(daten: bytes):
    """Passendes Map Pack im Archiv fuer ein Kunden-Original, oder None.
    {"name", "art": "identisch"}: genau dasselbe Original.
    {"name", "art": "softwarenummer"}: gleiche Groesse und gleiche Softwarenummer (Bosch- oder Continental-Nummer),
    Hardware- und Teilenummern weichen nicht ab - anderes File, der Admin prueft vor dem Schicken."""
    vorhanden = mit_mappack()
    if not vorhanden:
        return None
    info = erkenne(daten)
    eintraege = [e for e in lade_index()["eintraege"] if e["name"] in vorhanden]
    for e in eintraege:
        if e["sha256"] == info["sha256"]:
            return {"name": e["name"], "art": "identisch"}
    kennung = "bosch_sw" if info["bosch_sw"] else "conti_nr" if info["conti_nr"] else None
    if not kennung:
        return None
    for e in eintraege:
        if e["groesse"] != len(daten) or set(e.get(kennung, [])) != set(info[kennung]):
            continue
        if any(info[f] and e.get(f) and set(info[f]) != set(e[f]) for f in ("bosch_sw", "bosch_hw", "vag_teilenr", "conti_nr")):
            continue
        return {"name": e["name"], "art": "softwarenummer"}
    return None


def mappack_speichern(name: str, daten: bytes, ori: bytes = None) -> Path:
    """Map Pack beim Archiv-Eintrag ablegen. Ueberschreibt nie: liegt dort schon eins, gibt es einen Fehler.
    Mit ori: neuen Eintrag mit diesem Original anlegen (den Namen darf es noch nicht geben)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name or ""):
        raise ValueError("Der Archivname darf nur Buchstaben, Ziffern, . _ - enthalten.")
    ordner = ARCHIV / name
    if ori is not None:
        if ordner.exists():
            raise ValueError(f"Im Archiv gibt es „{name}“ schon – bitte einen anderen Namen wählen.")
        ordner.mkdir(parents=True)
        (ordner / "ori.bin").write_bytes(ori)
    elif not ordner.is_dir():
        raise ValueError(f"„{name}“ gibt es im Archiv nicht.")
    try:
        with open(ordner / MAPPACK_DATEI, "xb") as f:   # "x": ein vorhandenes Map Pack wird nie ueberschrieben
            f.write(daten)
    except FileExistsError:
        raise ValueError(f"Bei „{name}“ liegt schon ein Map Pack. Zum Ersetzen das alte erst im Archiv löschen.") from None
    if ori is not None:
        baue_index()
    return ordner / MAPPACK_DATEI


# ---------------------------------------------------------------------------
# Befehle
# ---------------------------------------------------------------------------

def cmd_info(args):
    info = erkenne(Path(args.datei).read_bytes())
    for k, v in info.items():
        print(f"{k:12}: {', '.join(v) if isinstance(v, list) else v}")


def cmd_index(args):
    baue_index()


def cmd_pruefen(args):
    pfad = Path(args.datei)
    info, loesungen = finde_loesungen(pfad.read_bytes(), args.nur_identisch)
    print(f"ECU      : {', '.join(info['ecu']) or '?'}")
    print(f"Software : {', '.join(software_nummern(info)) or '?'}")
    if not loesungen:
        print("Kein 100-%-Treffer im Archiv.")
        return 2
    ausgabe = Path(args.ausgabe or pfad.parent)
    ausgabe.mkdir(parents=True, exist_ok=True)
    for opt, l in loesungen.items():
        ziel = ausgabe / f"{pfad.stem}_{opt}.bin"
        ziel.write_bytes(l["daten"])
        print(f"{opt:10} <- {l['quelle']} ({l['art']}) -> {ziel}")
    print("Checksumme: NICHT korrigiert -> Flash-Tool / WinOLS")
    return 0


def cmd_lernen(args):
    try:
        ziel = lerne(Path(args.ori).read_bytes(), Path(args.mod).read_bytes(), args.name, args.option)
    except ValueError as e:
        sys.exit(str(e))
    print(f"Gespeichert in {ziel}")


def main():
    p = argparse.ArgumentParser(description="OneClick Tuning")
    sub = p.add_subparsers(dest="befehl", required=True)

    sub.add_parser("index", help="Archiv einlesen").set_defaults(func=cmd_index)

    s = sub.add_parser("info", help="Datei erkennen")
    s.add_argument("datei")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("pruefen", help="100-%%-Treffer suchen und Files fuer alle gefundenen Optionen erzeugen")
    s.add_argument("datei")
    s.add_argument("--ausgabe", help="Ausgabeordner (Standard: neben der Datei)")
    s.add_argument("--nur-identisch", action="store_true", help="Nur komplett identische Originale")
    s.set_defaults(func=cmd_pruefen)

    s = sub.add_parser("lernen", help="Neues Paar ins Archiv aufnehmen")
    s.add_argument("ori")
    s.add_argument("mod")
    s.add_argument("--name", required=True)
    s.add_argument("-o", "--option", default="stage1")
    s.set_defaults(func=cmd_lernen)

    args = p.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
