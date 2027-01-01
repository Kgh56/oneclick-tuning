"""
Automatische Tests. Ausfuehren im Projektordner:

    python -m unittest discover tests

Arbeiten komplett in einem temporaeren Ordner, echte Daten werden nicht angefasst.
"""

import base64
import html
import io
import json
import random
import re
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as A
from flask.testing import FlaskClient


TEST_KONTO_SCHLUESSEL = "test-schluessel-fuer-das-kundenkonto-0000000000"


class ProgrammClient(FlaskClient):
    """Testet wie das Windows-Programm (die Kunden-Schnittstelle beantwortet nur das Programm),
    angemeldet mit dem Test-Kundenkonto "kunde@example.com"."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.environ_base["HTTP_USER_AGENT"] = "Mozilla/5.0 (Windows NT 10.0) Edg/130.0 OneClickProgramm/test"
        self.environ_base["HTTP_X_KONTO"] = TEST_KONTO_SCHLUESSEL


A.app.test_client_class = ProgrammClient          # noqa: E402
import oneclick          # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

GROESSE = 512 * 1024


def zufall(n: int, seed: int) -> bytearray:
    return bytearray(random.Random(seed).randbytes(n))


def neubau_abwarten(sekunden: float = 20):
    """Bis ein Index-Neubau im Hintergrund fertig ist (der schreibt sonst in den naechsten Testordner)."""
    ende = time.time() + sekunden
    while oneclick.index_neubau_laeuft() and time.time() < ende:
        time.sleep(0.02)


class Basis(unittest.TestCase):
    """Legt fuer jeden Test ein frisches Archiv in einem temporaeren Ordner an."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        oneclick.ARCHIV, oneclick.INDEX_DATEI = d / "archiv", d / "index.json"
        oneclick.OPTIONEN_DATEI = d / "optionen.json"
        oneclick.NAMEN_DATEI = d / "loesung_namen.json"
        A.AUFTRAEGE, A.BENUTZER_DATEI, A.CONFIG_DATEI = d / "auftraege", d / "benutzer.json", d / "config.json"
        A.EINGANG = d / "eingang"
        A.EIGENE = d / "eigene"
        A.TICKETS = d / "tickets"
        A.INSTALLATIONEN = d / "installationen.json"
        A.DOWNLOADS = d / "downloads.json"
        A.UMSATZ_DATEI = d / "umsatz.json"
        A.SHOP_DATEI, A.BESTELLUNGEN_DATEI = d / "shop.json", d / "bestellungen.json"
        A.speichere_config({"archiv_sofort": False})   # alte Tests pruefen den Ablauf mit Freigabe; Sofort-Kauf siehe test_sofort_kauf_*
        A.SICHERUNGEN = d / "sicherungen"
        A.neuaufbau.update(laeuft=False, text="")
        A.AUFTRAEGE.mkdir()
        A.versuche.clear()
        self.telegram = []
        A.telegram_api = lambda m, daten, timeout=15: self.telegram.append((m, daten)) or {
            "ok": True, "result": {"message_id": 1}}
        A.BENUTZER_DATEI.write_text(json.dumps({"chef": {"pw": generate_password_hash("Geheim123"), "rolle": "admin"}}))
        A.KUNDEN_DATEI = d / "kunden.json"
        A.KUNDEN_DATEI.write_text(json.dumps({"kunde@example.com": {
            "name": "kunde@example.com", "pw": generate_password_hash("Kunde12345"), "seit": "2026-01-01T00:00:00",
            "schluessel": [{"hash": A.geraet_hash(TEST_KONTO_SCHLUESSEL), "seit": "2026-01-01T00:00:00"}]}}))

        # Golf: Original mit Softwarenummer, Stage 1 (viele Aenderungen) und Start/Stopp
        self.golf = zufall(GROESSE, 1)
        self.golf[0x100:0x120] = b"EDC17C46  1037541778 03L906018JL"
        self.stage1 = bytearray(self.golf)
        self.stellen = []
        rnd = random.Random(5)
        for _ in range(20):
            off, laenge = rnd.randrange(0x8000, GROESSE - 0x400), rnd.randrange(2, 200)
            self.stellen.append((off, laenge))
            for i in range(laenge):
                self.stage1[off + i] ^= 0x5A
        self.startstopp = bytearray(self.golf)
        self.startstopp[0x7000:0x7004] = b"\0\0\0\0"
        self.ablegen("Golf7", {"Golf7_ORI.bin": self.golf, "Golf7_Stage1.bin": self.stage1,
                               "Golf7_StartStop.bin": self.startstopp})
        # BMW: nur Stage 1
        self.bmw = zufall(GROESSE, 2)
        self.bmw_st1 = bytearray(self.bmw)
        self.bmw_st1[0x9000:0x9010] = bytes(16)
        self.ablegen("BMW", {"ori.bin": self.bmw, "stage1.bin": self.bmw_st1})
        oneclick.baue_index()

    def tearDown(self):
        neubau_abwarten()   # sonst schreibt ein Hintergrund-Neubau noch in den Testordner, waehrend er geloescht wird
        self.tmp.cleanup()

    def ablegen(self, name, dateien):
        ordner = oneclick.ARCHIV / name
        ordner.mkdir(parents=True)
        for n, d in dateien.items():
            (ordner / n).write_bytes(bytes(d))

    def mit_fin(self):
        """Golf-Original mit anderer Fahrgestellnummer (weit weg von allen Tuning-Stellen)."""
        v = bytearray(self.golf)
        v[0x200:0x211] = b"WVWZZZAUZHW123456"
        return v


class KernTests(Basis):
    def test_identisch_alle_optionen(self):
        _, l = oneclick.finde_loesungen(bytes(self.golf))
        self.assertEqual(set(l), {"stage1", "startstopp"})
        self.assertEqual(l["stage1"]["daten"], bytes(self.stage1))
        self.assertEqual(l["stage1"]["art"], "identisch")

    def test_nur_vorhandene_optionen(self):
        _, l = oneclick.finde_loesungen(bytes(self.bmw))
        self.assertEqual(set(l), {"stage1"})

    def test_andere_fin_gleiche_stellen(self):
        v = self.mit_fin()
        _, l = oneclick.finde_loesungen(bytes(v))
        erwartet = bytearray(v)
        for off, laenge in self.stellen:
            erwartet[off:off + laenge] = self.stage1[off:off + laenge]
        self.assertEqual(l["stage1"]["daten"], bytes(erwartet))
        self.assertEqual(l["stage1"]["art"], "gleiche Stellen")

    def test_nur_identisch_schaltet_gleiche_stellen_ab(self):
        _, l = oneclick.finde_loesungen(bytes(self.mit_fin()), nur_identisch=True)
        self.assertEqual(l, {})

    def test_ein_byte_im_kennfeld_anders(self):
        v = self.mit_fin()
        off, _ = self.stellen[3]
        v[off] ^= 1
        _, l = oneclick.finde_loesungen(bytes(v))
        self.assertNotIn("stage1", l)
        self.assertIn("startstopp", l)   # Start/Stopp-Stelle ist unberuehrt

    def test_ein_byte_neben_kennfeld_anders(self):
        v = self.mit_fin()
        off, _ = self.stellen[3]
        v[off - 5] ^= 1
        _, l = oneclick.finde_loesungen(bytes(v))
        self.assertNotIn("stage1", l)

    def test_andere_softwarenummer(self):
        v = self.mit_fin()
        v[0x10A:0x114] = b"1037999999"
        _, l = oneclick.finde_loesungen(bytes(v))
        self.assertEqual(l, {})

    def test_verschoben_kein_treffer(self):
        v = bytearray(self.golf)
        v[0x4000:0x4000] = b"x" * 64
        _, l = oneclick.finde_loesungen(bytes(v[:GROESSE]))
        self.assertEqual(l, {})

    def test_fremd_und_andere_groesse(self):
        self.assertEqual(oneclick.finde_loesungen(bytes(zufall(GROESSE, 9)))[1], {})
        self.assertEqual(oneclick.finde_loesungen(bytes(self.golf[:1000]))[1], {})

    def test_rueckruesten_identisch(self):
        _, l = oneclick.finde_loesungen(bytes(self.stage1))
        self.assertIn("original", l)
        self.assertEqual(l["original"]["daten"], bytes(self.golf))
        self.assertEqual(l["original"]["art"], "identisch")

    def test_rueckruesten_andere_fin(self):
        v = bytearray(self.stage1)
        v[0x200:0x211] = b"WVWZZZAUZHW123456"
        _, l = oneclick.finde_loesungen(bytes(v))
        erwartet = bytearray(v)
        for off, laenge in self.stellen:
            erwartet[off:off + laenge] = self.golf[off:off + laenge]
        self.assertEqual(l["original"]["daten"], bytes(erwartet))   # FIN bleibt vom Kunden
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(v), nur_identisch=True)[1])

    def test_rueckruesten_fremdes_tuning(self):
        v = bytearray(self.stage1)
        off, _ = self.stellen[2]
        v[off] ^= 1   # anderes Tuning an einer Stage-1-Stelle
        l = oneclick.finde_loesungen(bytes(v))[1]
        # kein 100-%-Treffer mehr, nur noch ueber die Softwarenummer (Admin prueft)
        self.assertEqual(l["original"]["art"], "softwarenummer")
        self.assertEqual(l["original"]["daten"], bytes(self.golf))

    def test_original_kein_rueckruesten(self):
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(self.golf))[1])

    def test_kombiniere(self):
        basis = bytes(10)
        a, b = bytearray(basis), bytearray(basis)
        a[1], b[5] = 7, 9
        self.assertEqual(oneclick.kombiniere(basis, [bytes(a), bytes(b)]), bytes([0, 7, 0, 0, 0, 9, 0, 0, 0, 0]))
        b[1] = 7   # gleiche Aenderung an gleicher Stelle ist ok
        self.assertIsNotNone(oneclick.kombiniere(basis, [bytes(a), bytes(b)]))
        b[1] = 8   # unterschiedlich -> nicht kombinierbar
        self.assertIsNone(oneclick.kombiniere(basis, [bytes(a), bytes(b)]))

    def nur_original_ablegen(self):
        """Archiv-Eintrag ohne Tuning-File: nur das Original (mit Softwarenummer)."""
        self.mazda = zufall(GROESSE, 31)
        self.mazda[0x100:0x120] = b"EDC17CP42 1037399999 0281099999 "
        self.ablegen("Mazda_nur_ORI", {"Mazda_ORI.bin": self.mazda})
        oneclick.baue_index()

    def fremdes_tuning(self, basis, anzahl=3000):
        mod = bytearray(basis)
        rnd = random.Random(77)
        for _ in range(anzahl):
            mod[rnd.randrange(0x10000, GROESSE)] ^= 0x33
        return mod

    def test_rueckruesten_ueber_softwarenummer(self):
        self.nur_original_ablegen()
        _, l = oneclick.finde_loesungen(bytes(self.fremdes_tuning(self.mazda)))
        self.assertEqual(set(l), {"original"})
        self.assertEqual(l["original"]["art"], "softwarenummer")
        self.assertEqual(l["original"]["daten"], bytes(self.mazda))

    def test_rueckruesten_neues_softwareformat_10sw(self):
        """Neuere Bosch-Steuergeraete (z. B. Mercedes EDC17CP57) schreiben '10SW054399' statt '1037...'."""
        ori = zufall(GROESSE, 31)
        ori[0x300:0x340] = b"46/1/EDC17CP57/1/P695//P_695_GHB0__CV1923 10SW054399P695GHB0"[:0x40]
        self.assertEqual(oneclick.erkenne(bytes(ori))["bosch_sw"], ["10SW054399"])
        self.ablegen("MB", {"ori.bin": ori})
        oneclick.baue_index()
        st1 = bytearray(ori)
        for off in range(0x9000, 0x9000 + 3000, 3):   # fremde Stage 1, nur Original im Archiv
            st1[off] ^= 0x21
        _, l = oneclick.finde_loesungen(bytes(st1))
        self.assertEqual((l["original"]["art"], l["original"]["daten"]), ("softwarenummer", bytes(ori)))
        i = st1.find(b"10SW054399")
        st1[i:i + 10] = b"10SW054400"   # andere Software -> nichts
        self.assertEqual(oneclick.finde_loesungen(bytes(st1))[1], {})

    def test_rueckruesten_continental(self):
        """Continental-Steuergeraete haben keine Bosch-Nummer, sondern Kennungen wie A2C118827000005 / A3C0351190001."""
        ori = zufall(GROESSE, 41)
        ori[0x10A8:0x10C0] = b"A2C118827000005 FOIX\x00\x00\x00\x00"
        ori[0x1150:0x1160] = b"A3C0351190001   "
        info = oneclick.erkenne(bytes(ori))
        self.assertEqual((info["bosch_sw"], info["conti_nr"]), ([], ["A2C118827000005", "A3C0351190001"]))
        self.assertEqual(oneclick.software_nummern(info), ["A2C118827000005", "A3C0351190001"])
        self.ablegen("Conti", {"ori.bin": ori})
        oneclick.baue_index()
        fremd = bytearray(ori)
        for off in range(0x9000, 0x9000 + 66, 3):   # fremdes Tuning, nur das Original liegt im Archiv
            fremd[off] ^= 0x21
        _, l = oneclick.finde_loesungen(bytes(fremd))
        self.assertEqual((l["original"]["art"], l["original"]["daten"]), ("softwarenummer", bytes(ori)))
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(ori))[1])   # Original selbst -> nichts
        andere = bytearray(fremd)
        andere[0x10A8:0x10B7] = b"A2C118827000006"   # anderer Software-Stand -> kein Angebot
        self.assertEqual(oneclick.finde_loesungen(bytes(andere))[1], {})

    def test_index_nach_update_im_hintergrund(self):
        """Neue INDEX_VERSION nach einem Update: Anfragen warten NICHT auf das Neu-Einlesen (bei grossem Archiv
        haette das den Server minutenlang blockiert), der alte Index gilt so lange weiter."""
        alt = json.loads(oneclick.INDEX_DATEI.read_text())
        alt["version"] = oneclick.INDEX_VERSION - 1
        for e in alt["eintraege"]:
            e.pop("conti_nr", None)   # so sah der Index vor dem Update aus
        oneclick.INDEX_DATEI.write_text(json.dumps(alt))
        with oneclick.INDEX_SPERRE:   # Neu-Einlesen haengt fest (z. B. riesiges Archiv) ...
            idx = oneclick.lade_index()
            self.assertEqual(idx["version"], oneclick.INDEX_VERSION - 1)   # ... trotzdem sofort eine Antwort
            self.assertTrue(oneclick.index_neubau_laeuft())
            info, l = oneclick.finde_loesungen(bytes(self.golf))           # und alles funktioniert mit dem alten Index
            self.assertIn("stage1", l)
            oneclick.lade_index()   # kein zweites Neu-Einlesen
            self.assertEqual(sum(t.name == "index-neu" for t in threading.enumerate()), 1)
        for _ in range(200):
            if not oneclick.index_neubau_laeuft():
                break
            time.sleep(0.05)
        neu = oneclick.lade_index()
        self.assertEqual(neu["version"], oneclick.INDEX_VERSION)
        self.assertTrue(all("conti_nr" in e for e in neu["eintraege"]))

    def test_rueckruesten_softwarenummer_grenzen(self):
        self.nur_original_ablegen()
        # Original selbst hochgeladen -> nichts zurueckzuruesten
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(self.mazda))[1])
        # zu viel veraendert (> 5 %) -> kein Angebot
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(self.fremdes_tuning(self.mazda, 60000)))[1])
        # andere Softwarenummer -> kein Angebot
        v = self.fremdes_tuning(self.mazda)
        v[0x10A:0x114] = b"1037888888"
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(v))[1])
        # Softwarenummer nicht lesbar -> kein Angebot
        v = self.fremdes_tuning(self.mazda)
        v[0x10A:0x114] = bytes(10)
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(v))[1])
        # Einstellung "nur identisch" schaltet es ab
        self.assertNotIn("original", oneclick.finde_loesungen(bytes(self.fremdes_tuning(self.mazda)), nur_identisch=True)[1])

    def test_dateinamen_erkennung(self):
        k = oneclick.klassifiziere
        self.assertEqual(k(["Golf_ORI.bin", "Golf_Stage1.bin"]), ("Golf_ORI.bin", {"stage1": "Golf_Stage1.bin"}))
        self.assertEqual(k(["a.ori", "a_mod.bin"]), ("a.ori", {"stage1": "a_mod.bin"}))
        self.assertEqual(k(["x original.bin", "x st2.bin", "x vmax.bin"])[1], {"stage2": "x st2.bin", "vmax": "x vmax.bin"})
        self.assertEqual(k(["eins.bin", "zwei.bin"]), (None, {}))
        self.assertEqual(k(["ori.bin", ".tmp.bin", "x.sync-conflict.bin"]), ("ori.bin", {}))


class WebTests(Basis):
    def setUp(self):
        super().setUp()
        self.kunde = self.client()

    def client(self):
        c = A.app.test_client()
        c.get("/")
        with c.session_transaction() as s:
            c.csrf = s["csrf"]
        return c

    def admin(self):
        c = self.client()
        c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        with c.session_transaction() as s:
            c.csrf = s["csrf"]
        return c

    # --- Kunde = Windows-Programm (Schnittstelle /api/...) ---
    def hochladen(self, daten, name="kunde.bin"):
        r = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(daten)), name)},
                            content_type="multipart/form-data")
        return r.json["id"] if r.status_code == 200 else None

    def angebot(self, aid):
        """{schluessel: Anzeigename} der Loesungen, die das Programm anzeigt."""
        return {o["key"]: o["name"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]}

    def laden(self, aid):
        return self.kunde.get(f"/api/auftrag/{aid}/download")

    def auftrag(self, aid):
        return json.loads((A.AUFTRAEGE / aid / "auftrag.json").read_text())

    def test_ablauf_komplett(self):
        aid = self.hochladen(self.golf)
        self.assertEqual(list(self.angebot(aid)), ["stage1", "startstopp"])
        self.assertEqual(self.laden(aid).status_code, 403)
        self.assertEqual(self.telegram, [])   # Meldung erst nach dem Bestellen

        self.bestellen(aid, "startstopp")
        self.assertEqual(self.auftrag(aid)["status"], "WARTET")
        self.assertEqual(self.laden(aid).status_code, 403)

        A.entscheide(aid, True, wer="test")
        d = self.laden(aid)
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.data, bytes(self.startstopp))

    def test_admin_downloads_ohne_cookie_wie_mac_app(self):
        """Die Mac-Admin-App (WebKit) laedt Downloads ein zweites Mal ohne Anmelde-Cookie. Die Links im Admin
        muessen trotzdem das echte File liefern - nicht die Anmeldeseite."""
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        a = self.admin()
        seite = a.get(f"/auftrag/{aid}").text
        links = {art: url for url, art in re.findall(r'href="((?:/api)?/auftrag/[0-9a-f]+/(original|download)\?dl=[0-9a-f.]+)"', seite)}
        self.assertEqual(set(links), {"original", "download"})
        mac = A.app.test_client()   # kein Cookie, keine Anmeldung
        r = mac.get(links["original"])
        self.assertEqual((r.status_code, r.data), (200, bytes(self.golf)))
        r = mac.get(links["download"])
        self.assertEqual((r.status_code, r.data), (200, bytes(self.stage1)))
        # Zeichen gilt nur fuer genau diesen Pfad, nur zum Herunterladen und nicht verfaelscht
        pfad, zeichen = links["original"].split("?")
        self.assertEqual(mac.get(f"/auftrag/{self.hochladen(self.golf)}/original?{zeichen}").status_code, 302)
        self.assertEqual(mac.get(pfad + "?dl=" + zeichen[3:-1] + ("0" if zeichen[-1] != "0" else "1")).status_code, 302)
        self.assertEqual(mac.get("/admin?" + zeichen).status_code, 302)
        self.assertEqual(mac.get(pfad).status_code, 302)
        abgelaufen = int(time.time()) - 5
        self.assertEqual(mac.get(f"{pfad}?dl={abgelaufen}.{A._download_signatur(pfad, abgelaufen)}").status_code, 302)
        # Ticket-Anhang und Archiv-ZIP
        archiv = a.get("/admin/archiv").text
        zip_link = re.search(r'href="(/admin/archiv\.zip\?dl=[0-9a-f.]+)"', archiv).group(1)
        r = mac.get(zip_link)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data[:2], b"PK")

    def test_ecu_von_hand_zuordnen(self):
        """Nicht erkanntes Steuergeraet (z. B. Delco E98) von Hand zuordnen - wird ueber die Nummern im File gemerkt."""
        e98 = zufall(GROESSE, 98)
        e98[0x10A8:0x10C0] = b"A2C118827000005 FOIX\x00\x00\x00\x00"
        e98[0x1150:0x1160] = b"A3C0351190001   "
        st1 = bytearray(e98)
        st1[0x8000:0x8040] = bytes(64)
        self.ablegen("E98_Kunde1", {"ori.bin": e98, "stage1.bin": st1})
        oneclick.baue_index()
        a = self.admin()
        aid = self.hochladen(e98, "e98.bin")
        self.assertEqual(self.auftrag(aid)["ecu"], "?")
        seite = a.get(f"/auftrag/{aid}").text
        self.assertIn("Zuordnen &amp; merken", seite)
        r = a.post("/admin/ecu", data={"csrf": a.csrf, "auftrag": aid, "ecu": "Delco E98"}, follow_redirects=True)
        self.assertIn("werden ab jetzt als „Delco E98“ erkannt", r.text)
        self.assertEqual((self.auftrag(aid)["ecu"], self.auftrag(aid)["ecu_gemerkt"]), ("Delco E98", True))
        self.assertEqual(A.lade_config()["ecu_zuordnung"]["A2C118827000005"], "Delco E98")
        eintrag = next(e for e in oneclick.lade_index()["eintraege"] if e["name"] == "E98_Kunde1")
        self.assertEqual(eintrag["ecu"], ["Delco E98"])
        # naechstes File mit diesen Nummern (fremdes Tuning) -> sofort erkannt, auch beim Kunden
        fremd = bytearray(e98)
        fremd[0x9000:0x9010] = b"\x11" * 16
        aid2 = self.hochladen(fremd, "fremd.bin")
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid2}").json["ecu"], "Delco E98")
        archiv = a.get("/admin/archiv").text
        self.assertIn("Delco E98", archiv)
        self.assertIn("A3C0351190001", archiv)
        # aendern (im Archiv) -> Auftraege und Index ziehen mit
        a.post("/admin/ecu", data={"csrf": a.csrf, "archiv": "E98_Kunde1", "ecu": "GM E98"})
        self.assertEqual(self.auftrag(aid)["ecu"], "GM E98")
        self.assertEqual(oneclick.erkenne(bytes(fremd))["ecu"], ["GM E98"])
        # vergessen -> wieder unbekannt
        a.post("/admin/ecu", data={"csrf": a.csrf, "vergessen": "GM E98"})
        self.assertEqual(A.lade_config()["ecu_zuordnung"], {})
        self.assertEqual(self.auftrag(aid)["ecu"], "?")
        self.assertEqual(next(e for e in oneclick.lade_index()["eintraege"] if e["name"] == "E98_Kunde1")["ecu"], [])
        # File ohne lesbare Nummern: nur fuer diesen Auftrag, mit Hinweis
        ohne = zufall(GROESSE, 99)
        aid3 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(ohne)), "ohne.bin")},
                               content_type="multipart/form-data").json["id"]   # keine Loesung -> Anfrage, Auftrag gibt es trotzdem
        r = a.post("/admin/ecu", data={"csrf": a.csrf, "auftrag": aid3, "ecu": "Delco E98"}, follow_redirects=True)
        self.assertIn("keine lesbare Software- oder Teilenummer – es wird über das File selbst", r.text)
        self.assertEqual(self.auftrag(aid3)["ecu"], "Delco E98")
        sha_ohne = oneclick.erkenne(bytes(ohne))["sha256"]
        self.assertEqual(A.lade_config()["ecu_zuordnung"], {f"sha256:{sha_ohne}": "Delco E98"})   # ueber das File gemerkt
        a.post("/admin/ecu", data={"csrf": a.csrf, "vergessen": "Delco E98"})
        self.assertEqual(A.lade_config()["ecu_zuordnung"], {})
        # selbst erkanntes Steuergeraet: kein Feld, Zuordnung ueberschreibt es nicht
        aid4 = self.hochladen(self.golf, "golf.bin")
        self.assertNotIn("Zuordnen &amp; merken", a.get(f"/auftrag/{aid4}").text)
        a.post("/admin/ecu", data={"csrf": a.csrf, "auftrag": aid4, "ecu": "Falsch"})
        self.assertEqual(oneclick.erkenne(bytes(self.golf))["ecu"], ["EDC17C46"])
        self.assertEqual(self.auftrag(aid4)["ecu"], "EDC17C46")
        # nur mit Admin-Anmeldung
        self.assertEqual(A.app.test_client().post("/admin/ecu", data={"auftrag": aid, "ecu": "x"}).status_code, 400)

    def test_ecu_im_archiv_ohne_nummern_bleibt_gemerkt(self):
        """Archiv-Eintrag ohne lesbare Software-/Teilenummer (z. B. winols-ford): von Hand eingetragenes Steuergeraet
        bleibt gespeichert - ueber das File selbst -, auch nach dem Neu-Einlesen und beim Kunden mit genau diesem File."""
        ford = zufall(GROESSE, 77)
        self.assertEqual(oneclick.software_nummern(oneclick.erkenne(bytes(ford))), [])
        st1 = bytearray(ford)
        st1[0x8000:0x8040] = bytes(64)
        self.ablegen("winols-ford", {"ori.bin": ford, "stage1.bin": st1})
        oneclick.baue_index()
        vorher = {p.name: p.read_bytes() for p in (oneclick.ARCHIV / "winols-ford").iterdir()}
        a = self.admin()
        r = a.post("/admin/ecu", data={"csrf": a.csrf, "archiv": "winols-ford", "ecu": "Ford SID208"}, follow_redirects=True)
        self.assertIn("über das File selbst als „Ford SID208“", html.unescape(r.text))
        eintrag = lambda: next(e for e in oneclick.lade_index()["eintraege"] if e["name"] == "winols-ford")   # noqa: E731
        self.assertEqual((eintrag()["ecu"], eintrag().get("ecu_gemerkt")), (["Ford SID208"], True))
        archiv = html.unescape(a.get("/admin/archiv").text)
        self.assertIn('value="Ford SID208"', archiv)                    # steht nach dem Speichern im Feld
        self.assertIn("File „winols-ford“", archiv)                      # Liste "von Hand zugeordnet"
        oneclick.baue_index()                                             # Neu einlesen: bleibt
        self.assertEqual(eintrag()["ecu"], ["Ford SID208"])
        aid = self.hochladen(ford, "kunde_ford.bin")                     # Kunde mit genau diesem Original
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["ecu"], "Ford SID208")
        aehnlich = bytearray(ford)                                        # anderes File, aber an allen Tuning-Stellen gleich
        aehnlich[0x100] ^= 0xFF
        aid2 = self.hochladen(aehnlich, "kunde_ford2.bin")
        self.assertEqual(list(self.angebot(aid2)), ["stage1"])
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid2}").json["ecu"], "Ford SID208")   # Name vom Archiv-Fahrzeug
        self.assertTrue(self.auftrag(aid2)["ecu_gemerkt"])                 # im Admin aenderbar
        fremd = zufall(GROESSE, 78)                                       # passt zu nichts -> bleibt unbekannt
        aid3 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(fremd)), "fremd.bin")},
                               content_type="multipart/form-data").json["id"]
        self.assertEqual(self.auftrag(aid3)["ecu"], "?")
        self.assertEqual({p.name: p.read_bytes() for p in (oneclick.ARCHIV / "winols-ford").iterdir()}, vorher)   # Archiv unveraendert

    def test_rundmail_an_alle_kunden(self):
        """Admin schreibt allen Kunden eine E-Mail (z. B. Support faellt aus): jeder einzeln, gesperrte nicht, doppelte einmal."""
        A.json_speichern(A.KUNDEN_DATEI, {
            "k1": {"name": "anna@example.com", "seit": "2026-01-01T10:00:00"},
            "k2": {"name": "ben@example.com", "seit": "2026-01-02T10:00:00"},
            "k3": {"name": "Ben@Example.com", "seit": "2026-01-03T10:00:00"},
            "k4": {"name": "gesperrt@example.com", "gesperrt": True},
            "k5": {"name": "keine-adresse"}})
        gesendet = []
        alt_senden, alt_pause = A.mail_senden, A.RUNDMAIL_PAUSE
        A.mail_senden = lambda an, betreff, text, **g: gesendet.append((an, betreff, text, g))
        A.RUNDMAIL_PAUSE = 0
        self.addCleanup(setattr, A, "mail_senden", alt_senden)
        self.addCleanup(setattr, A, "RUNDMAIL_PAUSE", alt_pause)
        A.rundmail_lauf.clear()
        A.rundmail_lauf["laeuft"] = False
        A.speichere_config({"smtp_host": "smtp.example.com", "smtp_absender": "info@example.com"})
        a = self.admin()
        seite = html.unescape(a.get("/admin/rundmail").text)
        self.assertIn("Geht an <b>2</b> Kundenkonto", seite)
        self.assertIn("Support fällt heute aus", seite)                     # Vorlage
        self.assertIn("Rundmail", html.unescape(a.get("/admin").text))      # im Menue
        felder = {"csrf": a.csrf, "betreff": "Support heute nicht erreichbar", "titel": "Heute kein Support",
                  "text": "Hallo,\n\nheute kein Support.\n\n<script>alert(1)</script>", "box": "Support geschlossen",
                  "box_unter": "Ab morgen wieder da"}
        v = a.post("/admin/rundmail", data={**felder, "aktion": "vorschau"}).text   # Vorschau im Design der E-Mails
        for text in ("Heute kein Support", "Support geschlossen", "Ab morgen wieder da", "weil du ein Kundenkonto", "/bilder/mail-logo.png"):
            self.assertIn(text, html.unescape(v))
        self.assertNotIn("<script>alert", v)
        a.post("/admin/rundmail", data={**felder, "aktion": "test", "test_an": "chef@example.com"})
        self.assertEqual([x[:2] for x in gesendet], [("chef@example.com", "[Test] Support heute nicht erreichbar")])
        gesendet.clear()
        r = a.post("/admin/rundmail", data={**felder, "aktion": "senden"}, follow_redirects=True)   # ohne Haekchen: nichts
        self.assertIn("Häkchen", html.unescape(r.text))
        self.assertEqual(gesendet, [])
        r = a.post("/admin/rundmail", data={**felder, "aktion": "senden", "bestaetigt": "1"})
        self.assertEqual(r.status_code, 302)
        for _ in range(250):
            if not A.rundmail_lauf.get("laeuft"):
                break
            time.sleep(0.02)
        self.assertEqual(sorted(x[0] for x in gesendet), ["anna@example.com", "ben@example.com"])   # jede Adresse einzeln
        self.assertTrue(all(x[3]["box"] == "Support geschlossen" and "Kundenkonto" in x[3]["hinweis"] for x in gesendet))
        letzte = A.lade_config()["rundmail_verlauf"][-1]
        self.assertEqual((letzte["betreff"], letzte["gesendet"], letzte["gesamt"]), ("Support heute nicht erreichbar", 2, 2))
        self.assertIn("Zuletzt verschickt", a.get("/admin/rundmail").text)
        self.assertEqual(a.get("/admin/rundmail/stand").json["gesendet"], 2)
        # Pflichtfelder, ohne Anmeldung, ohne CSRF
        r = a.post("/admin/rundmail", data={"csrf": a.csrf, "aktion": "senden", "bestaetigt": "1"}, follow_redirects=True)
        self.assertIn("Betreff und Text", html.unescape(r.text))
        self.assertEqual(A.app.test_client().get("/admin/rundmail").status_code, 302)
        self.assertEqual(a.post("/admin/rundmail", data={**felder, "aktion": "senden", "bestaetigt": "1", "csrf": "x"}).status_code, 400)
        self.assertEqual(len(gesendet), 2)

    def test_archiv_original_pruefen(self):
        """Im Archiv neben dem Steuergeraet: Original herunterladen und Kennungen ansehen - nur lesen, nichts aendern."""
        e98 = zufall(GROESSE, 98)
        e98[0x10A7:0x10C0] = b"\x00A2C118827000005 FOIX\x00\x00\x00\x00"
        e98[0x1FFF:0x2010] = b"\x00DELCO E98 1234\x00\x00"
        st1 = bytearray(e98)
        st1[0x8000:0x8040] = bytes(64)
        self.ablegen("E98_Kunde1", {"ori.bin": e98, "stage1.bin": st1})   # "Golf7" liegt schon im Test-Archiv
        oneclick.baue_index()
        vorher = {p.name: p.read_bytes() for p in (oneclick.ARCHIV / "E98_Kunde1").iterdir()}
        a = self.admin()
        archiv = a.get("/admin/archiv").text
        link = re.search(r'href="(/admin/archiv/E98_Kunde1/original\?dl=[0-9a-f.]+)"', archiv).group(1)
        self.assertIn('href="/admin/archiv/E98_Kunde1/kennungen"', archiv)
        r = a.get(link)
        self.assertEqual((r.status_code, r.data), (200, bytes(e98)))
        self.assertIn("E98_Kunde1_ORI.bin", r.headers["Content-Disposition"])
        r.close()
        r = A.app.test_client().get(link)
        self.assertEqual(r.status_code, 200)    # Mac-App: zweiter Abruf ohne Cookie
        r.close()
        seite = html.unescape(a.get("/admin/archiv/E98_Kunde1/kennungen").text)
        self.assertIn("A2C118827000005 FOIX", seite)
        self.assertIn("0x0010A8", seite)
        self.assertIn('class=wichtig><td><code>0x002000</code></td><td>DELCO E98 1234<', seite)   # typische Kennung oben
        self.assertNotRegex(seite.split("Weitere Texte")[1], r"<td>[^<]*[a-z][^<]*[A-Z][^< ]*</td>")   # kein Zeichensalat (gross/klein gemischt)
        golf = html.unescape(a.get("/admin/archiv/Golf7/kennungen").text).split("Weitere Texte")[0]
        for kennung in ["EDC17C46", "1037541778", "03L906018JL"]:   # die echten Nummern stehen bei den typischen Kennungen
            self.assertIn(kennung, golf)
        # unbekannt, Pfad-Tricks, ohne Anmeldung
        for name in ["Gibtsnicht", "..", "E98_Kunde1%2F..%2F.."]:
            self.assertEqual(a.get(f"/admin/archiv/{name}/original").status_code, 404)
        self.assertEqual(A.app.test_client().get("/admin/archiv/E98_Kunde1/original").status_code, 302)
        self.assertEqual(A.app.test_client().get("/admin/archiv/E98_Kunde1/kennungen").status_code, 302)
        self.assertEqual({p.name: p.read_bytes() for p in (oneclick.ARCHIV / "E98_Kunde1").iterdir()}, vorher)   # Archiv unveraendert

    def test_download_name_mit_firma(self):
        """Kunden bekommen: GH-MAPPING_<ihr Dateiname>_<Loesung>.bin - nie den Namen aus dem Archiv."""
        aid = self.hochladen(self.golf, "Golf7_ORI.bin")
        self.bestellen(aid, "stage1")
        A.entscheide(aid, True, wer="test")
        kopf = self.laden(aid).headers["Content-Disposition"]
        self.assertIn("GH-MAPPING_Golf7_ORI_stage1.bin", kopf)
        n = lambda datei, option="stage1": A.download_dateiname({"datei": datei, "option": option})
        self.assertEqual(n("GH-MAPPING_Golf7_ORI_stage1.bin", "original"), "GH-MAPPING_Golf7_ORI_stage1_original.bin")
        self.assertEqual(n("gh-mapping golf.ori"), "GH-MAPPING_golf_stage1.bin")
        self.assertEqual(n("GH-MAPPING.bin"), "GH-MAPPING_file_stage1.bin")
        self.assertEqual(n("Golf Prüfung.bin", "stage1+startstopp"), "GH-MAPPING_Golf Prüfung_stage1+startstopp.bin")

    def test_eigenes_file_kostenlos_fuer_admin(self):
        a = self.admin()
        self.assertEqual(self.kunde.get("/admin/eigenes-file").status_code, 302)   # nur Admin
        r = a.post("/admin/eigenes-file", data={"csrf": a.csrf, "datei": (io.BytesIO(bytes(self.golf)), "mein.bin")},
                   content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Stage 1", r.text)
        eid = re.search(r"/admin/eigenes-file/([0-9a-f]{32})", r.text).group(1)
        weiter = a.post(f"/admin/eigenes-file/{eid}", data={"csrf": a.csrf, "option": ["stage1", "startstopp"]})
        self.assertEqual(weiter.status_code, 302)
        # Mac-Admin-App: macOS holt den Download ein zweites Mal - ohne Cookie und ohne Formulardaten
        d = A.app.test_client().get(weiter.headers["Location"])
        self.assertEqual(d.status_code, 200)
        erwartet = bytearray(self.stage1)
        erwartet[0x7000:0x7004] = self.startstopp[0x7000:0x7004]
        self.assertEqual(d.data, bytes(erwartet))
        self.assertIn("mein_stage1+startstopp.bin", d.headers["Content-Disposition"])
        self.assertEqual(self.telegram, [])        # keine Meldung
        self.assertEqual(list(A.AUFTRAEGE.glob("*/auftrag.json")), [])   # kein Auftrag
        self.assertEqual(self.kunde.post(f"/admin/eigenes-file/{eid}", data={"csrf": self.kunde.csrf,
                                         "option": "stage1"}).status_code, 302)   # Kunde kommt nicht ran
        self.assertIn("nicht mehr da", a.post("/admin/eigenes-file/" + "0" * 32, data={"csrf": a.csrf},
                                              follow_redirects=True).text)

    def test_ganzes_archiv_neu_sortieren_und_zurueckholen(self):
        a = self.admin()
        vorher = sorted(e["name"] for e in oneclick.lade_index()["eintraege"])
        self.assertTrue(vorher)
        dateien = sum(1 for p in oneclick.ARCHIV.rglob("*") if p.is_file())

        def warten():
            for _ in range(200):
                if not A.neuaufbau["laeuft"]:
                    return
                time.sleep(0.05)

        # ohne Bestaetigung passiert nichts
        a.post("/admin/archiv/alles", data={"csrf": a.csrf, "aktion": "loeschen", "bestaetigung": "ja"})
        warten()
        self.assertEqual(sorted(e["name"] for e in oneclick.lade_index()["eintraege"]), vorher)

        a.post("/admin/archiv/alles", data={"csrf": a.csrf, "aktion": "sortieren", "bestaetigung": "alles"})
        warten()
        self.assertEqual(oneclick.lade_index()["eintraege"], [])
        stapel = A.alle_stapel()
        namen = [d["name"] for s in stapel for d in s["dateien"]]
        self.assertEqual(len(namen), dateien)
        self.assertTrue(all("__" in n for n in namen))
        self.assertIn("unter „Sortieren“", a.get("/admin/archiv").text)
        sich = A.sicherungen()
        self.assertEqual(len(sich), 1)

        # Kunde bekommt jetzt nichts mehr, Admin holt die Sicherung zurueck
        r = a.post(f"/admin/sicherung/{sich[0]['name']}", data={"csrf": a.csrf, "aktion": "zurueck"}, follow_redirects=True)
        self.assertIn("zurückgeholt", r.text)
        self.assertEqual(sorted(e["name"] for e in oneclick.lade_index()["eintraege"]), vorher)
        self.assertEqual(A.sicherungen(), [])   # leeres Archiv wird nicht extra gesichert

        # Alles loeschen + Sicherung loeschen
        a.post("/admin/archiv/alles", data={"csrf": a.csrf, "aktion": "loeschen", "bestaetigung": "ALLES"})
        warten()
        self.assertEqual(oneclick.lade_index()["eintraege"], [])
        name = A.sicherungen()[0]["name"]
        a.post(f"/admin/sicherung/{name}", data={"csrf": a.csrf, "aktion": "loeschen"})
        self.assertEqual(A.sicherungen(), [])
        self.assertEqual(self.kunde.post("/admin/archiv/alles", data={"csrf": self.kunde.csrf, "aktion": "loeschen",
                                                                      "bestaetigung": "ALLES"}).status_code, 302)

    def test_kundenseite_im_browser_und_als_iphone_app(self):
        pc = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36 Edg/130"}
        handy = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"}
        a = self.admin()
        for c, ua in ((self.kunde, pc), (self.kunde, handy), (a, pc)):        # Anmeldung + alles aus dem Programm, in jedem Browser
            r = c.get("/", headers=ua)
            self.assertEqual(r.status_code, 200)
            self.assertIn('id="zone"', r.text)
            self.assertIn('id="konto-dialog"', r.text)
            self.assertIn('<link rel="manifest" href="/app.webmanifest">', r.text)
            self.assertIn('<a href="/impressum" target="_blank">Impressum</a>', r.text)   # Rechtliches direkt von der Startseite
            self.assertNotIn("/download/", r.text)
        self.assertIn('id="zone"', self.kunde.get("/").text)                 # alte Programme bekommen dieselbe Seite
        self.assertEqual(self.kunde.get("/?bezahlt=abc", headers=handy).status_code, 200)   # zurueck von Stripe
        self.assertTrue(self.kunde.get("/app", headers=handy).headers["Location"].endswith("/"))
        info = self.kunde.get("/info", headers=pc)                           # Infoseite ohne Download
        self.assertEqual(info.status_code, 200)
        self.assertNotIn("/download/", info.text)
        self.assertIn('<a class="btn" href="/">', info.text)
        r = self.kunde.get("/programm", headers=pc)
        self.assertEqual(r.status_code, 301)
        self.assertTrue(r.headers["Location"].endswith("/info"))
        # Schnittstelle: Kundenseite (mit Kennung), Programm und Admin erlaubt; fremde Abfragen nicht
        web = {**pc, "X-OneClick-App": "web"}
        self.assertEqual(self.kunde.get("/api/info", headers=pc).status_code, 403)
        self.assertEqual(self.kunde.post("/api/pruefen", headers=pc).status_code, 403)
        self.assertEqual(self.kunde.get("/api/info", headers=web).json["firma"], "OneClick Solutions")
        self.assertEqual(self.kunde.get("/api/info").json["firma"], "OneClick Solutions")
        # App fuer den Home-Bildschirm (iPhone): Manifeste und Symbole fuer Kunde und Admin
        m = self.kunde.get("/app.webmanifest")
        self.assertEqual((m.mimetype, m.json["start_url"], m.json["display"]), ("application/manifest+json", "/", "standalone"))
        self.assertEqual(self.kunde.get("/admin.webmanifest").json["start_url"], "/admin")
        self.assertEqual(self.kunde.get("/nix.webmanifest").status_code, 404)
        for name in ("app-180.png", "app-192.png", "app-512.png", "admin-180.png", "admin-192.png", "admin-512.png"):
            r = self.kunde.get("/icons/" + name)
            self.assertEqual((r.status_code, r.mimetype), (200, "image/png"))
        self.assertEqual(self.kunde.get("/icons/app-999.png").status_code, 404)
        self.assertEqual(self.kunde.get("/apple-touch-icon.png").mimetype, "image/png")
        self.assertEqual(a.get("/api/info", headers=pc).status_code, 200)
        self.assertEqual(a.get("/admin", headers=pc).status_code, 200)        # Admin-Bereich im Browser
        self.assertEqual(self.kunde.get("/bilder/programm-auswahl.webp", headers=pc).status_code, 200)
        self.assertEqual(self.kunde.get("/bilder/../app.py").status_code, 404)
        self.assertEqual(self.kunde.get("/impressum", headers=pc).status_code, 200)
        self.assertNotIn("nur_programm", a.get("/admin/einstellungen").text)  # kein Schalter mehr
        self.assertIn('rel="icon"', self.kunde.get("/info", headers=pc).text)    # Infoseite mit blauem Logo
        r = self.kunde.get("/favicon.ico", headers=pc)
        self.assertEqual((r.status_code, r.mimetype), (200, "image/x-icon"))

    def test_support_tickets(self):
        A.speichere_config({"telegram_chat_id": "1"})
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        k = self.kunde
        # neues Ticket zum Auftrag
        r = k.post("/api/ticket", json={"thema": "auto", "text": "Motorleuchte an, P0299", "auftrag": aid, "kontakt": "Max 0171"})
        self.assertEqual(r.status_code, 200)
        t = r.json
        self.assertEqual((t["status"], t["thema_text"], t["auftrag"]), ("OFFEN", "Fehler am Auto nach dem Aufspielen", aid))
        self.assertEqual(k.get(f"/api/ticket/{t['id']}").json["nachrichten"][0]["text"], "Motorleuchte an, P0299")
        # Telegram: nur Nummer + Thema, kein Text, kein Kontakt
        for _ in range(50):   # Meldung laeuft im Hintergrund
            tg = [d["text"] for m, d in self.telegram if m == "sendMessage" and "Ticket" in d["text"]]
            if tg:
                break
            time.sleep(0.05)
        self.assertTrue(tg)
        self.assertFalse(any("P0299" in x or "Max" in x for x in tg))
        # Pruefungen
        self.assertEqual(k.post("/api/ticket", json={"thema": "x", "text": "hallo"}).status_code, 422)
        self.assertEqual(k.post("/api/ticket", json={"thema": "file", "text": ""}).status_code, 422)
        self.assertEqual(k.get("/api/ticket/" + "0" * 32).status_code, 404)
        self.assertEqual(k.get("/api/ticket/../x").status_code, 404)
        self.assertEqual(k.post("/api/ticket", json={"thema": "file", "text": "hallo"},
                                headers={"User-Agent": "Mozilla/5.0 Chrome"}).status_code, 403)   # nur das Programm
        # Admin sieht und antwortet
        a = self.admin()
        self.assertIn("#" + t["kurz"], a.get("/admin/tickets").text)
        self.assertIn("Tickets (1)", a.get("/admin").text)
        seite = a.get(f"/admin/ticket/{t['id']}").text
        self.assertIn("Motorleuchte an", seite)
        self.assertIn("Max 0171", seite)
        a.post(f"/admin/ticket/{t['id']}", data={"csrf": a.csrf, "aktion": "antworten", "text": "Bitte Fehlerspeicher löschen."})
        neu = k.get(f"/api/ticket/{t['id']}").json
        self.assertEqual((neu["status"], neu["nachrichten"][-1]["von"]), ("BEANTWORTET", "admin"))
        # Kunde antwortet -> wieder offen; schliessen
        self.assertEqual(k.post(f"/api/ticket/{t['id']}/nachricht", json={"text": "Danke, geht wieder."}).json["status"], "OFFEN")
        a.post(f"/admin/ticket/{t['id']}", data={"csrf": a.csrf, "aktion": "schliessen"})
        self.assertEqual(k.get(f"/api/ticket/{t['id']}").json["status"], "GESCHLOSSEN")
        self.assertEqual(self.kunde.get(f"/admin/ticket/{t['id']}", headers={"User-Agent": "x"}).status_code, 302)   # nur Admin
        # Nachladen im Admin (Ticket-Seite + Liste)
        self.assertEqual(len(a.get(f"/admin/ticket/{t['id']}/daten").json["nachrichten"]), 3)
        self.assertIn(t["id"], json.dumps(a.get("/admin/tickets/stand").json))
        self.assertEqual(self.kunde.get(f"/admin/ticket/{t['id']}/daten", headers={"User-Agent": "x"}).status_code, 302)
        self.assertTrue(k.get("/api/info").json["ui"])                       # Stand der Oberflaeche fuer den Update-Knopf
        # Aufraeumen nach der Frist
        A.speichere_config({"aufbewahrung_tage": 1})
        alt = A.finde_ticket(t["id"]); alt["nachrichten"][-1]["zeit"] = "2020-01-01T00:00:00"; A.speichere_ticket(alt)
        A.aufraeumen()
        self.assertIsNone(A.finde_ticket(t["id"]))

    def test_kunden_upload_mit_abgas_namen_abgelehnt(self):
        for name in ["golf_dpf_off.bin", "A4 EGR OFF.bin", "passat_adblue_delete.ori", "x_kat-off.bin"]:
            r = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(self.golf)), name)}, content_type="multipart/form-data")
            self.assertEqual(r.status_code, 422, name)
            self.assertIn("Abgasreinigung", r.json["fehler"])
        for name in ["golf_ori.bin", "Lambda_Sonde_Test_ORI.bin", "katalog.bin", "Golf 7 Stage1 Kat.bin"]:   # keine Abschaltung
            r = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(self.golf)), name)}, content_type="multipart/form-data")
            self.assertEqual(r.status_code, 200, name)

    def test_ticket_datei_vom_admin(self):
        k, a = self.kunde, self.admin()
        t = k.post("/api/ticket", json={"thema": "file", "text": "Ruckelt im Teillastbereich"}).json
        url = f"/admin/ticket/{t['id']}"
        inhalt = b"\x01\x02neues-file" * 100
        # File ohne Text in den Chat
        a.post(url, data={"csrf": a.csrf, "aktion": "antworten", "text": "",
                          "datei": (io.BytesIO(inhalt), "Golf_stage1_v2.bin")}, content_type="multipart/form-data")
        n = k.get(f"/api/ticket/{t['id']}").json["nachrichten"][-1]
        self.assertEqual((n["von"], n["datei"]["name"], n["datei"]["groesse"]), ("admin", "Golf_stage1_v2.bin", len(inhalt)))
        r = k.get(f"/api/ticket/{t['id']}/datei/{n['datei']['id']}")
        self.assertEqual((r.status_code, r.data), (200, inhalt))
        self.assertIn("Golf_stage1_v2.bin", r.headers["Content-Disposition"])
        self.assertEqual(a.get(f"{url}/datei/{n['datei']['id']}").data, inhalt)          # Admin sieht es auch
        self.assertIn("Golf_stage1_v2.bin", a.get(url).text)
        # falsche Kennung / fremder Browser / ohne Admin
        self.assertEqual(k.get(f"/api/ticket/{t['id']}/datei/" + "0" * 12).status_code, 404)
        self.assertEqual(k.get(f"/api/ticket/{t['id']}/datei/../../x").status_code, 404)
        self.assertEqual(k.get(f"/api/ticket/{t['id']}/datei/{n['datei']['id']}",
                               headers={"User-Agent": "Mozilla/5.0 Chrome"}).status_code, 403)
        self.assertEqual(self.kunde.get(f"{url}/datei/{n['datei']['id']}", headers={"User-Agent": "x"}).status_code, 302)
        # leeres File und gesperrter Name werden abgelehnt, ohne Text und File passiert nichts
        anzahl = len(k.get(f"/api/ticket/{t['id']}").json["nachrichten"])
        a.post(url, data={"csrf": a.csrf, "aktion": "antworten", "text": "",
                          "datei": (io.BytesIO(b""), "leer.bin")}, content_type="multipart/form-data")
        a.post(url, data={"csrf": a.csrf, "aktion": "antworten", "text": "",
                          "datei": (io.BytesIO(b"x"), "golf_dpf_off.bin")}, content_type="multipart/form-data")
        a.post(url, data={"csrf": a.csrf, "aktion": "antworten", "text": "  "})
        self.assertEqual(len(k.get(f"/api/ticket/{t['id']}").json["nachrichten"]), anzahl)
        # Aufraeumen loescht auch die Anhaenge
        A.speichere_config({"aufbewahrung_tage": 1})
        alt = A.finde_ticket(t["id"]); alt["nachrichten"][-1]["zeit"] = "2020-01-01T00:00:00"; A.speichere_ticket(alt)
        A.aufraeumen()
        self.assertFalse((A.TICKETS / "anhang" / t["id"]).exists())

    def test_ticket_datei_vom_kunden(self):
        k, a = self.kunde, self.admin()
        mp = {"content_type": "multipart/form-data"}
        # neues Ticket direkt mit Datei
        t = k.post("/api/ticket", data={"thema": "file", "text": "Hier mein neu ausgelesenes File",
                                        "datei": (io.BytesIO(b"ORI" * 50), "ausgelesen.bin")}, **mp).json
        d = t["nachrichten"][0]["datei"]
        self.assertEqual((d["name"], d["groesse"]), ("ausgelesen.bin", 150))
        self.assertEqual(a.get(f"/admin/ticket/{t['id']}/datei/{d['id']}").data, b"ORI" * 50)   # Admin laedt es
        self.assertIn("ausgelesen.bin", a.get(f"/admin/ticket/{t['id']}").text)
        # Nachricht nur mit Datei (ohne Text) ist erlaubt
        neu = k.post(f"/api/ticket/{t['id']}/nachricht", data={"text": "", "datei": (io.BytesIO(b"\x89PNG.."), "fehler.png")}, **mp).json
        self.assertEqual((neu["nachrichten"][-1]["text"], neu["nachrichten"][-1]["datei"]["name"], neu["status"]), ("", "fehler.png", "OFFEN"))
        # Umlaute im Namen bleiben lesbar (statt "Pr-fstand-Log.csv")
        neu = k.post(f"/api/ticket/{t['id']}/nachricht", data={"text": "", "datei": (io.BytesIO(b"rpm;boost"), "Prüfstand Lög ß.csv")}, **mp).json
        self.assertEqual(neu["nachrichten"][-1]["datei"]["name"], "Pruefstand-Loeg-ss.csv")
        mac = "Prüfstand.csv"   # so liefert der Mac Umlaute oft (zerlegt)
        neu = k.post(f"/api/ticket/{t['id']}/nachricht", data={"text": "", "datei": (io.BytesIO(b"x"), mac)}, **mp).json
        self.assertEqual(neu["nachrichten"][-1]["datei"]["name"], "Pruefstand.csv")
        # ohne Text und ohne Datei / leer / gesperrter Name -> abgelehnt
        url = f"/api/ticket/{t['id']}/nachricht"
        self.assertEqual(k.post(url, data={"text": ""}, **mp).status_code, 422)
        self.assertEqual(k.post(url, data={"text": "x", "datei": (io.BytesIO(b""), "leer.bin")}, **mp).status_code, 422)
        self.assertEqual(k.post(url, data={"text": "x", "datei": (io.BytesIO(b"1"), "egr_off.bin")}, **mp).status_code, 422)
        self.assertEqual(k.post("/api/ticket", data={"thema": "file", "text": "hallo du",
                                                     "datei": (io.BytesIO(b"1"), "dpf_off.bin")}, **mp).status_code, 422)
        self.assertEqual(k.post("/api/ticket/" + "0" * 32 + "/nachricht", data={"text": "", "datei": (io.BytesIO(b"1"), "a.bin")}, **mp).status_code, 404)
        # zu gross (Grenze 16 MB fuer Kunden)
        self.assertEqual(k.post(url, data={"text": "x", "datei": (io.BytesIO(b"0" * (17 * 1024 * 1024)), "riesig.bin")}, **mp).status_code, 413)
        # JSON geht weiterhin
        self.assertEqual(k.post(url, json={"text": "nur Text"}).status_code, 200)
        self.assertEqual(len(list((A.TICKETS / "anhang" / t["id"]).iterdir())), 4)

    def test_installationen_zaehlen(self):
        k = self.kunde
        ids = ["a" * 32, "b" * 32, "c" * 32]
        for i, kennung in enumerate(ids):
            self.assertEqual(k.post("/api/hallo", json={"id": kennung, "plattform": "mac" if i == 2 else "windows", "version": "3.19"}).status_code, 200)
        k.post("/api/hallo", json={"id": ids[0], "plattform": "windows", "version": "3.20"})   # Neustart: zaehlt nicht doppelt
        for falsch in [{}, {"id": "x"}, {"id": "A" * 32}, {"id": "../" + "a" * 29}]:
            self.assertEqual(k.post("/api/hallo", json=falsch).status_code, 422)
        self.assertEqual(k.post("/api/hallo", json={"id": "d" * 32}, headers={"User-Agent": "Mozilla/5.0 Chrome"}).status_code, 403)
        st = A.installations_statistik()
        self.assertEqual((st["gesamt"], st["windows"], st["mac"], st["aktiv_30"], st["neu_7"]), (3, 2, 1, 3, 3))
        self.assertEqual(dict(st["versionen"]), {"3.20": 1, "3.19": 2})
        alt = A.lade_installationen(); alt["b" * 32].update(erst="2025-01-01", zuletzt="2025-02-01"); A.json_speichern(A.INSTALLATIONEN, alt)
        st = A.installations_statistik()
        self.assertEqual((st["gesamt"], st["aktiv_30"], st["neu_30"]), (3, 2, 2))
        seite = html.unescape(self.admin().get("/admin").text)
        self.assertNotIn("Programm-Installationen", seite)   # Karte im Admin entfernt (alles im Browser)
        self.assertNotIn("Heruntergeladen (gesamt)", seite)
        self.assertNotIn("1.2.3.4", A.INSTALLATIONEN.read_text())   # keine IP gespeichert
        self.assertEqual(set(alt["a" * 32]), {"erst", "zuletzt", "plattform", "version"})

    def test_alte_download_links_fuehren_zur_anmeldung(self):
        browser = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130"}
        for plattform in ("windows", "mac"):                     # kein Programm-Download mehr: alles im Browser
            r = self.kunde.get(f"/download/{plattform}", headers=browser)
            self.assertEqual(r.status_code, 302)
            self.assertTrue(r.headers["Location"].endswith("/"))
        self.assertEqual(self.kunde.get("/download/linux", headers=browser).status_code, 404)
        st = A.download_statistik()
        self.assertEqual((st["windows"], st["mac"]), (0, 0))     # nichts mehr gezaehlt
        self.assertNotIn("/download/", self.kunde.get("/info", headers=browser).text)
        self.assertNotIn("Heruntergeladen (gesamt)", self.admin().get("/admin").text)   # Karte entfernt

    def test_rueckfrage_vom_admin_zum_auftrag(self):
        A.speichere_config({"telegram_chat_id": "1"})
        k, a = self.kunde, self.admin()
        aid = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(zufall(GROESSE, 41))), "golf.bin")},
                              content_type="multipart/form-data").json["id"]
        self.anfrage(aid)
        self.assertEqual(k.get(f"/api/auftrag/{aid}").json["ticket"], "")
        self.assertIn("Chat mit dem Kunden", a.get(f"/auftrag/{aid}").text)
        # leer -> nichts; ohne Login -> Login
        a.post(f"/admin/auftrag/{aid}/rueckfrage", data={"csrf": a.csrf, "text": " "})
        self.assertEqual(k.get(f"/api/auftrag/{aid}").json["ticket"], "")
        self.assertEqual(self.kunde.post(f"/admin/auftrag/{aid}/rueckfrage", data={"text": "x"}, headers={"User-Agent": "x"}).status_code, 400)
        # Admin fragt nach (mit Datei)
        r = a.post(f"/admin/auftrag/{aid}/rueckfrage", data={"csrf": a.csrf, "text": "Ist eine Downpipe verbaut?",
                                                              "datei": (io.BytesIO(b"bild"), "foto.png")}, content_type="multipart/form-data")
        tid = k.get(f"/api/auftrag/{aid}").json["ticket"]
        self.assertTrue(tid)
        self.assertIn(f"/admin/ticket/{tid}", r.headers["Location"])
        t = k.get(f"/api/ticket/{tid}").json
        self.assertEqual((t["thema"], t["status"], t["auftrag"], t["nachrichten"][0]["von"]), ("rueckfrage", "BEANTWORTET", aid, "admin"))
        self.assertEqual(t["nachrichten"][0]["datei"]["name"], "foto.png")
        # zweite Frage landet im selben Chat
        a.post(f"/admin/auftrag/{aid}/rueckfrage", data={"csrf": a.csrf, "text": "Und welches Getriebe?"})
        self.assertEqual(k.get(f"/api/auftrag/{aid}").json["ticket"], tid)
        self.assertEqual(len(k.get(f"/api/ticket/{tid}").json["nachrichten"]), 2)
        # Kunde antwortet im Programm -> Admin sieht es, Telegram meldet es
        anzahl = len(self.telegram)
        self.assertEqual(k.post(f"/api/ticket/{tid}/nachricht", json={"text": "Ja, Downpipe ist verbaut, Getriebe DSG."}).json["status"], "OFFEN")
        self.warte_telegram(anzahl + 1)
        self.assertIn("Rückfrage zu deinem Auftrag", self.telegram[-1][1]["text"])
        self.assertIn("Kunde hat geantwortet", a.get(f"/auftrag/{aid}").text)
        self.assertIn("💬 Chat", a.get("/admin").text)
        # Admin-Ticketseite verlinkt den Auftrag
        self.assertIn(f"/auftrag/{aid}", a.get(f"/admin/ticket/{tid}").text)

    def test_kundenkonto(self):
        def programm(schluessel=None):
            c = A.app.test_client()
            c.environ_base.pop("HTTP_X_KONTO", None)
            if schluessel:
                c.environ_base["HTTP_X_KONTO"] = schluessel
            return c
        def json_post(c, url, daten):
            return c.post(url, data=json.dumps(daten), content_type="application/json")
        neu = programm()
        # ohne Anmeldung: nur Info/Preise, alles andere verlangt die Anmeldung
        self.assertEqual(neu.get("/api/info").status_code, 200)
        r = neu.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(self.golf)), "x.bin")}, content_type="multipart/form-data")
        self.assertEqual((r.status_code, r.json.get("anmelden")), (401, True))
        self.assertEqual(neu.get("/api/konto/auftraege").status_code, 401)
        # Registrieren: Pruefungen
        for falsch in ["ab", "werkstatt", "werkstatt@", "@example.com", "werk statt@example.com", "a@b", "x@example.c"]:
            self.assertEqual(json_post(neu, "/api/konto/registrieren", {"email": falsch, "passwort": "geheim123"}).status_code, 422, falsch)
        self.assertEqual(json_post(neu, "/api/konto/registrieren", {"email": "werkstatt@example.com", "passwort": "kurz"}).status_code, 422)
        self.assertEqual(json_post(neu, "/api/konto/registrieren", {"email": "Kunde@Example.com", "passwort": "geheim123"}).status_code, 409)
        r = json_post(neu, "/api/konto/registrieren", {"email": " Werkstatt@Example.com ", "passwort": "geheim123"})
        self.assertEqual(r.status_code, 200)
        s1 = r.json["schluessel"]
        konten = A.lade_kunden()
        self.assertNotIn(s1, json.dumps(konten))                         # Schluessel nur als Hash
        self.assertNotIn("geheim123", json.dumps(konten))                # Passwort nur als Hash
        # Anmelden (Gross/Klein egal), falsches Passwort
        self.assertEqual(json_post(programm(), "/api/konto/anmelden", {"email": "werkstatt@example.com", "passwort": "falsch!!"}).status_code, 401)
        r = json_post(programm(), "/api/konto/anmelden", {"email": "WERKSTATT@EXAMPLE.COM", "passwort": "geheim123"})
        self.assertEqual((r.status_code, r.json["name"]), (200, "werkstatt@example.com"))
        s2 = r.json["schluessel"]
        w1, w2 = programm(s1), programm(s2)
        self.assertEqual(w1.get("/api/konto").json["name"], "werkstatt@example.com")
        self.assertEqual(A.email_kurz("werkstatt@example.com"), "we***@example.com")   # nur so an Telegram
        # Auftrag gehoert dem Konto, das ihn hochgeladen hat
        aid = w1.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(self.golf)), "golf.bin")},
                      content_type="multipart/form-data").json["id"]
        self.assertEqual(self.auftrag(aid)["konto"], "werkstatt@example.com")
        json_post(w1, f"/api/auftrag/{aid}/bestellen", {"optionen": ["stage1"]})
        self.assertEqual([a["id"] for a in w2.get("/api/konto/auftraege").json["auftraege"]], [aid])   # anderer PC, gleiches Konto
        # fremdes Konto sieht nichts davon
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").status_code, 404)
        self.assertEqual(json_post(self.kunde, f"/api/auftrag/{aid}/bestellen", {"optionen": ["stage1"]}).status_code, 404)
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}/download").status_code, 404)
        self.assertEqual(self.kunde.get("/api/konto/auftraege").json["auftraege"], [])
        # Tickets: eigenes ja, fremdes nein
        tid = json_post(w1, "/api/ticket", {"thema": "file", "text": "Hallo, bitte prüfen", "auftrag": aid}).json["id"]
        self.assertEqual(w2.get(f"/api/ticket/{tid}").status_code, 200)
        self.assertEqual(self.kunde.get(f"/api/ticket/{tid}").status_code, 404)
        self.assertEqual(json_post(self.kunde, f"/api/ticket/{tid}/nachricht", {"text": "fremd"}).status_code, 404)
        self.assertEqual([t["id"] for t in w2.get("/api/konto/tickets").json["tickets"]], [tid])
        # Ticket darf nicht mit einem fremden Auftrag verknuepft werden
        t2 = json_post(self.kunde, "/api/ticket", {"thema": "file", "text": "fremder Auftrag", "auftrag": aid}).json
        self.assertEqual(t2["auftrag"], "")
        # alter Auftrag (ohne Konto) wird vom ersten Konto uebernommen, das seine Nummer kennt
        alt = self.auftrag(aid); alt.pop("konto"); A.speichere_auftrag(alt)
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").status_code, 200)
        self.assertEqual(self.auftrag(aid)["konto"], "kunde@example.com")
        self.assertEqual(w1.get(f"/api/auftrag/{aid}").status_code, 404)
        # Download: Schluessel auch als ?k= (das Programm laedt selbst herunter), aber nur bei GET
        self.assertEqual(programm().get(f"/api/auftrag/{aid}?k={s1}").status_code, 401)   # Status-Abfrage nur per Kopf
        # Abmelden macht nur diesen Schluessel ungueltig
        self.assertEqual(w2.post("/api/konto/abmelden").status_code, 200)
        self.assertEqual(w2.get("/api/konto").status_code, 401)
        self.assertEqual(w1.get("/api/konto").status_code, 200)
        # gesperrtes Konto kommt nicht mehr rein
        k = A.lade_kunden(); k["werkstatt@example.com"]["gesperrt"] = True; A.json_speichern(A.KUNDEN_DATEI, k)
        self.assertEqual(w1.get("/api/konto").status_code, 401)
        self.assertEqual(json_post(programm(), "/api/konto/anmelden", {"email": "werkstatt@example.com", "passwort": "geheim123"}).status_code, 403)
        # Raten wird gebremst
        A.versuche.clear()
        for _ in range(11):
            r = json_post(programm(), "/api/konto/anmelden", {"email": "kunde@example.com", "passwort": "falsch!!"})
        self.assertEqual(r.status_code, 429)

    def test_passwort_vergessen(self):
        mails = []
        original = A.mail_im_hintergrund
        self.addCleanup(setattr, A, "mail_im_hintergrund", original)
        A.mail_im_hintergrund = lambda an, betreff, text, **k: mails.append((an, betreff, text))
        def post(url, daten):
            c = A.app.test_client(); c.environ_base.pop("HTTP_X_KONTO", None)
            return c.post(url, data=json.dumps(daten), content_type="application/json")
        # ohne eingerichtetes Postfach: klare Meldung
        self.assertEqual(post("/api/konto/passwort-vergessen", {"email": "kunde@example.com"}).status_code, 503)
        A.speichere_config({"smtp_host": "smtp.example.com", "smtp_absender": "info@example.com"})
        # unbekannte Adresse: gleiche Antwort, aber keine Mail
        self.assertEqual(post("/api/konto/passwort-vergessen", {"email": "gibtsnicht@example.com"}).json, {"ok": True})
        self.assertEqual(mails, [])
        # bekannte Adresse: Code per Mail, nur als Hash gespeichert
        self.assertEqual(post("/api/konto/passwort-vergessen", {"email": "Kunde@Example.com"}).json, {"ok": True})
        self.assertEqual(len(mails), 1)
        an, betreff, text = mails[0]
        code = re.search(r"Dein Code: (\d{6})", text).group(1)
        self.assertEqual(an, "kunde@example.com")
        self.assertNotIn(code, json.dumps(A.lade_kunden()))
        # sofort nochmal anfordern: keine zweite Mail (hoechstens 1x pro Minute)
        post("/api/konto/passwort-vergessen", {"email": "kunde@example.com"})
        self.assertEqual(len(mails), 1)
        # falscher Code, zu kurzes Passwort
        self.assertEqual(post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": "000000", "passwort": "neues12345"}).status_code, 400)
        self.assertEqual(post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": code, "passwort": "kurz"}).status_code, 422)
        # richtiger Code: neues Passwort, neu angemeldet, alte Geraete abgemeldet, Code verbraucht
        r = post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": code, "passwort": "neues12345"})
        self.assertEqual(r.status_code, 200)
        neu = A.app.test_client(); neu.environ_base["HTTP_X_KONTO"] = r.json["schluessel"]
        self.assertEqual(neu.get("/api/konto").status_code, 200)
        self.assertEqual(self.kunde.get("/api/konto").status_code, 401)
        self.assertEqual(post("/api/konto/anmelden", {"email": "kunde@example.com", "passwort": "neues12345"}).status_code, 200)
        self.assertEqual(post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": code, "passwort": "nochmal1234"}).status_code, 400)
        # Raten: nach 5 falschen Codes ist auch der richtige ungueltig
        A.versuche.clear()
        post("/api/konto/passwort-vergessen", {"email": "kunde@example.com"})
        code2 = re.search(r"Dein Code: (\d{6})", mails[-1][2]).group(1)
        for _ in range(5):
            post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": "111111" if code2 != "111111" else "222222", "passwort": "egal12345"})
        self.assertEqual(post("/api/konto/passwort-neu", {"email": "kunde@example.com", "code": code2, "passwort": "egal12345"}).status_code, 400)

    def test_status_mails(self):
        mails = []
        original = A.mail_im_hintergrund
        self.addCleanup(setattr, A, "mail_im_hintergrund", original)
        A.mail_im_hintergrund = lambda an, betreff, text, **k: mails.append((an, betreff, text))
        # Freigabe -> "Dein File ist fertig" an die Konto-Adresse, ohne Fahrzeugdaten
        aid = self.hochladen(self.golf, "golf_ori.bin")
        self.kunde.post(f"/api/auftrag/{aid}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        A.entscheide(aid, True, wer="test")
        self.assertEqual(mails[-1][0], "kunde@example.com")
        self.assertIn("fertig", mails[-1][1])
        self.assertIn("golf_ori.bin", mails[-1][2])
        # Ablehnung mit Grund
        aid2 = self.hochladen(self.bmw, "bmw.bin")
        self.kunde.post(f"/api/auftrag/{aid2}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        A.entscheide(aid2, False, grund="Software passt nicht")
        self.assertIn("Software passt nicht", mails[-1][2])
        # Support-Antwort: Hinweis ohne Nachrichtentext, hoechstens alle 10 Minuten
        tid = self.kunde.post("/api/ticket", data=json.dumps({"thema": "file", "text": "Hallo Support"}), content_type="application/json").json["id"]
        a = self.admin(); vorher = len(mails)
        for text in ["Antwort 1 – geheimer Inhalt", "Antwort 2"]:
            a.post(f"/admin/ticket/{tid}", data={"csrf": a.csrf, "aktion": "antworten", "text": text})
        self.assertEqual(len(mails), vorher + 1)
        self.assertIn("Support", mails[-1][1])
        self.assertNotIn("geheimer Inhalt", mails[-1][2])
        # Auftraege ohne Konto (von vor den Konten) bekommen keine Mail
        aid3 = self.hochladen(self.golf, "alt.bin")
        self.kunde.post(f"/api/auftrag/{aid3}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        alt = self.auftrag(aid3); alt["konto"] = ""; A.speichere_auftrag(alt)
        vorher = len(mails); A.entscheide(aid3, True, wer="test")
        self.assertEqual(len(mails), vorher)

    def test_umsatz(self):
        from datetime import datetime as dt
        A.json_speichern(A.UMSATZ_DATEI, [
            {"id": "a1", "am": "2026-11-03T10:00:00", "betrag": 14900, "option": "stage1", "konto": "kunde@example.com"},
            {"id": "a2", "am": "2026-11-10T10:00:00", "betrag": 3900, "option": "startstopp", "konto": "kunde@example.com"},
            {"id": "a3", "am": "2026-10-01T10:00:00", "betrag": 14900, "option": "stage1", "konto": "gelöscht:x@example.com"},
            {"id": "a4", "am": "2025-10-01T10:00:00", "betrag": 99900, "option": "stage1", "konto": ""},   # aelter als 12 Monate
        ])
        u = A.umsatz_auswertung(dt(2026, 11, 17))
        self.assertEqual([m["schluessel"] for m in u["monate"]][-2:], ["2026-10", "2026-11"])
        self.assertEqual(len(u["monate"]), 12)
        self.assertEqual((u["monat"]["umsatz"], u["vormonat"]["umsatz"], u["summe"], u["anzahl"]), (18800, 14900, 33700, 3))
        self.assertEqual(u["veraenderung"], 26)
        self.assertEqual(u["loesungen"][0][0], "Stage 1")
        self.assertEqual(dict(u["kunden"])["gelöschtes Konto"]["umsatz"], 14900)
        self.assertGreaterEqual(u["achse_max"], 18800)
        # bezahlter Auftrag, der noch nicht im Umsatzbuch steht, wird nachgetragen
        aid = self.hochladen(self.golf)
        self.kunde.post(f"/api/auftrag/{aid}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        a = self.auftrag(aid); a.update(bezahlt=True, bezahlt_am=dt.now().isoformat(timespec="seconds"), betrag=12345); A.speichere_auftrag(a)
        self.assertIn(aid, [b["id"] for b in A.umsatz_buchungen()])
        self.assertEqual(len([b for b in A.umsatz_buchungen() if b["id"] == aid]), 1)   # nicht doppelt
        seite = self.admin().get("/admin/umsatz").text
        self.assertIn("Umsatz pro Monat", seite)
        self.assertIn("Meistverkaufte Lösungen", seite)

    def test_mail_aufbau(self):
        """Gestaltete Mail: Text- und HTML-Fassung, Logo eingebettet, Code nur einmal, keine HTML-Einschleusung."""
        gesendet = []
        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def login(self, *a): pass
            def starttls(self, **k): pass
            def send_message(self, m): gesendet.append(m)
        alt = A.smtplib.SMTP_SSL
        self.addCleanup(setattr, A.smtplib, "SMTP_SSL", alt)
        A.smtplib.SMTP_SSL = FakeSMTP
        A.speichere_config({"smtp_host": "smtp.example.com", "smtp_port": 465, "smtp_absender": "info@example.com"})
        A.mail_senden("kunde@example.com", "Betreff", "Hallo,\n\nDein Code: 123456\n\nGib ihn ein.", titel="Code", box="123456", code=True)
        A.mail_senden("kunde@example.com", "Betreff", "Hallo,\n\n<script>x</script>", titel="<b>T</b>", box="<i>a.bin</i>")
        arten = [p.get_content_type() for p in gesendet[0].walk()]
        self.assertEqual(arten, ["multipart/alternative", "text/plain", "multipart/related", "text/html", "image/png"])
        text = next(p for p in gesendet[0].walk() if p.get_content_type() == "text/plain").get_content()
        html_teil = next(p for p in gesendet[0].walk() if p.get_content_type() == "text/html").get_content()
        self.assertEqual(text.count("123456"), 1)
        self.assertNotIn("Dein Code: 123456", html_teil)                 # sichtbar nur groß in der Box
        self.assertEqual(html_teil.count("123456"), 2)                     # Box + Vorschauzeile im Posteingang
        self.assertIn("cid:logo", html_teil)
        self.assertIn("nicht darauf antworten", text)
        boese = next(p for p in gesendet[1].walk() if p.get_content_type() == "text/html").get_content()
        self.assertNotIn("<script>", boese)
        self.assertNotIn("<i>a.bin</i>", boese)
        # Rundmail: eigene Fusszeile in Text- und HTML-Fassung, Empfaenger nur der eine Kunde
        A.mail_senden("kunde@example.com", "Support heute zu", "Hallo,\n\nheute kein Support.", box="Support geschlossen",
                      hinweis="Du bekommst diese E-Mail, weil du ein Kundenkonto hast.")
        rund = gesendet[2]
        self.assertEqual(rund["To"], "kunde@example.com")
        for teil in ("text/plain", "text/html"):
            inhalt = next(p for p in rund.walk() if p.get_content_type() == teil).get_content()
            self.assertIn("weil du ein Kundenkonto hast", inhalt)
            self.assertNotIn("Diese E-Mail wurde automatisch", inhalt)

    def test_mail_einstellungen(self):
        a = self.admin()
        r = a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "mail", "smtp_host": "smtp.strato.de", "smtp_port": "465",
                                                  "smtp_absender": "Info@Example.com", "smtp_passwort": "Pw-XyZ-98765"}, follow_redirects=True)
        self.assertIn("gespeichert", r.text)
        cfg = A.lade_config()
        self.assertEqual((cfg["smtp_host"], cfg["smtp_port"], cfg["smtp_absender"], cfg["smtp_benutzer"]), ("smtp.strato.de", 465, "info@example.com", "info@example.com"))
        self.assertNotIn("Pw-XyZ-98765", a.get("/admin/einstellungen").text)      # Passwort wird nie angezeigt
        self.assertIn("Den Versand übernimmt STRATO GmbH", html.unescape(self.kunde.get("/datenschutz").text))   # Datenschutz nennt den Dienst
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "mail_aus"})
        self.assertNotIn("smtp_host", A.lade_config())

    def test_admin_kunden(self):
        aid = self.hochladen(self.golf)
        self.kunde.post(f"/api/auftrag/{aid}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        a = self.admin()
        seite = a.get("/admin/kunden").text
        self.assertIn("kunde@example.com", seite)
        self.assertIn("kunde@example.com", a.get(f"/auftrag/{aid}").text)          # Kunde am Auftrag
        self.assertIn("Kunden", a.get("/admin").text)                      # Menuepunkt
        # Die Knoepfe der Seite schicken die Konto-ID (nicht die Geraete-Liste des Kontos)
        werte = re.findall(r'name="konto" value="([^"]*)"', seite)
        self.assertEqual(werte, ["kunde@example.com"])
        self.assertNotIn("hash", seite)
        post = lambda aktion: a.post("/admin/kunden", data={"csrf": a.csrf, "konto": "kunde@example.com", "aktion": aktion}, follow_redirects=True)
        # neues Passwort: wird einmal angezeigt, alte Anmeldungen ungueltig
        seite = post("passwort").text
        pw = re.search(r'user-select:all;margin-left:6px">([A-Za-z0-9]{10})<', seite).group(1)
        self.assertEqual(self.kunde.get("/api/konto").status_code, 401)
        self.assertNotIn(pw, a.get("/admin/kunden").text)
        neu = A.app.test_client(); neu.environ_base.pop("HTTP_X_KONTO", None)
        r = neu.post("/api/konto/anmelden", data=json.dumps({"name": "kunde@example.com", "passwort": pw}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        # sperren / entsperren
        post("sperren")
        self.assertTrue(A.lade_kunden()["kunde@example.com"]["gesperrt"])
        self.assertEqual(neu.post("/api/konto/anmelden", data=json.dumps({"name": "kunde@example.com", "passwort": pw}),
                                  content_type="application/json").status_code, 403)
        post("entsperren")
        self.assertNotIn("gesperrt", A.lade_kunden()["kunde@example.com"])
        # loeschen: Auftrag bleibt, gehoert aber niemandem mehr - auch nicht einem neuen Konto mit gleichem Namen
        post("loeschen")
        self.assertNotIn("kunde@example.com", A.lade_kunden())
        self.assertEqual(self.auftrag(aid)["konto"], "gelöscht:kunde@example.com")
        r = neu.post("/api/konto/registrieren", data=json.dumps({"name": "kunde@example.com", "passwort": "neu12345"}), content_type="application/json")
        n2 = A.app.test_client(); n2.environ_base["HTTP_X_KONTO"] = r.json["schluessel"]
        self.assertEqual(n2.get(f"/api/auftrag/{aid}").status_code, 404)
        self.assertEqual(n2.get("/api/konto/auftraege").json["auftraege"], [])

    def test_kundenkonto_download_mit_schluessel(self):
        aid = self.hochladen(self.golf)
        self.kunde.post(f"/api/auftrag/{aid}/bestellen", data=json.dumps({"optionen": ["stage1"]}), content_type="application/json")
        A.entscheide(aid, True, wer="test")
        ohne = A.app.test_client(); ohne.environ_base.pop("HTTP_X_KONTO", None)
        self.assertEqual(ohne.get(f"/api/auftrag/{aid}/download").status_code, 401)
        r = ohne.get(f"/api/auftrag/{aid}/download?k={TEST_KONTO_SCHLUESSEL}")   # so laedt das Programm selbst herunter
        self.assertEqual((r.status_code, r.data), (200, bytes(self.stage1)))
        r.close()

    def test_preisliste_live(self):
        c = A.app.test_client()
        # ohne Bezahlung: keine Preise, alles "auf Anfrage"
        d = c.get("/api/preise").get_json()
        self.assertTrue(d["liste"] and all(o["preis"] == 0 for o in d["liste"]))
        self.assertEqual([o["key"] for o in d["liste"][-2:]], [oneclick.ORIGINAL, oneclick.MAPPACK])
        A.speichere_config({"stripe_key": "sk_test_x", "preise": {"stage1": 14900}})
        d1 = c.get("/api/preise").get_json()
        self.assertEqual(next(o["preis"] for o in d1["liste"] if o["key"] == "stage1"), 14900)
        self.assertNotEqual(d1["stand"], d["stand"])
        # Admin aendert den Preis -> neuer Stand, neuer Preis
        A.speichere_config({"preise": {"stage1": 12900}})
        d2 = c.get("/api/preise").get_json()
        self.assertEqual(next(o["preis"] for o in d2["liste"] if o["key"] == "stage1"), 12900)
        self.assertNotEqual(d2["stand"], d1["stand"])
        self.assertEqual(c.get("/api/preise").get_json()["stand"], d2["stand"])   # unveraendert -> gleicher Stand
        # im Browser (nicht das Programm) gibt es die Schnittstelle nicht
        self.assertEqual(FlaskClient(A.app).get("/api/preise").status_code, 403)

    def test_zwei_faktor_anmeldung(self):
        a = self.admin()
        csrf = lambda c: c.session_transaction().__enter__()["csrf"]
        # einrichten: Schluessel + QR-Code, dann mit Code aus der "App" bestaetigen
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "2fa_start"})
        seite = a.get("/admin/einstellungen").text
        self.assertIn("<svg", seite)
        with a.session_transaction() as s:
            geheim = s["zfa_neu"]
        jetzt = int(time.time() // 30)
        self.assertIn("stimmt nicht", a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "2fa_bestaetigen", "code": "000000"},
                                             follow_redirects=True).text)
        seite = html.unescape(a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "2fa_bestaetigen",
                                                                   "code": A.totp_code(geheim, jetzt)}, follow_redirects=True).text)
        self.assertIn("Deine Ersatzcodes", seite)
        ersatz = re.findall(r"<span>([0-9a-f]{4}-[0-9a-f]{4})</span>", seite)
        self.assertEqual(len(ersatz), 8)
        b = A.lade_benutzer()["chef"]
        self.assertEqual((b["totp"], len(b["ersatz"])), (geheim, 8))
        self.assertNotIn(ersatz[0], json.dumps(b))                    # nur Hashes gespeichert
        self.assertNotIn("Deine Ersatzcodes", a.get("/admin/einstellungen").text)   # nur einmal angezeigt
        # Anmelden: Passwort allein reicht nicht mehr
        c = self.client()
        r = c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        self.assertIn("/login/code", r.headers["Location"])
        self.assertEqual(c.get("/admin").status_code, 302)                  # noch nicht drin
        k = csrf(c)
        self.assertIn("falsch", c.post("/login/code", data={"csrf": k, "code": "123456"}).text)
        self.assertEqual(c.get("/admin").status_code, 302)
        A.versuche.clear()
        # derselbe Code wie beim Einrichten gilt nicht nochmal; der naechste schon
        self.assertIn("falsch", c.post("/login/code", data={"csrf": k, "code": A.totp_code(geheim, jetzt)}).text)
        r = c.post("/login/code", data={"csrf": k, "code": A.totp_code(geheim, jetzt + 1)})
        self.assertTrue(r.headers["Location"].endswith("/admin"))
        self.assertEqual(c.get("/admin").status_code, 200)
        # Ersatzcode funktioniert genau einmal (auch in Grossbuchstaben / ohne Strich)
        for versuch, ok in [(ersatz[0].upper().replace("-", ""), True), (ersatz[0], False)]:
            d = self.client(); d.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": d.csrf})
            r = d.post("/login/code", data={"csrf": csrf(d), "code": versuch})
            self.assertEqual(r.status_code == 302 and r.headers["Location"].endswith("/admin"), ok)
        A.versuche.clear()
        # Code-Seite ohne vorheriges Passwort -> zurueck zum Login
        self.assertIn("/login", self.client().get("/login/code").headers["Location"])
        # Raten wird gebremst
        e = self.client(); e.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": e.csrf})
        for _ in range(6):
            t = e.post("/login/code", data={"csrf": csrf(e), "code": "999999"}).text
        self.assertIn("Zu viele", t)
        A.versuche.clear()
        # Ausschalten nur mit Passwort + Code
        self.assertIn("stimmt nicht", c.post("/admin/einstellungen", data={"csrf": csrf(c), "aktion": "2fa_aus", "pw": "falsch",
                                                                           "code": A.totp_code(geheim, jetzt + 2)}, follow_redirects=True).text)
        c.post("/admin/einstellungen", data={"csrf": csrf(c), "aktion": "2fa_aus", "pw": "Geheim123", "code": ersatz[1]})
        self.assertNotIn("totp", A.lade_benutzer()["chef"])
        f = self.client()
        self.assertTrue(f.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": f.csrf}).headers["Location"].endswith("/admin"))

    def test_mac_app_bleibt_angemeldet(self):
        app_ua = {"User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit/605.1.15 OneClickAdmin/7"}
        def app_client():
            c = A.app.test_client(); c.environ_base.update(HTTP_USER_AGENT=app_ua["User-Agent"])
            c.get("/login")
            with c.session_transaction() as s:
                c.csrf = s.setdefault("csrf", "x")
            return c
        def neu_gestartet(alt):     # App zu und wieder auf: Sitzung weg, nur der gespeicherte Schluessel bleibt
            c = A.app.test_client(); c.environ_base.update(HTTP_USER_AGENT=app_ua["User-Agent"])
            k = alt.get_cookie(A.GERAET_COOKIE)
            if k:
                c.set_cookie(A.GERAET_COOKIE, k.value)
            return c
        # Browser-Anmeldung merkt sich nichts
        b = self.client(); b.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": b.csrf})
        self.assertIsNone(b.get_cookie(A.GERAET_COOKIE))
        # Mac-App: nach dem Anmelden bleibt sie angemeldet
        c = app_client()
        self.assertTrue(c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf}).headers["Location"].endswith("/admin"))
        k = c.get_cookie(A.GERAET_COOKIE)
        self.assertIsNotNone(k)
        self.assertNotIn(k.value.split(":")[1], json.dumps(A.lade_benutzer()))   # nur der Hash liegt auf dem Server
        d = neu_gestartet(c)
        self.assertEqual(d.get("/admin").status_code, 200)
        self.assertIn("Gemerkte Geräte: <b>1</b>", d.get("/admin/einstellungen").text)
        # ohne Schluessel / mit falschem / im Browser mit kopiertem Schluessel: nicht drin
        self.assertEqual(neu_gestartet(A.app.test_client()).get("/admin").status_code, 302)
        f = A.app.test_client(); f.environ_base.update(HTTP_USER_AGENT=app_ua["User-Agent"])
        f.set_cookie(A.GERAET_COOKIE, "chef:falsch")
        self.assertEqual(f.get("/admin").status_code, 302)
        g = A.app.test_client(); g.set_cookie(A.GERAET_COOKIE, k.value)
        self.assertEqual(g.get("/admin").status_code, 302)
        A.versuche.clear()
        # abgelaufen nach 30 Tagen
        alles = A.lade_benutzer(); alles["chef"]["geraete"][0]["bis"] = time.time() - 1; A.json_speichern(A.BENUTZER_DATEI, alles)
        self.assertEqual(neu_gestartet(c).get("/admin").status_code, 302)
        # Abmelden in der App macht den Schluessel ungueltig
        c = app_client(); c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        alter = c.get_cookie(A.GERAET_COOKIE).value
        c.get("/logout")
        self.assertIsNone(c.get_cookie(A.GERAET_COOKIE))
        h = A.app.test_client(); h.environ_base.update(HTTP_USER_AGENT=app_ua["User-Agent"]); h.set_cookie(A.GERAET_COOKIE, alter)
        self.assertEqual(h.get("/admin").status_code, 302)
        # "Alle Geraete abmelden"
        c = app_client(); c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        a = self.admin()
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "geraete_aus"})
        self.assertEqual(neu_gestartet(c).get("/admin").status_code, 302)
        # Passwort aendern meldet ebenfalls ab
        c = app_client(); c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "passwort", "alt": "Geheim123", "neu": "Geheim456", "neu2": "Geheim456"})
        self.assertEqual(neu_gestartet(c).get("/admin").status_code, 302)

    def test_iphone_admin_bleibt_auf_wunsch_angemeldet(self):
        iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"
        def client(cookie=None):
            c = A.app.test_client(); c.environ_base.update(HTTP_USER_AGENT=iphone)
            if cookie:
                c.set_cookie(A.GERAET_COOKIE, cookie)
            c.get("/login")
            with c.session_transaction() as s:
                c.csrf = s.setdefault("csrf", "x")
            return c
        c = client()
        seite = c.get("/login").text
        self.assertIn('name="merken" value="1"', seite)                      # Haken "angemeldet bleiben"
        self.assertIn('<link rel="apple-touch-icon" href="/icons/admin-180.png?v=', seite)   # mit Bildversion (neues Symbol statt Zwischenspeicher)
        c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        self.assertIsNone(c.get_cookie(A.GERAET_COOKIE))                      # ohne Haken: nichts gemerkt
        c = client()
        c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf, "merken": "1"})
        k = c.get_cookie(A.GERAET_COOKIE)
        self.assertIsNotNone(k)
        self.assertEqual(client(k.value).get("/admin").status_code, 200)       # App wieder geoeffnet: angemeldet
        self.assertFalse(A.lade_benutzer()["chef"]["geraete"][-1]["app"])
        # mit Zwei-Faktor: der Wunsch gilt bis nach dem Code
        geheim = base64.b32encode(bytes(range(10))).decode()
        alles = A.lade_benutzer(); alles["chef"]["totp"] = geheim; alles["chef"].pop("geraete", None); A.json_speichern(A.BENUTZER_DATEI, alles)
        c = client()
        self.assertIn("/login/code", c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf, "merken": "1"}).headers["Location"])
        self.assertIsNone(c.get_cookie(A.GERAET_COOKIE))                      # vor dem Code noch nichts
        with c.session_transaction() as s:
            k = s["csrf"]
        c.post("/login/code", data={"csrf": k, "code": A.totp_code(geheim, int(time.time() // 30))})
        self.assertIsNotNone(c.get_cookie(A.GERAET_COOKIE))
        self.assertEqual(client(c.get_cookie(A.GERAET_COOKIE).value).get("/admin").status_code, 200)

    def test_totp_rfc_testwerte(self):
        g = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        self.assertEqual(A.totp_code(g, 59 // 30), "287082")
        self.assertEqual(A.totp_code(g, 1111111109 // 30), "081804")
        self.assertEqual(A.totp_pruefen(g, "287 082", 0, jetzt=59), 1)
        self.assertIsNone(A.totp_pruefen(g, "287082", 1, jetzt=59))      # schon benutzt

    def test_admin_app_design(self):
        app_ua = {"User-Agent": "Mozilla/5.0 (Macintosh) Safari/605.1.15 OneClickAdmin/1.3"}
        c = A.app.test_client()
        self.assertIn("/admin", c.get("/", headers=app_ua).headers["Location"])        # App startet im Admin
        self.assertIn("OneClick Admin", c.get("/login", headers=app_ua).text)          # Login im App-Design
        a = self.admin()
        seite = a.get("/admin", headers=app_ua).text
        self.assertIn('class="aa-leiste"', seite)
        self.assertIn('<body class="aa admin-app mit-tabs">', seite)
        # Browser: dasselbe Design mit Seitenleiste (am Handy per CSS das Menue oben)
        browser = a.get("/admin", headers={"User-Agent": "Mozilla/5.0 Chrome"}).text
        self.assertIn('<body class="aa aa-browser mit-tabs">', browser)
        self.assertIn('class="aa-leiste"', browser)
        self.assertIn('<nav class="aa-tabs"', browser)                       # am Handy: Menue unten
        self.assertIn('<link rel="manifest" href="/admin.webmanifest">', browser)
        self.assertNotIn('rel="manifest"', c.get("/impressum", headers={"User-Agent": "Mozilla/5.0 Chrome"}).text)
        self.assertIn('<body class="aa aa-browser ohne-leiste">', c.get("/impressum", headers={"User-Agent": "Mozilla/5.0 Chrome"}).text)
        self.assertEqual(c.get("/favicon.svg").mimetype, "image/svg+xml")
        # Anmeldung bleibt gleich streng: ohne Login kein Admin, auch nicht mit App-Kennung
        self.assertEqual(c.get("/admin", headers=app_ua).status_code, 302)

    def test_werbeseite_seo(self):
        b = A.app.test_client()
        browser = {"User-Agent": "Mozilla/5.0 Chrome/130"}
        seite = b.get("/info", headers=browser).text
        self.assertIn('<link rel="canonical" href="http://localhost/info">', seite)
        self.assertIn('property="og:image"', seite)
        ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', seite, re.S).group(1))
        typen = [g["@type"] for g in ld["@graph"]]
        for t in ("WebApplication", "FAQPage", "HowTo", "Organization"):
            self.assertIn(t, typen)
        faq = next(g for g in ld["@graph"] if g["@type"] == "FAQPage")["mainEntity"]
        self.assertEqual(len(faq), len(A.WERBE_FAQ))
        for q, _ in A.WERBE_FAQ:                                         # sichtbar UND in den Daten
            self.assertIn(html.escape(q, quote=False), seite)
        r = b.get("/robots.txt").text
        self.assertIn("Disallow: /admin", r)
        self.assertIn("Sitemap:", r)
        self.assertIn("GPTBot", r)
        self.assertIn("/impressum</loc>", b.get("/sitemap.xml").text)
        self.assertIn("/info</loc>", b.get("/sitemap.xml").text)
        self.assertNotIn("download", b.get("/llms.txt").text)
        self.assertIn("## Häufige Fragen", b.get("/llms.txt").text)
        self.assertEqual(b.get("/bilder/og-oneclick.png").mimetype, "image/png")
        # Admin, Login, Auftraege nicht in Google; Rechtstexte schon (mit eigenem Titel)
        self.assertEqual(b.get("/login", headers=browser).headers.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertIsNone(b.get("/", headers=browser).headers.get("X-Robots-Tag"))
        imp = b.get("/impressum", headers=browser)
        self.assertIsNone(imp.headers.get("X-Robots-Tag"))
        self.assertIn("<title>Impressum | OneClick Solutions</title>", imp.text)

    def test_rechtstexte_im_programm_mit_zurueck(self):
        for url in ["/impressum", "/datenschutz", "/agb", "/widerruf", "/haftung"]:
            self.assertIn("Zurück zum Programm", self.kunde.get(url).text)          # im Programm: Weg zurueck
            self.assertNotIn("Zurück zum Programm", self.kunde.get(url, headers={"User-Agent": "Mozilla/5.0 Chrome"}).text)

    def test_ohne_bezahlung_kein_gratis_sofort_kauf(self):
        # Sicherheit: ist Stripe nicht eingerichtet (oder kein Preis), gaebe es Archiv-Files gratis -> Admin entscheidet
        A.speichere_config({"archiv_sofort": True})
        aid = self.hochladen(self.golf)
        self.assertFalse(any(o["sofort"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]))
        self.bestellen(aid, "startstopp")
        self.assertEqual(self.auftrag(aid)["status"], "WARTET")
        self.assertEqual(self.laden(aid).status_code, 403)
        self.assertIn(aid, self.admin().get("/admin/wartend").text)   # landet in "Warten auf Freigabe"

    def test_rueckruesten_ueber_softwarenummer_bleibt_bei_freigabe(self):
        A.speichere_config({"archiv_sofort": True})
        mazda = zufall(GROESSE, 32)
        mazda[0x100:0x120] = b"EDC17CP42 1037311111 0281011111 "
        self.fahrzeug(self.admin(), "Mazda6", mazda)          # nur Original im Archiv
        fremd = bytearray(mazda)
        fremd[0x20000:0x20400] = bytes(1024)                  # fremdes Tuning, gleiche Software
        aid = self.hochladen(fremd, "mazda_mod.bin")
        self.assertEqual([o["sofort"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]], [False])
        self.bestellen(aid, "original")
        self.assertEqual(self.auftrag(aid)["status"], "WARTET")    # ohne Byte-Nachweis: erst deine Freigabe

    def test_rueckruesten_im_web(self):
        aid = self.hochladen(self.bmw_st1, "bmw_stage1.bin")
        self.assertEqual(self.angebot(aid), {"original": "Original (Rückrüsten)"})
        self.bestellen(aid, "original")
        self.assertEqual(self.laden(aid).status_code, 403)
        A.entscheide(aid, True)
        self.assertEqual(self.laden(aid).data, bytes(self.bmw))
        # Im Archiv-Formular gibt es kein Upload-Feld fuer "Original (Rueckruesten)"
        self.assertNotIn('name="original"', self.admin().get("/admin/archiv").text)

    def test_alter_index_wird_neu_gebaut(self):
        alt = json.loads(oneclick.INDEX_DATEI.read_text())
        del alt["version"]
        oneclick.INDEX_DATEI.write_text(json.dumps(alt))
        self.assertIn("original", oneclick.finde_loesungen(bytes(self.stage1))[1])
        neubau_abwarten()
        self.assertEqual(json.loads(oneclick.INDEX_DATEI.read_text())["version"], oneclick.INDEX_VERSION)   # im Hintergrund neu eingelesen

    def bestellen(self, aid, *optionen, kontakt=""):
        """Gibt die Antwort als Text zurueck (Fehlermeldung oder Auftrag)."""
        r = self.kunde.post(f"/api/auftrag/{aid}/bestellen", json={"optionen": list(optionen), "kontakt": kontakt})
        return json.dumps(r.json, ensure_ascii=False)

    def test_kombination_stage1_startstopp(self):
        A.speichere_config({"telegram_chat_id": "1"})
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1", "startstopp", kontakt="Max Mustermann 0171 123")
        a = self.auftrag(aid)
        self.assertEqual((a["status"], a["option"]), ("WARTET", "stage1+startstopp"))
        import time
        time.sleep(0.3)
        texte = [d["text"] for m, d in self.telegram if m == "sendMessage"]
        self.assertTrue(any("Stage 1 + Start/Stopp aus" in x for x in texte))
        self.assertFalse(any("Mustermann" in x or "kunde.bin" in x for x in texte))   # Datenschutz
        A.entscheide(aid, True)
        erwartet = bytearray(self.stage1)
        erwartet[0x7000:0x7004] = self.startstopp[0x7000:0x7004]
        self.assertEqual(self.laden(aid).data, bytes(erwartet))
        self.assertIn("Stage 1 + Start/Stopp aus", self.admin().get("/admin").text)

    def test_kombination_mit_ueberschneidung_abgelehnt(self):
        # Vmax aendert ein Byte, das auch Stage 1 aendert, aber anders
        vmax = bytearray(self.golf)
        off, _ = self.stellen[0]
        vmax[off] = (self.stage1[off] + 1) % 256
        self.fahrzeug(self.admin(), "Golf7", self.golf, vmax=vmax)
        aid = self.hochladen(self.golf)
        self.assertIn("nicht möglich", self.bestellen(aid, "stage1", "vmax"))
        self.assertEqual(self.auftrag(aid)["status"], "ENTWURF")
        self.bestellen(aid, "stage1")   # einzeln geht weiterhin
        self.assertEqual(self.auftrag(aid)["option"], "stage1")

    def test_original_nicht_kombinierbar(self):
        aid = self.hochladen(self.stage1, "golf_stage1.bin")
        self.assertIn("nicht mit anderen Lösungen kombiniert", self.bestellen(aid, "original", "startstopp"))
        self.assertEqual(self.auftrag(aid)["status"], "ENTWURF")

    def test_nur_original_im_web(self):
        A.speichere_config({"telegram_chat_id": "1"})
        a = self.admin()
        mazda = zufall(GROESSE, 32)
        mazda[0x100:0x120] = b"EDC17CP42 1037311111 0281011111 "
        self.assertIn("reines Original", self.fahrzeug(a, "Mazda6", mazda))
        self.assertIn("nur Original", a.get("/admin/archiv").text)
        fremd = bytearray(mazda)
        fremd[0x20000:0x20400] = bytes(1024)
        aid = self.hochladen(fremd, "mazda_mod.bin")
        self.assertIn("original", self.angebot(aid))
        self.bestellen(aid, "original")
        import time
        time.sleep(0.3)
        self.assertTrue(any("über Softwarenummer" in d["text"] for m, d in self.telegram if m == "sendMessage"))
        self.assertIn("Prüfen", a.get(f"/auftrag/{aid}").text)
        A.entscheide(aid, True)
        self.assertEqual(self.laden(aid).data, bytes(mazda))

    def test_bmw_nur_stage1(self):
        aid = self.hochladen(self.bmw)
        self.assertEqual(list(self.angebot(aid)), ["stage1"])

    def test_nicht_angebotene_option_abgelehnt(self):
        aid = self.hochladen(self.bmw)
        self.bestellen(aid, "startstopp")
        self.assertEqual(self.auftrag(aid)["status"], "ENTWURF")
        self.bestellen(aid)   # nichts gewaehlt
        self.assertEqual(self.auftrag(aid)["status"], "ENTWURF")

    def test_kein_treffer_kein_auftrag(self):
        self.assertIsNone(self.hochladen(zufall(GROESSE, 7)))
        # Original bleibt nur als Entwurf liegen (fuer eine Anfrage), im Admin-Bereich taucht nichts auf
        self.assertEqual([a["status"] for a in A.alle_auftraege()], ["ENTWURF"])
        self.assertIn("Nichts offen", self.admin().get("/admin").text)

    # --- Anfragen (Tickets) ---
    FAHRZEUG = {"marke": "VW", "modell": "Golf 7", "baujahr": "2016", "motor": "2.0 TDI 150 PS", "getriebe": "DSG"}

    def anfrage(self, aid, **daten):
        daten = {"fahrzeug": self.FAHRZEUG, "wunsch": ["stage1", "popsbangs"], "nachricht": "Bitte bis Freitag",
                 "kontakt": "Werkstatt X", **daten}
        return self.kunde.post(f"/api/auftrag/{aid}/anfrage", json=daten)

    def warte_telegram(self, anzahl):
        for _ in range(100):
            if len(self.telegram) >= anzahl:
                return
            time.sleep(0.02)

    def test_anfrage_steuergeraet_vom_kunden(self):
        A.speichere_config({"telegram_chat_id": "1"})
        # nicht erkannt -> Angabe des Kunden wird gespeichert und gekennzeichnet
        aid = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(zufall(GROESSE, 31))), "x.bin")},
                              content_type="multipart/form-data").json["id"]
        self.assertEqual(self.anfrage(aid, ecu="  EDC17C64 <script> ").json["status"], "WARTET")
        a = A.finde_auftrag(aid)
        self.assertEqual((a["ecu"], a["ecu_kunde"]), ("?", "EDC17C64 script"))
        self.assertIn("EDC17C64 script (vom Kunden angegeben)", html.unescape(self.admin().get(f"/auftrag/{aid}").text))
        self.warte_telegram(1); time.sleep(0.1)
        self.assertIn("(vom Kunden angegeben)", self.telegram[-1][1]["text"])
        # erkannt -> Angabe des Kunden wird ignoriert
        neu = zufall(GROESSE, 32); neu[0x100:0x120] = b"EDC17C46  1037999999 03L906018XX"
        aid2 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(neu)), "y.bin")},
                               content_type="multipart/form-data").json["id"]
        self.anfrage(aid2, ecu="MED17")
        b = A.finde_auftrag(aid2)
        self.assertEqual((b["ecu"], b.get("ecu_kunde")), ("EDC17C46", None))
        # ohne Angabe: alles wie bisher
        aid3 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(zufall(GROESSE, 33))), "z.bin")},
                               content_type="multipart/form-data").json["id"]
        self.anfrage(aid3)
        self.assertNotIn("ecu_kunde", A.finde_auftrag(aid3))

    def test_anfrage_kompletter_ablauf(self):
        A.speichere_config({"telegram_chat_id": "1"})
        neu = zufall(GROESSE, 7)
        r = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(neu)), "passat.bin")},
                            content_type="multipart/form-data")
        self.assertEqual(r.status_code, 422)
        self.assertTrue(r.json["anfrage"])
        aid = r.json["id"]
        self.assertIn("Anfrage", r.json["fehler"])
        # Pflichtfelder und erlaubte Loesungen
        self.assertIn("Modell", self.anfrage(aid, fahrzeug={**self.FAHRZEUG, "modell": "  "}).json["fehler"])
        self.assertIn("mindestens eine", self.anfrage(aid, wunsch=["gibtsnicht", "dpf"]).json["fehler"])   # nur bekannte Loesungen
        j = self.anfrage(aid).json
        self.assertEqual((j["status"], j["typ"], j["option"]), ("WARTET", "anfrage", "stage1+popsbangs"))
        self.assertEqual(j["fahrzeug"], "VW · Golf 7 · 2016 · 2.0 TDI 150 PS")
        self.assertEqual(self.anfrage(aid).json["status"], "WARTET")   # Doppelklick: kein zweites Ticket
        # Telegram: Meldung nur mit "Ablehnen" + Original als Datei
        self.warte_telegram(1)
        time.sleep(0.1)
        m, daten = self.telegram[0]
        self.assertIn("Neue Anfrage", daten["text"])
        self.assertIn("VW Golf 7 2016 2.0 TDI 150 PS", daten["text"])
        # Datenschutz: nichts Persoenliches und keine Datei an Telegram
        for privat in ("passat.bin", "Werkstatt X", "Bitte bis Freitag"):
            self.assertNotIn(privat, daten["text"])
        self.assertEqual([m for m, _ in self.telegram], ["sendMessage"])
        self.assertEqual([k["callback_data"] for k in daten["reply_markup"]["inline_keyboard"][0]], [f"nein:{aid}"])
        # Noch kein File: Freigeben geht nicht, Kunde kann nicht laden
        self.assertIn("Kein File", A.entscheide(aid, True))
        self.assertEqual(self.laden(aid).status_code, 403)
        a = self.admin()
        seite = html.unescape(a.get(f"/auftrag/{aid}").text)
        for text in ("Anfrage bearbeiten", "Golf 7", "DSG", "Bitte bis Freitag", "Stage 1 + Pops"):
            self.assertIn(text, seite)
        self.assertIn("Offene Anfragen", a.get("/admin").text)
        self.assertEqual(a.get(f"/auftrag/{aid}/original").data, bytes(neu))
        # Fertiges File hochladen -> Kunde bekommt es
        fertig = bytearray(neu)
        fertig[0x5000:0x5010] = bytes(16)
        a.post(f"/admin/auftrag/{aid}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(bytes(fertig)), "f.bin")},
               content_type="multipart/form-data")
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["status"], "FREIGEGEBEN")
        r = self.laden(aid)
        self.assertEqual(r.data, bytes(fertig))
        self.assertIn("GH-MAPPING_passat_stage1+popsbangs.bin", r.headers["Content-Disposition"])

    def test_anfrage_ablehnen_und_andere_loesung(self):
        # Auch wenn es Treffer gibt, kann der Kunde etwas anderes anfragen
        aid = self.hochladen(self.golf)
        self.assertEqual(self.anfrage(aid, wunsch=["popsbangs"]).json["option"], "popsbangs")
        self.assertEqual(list((A.AUFTRAEGE / aid).glob("loesung_*")), [])
        a = self.admin()
        a.post(f"/admin/auftrag/{aid}/entscheiden", data={"csrf": a.csrf, "aktion": "nein", "grund": "Nicht möglich"})
        j = self.kunde.get(f"/api/auftrag/{aid}").json
        self.assertEqual((j["status"], j["grund"]), ("ABGELEHNT", "Nicht möglich"))
        self.assertIn("nicht mehr auf dem Server", self.anfrage("0" * 32).json["fehler"])
        info = self.kunde.get("/api/info").json
        self.assertIn({"key": "popsbangs", "name": "Pops & Bangs"}, info["optionen"])
        self.assertEqual(info["optionen"][-2:], [{"key": "original", "name": "Original (Rückrüsten)"},   # Back 2 Stock anfragbar
                                                 {"key": "mappack", "name": "Map Pack (WinOLS)"}])
        # Original (Rueckruesten / Back 2 Stock) anfragen - nur allein, nicht zusammen mit Tuning-Loesungen
        aid2 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(zufall(GROESSE, 55))), "getunt.bin")},
                               content_type="multipart/form-data").json["id"]   # nichts im Archiv -> Anfrage
        r = self.anfrage(aid2, wunsch=["stage1", "original"])
        self.assertEqual(r.status_code, 422)
        self.assertIn("bitte allein anfragen", r.json["fehler"])
        j = self.anfrage(aid2, wunsch=["original"]).json
        self.assertEqual((j.get("option"), j.get("status")), ("original", "WARTET"), j)
        self.assertIn("Original (Rückrüsten)", html.unescape(self.admin().get(f"/auftrag/{aid2}").text))

    def test_map_pack_nur_fuer_autos(self):
        # Map Pack (WinOLS, .json): nur als Anfrage, nur allein, nur mit Bestaetigung "Auto (PKW)"
        aid = self.hochladen(self.golf)   # auch wenn es Tuning-Files im Archiv gibt
        self.assertNotIn("mappack", self.angebot(aid))   # nie sofort aus dem Archiv
        r = self.anfrage(aid, wunsch=["mappack"])
        self.assertEqual(r.status_code, 422)
        self.assertIn("nur für Autos", r.json["fehler"])
        self.assertEqual(self.anfrage(aid, wunsch=["mappack"], pkw="ja").status_code, 422)   # nur echtes true zaehlt
        r = self.anfrage(aid, wunsch=["stage1", "mappack"], pkw=True)
        self.assertIn("bitte allein anfragen", r.json["fehler"])
        j = self.anfrage(aid, wunsch=["mappack"], pkw=True).json
        self.assertEqual((j.get("option"), j.get("status")), ("mappack", "WARTET"), j)
        # nur Original-Files: ein getuntes File aus dem Archiv wird abgelehnt
        aid_t = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(self.stage1)), "getunt.bin")},
                                content_type="multipart/form-data").json["id"]
        r = self.anfrage(aid_t, wunsch=["mappack"], pkw=True)
        self.assertEqual(r.status_code, 422)
        self.assertIn("nur das Original-File", r.json["fehler"])
        self.assertEqual(self.auftrag(aid)["fahrzeugart"], "PKW")
        a = self.admin()
        mails = []
        self.addCleanup(setattr, A, "mail_im_hintergrund", A.mail_im_hintergrund)
        A.mail_im_hintergrund = lambda an, betreff, text, **k: mails.append((an, betreff, text))
        # 1. File ansehen: Kennungen des Kunden-Files (nur Admin), noch kein Upload moeglich
        seite = html.unescape(a.get(f"/auftrag/{aid}").text)
        self.assertIn("Anfrage annehmen", seite)
        self.assertNotIn(f"/admin/auftrag/{aid}/fertig", seite)   # Upload erst nach dem Annehmen
        self.assertIn("Kennungen im File", a.get(f"/admin/auftrag/{aid}/kennungen").text)
        self.assertEqual(self.kunde.get(f"/admin/auftrag/{aid}/kennungen").status_code, 302)
        r = a.post(f"/admin/auftrag/{aid}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(b"{}"), "x.json")},
                   content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("zuerst an und nimm die Anfrage an", html.unescape(r.text))
        self.assertFalse(self.kunde.get(f"/api/auftrag/{aid}").json["angenommen"])
        # 2. annehmen -> Kunde bekommt Bescheid
        r = a.post(f"/admin/auftrag/{aid}/annehmen", data={"csrf": a.csrf}, follow_redirects=True)
        self.assertIn("Anfrage angenommen", html.unescape(r.text))
        self.assertTrue(self.kunde.get(f"/api/auftrag/{aid}").json["angenommen"])
        self.assertEqual(self.auftrag(aid)["status"], "WARTET")
        self.assertTrue(any("Anfrage angenommen" in m[1] for m in mails), mails)
        self.assertIn("schon angenommen", html.unescape(a.post(f"/admin/auftrag/{aid}/annehmen", data={"csrf": a.csrf},
                                                                follow_redirects=True).text))
        seite = html.unescape(a.get(f"/auftrag/{aid}").text)
        formular = seite.split(f"/admin/auftrag/{aid}/fertig")[1].split("</form>")[0]
        self.assertIn("Fertiges Map Pack", formular)
        self.assertNotIn('name="archiv_name"', formular)
        self.assertNotIn('name="preis"', formular)   # fester Preis
        # nur .json mit gueltigem Inhalt
        for name, inhalt in [("pack.bin", b'{"a": 1}'), ("pack.json", b"kein json"), ("pack.kp", bytes(GROESSE))]:
            r = a.post(f"/admin/auftrag/{aid}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(inhalt), name)},
                       content_type="multipart/form-data", follow_redirects=True)
            self.assertIn(".json-Datei hochladen", html.unescape(r.text), name)
            self.assertEqual(self.auftrag(aid)["status"], "WARTET")
        pack = json.dumps({"maps": [{"name": "Ladedruck Soll", "adresse": "0x1A2B0"}]}).encode()
        anzahl_archiv = len(list(oneclick.ARCHIV.rglob("*")))
        a.post(f"/admin/auftrag/{aid}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(pack), "golf.json"),
                                                     "archiv_name": "darf_nicht_ins_archiv", "preis": "1,00"},
               content_type="multipart/form-data")
        self.assertEqual(self.auftrag(aid)["status"], "FREIGEGEBEN")
        self.assertEqual(self.auftrag(aid)["preis"], 1750)   # fester Preis 17,50 EUR, nicht aenderbar beim Hochladen
        self.assertEqual(len(list(oneclick.ARCHIV.rglob("*"))), anzahl_archiv)   # Map Packs kommen nie ins Archiv
        r = self.laden(aid)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, pack)
        self.assertIn("GH-MAPPING_kunde_MapPack.json", r.headers["Content-Disposition"])
        self.assertEqual(r.mimetype, "application/octet-stream")   # als Datei, nicht als JSON-Antwort
        # Preise: eigener Preis fuer das Map Pack, im Reiter "Preise" sichtbar
        liste = self.kunde.get("/api/preise").json["liste"]
        self.assertEqual([(o["key"], o["mappack"]) for o in liste][-1], ("mappack", True))
        self.assertEqual(A.preise()["mappack"], 1750)   # ohne Eintrag: 17,50 EUR
        seite = a.get("/admin/archiv").text
        self.assertIn('name="preis_mappack"', seite)
        self.assertIn('name="name_mappack"', seite)
        a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "preise", "preis_mappack": "149,00", "name_mappack": "Map Pack"})
        self.assertEqual((A.preise().get("mappack"), A.option_namen()["mappack"]), (14900, "Map Pack"))

    def test_map_pack_im_archiv(self):
        # Map Pack neben dem Original im Archiv: hochladen, nie ueberschreiben, bei Anfragen mit einem Klick schicken
        a = self.admin()
        mails = []
        self.addCleanup(setattr, A, "mail_im_hintergrund", A.mail_im_hintergrund)
        A.mail_im_hintergrund = lambda an, betreff, text, **k: mails.append((an, betreff, text))
        hoch = lambda name, inhalt, datei="pack.json": html.unescape(a.post(
            f"/admin/archiv/{name}/mappack/hochladen", data={"csrf": a.csrf, "datei": (io.BytesIO(inhalt), datei)},
            content_type="multipart/form-data", follow_redirects=True).text)
        self.assertIn("Noch kein Map Pack", html.unescape(a.get("/admin/archiv/Golf7/kennungen").text))
        self.assertIn(".json-Datei hochladen", hoch("Golf7", b"kein json"))
        self.assertIn(".json-Datei hochladen", hoch("Golf7", b'{"a": 1}', "pack.kp"))
        pack = json.dumps({"maps": [{"name": "Ladedruck Soll"}]}).encode()
        self.assertIn("Map Pack bei „Golf7“ gespeichert", hoch("Golf7", pack))
        pfad = oneclick.ARCHIV / "Golf7" / "mappack.json"
        self.assertEqual(pfad.read_bytes(), pack)
        self.assertIn("liegt schon ein Map Pack", hoch("Golf7", b'{"anders": 1}'))
        self.assertEqual(pfad.read_bytes(), pack)   # nie ueberschrieben
        self.assertIn(self.kunde.post("/admin/archiv/Golf7/mappack/loeschen").status_code, (302, 400))   # nur Admin
        self.assertEqual(pfad.read_bytes(), pack)
        self.assertEqual(len(oneclick.lade_index()["eintraege"]), 2)   # Index unveraendert, Original und Tuning bleiben
        seite = html.unescape(a.get("/admin/archiv").text)
        self.assertIn("Map Pack ✓", seite)
        self.assertIn("Map Pack herunterladen", html.unescape(a.get("/admin/archiv/Golf7/kennungen").text))
        r = a.get("/admin/archiv/Golf7/mappack")
        self.assertEqual((r.data, r.mimetype), (pack, "application/octet-stream"))
        self.assertEqual(self.kunde.get("/admin/archiv/Golf7/mappack").status_code, 302)

        # 1) Kunde mit genau diesem Original: Annehmen & aus dem Archiv schicken (ein Klick)
        aid = self.hochladen(self.golf, "golf.bin")
        self.assertEqual(self.anfrage(aid, wunsch=["mappack"], pkw=True).json["status"], "WARTET")
        seite = html.unescape(a.get(f"/auftrag/{aid}").text)
        self.assertIn("Im Archiv liegt ein passendes Map Pack", seite)
        self.assertIn("genau dasselbe Original", seite)
        self.assertIn("Annehmen & Map Pack aus dem Archiv schicken", seite)
        r = a.post(f"/admin/auftrag/{aid}/mappack-archiv", data={"csrf": a.csrf, "name": "BMW", "annehmen": "1"}, follow_redirects=True)
        self.assertIn("hat sich geändert", html.unescape(r.text))
        self.assertEqual(self.auftrag(aid)["status"], "WARTET")
        r = a.post(f"/admin/auftrag/{aid}/mappack-archiv", data={"csrf": a.csrf, "name": "Golf7", "annehmen": "1"}, follow_redirects=True)
        self.assertIn("aus dem Archiv („Golf7“) an den Kunden geschickt", html.unescape(r.text))
        j = self.auftrag(aid)
        self.assertEqual((j["status"], j["art"], j["quelle"], j["preis"]), ("FREIGEGEBEN", "mappack archiv", "Golf7", 1750))
        self.assertTrue(j["angenommen"])
        self.assertEqual(self.laden(aid).data, pack)
        self.assertEqual(pfad.read_bytes(), pack)   # Archiv-Datei unveraendert
        self.assertTrue(any("ist fertig" in m[1] for m in mails), mails)

        # 2) anderes Original mit derselben Softwarenummer (z. B. andere Fahrgestellnummer): kein "getunt", Treffer zum Pruefen
        golf2 = bytearray(self.golf)
        golf2[0x20000:0x20010] = bytes(16)
        aid2 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(golf2)), "golf2.bin")},
                               content_type="multipart/form-data").json["id"]
        self.assertFalse(self.kunde.get(f"/api/auftrag/{aid2}").json.get("getunt"))
        self.assertEqual(self.anfrage(aid2, wunsch=["mappack"], pkw=True).json.get("status"), "WARTET")
        seite = html.unescape(a.get(f"/auftrag/{aid2}").text)
        self.assertIn("gleiche Softwarenummer, aber ein anderes File", seite)
        r = a.post(f"/admin/auftrag/{aid2}/mappack-archiv", data={"csrf": a.csrf, "name": "Golf7"}, follow_redirects=True)
        self.assertIn("zuerst annehmen", html.unescape(r.text))   # ohne Annehmen nichts schicken
        a.post(f"/admin/auftrag/{aid2}/annehmen", data={"csrf": a.csrf})
        seite = html.unescape(a.get(f"/auftrag/{aid2}").text)
        self.assertIn("Map Pack aus dem Archiv schicken", seite)
        self.assertIn('name="mappack_name"', seite)   # anderes File -> eigener Eintrag statt Golf7

        # 3) neues Original: Map Pack hochladen und dabei als neuen Archiv-Eintrag speichern
        neu = bytes(zufall(GROESSE, 77))
        aid3 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(neu), "neu.bin")},
                               content_type="multipart/form-data").json["id"]
        self.anfrage(aid3, wunsch=["mappack"], pkw=True)
        self.assertNotIn("Im Archiv liegt ein passendes Map Pack", html.unescape(a.get(f"/auftrag/{aid3}").text))
        a.post(f"/admin/auftrag/{aid3}/annehmen", data={"csrf": a.csrf})
        self.assertIn('name="mappack_name"', a.get(f"/auftrag/{aid3}").text)
        pack3 = b'{"maps": ["Raildruck Soll"]}'
        r = a.post(f"/admin/auftrag/{aid3}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(pack3), "neu.json"),
                                                          "mappack_name": "Golf7"},
                   content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("gibt es „Golf7“ schon", html.unescape(r.text))   # bestehender Eintrag wird nicht angefasst
        self.assertEqual(self.auftrag(aid3)["status"], "FREIGEGEBEN")   # der Kunde bekommt sein Map Pack trotzdem
        self.assertEqual(pfad.read_bytes(), pack)
        aid4 = self.kunde.post("/api/pruefen", data={"datei": (io.BytesIO(neu), "neu.bin")},
                               content_type="multipart/form-data").json["id"]
        self.anfrage(aid4, wunsch=["mappack"], pkw=True)
        a.post(f"/admin/auftrag/{aid4}/annehmen", data={"csrf": a.csrf})
        r = a.post(f"/admin/auftrag/{aid4}/fertig", data={"csrf": a.csrf, "datei": (io.BytesIO(pack3), "neu.json"),
                                                          "mappack_name": "neu_mappack"},
                   content_type="multipart/form-data", follow_redirects=True)
        self.assertIn("im Archiv bei „neu_mappack“ gespeichert", html.unescape(r.text))
        self.assertEqual((oneclick.ARCHIV / "neu_mappack" / "ori.bin").read_bytes(), neu)
        self.assertEqual((oneclick.ARCHIV / "neu_mappack" / "mappack.json").read_bytes(), pack3)
        self.assertIn("neu_mappack", [e["name"] for e in oneclick.lade_index()["eintraege"]])
        self.assertEqual(oneclick.mappack_treffer(neu), {"name": "neu_mappack", "art": "identisch"})

        # 4) Loeschen nur per Knopf: Original und Tuning-Files bleiben
        r = a.post("/admin/archiv/Golf7/mappack/loeschen", data={"csrf": a.csrf}, follow_redirects=True)
        self.assertIn("Original und Tuning-Files sind noch da", html.unescape(r.text))
        self.assertFalse(pfad.exists())
        self.assertEqual({p.name for p in (oneclick.ARCHIV / "Golf7").iterdir()},
                         {"Golf7_ORI.bin", "Golf7_StartStop.bin", "Golf7_Stage1.bin"})
        self.assertIsNone(oneclick.mappack_treffer(self.golf))

    def test_ablehnen_mit_grund(self):
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        a = self.admin()
        a.post(f"/admin/auftrag/{aid}/entscheiden", data={"csrf": a.csrf, "aktion": "nein", "grund": "Test-Grund"})
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["grund"], "Test-Grund")
        self.assertEqual(self.laden(aid).status_code, 403)

    def test_doppelte_entscheidung_aendert_nichts(self):
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        self.assertEqual(A.entscheide(aid, True, wer="x"), "Freigegeben.")
        self.assertIn("schon", A.entscheide(aid, False, wer="x"))

    def test_admin_seiten_geschuetzt(self):
        for pfad in ["/admin", "/admin/archiv", "/admin/einstellungen"]:
            self.assertEqual(self.kunde.get(pfad).status_code, 302, pfad)
        a = self.admin()
        for pfad in ["/admin", "/admin/archiv", "/admin/einstellungen"]:
            self.assertEqual(a.get(pfad).status_code, 200, pfad)

    def test_csrf(self):
        self.assertEqual(A.app.test_client().post("/login", data={"name": "chef", "pw": "Geheim123"}).status_code, 400)

    def test_alte_formulare_weg_admin_seiten_geschuetzt(self):
        c = self.client()
        self.assertEqual(c.post("/pruefen", data={"csrf": c.csrf}).status_code, 404)
        aid = self.hochladen(self.golf)
        self.assertEqual(self.client().get(f"/auftrag/{aid}").status_code, 302)   # nur Admin
        self.assertEqual(self.admin().get(f"/auftrag/{aid}").status_code, 200)

    def test_login_sperre(self):
        c = self.client()
        for _ in range(5):
            c.post("/login", data={"name": "chef", "pw": "falsch", "csrf": c.csrf})
        r = c.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": c.csrf})
        self.assertIn("Zu viele Fehlversuche", r.text)
        with c.session_transaction() as s:
            self.assertFalse(s.get("admin"))

    def test_passwort_aendern(self):
        a = self.admin()
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "passwort", "alt": "Geheim123",
                                             "neu": "NeuesPW99", "neu2": "NeuesPW99"})
        c = self.client()
        c.post("/login", data={"name": "chef", "pw": "NeuesPW99", "csrf": c.csrf})
        self.assertEqual(c.get("/admin").status_code, 200)

    def test_firmenname_und_impressum(self):
        a = self.admin()
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "speichern", "firmenname": "Müller Tuning",
                                             "impressum": "Müller GmbH\nHauptstr. 1", "aufbewahrung_tage": "90"})
        self.assertIn("Müller", a.get("/admin").text)                       # Firmenname: Admin-Bereich
        self.assertEqual(self.kunde.get("/api/info").json["firma"], "OneClick Solutions")   # Programm heisst immer so
        self.assertIn("Hauptstr. 1", self.kunde.get("/impressum").text)

    def test_zip_import(self):
        a = self.admin()
        puffer = io.BytesIO()
        neu = zufall(GROESSE, 3)
        mod = bytearray(neu)
        mod[0x5000] ^= 0xFF
        with zipfile.ZipFile(puffer, "w") as z:
            z.writestr("Export/Audi A4/a4_ORI.bin", bytes(neu))
            z.writestr("Export/Audi A4/a4_Stage1.bin", bytes(mod))
            z.writestr("../../boese/ori.bin", b"x")
        puffer.seek(0)
        a.post("/admin/archiv/import", data={"csrf": a.csrf, "zip": (puffer, "files.zip")},
               content_type="multipart/form-data")
        self.assertTrue((oneclick.ARCHIV / "Audi-A4" / "stage1.bin").exists())
        self.assertIsNotNone(self.hochladen(neu))

    def fahrzeug(self, a, name, ori, **mods):
        daten = {"csrf": a.csrf, "name": name, "ori": (io.BytesIO(bytes(ori)), "o.bin")}
        for opt, d in mods.items():
            daten[opt] = (io.BytesIO(bytes(d)), f"{opt}.bin")
        r = a.post("/admin/archiv/neu", data=daten, content_type="multipart/form-data", follow_redirects=True)
        return r.text

    def test_map_pack_beim_hochladen_ins_archiv(self):
        # Original + Stage 1 + Map Pack in einem Rutsch hochladen
        a = self.admin()
        self.assertIn('name="mappack"', a.get("/admin/archiv").text)
        ori = zufall(GROESSE, 31)
        st1 = bytearray(ori); st1[0x6000:0x6008] = bytes(8)
        pack = b'{"maps": [{"name": "Ladedruck Soll"}]}'
        senden = lambda ori, mods, mp, mp_name="polo.json": html.unescape(a.post("/admin/archiv/neu", data={
            "csrf": a.csrf, "name": "Polo6", "ori": (io.BytesIO(bytes(ori)), "o.bin"),
            **{o: (io.BytesIO(bytes(d)), f"{o}.bin") for o, d in mods.items()},
            **({"mappack": (io.BytesIO(mp), mp_name)} if mp is not None else {})},
            content_type="multipart/form-data", follow_redirects=True).text)
        r = senden(ori, {"stage1": st1}, b"kein json")
        self.assertIn("Nicht gespeichert – Map Pack (WinOLS)", r)
        self.assertFalse((oneclick.ARCHIV / "Polo6").exists())   # nichts halb gespeichert
        r = senden(ori, {"stage1": st1}, pack)
        self.assertIn("„Polo6“ angelegt mit Stage 1", r)
        self.assertIn("„Polo6“: Map Pack (WinOLS) gespeichert", r)
        ordner = oneclick.ARCHIV / "Polo6"
        self.assertEqual({p.name for p in ordner.iterdir()}, {"ori.bin", "stage1.bin", "mappack.json"})
        self.assertEqual((ordner / "mappack.json").read_bytes(), pack)
        e = next(e for e in oneclick.lade_index()["eintraege"] if e["name"] == "Polo6")
        self.assertEqual(list(e["optionen"]), ["stage1"])   # das Map Pack ist keine Tuning-Loesung
        self.assertEqual(oneclick.mappack_treffer(bytes(ori)), {"name": "Polo6", "art": "identisch"})
        self.assertIn("schon genau so vorhanden", senden(ori, {}, pack))
        r = senden(ori, {}, b'{"anders": 1}')
        self.assertIn("liegt schon ein Map Pack", r)
        self.assertNotIn("nichts geändert", r)
        self.assertEqual((ordner / "mappack.json").read_bytes(), pack)   # nie ueberschrieben
        # vorhandenes Original (Golf7) nur mit Map Pack ergaenzen: Tuning-Files bleiben
        r = senden(self.golf, {}, pack)
        self.assertIn("„Golf7“: Map Pack (WinOLS) gespeichert", r)
        self.assertEqual({p.name for p in (oneclick.ARCHIV / "Golf7").iterdir()},
                         {"ori.bin", "stage1.bin", "startstopp.bin", "mappack.json"})
        # "Alles neu sortieren": Map Packs kommen nicht auf den Sortier-Stapel (bleiben in der Sicherung)
        quelle = Path(self.tmp.name) / "sicherung_test"
        (quelle / "X").mkdir(parents=True)
        (quelle / "X" / "ori.bin").write_bytes(bytes(ori)); (quelle / "X" / "mappack.json").write_bytes(pack)
        self.assertEqual(A.zum_sortieren_aus(quelle), 1)
        self.assertTrue((quelle / "X" / "mappack.json").exists())

    def test_fahrzeug_ohne_namen(self):
        a = self.admin()
        neu = zufall(GROESSE, 12)
        st1 = bytearray(neu); st1[0x6000:0x6008] = bytes(8)
        daten = {"csrf": a.csrf, "name": "", "ori": (io.BytesIO(bytes(neu)), "Passat_ORI.bin"),
                 "stage1": (io.BytesIO(bytes(st1)), "s.bin")}
        a.post("/admin/archiv/neu", data=daten, content_type="multipart/form-data")
        namen = {e["name"]: e for e in oneclick.lade_index()["eintraege"]}
        self.assertIn("passat", namen)                       # ohne ECU-Kennung: Dateiname ohne "ORI"
        self.assertEqual(list(namen["passat"]["optionen"]), ["stage1"])
        vmax = bytearray(neu); vmax[0x9000:0x9004] = bytes(4)
        a.post("/admin/archiv/neu", data={"csrf": a.csrf, "name": "", "ori": (io.BytesIO(bytes(neu)), "x.bin"),
                                          "vmax": (io.BytesIO(bytes(vmax)), "v.bin")}, content_type="multipart/form-data")
        namen = {e["name"]: e for e in oneclick.lade_index()["eintraege"]}
        self.assertEqual(sorted(namen["passat"]["optionen"]), ["stage1", "vmax"])   # gleiches Original -> ergaenzt
        self.assertEqual(A.auto_name(bytes(self.golf), "egal.bin").split("_")[0], "EDC17C46")

    def test_fahrzeug_ohne_zip_anlegen(self):
        a = self.admin()
        neu = zufall(GROESSE, 11)
        st1 = bytearray(neu)
        st1[0x6000:0x6008] = bytes(8)
        self.assertIn("angelegt", self.fahrzeug(a, "Passat B8", neu, stage1=st1))
        aid = self.hochladen(neu)
        self.assertIn("stage1", self.angebot(aid))

    def test_option_zu_vorhandenem_fahrzeug(self):
        a = self.admin()
        vmax = bytearray(self.golf)
        vmax[0x7100:0x7102] = b"\xff\xff"
        self.assertIn("ergänzt", self.fahrzeug(a, "Golf7", self.golf, vmax=vmax))
        _, l = oneclick.finde_loesungen(bytes(self.golf))
        self.assertEqual(set(l), {"stage1", "startstopp", "vmax"})   # vorhandene Optionen bleiben
        self.assertEqual(l["stage1"]["daten"], bytes(self.stage1))

    def test_fahrzeug_fehler_werden_abgewiesen(self):
        a = self.admin()
        anders = zufall(GROESSE, 12)
        st1 = bytearray(anders)
        st1[0x6000] ^= 1
        self.assertIn("anderen Original", self.fahrzeug(a, "Golf7", anders, stage1=st1))
        self.assertIn("andere Dateigröße", self.fahrzeug(a, "Neu", anders, stage1=st1[:1000]))
        self.assertIn("identisch mit dem Original", self.fahrzeug(a, "Neu", anders, stage1=anders))
        self.assertFalse((oneclick.ARCHIV / "Neu").exists())

    def ordner(self):
        return sorted(p.name for p in oneclick.ARCHIV.iterdir() if p.is_dir())

    def test_doppeltes_original_wird_erkannt(self):
        a = self.admin()
        # Gleiches Original unter anderem Namen, gleiche Stage 1 -> nichts Neues, kein zweiter Ordner
        text = html.unescape(self.fahrzeug(a, "Golf 7 nochmal", self.golf, stage1=self.stage1))
        self.assertIn("schon im Archiv als „Golf7“", text)
        self.assertIn("Stage 1 schon genau so vorhanden", text)
        self.assertEqual(self.ordner(), ["BMW", "Golf7"])
        # Gleiches Original + neue Lösung -> landet beim vorhandenen Fahrzeug
        vmax = bytearray(self.golf)
        vmax[0x7100:0x7102] = b"\xff\xff"
        text = html.unescape(self.fahrzeug(a, "Irgendwas", self.golf, vmax=vmax))
        self.assertIn("„Golf7“ ergänzt: Vmax", text)
        self.assertEqual(self.ordner(), ["BMW", "Golf7"])
        self.assertTrue((oneclick.ARCHIV / "Golf7" / "vmax.bin").exists())
        # Tuning-File, das schon bei einem anderen Original liegt -> Verwechslung, nicht speichern
        text = html.unescape(self.fahrzeug(a, "Neu", zufall(GROESSE, 13), stage1=self.bmw_st1))
        self.assertIn("schon bei „BMW“ (Stage 1). Falsches Original", text)
        self.assertFalse((oneclick.ARCHIV / "Neu" / "stage1.bin").exists())

    def test_doppelt_im_zip_und_live_pruefung(self):
        a = self.admin()
        neu = zufall(GROESSE, 3)
        mod = bytearray(neu)
        mod[0x5000] ^= 0xFF
        puffer = io.BytesIO()
        with zipfile.ZipFile(puffer, "w") as z:
            z.writestr("Golf/Golf_ORI.bin", bytes(self.golf))          # schon da, gleiche Stage 1
            z.writestr("Golf/Golf_Stage1.bin", bytes(self.stage1))
            z.writestr("A4/a4_ORI.bin", bytes(neu))                    # neu
            z.writestr("A4/a4_Stage1.bin", bytes(mod))
            z.writestr("A4 Kopie/a4_ORI.bin", bytes(neu))              # in derselben ZIP doppelt
            z.writestr("A4 Kopie/a4_Stage1.bin", bytes(mod))
        puffer.seek(0)
        r = a.post("/admin/archiv/import", data={"csrf": a.csrf, "zip": (puffer, "f.zip")},
                   content_type="multipart/form-data", follow_redirects=True)
        text = html.unescape(r.text)
        self.assertIn("1 Fahrzeug(e) neu ins Archiv übernommen. 2 waren schon komplett im Archiv", text)
        self.assertEqual(self.ordner(), ["A4", "BMW", "Golf7"])
        # Hinweis direkt nach der Dateiauswahl
        import hashlib
        h = lambda d: hashlib.sha256(bytes(d)).hexdigest()
        j = a.post("/admin/archiv/kennt", data={"csrf": a.csrf, "ori": h(self.golf),
                                                 "mods": f"{h(self.bmw_st1)},{h(b'x')}"}).json
        self.assertEqual(j["ori"], {"name": "Golf7", "optionen": ["Stage 1", "Start/Stopp aus"]})
        self.assertEqual(list(j["mods"].values()), [{"name": "BMW", "option": "Stage 1"}])
        self.assertEqual(a.post("/admin/archiv/kennt", data={"csrf": a.csrf, "ori": "0"}).json["ori"], None)
        self.assertEqual(self.client().post("/admin/archiv/kennt").status_code, 400)   # ohne Login/CSRF

    def test_alte_doppelte_werden_markiert(self):
        self.ablegen("Golf-Kopie", {"ori.bin": self.golf})
        oneclick.baue_index()
        text = html.unescape(self.admin().get("/admin/archiv").text)
        self.assertIn("doppelt: Golf-Kopie", text)
        self.assertIn("doppelt: Golf7", text)

    def loesung(self, a, aktion="neu", **daten):
        r = a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": aktion, **daten}, follow_redirects=True)
        return r.text

    def test_eigene_loesung_komplett(self):
        A.speichere_config({"telegram_chat_id": "1"})
        a = self.admin()
        self.assertIn("angelegt", self.loesung(a, name="Drallklappen"))
        self.assertIn("Drallklappen", a.get("/admin/archiv").text)
        # Fahrzeug mit Stage 1 + Drallklappen anlegen
        neu = zufall(GROESSE, 21)
        st1, drall = bytearray(neu), bytearray(neu)
        st1[0x6000:0x6004] = bytes(4)
        drall[0x6100:0x6102] = b"\x01\x01"
        self.assertIn("Drallklappen", self.fahrzeug(a, "Audi_A6", neu, stage1=st1, drallklappen=drall))
        # Kunde sieht beide, waehlt Drallklappen
        aid = self.hochladen(neu)
        self.assertEqual(self.angebot(aid)["drallklappen"], "Drallklappen")
        self.bestellen(aid, "drallklappen")
        import time
        time.sleep(0.3)
        texte = [d["text"] for m, d in self.telegram if m == "sendMessage"]
        self.assertTrue(any("Neuer Auftrag: Drallklappen" in t for t in texte))
        A.entscheide(aid, True)
        self.assertEqual(self.laden(aid).data, bytes(drall))
        # Benutzte Loesung kann nicht geloescht werden
        self.assertIn("noch im Archiv benutzt", self.loesung(a, "loeschen", key="drallklappen"))

    def test_abgas_filter_trifft_nur_echte_abschaltungen(self):
        frei = ["Lambda Volllast", "Lambda anpassen", "Pops & Bangs agressiv", "Kaltstart", "Knox", "Equinox", "Katalog",
                "Scramble", "O2 Anzeige", "Kat-Schutz", "Turbo Kat", "Lambda Regelung schneller", "Abgasklappe auf", "Golf7_stage1.bin"]
        gesperrt = ["DPF off", "DPF", "dpfoff", "golf dpf.bin", "FAP", "OPF off", "EGR", "egr_off", "AGR aus", "AdBlue", "Ad Blue off",
                    "SCR", "NOx", "Harnstoff aus", "Partikelfilter", "Abgasrückführung", "Lambda off", "lambdaoff", "O2 aus",
                    "Kat delete", "Katalysator entfernen", "seat nox.bin", "noegr", "Cat off", "Lambdasonde deaktivieren"]
        for n in frei:
            self.assertFalse(oneclick.abgas_abschaltung(n), n)
        for n in gesperrt:
            self.assertTrue(oneclick.abgas_abschaltung(n), n)
        a = self.admin()
        self.assertIn("angelegt", self.loesung(a, name="Lambda Volllast"))
        self.assertIn("angelegt", self.loesung(a, name="Pops agressiv"))
        self.assertIn("nicht unterstützt", self.loesung(a, name="Lambda aus"))

    def test_eigene_loesung_gesperrt_und_doppelt(self):
        a = self.admin()
        for name in ["DPF Off", "AGR aus", "AdBlue off", "Kat aus", "Lambda off"]:
            self.assertIn("nicht unterstützt", self.loesung(a, name=name), name)
        self.assertIn("gibt es schon", self.loesung(a, name="Stage 1"))
        self.assertIn("gibt es schon", self.loesung(a, name="Original"))
        self.loesung(a, name="Kickdown")
        self.assertIn("gibt es schon", self.loesung(a, name="kickdown"))
        self.assertIn("gelöscht", self.loesung(a, "loeschen", key="kickdown"))
        self.assertIn("entfernt", self.loesung(a, "loeschen", key="stage1"))   # feste: nur ausblenden
        self.assertNotIn("stage1", oneclick.optionen())
        self.loesung(a, "zurueck", key="stage1")
        self.assertIn("stage1", oneclick.optionen())
        self.assertEqual(set(oneclick.eigene_optionen()), set())

    def test_eigene_loesung_im_zip(self):
        a = self.admin()
        self.loesung(a, name="Drallklappen")
        neu = zufall(GROESSE, 22)
        drall = bytearray(neu)
        drall[0x7000] ^= 1
        puffer = io.BytesIO()
        with zipfile.ZipFile(puffer, "w") as z:
            z.writestr("Golf8/Golf8_ORI.bin", bytes(neu))
            z.writestr("Golf8/Golf8_Drallklappen.bin", bytes(drall))
        puffer.seek(0)
        a.post("/admin/archiv/import", data={"csrf": a.csrf, "zip": (puffer, "f.zip")}, content_type="multipart/form-data")
        _, l = oneclick.finde_loesungen(bytes(neu))
        self.assertEqual(set(l), {"drallklappen"})

    def test_aufraeumen(self):
        alt = (datetime.now() - timedelta(days=100)).isoformat(timespec="seconds")
        entwurf = self.hochladen(self.golf)
        erledigt = self.hochladen(self.golf)
        self.bestellen(erledigt, "stage1")
        A.entscheide(erledigt, True)
        wartet = self.hochladen(self.golf)
        self.bestellen(wartet, "stage1")
        for aid in (entwurf, erledigt, wartet):
            a = self.auftrag(aid)
            a["zeit"] = alt
            A.speichere_auftrag(a)
        A.aufraeumen()
        self.assertFalse((A.AUFTRAEGE / entwurf).exists())
        self.assertFalse((A.AUFTRAEGE / erledigt).exists())
        self.assertTrue((A.AUFTRAEGE / wartet).exists())   # wartende nie loeschen


class SortierenTests(WebTests):
    """Lose Dateien aus einer ZIP selbst zuordnen (Archiv -> Sortieren)."""

    def tuning(self, ori, seed, stellen=30):
        mod = bytearray(ori)
        rnd = random.Random(seed)
        for _ in range(stellen):
            off = rnd.randrange(0x8000, len(ori) - 64)
            mod[off:off + 16] = bytes(rnd.randrange(256) for _ in range(16))
        return bytes(mod)

    def zip_hochladen(self, a, dateien, sortieren="1"):
        puffer = io.BytesIO()
        with zipfile.ZipFile(puffer, "w") as z:
            for name, daten in dateien.items():
                z.writestr(name, bytes(daten))
        puffer.seek(0)
        return a.post("/admin/archiv/import", data={"csrf": a.csrf, "zip": (puffer, "kunden.zip"), "sortieren": sortieren},
                      content_type="multipart/form-data")

    def stapel(self):
        return A.alle_stapel()[0]

    def gruppe_von(self, name):
        return next(d["gruppe"] for d in self.stapel()["dateien"] if d["name"] == name)

    def test_lose_dateien_gruppieren_und_uebernehmen(self):
        a = self.admin()
        audi = bytes(zufall(GROESSE, 41))
        mazda = bytes(zufall(GROESSE, 42))
        dateien = {"123.bin": audi, "456.bin": self.tuning(audi, 1), "789.bin": self.tuning(audi, 2),
                   "mz_a.bin": mazda, "mz_b.bin": self.tuning(mazda, 3),
                   "kopie.bin": self.stage1,                              # liegt schon im Archiv (Golf7)
                   "bmw_neu.bin": self.tuning(self.bmw, 4)}              # Tuning zu einem Archiv-Original
        r = self.zip_hochladen(a, dateien)
        self.assertTrue(r.headers["Location"].endswith("/admin/sortieren"))
        g = {n: self.gruppe_von(n) for n in dateien}
        self.assertEqual(g["123.bin"], g["456.bin"]); self.assertEqual(g["123.bin"], g["789.bin"])
        self.assertEqual(g["mz_a.bin"], g["mz_b.bin"])
        self.assertEqual(len({g["123.bin"], g["mz_a.bin"], g["kopie.bin"], g["bmw_neu.bin"]}), 4)
        seite = html.unescape(a.get("/admin/sortieren").text)
        self.assertIn("Sortieren (7)", seite)                                # Menue zeigt die Anzahl
        self.assertIn("schon im Archiv: Stage 1 bei „Golf7“", seite)
        self.assertIn("Passt zum Archiv-Eintrag <b>BMW</b>", seite)
        # Vorschlag: bei 3 Files ist die "Mitte" das Original
        s = self.stapel()
        ga = A.gruppe_auswerten(s, g["123.bin"])
        self.assertEqual([d["name"] for d in ga["dateien"] if d["vorschlag"] == "original"], ["123.bin"])
        ids = {d["name"]: d["id"] for d in s["dateien"]}
        def senden(gruppe, name, rollen):
            return html.unescape(a.post(f"/admin/sortieren/{s['id']}/{gruppe}", data={
                "csrf": a.csrf, "aktion": "uebernehmen", "name": name,
                **{f"rolle_{ids[n]}": r for n, r in rollen.items()}}, follow_redirects=True).text)
        # Fehler: Rolle fehlt / Loesung doppelt
        self.assertIn("Bitte für jede Datei auswählen", senden(g["123.bin"], "Audi A4", {"123.bin": "original", "456.bin": "stage1"}))
        self.assertIn("zweimal ausgewählt", senden(g["123.bin"], "Audi A4", {"123.bin": "original", "456.bin": "stage1", "789.bin": "stage1"}))
        # Richtig zugeordnet -> im Archiv, Kunde bekommt Treffer
        self.assertIn("„Audi-A4“ angelegt mit Stage 1, Pops & Bangs", senden(g["123.bin"], "Audi A4", {"123.bin": "original", "456.bin": "stage1", "789.bin": "popsbangs"}))
        _, l = oneclick.finde_loesungen(audi)
        self.assertLessEqual({"stage1", "popsbangs"}, set(l))
        # Nur Tuning-File, Original liegt im Archiv: Name des Archiv-Eintrags reicht
        self.assertIn("„BMW“ ergänzt: Vmax", senden(g["bmw_neu.bin"], "BMW", {"bmw_neu.bin": "vmax"}))
        # Ohne Original und ohne passenden Archiv-Namen geht es nicht
        self.assertIn("Kein Original markiert", senden(g["mz_a.bin"], "Mazda", {"mz_a.bin": "stage1", "mz_b.bin": "ignorieren"}))
        # Verschieben in neue Gruppe, dann verwerfen
        a.post(f"/admin/sortieren/{s['id']}/{g['mz_a.bin']}", data={"csrf": a.csrf, "aktion": "verschieben",
               f"ziel_{ids['mz_b.bin']}": "neu", f"ziel_{ids['mz_a.bin']}": str(g["mz_a.bin"])})
        self.assertNotEqual(self.gruppe_von("mz_a.bin"), self.gruppe_von("mz_b.bin"))
        for gid in {d["gruppe"] for d in self.stapel()["dateien"]}:
            a.post(f"/admin/sortieren/{s['id']}/{gid}", data={"csrf": a.csrf, "aktion": "verwerfen"})
        self.assertEqual(A.alle_stapel(), [])                               # leerer Stapel wird geloescht
        self.assertNotIn("Sortieren (", a.get("/admin/sortieren").text)

    def test_zwei_autos_in_einer_gruppe_und_kombi_files(self):
        """Gleiche Software, zwei Autos: beide Originale markieren; ein File mit Stage 1 + Pops & Bangs."""
        a = self.admin()
        auto1 = bytearray(zufall(GROESSE, 71))
        auto2 = bytearray(auto1)
        for off in range(0x40000, 0x40000 + 0x2000):   # zweites Auto: nur ein paar Kennfelder anders
            auto2[off] ^= 0x33
        auto1, auto2 = bytes(auto1), bytes(auto2)
        st1_a1, st1_a2 = self.tuning(auto1, 11), self.tuning(auto2, 12)
        kombi_a1 = self.tuning(st1_a1, 13, stellen=8)
        self.zip_hochladen(a, {"k1.bin": auto1, "k2.bin": auto2, "k3.bin": st1_a1, "k4.bin": st1_a2, "k5.bin": kombi_a1})
        s = self.stapel()
        self.assertEqual(len({d["gruppe"] for d in s["dateien"]}), 1)   # alles aehnlich -> eine Gruppe
        ids = {d["name"]: d["id"] for d in s["dateien"]}
        gid = s["dateien"][0]["gruppe"]
        def senden(rollen, namen):
            return html.unescape(a.post(f"/admin/sortieren/{s['id']}/{gid}", data={
                "csrf": a.csrf, "aktion": "uebernehmen", "name": "",
                **{f"rolle_{ids[n]}": r for n, r in rollen.items()},
                **{f"name_{ids[n]}": v for n, v in namen.items()}}, follow_redirects=True).text)
        rollen = {"k1.bin": "original", "k2.bin": "original", "k3.bin": "stage1", "k4.bin": "stage1",
                  "k5.bin": "stage1,popsbangs"}
        self.assertIn("Bitte einen Namen", senden(rollen, {"k1.bin": "Auto Eins"}))
        self.assertIn("zweimal vergeben", senden(rollen, {"k1.bin": "Gleich", "k2.bin": "Gleich"}))
        text = senden(rollen, {"k1.bin": "Auto Eins", "k2.bin": "Auto Zwei"})
        self.assertIn("„Auto-Eins“ angelegt mit Stage 1, Stage 1 + Pops & Bangs", text)
        self.assertIn("„Auto-Zwei“ angelegt mit Stage 1", text)
        self.assertNotIn("_2", text)
        self.assertEqual(A.alle_stapel(), [])
        self.assertTrue((oneclick.ARCHIV / "Auto-Eins" / "stage1+popsbangs.bin").exists())
        # Kunde: Kombi-File wird als eigene Loesung angeboten, Preis = Summe der Teile
        _, l = oneclick.finde_loesungen(auto1)
        self.assertEqual(set(l), {"stage1", "stage1+popsbangs"})
        A.speichere_config({"stripe_key": "sk_test_x", "preise": {"stage1": 20000, "popsbangs": 5000}})
        aid = self.hochladen(auto1)
        self.assertEqual([o["name"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]],
                         ["Stage 1", "Stage 1 + Pops & Bangs"])
        j = json.loads(self.bestellen(aid, "stage1+popsbangs"))
        self.assertEqual((j["option"], j["preis"]), ("stage1+popsbangs", 25000))
        A.entscheide(aid, True)
        A.speichere_config({"stripe_key": ""})
        self.assertEqual(self.laden(aid).data, kombi_a1)

    def test_automatisch_zuordnen_nur_was_sicher_ist(self):
        a = self.admin()
        audi, x, m = bytes(zufall(GROESSE, 81)), bytes(zufall(GROESSE, 82)), bytes(zufall(GROESSE, 83))
        self.zip_hochladen(a, {
            "audi ori.bin": audi, "audi stage1.bin": self.tuning(audi, 1), "audi st1 pops.bin": self.tuning(audi, 2),
            "golf_stage2.bin": self.tuning(self.golf, 3),          # Original liegt im Archiv (Golf7)
            "kopie.bin": self.stage1,                              # schon im Archiv -> aufraeumen
            "x1.bin": x, "x2.bin": self.tuning(x, 4),              # wer ist Original? -> du
            "m1.bin": m, "m2.bin": self.tuning(m, 5), "m3.bin": self.tuning(m, 6)})   # Loesung unbekannt -> du
        seite = html.unescape(a.get("/admin/sortieren").text)
        self.assertIn("automatisch möglich", seite)
        self.assertIn("Original nicht sicher erkennbar", seite)
        text = html.unescape(a.post("/admin/sortieren/automatisch", data={"csrf": a.csrf}, follow_redirects=True).text)
        self.assertIn("Automatisch erledigt: 2 Gruppe(n), 2 Fahrzeug(e)", text)   # Audi + Golf (Kopie und Stage 2 sind eine Gruppe)
        self.assertIn("2 Gruppe(n) brauchen dich", text)
        self.assertIn("1× Original nicht sicher erkennbar", text)
        self.assertIn("1× Lösung nicht aus dem Dateinamen erkennbar", text)
        e = {x["name"]: x for x in oneclick.lade_index()["eintraege"]}
        audi_name = next(n for n in e if n.lower().startswith("audi"))
        self.assertEqual(set(e[audi_name]["optionen"]), {"stage1", "stage1+popsbangs"})
        self.assertIn("stage2", e["Golf7"]["optionen"])
        rest = sorted(d["name"] for d in self.stapel()["dateien"])
        self.assertEqual(rest, ["m1.bin", "m2.bin", "m3.bin", "x1.bin", "x2.bin"])
        # Zweiter Lauf aendert nichts mehr
        text = html.unescape(a.post("/admin/sortieren/automatisch", data={"csrf": a.csrf}, follow_redirects=True).text)
        self.assertIn("Automatisch erledigt: 0 Gruppe(n)", text)

    def test_abgas_files_werden_ignoriert(self):
        a = self.admin()
        audi, seat = bytes(zufall(GROESSE, 91)), bytes(zufall(GROESSE, 92))
        # Wie ein schon hochgeladener Stapel (neue Importe lassen solche Files gar nicht erst rein, siehe unten)
        A.eingang_anlegen([("audi ori.bin", audi), ("audi stage1.bin", self.tuning(audi, 1)),
                           ("audi dpf off.bin", self.tuning(audi, 2)), ("audi stage1 egr.bin", self.tuning(audi, 3)),
                           ("seat.bin", seat), ("seat AdBlue off.bin", self.tuning(seat, 4)), ("seat nox.bin", self.tuning(seat, 5))], "alt.zip")
        seite = html.unescape(a.get("/admin/sortieren").text)
        for name in ("audi dpf off.bin", "audi stage1 egr.bin", "seat AdBlue off.bin", "seat nox.bin"):
            self.assertNotIn(name, seite)                                   # ausgeblendet
        self.assertIn("4 Datei(en) mit Abschaltung der Abgasreinigung", seite)
        self.assertIn("Sortieren (3)", seite)                               # zaehlen nicht mit
        # Von Hand ohne Angabe fuer die ausgeblendeten Files: werden automatisch ignoriert
        s = self.stapel(); ids = {d["name"]: d["id"] for d in s["dateien"]}
        g_seat = self.gruppe_von("seat.bin")
        text = html.unescape(a.post(f"/admin/sortieren/{s['id']}/{g_seat}", data={"csrf": a.csrf, "aktion": "uebernehmen",
            "name": "Seat", f"rolle_{ids['seat.bin']}": "original"}, follow_redirects=True).text)
        self.assertIn("„Seat“ als reines Original angelegt", text)
        # Von Hand: Abgas-File als Stage 1 geht nicht
        s = self.stapel(); ids = {d["name"]: d["id"] for d in s["dateien"]}
        g = self.gruppe_von("audi ori.bin")
        text = html.unescape(a.post(f"/admin/sortieren/{s['id']}/{g}", data={"csrf": a.csrf, "aktion": "uebernehmen", "name": "Audi",
            f"rolle_{ids['audi ori.bin']}": "original", f"rolle_{ids['audi stage1.bin']}": "stage1",
            f"rolle_{ids['audi dpf off.bin']}": "stage2", f"rolle_{ids['audi stage1 egr.bin']}": "ignorieren"}, follow_redirects=True).text)
        self.assertIn("Abschaltung der Abgasreinigung", text)
        # Automatisch: Audi mit Stage 1, Seat als reines Original (Mitte der Gruppe), Abgas-Files weg
        text = html.unescape(a.post("/admin/sortieren/automatisch", data={"csrf": a.csrf}, follow_redirects=True).text)
        self.assertIn("Automatisch erledigt: 1 Gruppe(n)", text)
        e = {x["name"]: x for x in oneclick.lade_index()["eintraege"]}
        self.assertEqual(set(e[next(n for n in e if n.lower().startswith("audi"))]["optionen"]), {"stage1"})
        self.assertEqual(A.alle_stapel(), [])
        # Nur ausgeblendete uebrig: Stapel verschwindet aus der Liste, Loeschen nur auf Knopfdruck
        A.eingang_anlegen([("bmw dpf.bin", self.tuning(self.bmw, 9)), ("bmw egr.bin", self.tuning(self.bmw, 10))], "rest.zip")
        seite = html.unescape(a.get("/admin/sortieren").text)
        self.assertNotIn("rest.zip", seite)
        self.assertIn("2 Datei(en) mit Abschaltung", seite)
        a.post("/admin/sortieren/abgas-loeschen", data={"csrf": a.csrf})
        self.assertEqual(A.alle_stapel(), [])
        # Neue ZIP-Importe (mit und ohne Sortieren) uebernehmen sie gar nicht erst
        self.zip_hochladen(a, {"Polo/polo_ori.bin": seat, "Polo/polo_dpf.bin": self.tuning(seat, 6)}, sortieren="")
        self.assertIn("1 Datei(en) mit Abschaltung der Abgasreinigung", html.unescape(a.get("/admin/archiv").text))
        self.zip_hochladen(a, {"x_egr.bin": self.tuning(seat, 7), "x_stage1.bin": self.tuning(seat, 8)})
        self.assertEqual([d["name"] for d in self.stapel()["dateien"]], ["x_stage1.bin"])

    def test_zwei_originale_selbst_zuordnen_und_namenskonflikt(self):
        """'gehört zu' ueberstimmt die automatische Zuordnung; belegter Name -> _2 statt Fehler."""
        a = self.admin()
        o1 = bytes(zufall(GROESSE, 101))
        o2 = bytearray(o1)
        for off in range(0x60000, 0x62000):
            o2[off] ^= 0x5A
        o2 = bytes(o2)
        st_a, st_b = self.tuning(o1, 21), self.tuning(o2, 22)
        A.eingang_anlegen([("a.bin", o1), ("b.bin", o2), ("a_st.bin", st_a), ("b_st.bin", st_b)], "zwei.zip")
        s = self.stapel(); ids = {d["name"]: d["id"] for d in s["dateien"]}; gid = s["dateien"][0]["gruppe"]
        self.assertEqual(len({d["gruppe"] for d in s["dateien"]}), 1)
        # "gehört zu" absichtlich vertauscht -> so wird es gespeichert (Admin hat das letzte Wort)
        text = html.unescape(a.post(f"/admin/sortieren/{s['id']}/{gid}", data={"csrf": a.csrf, "aktion": "uebernehmen", "name": "",
            f"rolle_{ids['a.bin']}": "original", f"rolle_{ids['b.bin']}": "original",
            f"rolle_{ids['a_st.bin']}": "stage1", f"rolle_{ids['b_st.bin']}": "stage1",
            f"name_{ids['a.bin']}": "BMW", f"name_{ids['b.bin']}": "Wagen B",           # "BMW" gibt es schon (anderes Original)
            f"zu_{ids['a_st.bin']}": ids["b.bin"], f"zu_{ids['b_st.bin']}": ids["a.bin"]}, follow_redirects=True).text)
        self.assertIn("„BMW_2“ angelegt mit Stage 1", text)
        self.assertIn("„Wagen-B“ angelegt mit Stage 1", text)
        self.assertEqual((oneclick.ARCHIV / "BMW_2" / "stage1.bin").read_bytes(), st_b)
        self.assertEqual((oneclick.ARCHIV / "BMW" / "ori.bin").read_bytes(), bytes(self.bmw))   # altes BMW unberuehrt

    def test_automatisch_und_rest_zum_sortieren(self):
        a = self.admin()
        neu = bytes(zufall(GROESSE, 51))
        self.zip_hochladen(a, {"Polo/polo_ori.bin": neu, "Polo/polo_stage1.bin": self.tuning(neu, 5),
                               "lose_datei.bin": bytes(zufall(GROESSE, 52))}, sortieren="")
        self.assertTrue((oneclick.ARCHIV / "Polo" / "stage1.bin").exists())   # automatisch wie bisher
        self.assertEqual([d["name"] for d in self.stapel()["dateien"]], ["lose_datei.bin"])   # Rest wartet

    def test_nur_admin_und_kaputte_nummern(self):
        k = self.client()
        self.assertEqual(k.get("/admin/sortieren").status_code, 302)
        a = self.admin()
        self.assertEqual(a.get("/admin/sortieren/../datei/x").status_code, 404)
        self.assertEqual(a.get("/admin/sortieren/" + "0" * 32 + "/datei/x").status_code, 404)
        self.assertEqual(a.post("/admin/sortieren/" + "0" * 32 + "/1", data={"csrf": a.csrf, "aktion": "verwerfen"}).status_code, 404)

    def test_aehnlichkeit(self):
        audi = bytes(zufall(GROESSE, 61))
        a, b, c = (A.block_abdruck(x) for x in (audi, self.tuning(audi, 9), zufall(GROESSE, 62)))
        self.assertGreater(A.aehnlichkeit(a, b), 0.8)
        self.assertLess(A.aehnlichkeit(a, c), 0.05)
        self.assertEqual(A.gruppieren([a, b, c]), [1, 1, 2])


for _name in [n for n in vars(WebTests) if n.startswith("test_") and n not in vars(SortierenTests)]:
    setattr(SortierenTests, _name, None)


class ZahlungTests(WebTests):
    """Bezahlen mit Stripe: erst Freigabe, dann Zahlung, dann Download (Stripe selbst ist nachgebaut)."""

    def setUp(self):
        super().setUp()
        A.speichere_config({"stripe_key": "sk_test_abc", "stripe_webhook_secret": "whsec_test",
                            "preise": {"stage1": 19900, "startstopp": 4950}, "basis_url": "https://files.test"})
        self.stripe = {"anfragen": [], "sitzungen": {}}
        A._stripe_zuletzt.clear()

        def stripe(methode, pfad, felder=None):
            self.stripe["anfragen"].append((methode, pfad, dict(felder or [])))
            if methode == "POST" and pfad == "/checkout/sessions":
                f = dict(felder)
                s = {"id": f"cs_{len(self.stripe['sitzungen'])}", "url": "https://checkout.stripe.test/x",
                     "status": "open", "payment_status": "unpaid", "currency": "eur",
                     "amount_total": int(f["line_items[0][price_data][unit_amount]"]),
                     "metadata": {"auftrag": f["metadata[auftrag]"]}, "payment_intent": "pi_1"}
                self.stripe["sitzungen"][s["id"]] = s
                return dict(s)
            if methode == "GET" and pfad.startswith("/checkout/sessions/"):
                return dict(self.stripe["sitzungen"][pfad.rsplit("/", 1)[1]])
            return {}
        A.stripe_anfrage = stripe

    def webhook(self, s, geheim="whsec_test", zeit=None):
        import hashlib as h, hmac as hm
        inhalt = json.dumps({"type": "checkout.session.completed", "data": {"object": s}}).encode()
        zeit = str(int(time.time()) if zeit is None else zeit)
        sig = hm.new(geheim.encode(), zeit.encode() + b"." + inhalt, h.sha256).hexdigest()
        return self.client().post("/stripe/webhook", data=inhalt, content_type="application/json",
                                  headers={"Stripe-Signature": f"t={zeit},v1={sig}"})

    def freigegeben(self, *optionen):
        aid = self.hochladen(self.golf)
        self.bestellen(aid, *optionen)
        A.entscheide(aid, True)
        return aid

    def test_sofort_kauf_mit_bezahlung(self):
        A.speichere_config({"archiv_sofort": True, "preise": {"stage1": 19900}})
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        info = self.kunde.get(f"/api/auftrag/{aid}").json
        self.assertEqual((info["status"], info["zahlung"]), ("FREIGEGEBEN", "offen"))   # sofort bezahlbar
        self.assertEqual(self.laden(aid).status_code, 402)                               # aber erst nach Zahlung laden
        url = self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={"zustimmung": True}).json["url"]
        self.assertTrue(url.startswith("https://checkout.stripe.test"))
        # Loesung ohne Preis (waere gratis): nicht sofort, sondern erst deine Freigabe
        aid2 = self.hochladen(self.golf)
        self.assertEqual({o["key"]: o["sofort"] for o in self.kunde.get(f"/api/auftrag/{aid2}").json["angebot"]},
                         {"stage1": True, "startstopp": False})
        self.bestellen(aid2, "startstopp")
        self.assertEqual(self.auftrag(aid2)["status"], "WARTET")

    def test_preise_und_ablauf(self):
        info = self.kunde.get("/api/info").json
        self.assertEqual((info["zahlung_aktiv"], info["preise"]), (True, {"stage1": 19900, "startstopp": 4950, "mappack": 1750}))
        aid = self.hochladen(self.golf)
        j = json.loads(self.bestellen(aid, "stage1", "startstopp"))
        self.assertEqual((j["preis"], j["preis_text"], j["zahlung"]), (24850, "248,50 €", None))   # wartet: noch nichts zu zahlen
        self.assertEqual(self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={"zustimmung": True}).status_code, 422)
        A.entscheide(aid, True)
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["zahlung"], "offen")
        r = self.laden(aid)
        self.assertEqual(r.status_code, 402)
        self.assertIn("zuerst bezahlen", r.json["fehler"])
        # Ohne Zustimmung zum Widerrufs-Hinweis keine Bezahlseite
        self.assertIn("Widerrufsrecht", self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={}).json["fehler"])
        url = self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={"zustimmung": True}).json["url"]
        self.assertTrue(url.startswith("https://checkout.stripe.test"))
        felder = self.stripe["anfragen"][-1][2]
        self.assertEqual((felder["line_items[0][price_data][unit_amount]"], felder["success_url"]),
                         ("24850", f"https://files.test/?bezahlt={aid}"))
        self.assertNotIn("golf", json.dumps(felder).lower())   # kein Dateiname an Stripe
        a = self.auftrag(aid)
        self.assertTrue(a["zustimmung"] and "Widerrufsrecht" in a["zustimmung_text"])
        # Zweiter Klick: dieselbe offene Bezahlseite, keine neue
        self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={"zustimmung": True})
        self.assertEqual(len(self.stripe["sitzungen"]), 1)
        # Stripe meldet: bezahlt (Webhook mit gueltiger Signatur)
        s = dict(self.stripe["sitzungen"]["cs_0"], payment_status="paid", status="complete")
        self.assertEqual(self.webhook(s, geheim="falsch").status_code, 400)
        self.assertEqual(self.webhook(s, zeit=time.time() - 3600).status_code, 400)   # zu alt
        self.assertEqual(self.webhook(s).status_code, 200)
        a = self.auftrag(aid)
        self.assertEqual((a["bezahlt"], a["betrag"], a["zahlung_id"]), (True, 24850, "pi_1"))
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["zahlung"], "bezahlt")
        self.assertEqual(self.laden(aid).status_code, 200)

    def test_bezahlt_ohne_webhook_und_falscher_betrag(self):
        aid = self.freigegeben("stage1")
        self.kunde.post(f"/api/auftrag/{aid}/bezahlen", json={"zustimmung": True})
        # falscher Betrag wird nicht verbucht
        self.stripe["sitzungen"]["cs_0"].update(payment_status="paid", amount_total=100)
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["zahlung"], "offen")
        # Webhook kam nicht an: Statusabfrage fragt selbst bei Stripe nach
        self.stripe["sitzungen"]["cs_0"]["amount_total"] = 19900
        A._stripe_zuletzt.clear()
        self.assertEqual(self.kunde.get(f"/api/auftrag/{aid}").json["zahlung"], "bezahlt")
        self.assertEqual(self.laden(aid).status_code, 200)

    def test_loesungen_umbenennen(self):
        a = self.admin()
        speichern = lambda **namen: html.unescape(a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "preise",
            **{f"name_{k}": v for k, v in namen.items()}}, follow_redirects=True).text)
        oneclick.option_anlegen("Drallklappen")
        r = speichern(stage1="Stage 1 (+40 PS)", original="Serien-Software", drallklappen="Swirl Flaps", popsbangs="Pops & Bangs")
        self.assertIn("3 Name(n) geändert", r)
        namen = A.option_namen()
        self.assertEqual((namen["stage1"], namen["original"], namen["drallklappen"], namen["popsbangs"]),
                         ("Stage 1 (+40 PS)", "Serien-Software", "Swirl Flaps", "Pops & Bangs"))
        self.assertIn('value="Stage 1 (+40 PS)"', a.get("/admin/archiv").text)
        # Kunde sieht die neuen Namen, Schluessel bleiben gleich
        aid = self.hochladen(self.golf)
        angebot = {o["key"]: o["name"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]}
        self.assertEqual(angebot["stage1"], "Stage 1 (+40 PS)")
        self.assertEqual(self.kunde.get("/api/info").json["optionen"][0], {"key": "stage1", "name": "Stage 1 (+40 PS)"})
        # ZIP-Import erkennt auch den neuen Namen
        self.assertEqual(oneclick.loesung_aus_name("Golf_SwirlFlaps.bin"), "drallklappen")
        self.assertEqual(oneclick.loesung_aus_name("Golf_Stage1.bin"), "stage1")
        # Fehler: doppelt, Abgas, leere eigene Loesung -> nichts geaendert
        self.assertIn("doppelt", speichern(stage2="stage 1 (+40 ps)"))
        self.assertIn("Abgasreinigung", speichern(vmax="DPF off"))
        self.assertIn("darf nicht leer", speichern(drallklappen="  "))
        self.assertEqual((A.option_namen()["stage2"], A.option_namen()["vmax"]), ("Stage 2", "Vmax offen"))
        # leer = Standardname zurueck
        speichern(stage1="", original="")
        self.assertEqual((A.option_namen()["stage1"], A.option_namen()["original"]), ("Stage 1", "Original (Rückrüsten)"))
        self.assertEqual(json.loads(oneclick.NAMEN_DATEI.read_text()), {})

    def test_feste_loesung_entfernen_und_zurueckholen(self):
        a = self.admin()
        # Archiv mit Stage 2 fuer den Golf
        st2 = bytearray(self.golf); st2[0x30000:0x30040] = bytes(64)
        oneclick.lerne(bytes(self.golf), bytes(st2), "Golf7", "stage2")
        aid = self.hochladen(self.golf)
        self.assertIn("stage2", {o["key"] for o in self.kunde.get(f"/api/auftrag/{aid}").json["angebot"]})
        r = html.unescape(a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "loeschen", "key": "stage2"}, follow_redirects=True).text)
        self.assertIn("„Stage 2“ entfernt", r)
        self.assertIn("1 Fahrzeug(e)", r)
        self.assertNotIn("stage2", oneclick.optionen())
        # nicht mehr angeboten: weder beim Kauf noch bei Anfragen noch im Archiv-Formular
        aid2 = self.hochladen(self.golf)
        self.assertNotIn("stage2", {o["key"] for o in self.kunde.get(f"/api/auftrag/{aid2}").json["angebot"]})
        self.assertNotIn("stage2", {o["key"] for o in self.kunde.get("/api/info").json["optionen"]})
        self.assertNotIn('name="stage2"', a.get("/admin/archiv").text)
        self.assertIn("↺ Stage 2", a.get("/admin/archiv").text)
        # Files bleiben; Dateiname "Stage2" wird weiter als Stage 2 erkannt (nicht als Stage 1)
        self.assertTrue((oneclick.ARCHIV / "Golf7" / "stage2.bin").exists())
        self.assertEqual(oneclick.klassifiziere(["x_ORI.bin", "x_Stage2.bin"])[1], {"stage2": "x_Stage2.bin"})
        # eigene Loesung mit gleichem Schluessel geht nicht
        with self.assertRaises(ValueError):
            oneclick.option_anlegen("Stage 2")
        # zurueckholen
        a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "zurueck", "key": "stage2"})
        aid3 = self.hochladen(self.golf)
        self.assertIn("stage2", {o["key"] for o in self.kunde.get(f"/api/auftrag/{aid3}").json["angebot"]})
        # beim Server-Start wird Stage 2 genau einmal entfernt; holt der Admin sie zurueck, bleibt sie
        A.einmalige_anpassungen()
        self.assertNotIn("stage2", oneclick.optionen())
        oneclick.option_zurueck("stage2"); A.einmalige_anpassungen()
        self.assertIn("stage2", oneclick.optionen())
        # Original kann nicht entfernt werden
        self.assertIn("nicht gelöscht", html.unescape(a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "loeschen", "key": "original"},
                                                             follow_redirects=True).text))

    def test_admin_preise_und_preis_beim_freigeben(self):
        a = self.admin()
        r = a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "preise", "preis_stage1": "299,00",
                                             "preis_original": "49", "preis_vmax": ""}, follow_redirects=True)
        self.assertIn("Gespeichert", r.text)
        self.assertEqual(A.lade_config()["preise"], {"stage1": 29900, "original": 4900})
        self.assertIn("kein Preis", a.post("/admin/loesungen", data={"csrf": a.csrf, "aktion": "preise", "preis_stage1": "abc"},
                                           follow_redirects=True).text.replace("gültiger Preis", "kein Preis"))
        aid = self.hochladen(self.golf)
        self.bestellen(aid, "stage1")
        self.assertIn("299,00 €", a.get(f"/auftrag/{aid}").text)
        a.post(f"/admin/auftrag/{aid}/entscheiden", data={"csrf": a.csrf, "aktion": "ok", "preis": "250"})
        self.assertEqual((self.auftrag(aid)["status"], self.auftrag(aid)["preis"]), ("FREIGEGEBEN", 25000))
        seite = a.get("/admin").text
        self.assertIn("250,00 € offen", seite)
        # Preis 0 beim Freigeben = kostenlos
        aid2 = self.hochladen(self.golf)
        self.bestellen(aid2, "stage1")
        a.post(f"/admin/auftrag/{aid2}/entscheiden", data={"csrf": a.csrf, "aktion": "ok", "preis": "0"})
        self.assertEqual(self.laden(aid2).status_code, 200)

    def test_einstellungen_schluessel_nie_anzeigen(self):
        a = self.admin()
        seite = a.get("/admin/einstellungen").text
        self.assertNotIn("sk_test_abc", seite)
        self.assertNotIn("whsec_test", seite)
        self.assertIn("gespeichert ✓", seite)
        self.assertIn("muss mit sk_live_", a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "stripe",
                                                  "stripe_key": "pk_live_x"}, follow_redirects=True).text)
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "stripe", "stripe_key": ""})
        self.assertEqual(A.lade_config()["stripe_key"], "sk_test_abc")   # leer = behalten
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "stripe_aus"})
        self.assertNotIn("stripe_key", A.lade_config())
        # Ohne Stripe: wie frueher, kein Bezahlen
        aid = self.freigegeben("stage1")
        self.assertIsNone(self.kunde.get(f"/api/auftrag/{aid}").json["zahlung"])
        self.assertEqual(self.laden(aid).status_code, 200)

    def test_cent_und_euro(self):
        self.assertEqual([A.cent_aus(x) for x in ("249", "249,5", "1.249,50 €", "0")], [24900, 24950, 124950, 0])
        for falsch in ("abc", "-5", ""):
            with self.assertRaises(ValueError):
                A.cent_aus(falsch)
        self.assertEqual(A.euro(124950), "1.249,50 €")


# ZahlungTests nutzt nur die Hilfsfunktionen von WebTests, nicht deren Tests (die laufen ohne Bezahlen)
for _name in [n for n in vars(WebTests) if n.startswith("test_") and n not in vars(ZahlungTests)]:
    setattr(ZahlungTests, _name, None)


class ApiTests(Basis):
    """Schnittstelle fuer die Kundenseite."""

    def setUp(self):
        super().setUp()
        self.c = A.app.test_client()   # ohne Cookies / CSRF, wie die Kundenseite

    def pruefen(self, daten, name="kunde.bin"):
        return self.c.post("/api/pruefen", data={"datei": (io.BytesIO(bytes(daten)), name)},
                           content_type="multipart/form-data")

    def test_kundenseite(self):
        r = self.c.get("/")
        self.assertEqual((r.status_code, r.headers["Cache-Control"]), (200, "no-cache"))
        for teil in ('id="zone"', "/api/pruefen", "/api/auftrag/", "Anfrage stellen", "/impressum", "/datenschutz"):
            self.assertIn(teil, r.text)
        for teil in ("window.pywebview.api", 'data-fenster="schliessen"'):
            self.assertIn(teil, r.text)                    # Windows-Programm: Fensterknoepfe
        self.assertIn("<title>OneClick Solutions</title>", r.text)

    def test_support_whatsapp_und_suche(self):
        self.assertEqual(self.c.get("/api/info").json["support_whatsapp"], "4915568540674")   # Standard
        A.speichere_config({"support_whatsapp": ""})
        self.assertEqual(self.c.get("/api/info").json["support_whatsapp"], "")              # Knopf aus
        self.assertIn("supportUrl", self.c.get("/").text)
        # Admin findet den Auftrag ueber die Kurz-Nummer aus der WhatsApp
        aid = self.pruefen(self.golf).json["id"]
        self.c.post(f"/api/auftrag/{aid}/bestellen", json={"optionen": ["stage1"]})
        a = A.app.test_client()
        a.get("/login")
        with a.session_transaction() as s:
            csrf = s["csrf"]
        a.post("/login", data={"name": "chef", "pw": "Geheim123", "csrf": csrf})
        r = a.get(f"/admin/suche?q={aid[:8].upper()}")
        self.assertTrue(r.headers["Location"].endswith(f"/auftrag/{aid}"))
        self.assertIn(aid[:8], a.get(f"/auftrag/{aid}").text)
        self.assertIn("Kein Auftrag", html.unescape(a.get("/admin/suche?q=ffffffff", follow_redirects=True).text))
        self.assertEqual(A.app.test_client().get(f"/admin/suche?q={aid[:8]}").status_code, 302)   # ohne Login -> Login

    def test_rechtstexte(self):
        for pfad, text in [("/impressum", "DE460621511"), ("/agb", "§ 3 Vertragsschluss"), ("/widerruf", "Muster-Widerrufsformular"),
                           ("/haftung", "Einsatzbereich"), ("/datenschutz", "nach 90 Tagen automatisch gelöscht")]:
            r = self.c.get(pfad)
            self.assertEqual(r.status_code, 200, pfad)
            self.assertIn(text, html.unescape(r.text), pfad)
        self.assertIn("<h3>§ 1 Geltungsbereich</h3>", self.c.get("/agb").text)                       # Ueberschriften
        self.assertIn('<a href="https://stripe.com/de/privacy"', self.c.get("/datenschutz").text)    # Links klickbar
        A.speichere_config({"aufbewahrung_tage": 30, "agb": "Meine eigenen <AGB>"})
        self.assertIn("nach 30 Tagen automatisch gelöscht", html.unescape(self.c.get("/datenschutz").text))
        r = self.c.get("/agb").text
        self.assertIn("Meine eigenen &lt;AGB&gt;", r)                                                # eigener Text, sicher
        self.assertNotIn("§ 3 Vertragsschluss", r)
        seite = self.c.get("/").text
        for link in ('href="/agb"', 'href="/widerruf"', 'href="/haftung"', 'id="zd-agb"'):
            self.assertIn(link, seite)

    def test_info(self):
        j = self.c.get("/api/info").json
        self.assertEqual(j["firma"], "OneClick Solutions")
        self.assertEqual(j["original"], "original")

    def test_ablauf(self):
        A.speichere_config({"telegram_chat_id": "1"})
        r = self.pruefen(self.golf)
        self.assertEqual(r.status_code, 200)
        j = r.json
        self.assertEqual(j["status"], "ENTWURF")
        self.assertEqual([o["key"] for o in j["angebot"]], ["stage1", "startstopp"])
        self.assertEqual(j["ecu"], "EDC17C46")
        aid = j["id"]
        self.assertEqual(self.c.get(f"/api/auftrag/{aid}/download").status_code, 403)
        r = self.c.post(f"/api/auftrag/{aid}/bestellen", json={"optionen": ["stage1", "startstopp"], "kontakt": "Werkstatt X"})
        self.assertEqual(r.json["status"], "WARTET")
        self.assertEqual(r.json["option_name"], "Stage 1 + Start/Stopp aus")
        self.assertEqual(self.c.get(f"/api/auftrag/{aid}/download").status_code, 403)
        A.entscheide(aid, True)
        self.assertEqual(self.c.get(f"/api/auftrag/{aid}").json["status"], "FREIGEGEBEN")
        d = self.c.get(f"/api/auftrag/{aid}/download")
        self.assertEqual(d.status_code, 200)
        erwartet = bytearray(self.stage1)
        erwartet[0x7000:0x7004] = self.startstopp[0x7000:0x7004]
        self.assertEqual(d.data, bytes(erwartet))

    def test_fehler(self):
        r = self.pruefen(zufall(GROESSE, 8))
        self.assertEqual(r.status_code, 422)
        self.assertIn("keine Lösung", r.json["fehler"])
        aid = self.pruefen(self.golf).json["id"]
        r = self.c.post(f"/api/auftrag/{aid}/bestellen", json={"optionen": ["vmax"]})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.c.get("/api/auftrag/gibtsnicht").status_code, 404)

    def test_abgelehnt_mit_grund(self):
        aid = self.pruefen(self.bmw).json["id"]
        self.c.post(f"/api/auftrag/{aid}/bestellen", json={"optionen": ["stage1"]})
        A.entscheide(aid, False, grund="Software unbekannt")
        j = self.c.get(f"/api/auftrag/{aid}").json
        self.assertEqual((j["status"], j["grund"]), ("ABGELEHNT", "Software unbekannt"))


class UpdateTests(unittest.TestCase):
    """Update-Knopf mit echten Git-Repositories in einem temporaeren Ordner."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.origin, self.server, self.entwickler = d / "origin.git", d / "server", d / "entwickler"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git("clone", "-q", str(self.origin), str(self.entwickler))
        (self.entwickler / "requirements.txt").write_text("")
        (self.entwickler / ".gitignore").write_text("archiv/\n")
        (self.entwickler / "app.py").write_text("# Version 1\n")
        self.commit(self.entwickler, "Version 1")
        self.git("clone", "-q", str(self.origin), str(self.server))
        (self.server / "archiv").mkdir()
        (self.server / "archiv" / "kunde.bin").write_bytes(b"wichtig")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd=None):
        import subprocess
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                       capture_output=True)

    def commit(self, ordner, text):
        self.git("add", "-A", cwd=ordner)
        self.git("commit", "-q", "-m", text, cwd=ordner)
        self.git("push", "-q", "origin", "main", cwd=ordner)

    def test_update_finden_und_installieren(self):
        self.assertEqual(A.update_pruefen(self.server), [])
        (self.entwickler / "app.py").write_text("# Version 2\n")
        self.commit(self.entwickler, "Neue Funktion")
        neu = A.update_pruefen(self.server)
        self.assertEqual([titel for _, titel in neu], ["Neue Funktion"])
        A.update_installieren(self.server)
        self.assertEqual((self.server / "app.py").read_text(), "# Version 2\n")
        self.assertEqual(A.version(self.server)["titel"], "Neue Funktion")
        self.assertEqual(A.update_pruefen(self.server), [])
        self.assertEqual((self.server / "archiv" / "kunde.bin").read_bytes(), b"wichtig")   # Daten bleiben

    def test_update_bricht_ab_wenn_daten_im_repository(self):
        """Gerät je ein Archiv-File ins Repository, darf das Update die Server-Daten nicht überschreiben."""
        (self.entwickler / "archiv").mkdir()
        (self.entwickler / "archiv" / "kunde.bin").write_bytes(b"aus Versehen")
        self.git("add", "-f", "archiv/kunde.bin", cwd=self.entwickler)
        (self.entwickler / "app.py").write_text("# Version 2\n")
        self.commit(self.entwickler, "Versehen")
        with self.assertRaises(RuntimeError) as f:
            A.update_installieren(self.server)
        self.assertIn("Update abgebrochen", str(f.exception))
        self.assertEqual((self.server / "archiv" / "kunde.bin").read_bytes(), b"wichtig")
        self.assertEqual((self.server / "app.py").read_text(), "# Version 1\n")   # gar nichts geaendert

    def test_ohne_git_keine_version(self):
        self.assertEqual(A.version(Path(self.tmp.name)), {})


def programm_modul():
    """programm/oneclick_programm.py laden (pywebview wird dort erst bei Bedarf importiert)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "oneclick_programm_test", Path(__file__).resolve().parent.parent / "programm" / "oneclick_programm.py")
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


class ProgrammUpdateTests(unittest.TestCase):
    """Auto-Update des Kunden-Programms (Windows: .exe tauschen, Mac: .app tauschen) mit Dateien im Testordner."""

    def setUp(self):
        import hashlib
        self.P = programm_modul()
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.neu = random.Random(5).randbytes(2 * 1024 * 1024)
        self.sha = hashlib.sha256(self.neu).hexdigest()

    def tearDown(self):
        self.tmp.cleanup()

    def holen(self, dateien):
        def holen(url, timeout=30):
            name = url.rsplit("/", 1)[1].split("?")[0]
            return dateien[name]
        return holen

    def test_windows_exe_tauschen(self):
        exe = self.d / "OneClick-Solutions.exe"
        exe.write_bytes(b"alte Version")
        info = {"version": 22, "sha256": self.sha}
        u = self.P.Updater("https://x/programm", exe=exe, eigene=21,
                           holen=self.holen({"version.json": json.dumps(info).encode(), "OneClick-Solutions.exe": self.neu}))
        self.assertEqual(u.pruefen()["version"], 22)
        u.installieren(u.pruefen())
        self.assertEqual(exe.read_bytes(), self.neu)
        self.assertEqual(u.alte_exe.read_bytes(), b"alte Version")
        u.aufraeumen()
        self.assertFalse(u.alte_exe.exists())
        # gleiche Version -> kein Update
        self.assertIsNone(self.P.Updater("https://x/programm", exe=exe, eigene=22,
                                         holen=self.holen({"version.json": json.dumps(info).encode()})).pruefen())

    def test_windows_beschaedigter_download_aendert_nichts(self):
        exe = self.d / "OneClick-Solutions.exe"
        exe.write_bytes(b"alte Version")
        u = self.P.Updater("https://x/programm", exe=exe, eigene=21,
                           holen=self.holen({"OneClick-Solutions.exe": self.neu[:-1]}))
        with self.assertRaises(RuntimeError):
            u.installieren({"version": 22, "sha256": self.sha})
        self.assertEqual(exe.read_bytes(), b"alte Version")
        self.assertFalse(u.alte_exe.exists())

    def test_mac_app_tauschen(self):
        import hashlib
        app = self.d / "Programme" / "OneClick Solutions.app"
        (app / "Contents").mkdir(parents=True)
        (app / "Contents" / "version.txt").write_text("5")
        puffer = io.BytesIO()
        with zipfile_modul().ZipFile(puffer, "w") as z:
            z.writestr("OneClick Solutions.app/Contents/version.txt", "6")
            z.writestr("OneClick Solutions.app/Contents/fuellung.bin", self.neu)
        zip_daten = puffer.getvalue()
        info = {"version": 6, "sha256": hashlib.sha256(zip_daten).hexdigest()}
        u = self.P.MacUpdater("https://x/programm", app=app, eigene=5,
                              holen=self.holen({"version-mac.json": json.dumps(info).encode(),
                                                "OneClick-Solutions-Mac.zip": zip_daten}))
        u.installieren(u.pruefen())
        self.assertEqual((app / "Contents" / "version.txt").read_text(), "6")
        self.assertEqual((u.alte_app / "Contents" / "version.txt").read_text(), "5")
        self.assertFalse((app.parent / ".oneclick-update").exists())   # Zwischenordner weg
        u.aufraeumen()
        self.assertFalse(u.alte_app.exists())
        # direkt aus dem Download-Ordner gestartet (macOS "App Translocation") -> verstaendlicher Hinweis
        mac2 = self.P.MacUpdater("https://x/programm", app=Path("/private/var/folders/x/AppTranslocation/y/OneClick Solutions.app"),
                                 eigene=5, holen=self.holen({}))
        with self.assertRaisesRegex(RuntimeError, "Programme"):
            mac2.installieren(info)

    def test_dateiname_aus_kopf(self):
        self.assertEqual(self.P.dateiname_aus("attachment; filename*=UTF-8''Golf%20Pr%C3%BCfung_stage1.bin"),
                         "Golf Prüfung_stage1.bin")
        self.assertEqual(self.P.dateiname_aus('attachment; filename="../../etc/passwd"'), "passwd")
        self.assertEqual(self.P.dateiname_aus(""), "file.bin")


def zipfile_modul():
    import zipfile
    return zipfile


if __name__ == "__main__":
    unittest.main()


class ShopTests(WebTests):
    """WinOLS-Credits: Pakete anlegen, kaufen (WinOLS-Kundennummer Pflicht), bezahlen, buchen, stornieren."""

    def setUp(self):
        super().setUp()
        self.stripe = {"anfragen": [], "sitzungen": {}}
        A._stripe_zuletzt.clear()
        self.mails = []
        self.addCleanup(setattr, A, "mail_im_hintergrund", A.mail_im_hintergrund)
        A.mail_im_hintergrund = lambda an, betreff, text, **k: self.mails.append((an, betreff, text))

        def stripe(methode, pfad, felder=None):
            self.stripe["anfragen"].append((methode, pfad, dict(felder or [])))
            if methode == "POST" and pfad == "/checkout/sessions":
                f = dict(felder)
                s = {"id": f"cs_{len(self.stripe['sitzungen'])}", "url": "https://checkout.stripe.test/x",
                     "status": "open", "payment_status": "unpaid", "currency": "eur",
                     "amount_total": int(f["line_items[0][price_data][unit_amount]"]) * int(f["line_items[0][quantity]"]),
                     "metadata": {k[9:-1]: v for k, v in f.items() if k.startswith("metadata[")}, "payment_intent": "pi_1"}
                self.stripe["sitzungen"][s["id"]] = s
                return dict(s)
            if methode == "GET" and pfad.startswith("/checkout/sessions/"):
                return dict(self.stripe["sitzungen"][pfad.rsplit("/", 1)[1]])
            return {}
        A.stripe_anfrage = stripe

    def paket(self, a, **felder):
        daten = {"csrf": a.csrf, "aktion": "produkt", "credits": "50", "preis": "49,00", "max_menge": "10", "aktiv": "1", **felder}
        return html.unescape(a.post("/admin/shop", data=daten, follow_redirects=True).text)

    def kaufen(self, **daten):
        pid = A.shop_produkte()[0]["id"]
        return self.kunde.post("/api/shop/bestellen", json={"produkt": pid, "menge": 2, "angabe": "123456", "zustimmung": True, **daten})

    def test_credits_ohne_online_bezahlung(self):
        a = self.admin()
        self.assertEqual(self.kunde.get("/api/shop").json["produkte"], [])
        self.assertIn("Anzahl Credits", self.paket(a, credits=""))
        self.assertEqual(A.shop_produkte(), [])
        self.assertIn("„50 WinOLS-Credits“ angelegt", self.paket(a))
        p = self.kunde.get("/api/shop").json["produkte"][0]
        self.assertEqual((p["name"], p["credits"], p["preis"], p["angabe"]), ("50 WinOLS-Credits", 50, 4900, "WinOLS-Kundennummer"))
        self.assertEqual(self.kunde.get("/api/preise").json["shop"][0]["credits"], 50)
        # WinOLS-Kundennummer ist Pflicht, Zustimmung auch, Menge begrenzt
        r = self.kaufen(angabe="")
        self.assertEqual((r.status_code, r.json.get("feld")), (422, "angabe"))
        self.assertEqual(self.kaufen(angabe="!!").status_code, 422)
        self.assertEqual(self.kaufen(zustimmung=False).status_code, 422)
        self.assertEqual(self.kaufen(menge=11).status_code, 422)
        fremd = A.app.test_client(); fremd.environ_base.pop("HTTP_X_KONTO", None)   # ohne Anmeldung
        self.assertEqual(fremd.post("/api/shop/bestellen", json={}).status_code, 401)
        j = self.kaufen().json
        b = j["bestellung"]
        self.assertEqual((j["url"], b["status"], b["credits"], b["summe"], b["angabe"], b["online_zahlen"]),
                         ("", "OFFEN", 100, 9800, "123456", False))
        self.assertEqual(self.stripe["anfragen"], [])   # ohne Stripe keine Bezahlseite
        seite = html.unescape(a.get("/admin/shop").text)
        self.assertIn("Online-Bezahlung ist noch nicht eingerichtet", seite)
        self.assertIn("Zahlung erhalten", seite)
        # von Hand bezahlt -> Umsatz, Mail, Hinweis im Admin
        a.post(f"/admin/shop/bestellung/{b['id']}", data={"csrf": a.csrf, "aktion": "bezahlt"})
        self.assertEqual(A.bestellung_finden(b["id"])["status"], "BEZAHLT")
        u = next(e for e in A.lade_umsatz() if e["id"] == f"shop:{b['id']}")
        self.assertEqual((u["betrag"], u["name"], u["typ"]), (9800, "WinOLS-Credits", "shop"))
        self.assertTrue(any("Danke für deine Bestellung: 100 WinOLS-Credits" in m[1] for m in self.mails), self.mails)
        self.assertIn("1 Credit-Bestellung bezahlt", html.unescape(a.get("/admin").text))
        seite = html.unescape(a.get("/admin/shop").text)
        self.assertIn("100 Credits buchen", seite)
        self.assertIn("123456", seite)
        self.assertIn(("WinOLS-Credits", 9800), [(n, x["umsatz"]) for n, x in A.umsatz_auswertung()["loesungen"]])
        # zurueckziehen geht nur unbezahlt
        self.assertEqual(self.kunde.post(f"/api/shop/{b['id']}/zurueckziehen").status_code, 422)
        # erledigt -> Kunde bekommt Bescheid
        a.post(f"/admin/shop/bestellung/{b['id']}", data={"csrf": a.csrf, "aktion": "erledigt", "lieferung": ""})
        x = self.kunde.get(f"/api/shop/{b['id']}").json
        self.assertEqual(x["status"], "ERLEDIGT")
        self.assertIn("100 WinOLS-Credits wurden auf deine WinOLS-Kundennummer 123456 gebucht", x["lieferung"])
        self.assertTrue(any("sind gebucht" in m[1] for m in self.mails))
        self.assertIn("nicht (mehr)", html.unescape(a.post(f"/admin/shop/bestellung/{b['id']}", data={"csrf": a.csrf, "aktion": "bezahlt"},
                                                          follow_redirects=True).text))
        # fremde Bestellungen sieht niemand
        self.assertEqual(fremd.get(f"/api/shop/{b['id']}").status_code, 401)

    def test_credits_mit_stripe(self):
        A.speichere_config({"stripe_key": "sk_test_abc", "stripe_webhook_secret": "whsec_test", "basis_url": "https://files.test"})
        a = self.admin()
        self.paket(a)
        j = self.kaufen(menge=3).json
        b = j["bestellung"]
        self.assertEqual(j["url"], "https://checkout.stripe.test/x")
        felder = self.stripe["anfragen"][-1][2]
        self.assertEqual((felder["line_items[0][quantity]"], felder["line_items[0][price_data][unit_amount]"], felder["metadata[bestellung]"]),
                         ("3", "4900", b["id"]))
        self.assertEqual(felder["success_url"], f"https://files.test/?shop_bezahlt={b['id']}")
        s = self.stripe["sitzungen"]["cs_0"]
        # falscher Betrag wird nicht verbucht
        self.assertFalse(A.zahlung_verbuchen({**s, "payment_status": "paid", "amount_total": 100}))
        self.assertEqual(A.bestellung_finden(b["id"])["status"], "OFFEN")
        # Webhook
        inhalt = json.dumps({"type": "checkout.session.completed", "data": {"object": {**s, "payment_status": "paid"}}}).encode()
        import hashlib as h, hmac as hm
        zeit = str(int(time.time()))
        sig = hm.new(b"whsec_test", zeit.encode() + b"." + inhalt, h.sha256).hexdigest()
        self.assertEqual(self.client().post("/stripe/webhook", data=inhalt, content_type="application/json",
                                            headers={"Stripe-Signature": f"t={zeit},v1={sig}"}).status_code, 200)
        x = A.bestellung_finden(b["id"])
        self.assertEqual((x["status"], x["betrag"]), ("BEZAHLT", 14700))
        self.assertEqual(sum(1 for e in A.lade_umsatz() if e["id"] == f"shop:{b['id']}"), 1)
        self.assertFalse(A.zahlung_verbuchen({**s, "payment_status": "paid"}))   # nicht doppelt
        # ohne Webhook: Nachfragen bei Stripe beim Abruf
        b2 = self.kaufen(menge=1).json["bestellung"]
        self.stripe["sitzungen"]["cs_1"]["payment_status"] = "paid"
        A._stripe_zuletzt.clear()
        self.assertEqual(self.kunde.get(f"/api/shop/{b2['id']}").json["status"], "BEZAHLT")
        # offene Bestellung spaeter bezahlen / zurueckziehen
        b3 = self.kaufen(menge=1).json["bestellung"]
        self.assertTrue(next(x for x in self.kunde.get("/api/shop").json["bestellungen"] if x["id"] == b3["id"])["online_zahlen"])
        self.assertEqual(self.kunde.post(f"/api/shop/{b3['id']}/bezahlen", json={}).status_code, 422)
        self.assertEqual(self.kunde.post(f"/api/shop/{b3['id']}/bezahlen", json={"zustimmung": True}).json["url"],
                         "https://checkout.stripe.test/x")
        self.assertEqual(self.kunde.post(f"/api/shop/{b3['id']}/zurueckziehen").json["status"], "STORNIERT")
        # bezahlte Bestellung stornieren: erst nach Erstattung, dann zaehlt der Umsatz nicht mehr
        r = html.unescape(a.post(f"/admin/shop/bestellung/{b['id']}", data={"csrf": a.csrf, "aktion": "storno", "grund": "Nummer falsch"},
                                 follow_redirects=True).text)
        self.assertIn("zuerst das Geld erstatten", r)
        self.assertEqual(A.bestellung_finden(b["id"])["status"], "BEZAHLT")
        a.post(f"/admin/shop/bestellung/{b['id']}", data={"csrf": a.csrf, "aktion": "storno", "grund": "Nummer falsch", "erstattet": "1"})
        self.assertEqual(A.bestellung_finden(b["id"])["status"], "STORNIERT")
        self.assertTrue(next(e for e in A.lade_umsatz() if e["id"] == f"shop:{b['id']}")["storniert"])
        self.assertEqual(A.umsatz_auswertung()["summe"], 4900)   # nur noch b2
        self.assertTrue(any("storniert" in m[1] and "erstattet" in m[2] for m in self.mails))

    def test_pakete_verwalten_und_konto_loeschen(self):
        a = self.admin()
        self.paket(a)
        self.paket(a, credits="100", preis="89,00", name="Profi-Paket", beschreibung="Für Vielkäufer")
        ids = [p["id"] for p in A.shop_produkte()]
        a.post("/admin/shop", data={"csrf": a.csrf, "aktion": "hoch", "id": ids[1]})
        self.assertEqual([p["name"] for p in A.shop_produkte()], ["Profi-Paket", "50 WinOLS-Credits"])
        b = self.kaufen().json["bestellung"]   # kauft das erste Paket (Profi-Paket)
        self.assertEqual(b["credits"], 200)
        self.paket(a, id=ids[1], credits="100", preis="89,00", name="Profi-Paket", aktiv="")   # ausgeblendet
        self.assertEqual([p["name"] for p in self.kunde.get("/api/shop").json["produkte"]], ["50 WinOLS-Credits"])
        a.post("/admin/shop", data={"csrf": a.csrf, "aktion": "loeschen", "id": ids[1]})
        self.assertEqual(len(A.shop_produkte()), 1)
        self.assertEqual(self.kunde.get(f"/api/shop/{b['id']}").json["produkt"], "Profi-Paket")   # Bestellung bleibt
        self.assertIn("Profi-Paket", html.unescape(a.get("/admin/shop").text))
        a.post("/admin/kunden", data={"csrf": a.csrf, "aktion": "loeschen", "konto": "kunde@example.com"})
        self.assertTrue(A.bestellung_finden(b["id"])["konto"].startswith("gelöscht:"))

    def evc_nachbau(self, antworten):
        """EVC-Reseller-API nachgebaut (Version 2, reines JSON). antworten: verb -> dict | Exception | Funktion(q)."""
        import urllib.parse as up
        aufrufe = []
        def http(url):
            q = dict(up.parse_qsl(up.urlsplit(url).query))
            aufrufe.append(q)
            a = antworten[q["verb"]]
            a = a(q) if callable(a) else a
            if isinstance(a, Exception):
                raise a
            return json.dumps(a)
        self.addCleanup(setattr, A, "evc_http", A.evc_http)
        A.evc_http = http
        self.addCleanup(setattr, A, "evc_starten", A.evc_starten)
        A.evc_starten = lambda bid: A.evc_buchen(bid)   # im Test sofort statt im Hintergrund
        return aufrufe

    def test_credits_automatisch_ueber_evc(self):
        ja = lambda wert=True, meldung="": {"success": True, "status": "OK", "data": {"value": wert, **({"message": meldung} if meldung else {})}}
        antworten = {"checkevccustomer": ja(True, "evc customer exists"), "checkcustomer": ja(True),
                     "listcustomers": {"success": True, "status": "OK", "data": [{"Customer": 1, "Credits": 0}]},
                     "addcustomer": ja(True), "addcustomeraccount": ja(160),
                     "getrecentaccountchanges": {"success": True, "status": "OK", "data": [
                         {"Date": "2027-01-01T10:00:00", "CreditsBefore": 60, "CreditsAfter": 160, "Description": "Reseller"}]}}
        aufrufe = self.evc_nachbau(antworten)
        A.speichere_config({"stripe_key": "sk_test_abc", "stripe_webhook_secret": "whsec_test", "basis_url": "https://files.test"})
        a = self.admin()
        # Einstellungen: Kennwort wird nie angezeigt
        r = html.unescape(a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "evc", "evc_nutzer": "12ab"}, follow_redirects=True).text)
        self.assertIn("nur aus Ziffern", r)
        a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "evc", "evc_apiid": "api-test-id", "evc_nutzer": "555555",
                                             "evc_passwort": "GeheimesApiKennwort1", "evc_auto": "1"})
        self.assertTrue(A.evc_auto())
        seite = a.get("/admin/einstellungen").text
        self.assertNotIn("GeheimesApiKennwort1", seite)
        self.assertNotIn("api-test-id", seite)
        r = html.unescape(a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "evc_test"}, follow_redirects=True).text)
        self.assertIn("Verbindung zu EVC klappt", r)
        self.assertIn("1 persönliche Kunden", r)
        self.assertEqual((aufrufe[0]["username"], aufrufe[0]["password"], aufrufe[0]["bPureJson"]), ("555555", "GeheimesApiKennwort1", "1"))
        antworten["checkevccustomer"] = {"success": False, "status": "FAIL", "message": "no user authorization"}
        r = html.unescape(a.post("/admin/einstellungen", data={"csrf": a.csrf, "aktion": "evc_test"}, follow_redirects=True).text)
        self.assertIn("EVC sagt: no user authorization", r)
        self.assertNotIn("GeheimesApiKennwort1", r)
        self.paket(a)
        # unbekannte Kundennummer
        antworten["checkevccustomer"] = ja(False, "unknown evc customer")
        r = self.kaufen()
        self.assertEqual((r.status_code, r.json["feld"]), (422, "angabe"))
        self.assertIn("kennt EVC nicht", r.json["fehler"])
        self.assertEqual(A.lade_bestellungen(), [])
        self.assertEqual(self.kaufen(angabe="12ab").status_code, 422)   # nur Ziffern
        # noch kein persoenlicher Kunde: eintragen, EVC schickt Bestaetigungs-Mail, erst danach bezahlen
        antworten["checkevccustomer"] = ja(True, "evc customer exists")
        antworten["checkcustomer"] = ja(False)
        r = self.kaufen()
        self.assertEqual((r.status_code, r.json["feld"]), (409, "evc"))
        self.assertIn("E-Mail geschickt", r.json["fehler"])
        self.assertEqual([q["customer"] for q in aufrufe if q["verb"] == "addcustomer"], ["123456"])
        self.assertEqual(A.lade_bestellungen(), [])
        for _ in range(2):
            self.kaufen()
        self.assertIn("mehrere Kundennummern", self.kaufen().json["fehler"])   # hoechstens 3 am Tag
        # bestaetigt -> kaufen -> bezahlt -> sofort gebucht
        antworten["checkcustomer"] = ja(True)
        A.versuche.clear()
        b = self.kaufen().json["bestellung"]
        self.assertTrue(self.kunde.get("/api/shop").json["automatisch"])
        s = self.stripe["sitzungen"]["cs_0"]
        self.assertTrue(A.zahlung_verbuchen({**s, "payment_status": "paid"}))
        x = A.bestellung_finden(b["id"])
        self.assertEqual((x["status"], x["evc"]["status"]), ("ERLEDIGT", "gebucht"))
        buchungen = [q for q in aufrufe if q["verb"] == "addcustomeraccount"]
        self.assertEqual([(q["customer"], q["credits"]) for q in buchungen], [("123456", "100")])
        self.assertIn("100 WinOLS-Credits wurden auf deine WinOLS-Kundennummer 123456 gebucht", x["lieferung"])
        self.assertTrue(any("sind gebucht" in m[1] for m in self.mails))
        self.assertEqual(A.evc_buchen(b["id"]), "")   # nie doppelt
        self.assertEqual(len([q for q in aufrufe if q["verb"] == "addcustomeraccount"]), 1)
        self.assertFalse(A.zahlung_verbuchen({**s, "payment_status": "paid"}))
        # EVC sagt eindeutig nein -> nichts gebucht, spaeter automatisch erneut versuchen
        antworten["addcustomeraccount"] = {"success": False, "status": "FAIL", "message": "not a personal customer"}
        b2 = self.kaufen(menge=1).json["bestellung"]
        A.zahlung_verbuchen({**self.stripe["sitzungen"]["cs_1"], "payment_status": "paid"})
        x = A.bestellung_finden(b2["id"])
        self.assertEqual((x["status"], x["evc"]["status"], x["evc"]["meldung"]), ("BEZAHLT", "fehler", "not a personal customer"))
        self.assertIn("nicht gebucht", html.unescape(a.get("/admin/shop").text))
        antworten["addcustomeraccount"] = ja(210)
        self.assertEqual(A.evc_nachbuchen(), 1)
        self.assertEqual(A.bestellung_finden(b2["id"])["status"], "ERLEDIGT")
        # keine Antwort -> unklar, nie automatisch wiederholen; Admin sieht nach und bucht bewusst nochmal
        antworten["addcustomeraccount"] = TimeoutError("zu langsam")
        b3 = self.kaufen(menge=1).json["bestellung"]
        A.zahlung_verbuchen({**self.stripe["sitzungen"]["cs_2"], "payment_status": "paid"})
        x = A.bestellung_finden(b3["id"])
        self.assertEqual((x["status"], x["evc"]["status"]), ("BEZAHLT", "unklar"))
        vorher = len(aufrufe)
        self.assertEqual(A.evc_nachbuchen(), 0)
        self.assertEqual(len(aufrufe), vorher)
        seite = html.unescape(a.get("/admin/shop").text)
        self.assertIn("Antwort unklar", seite)
        self.assertNotIn("GeheimesApiKennwort1", seite)
        r = html.unescape(a.post(f"/admin/shop/bestellung/{b3['id']}", data={"csrf": a.csrf, "aktion": "evc_verlauf"}, follow_redirects=True).text)
        self.assertIn("letzte Buchungen bei Kundennummer 123456", r)
        self.assertIn("60 → 160", r)
        antworten["addcustomeraccount"] = ja(260)
        r = html.unescape(a.post(f"/admin/shop/bestellung/{b3['id']}", data={"csrf": a.csrf, "aktion": "evc_nochmal"}, follow_redirects=True).text)
        self.assertIn("Bitte zuerst bei EVC nachsehen", r)
        self.assertEqual(A.bestellung_finden(b3["id"])["status"], "BEZAHLT")
        r = html.unescape(a.post(f"/admin/shop/bestellung/{b3['id']}", data={"csrf": a.csrf, "aktion": "evc_nochmal", "geprueft": "1"},
                                 follow_redirects=True).text)
        self.assertIn("Über EVC gebucht", r)
        self.assertEqual(A.bestellung_finden(b3["id"])["status"], "ERLEDIGT")
        # EVC nicht erreichbar beim Bestellen: trotzdem bestellen lassen (Buchung wird nachgeholt)
        antworten["checkevccustomer"] = OSError("weg")
        self.assertEqual(self.kaufen(menge=1).status_code, 200)

    def test_bestellen_wenn_admin_im_selben_browser(self):
        # Admin ist angemeldet UND im Portal ein Kundenkonto -> die Bestellung gehoert dem Kundenkonto
        a = self.admin()
        self.paket(a)
        pid = A.shop_produkte()[0]["id"]
        daten = {"produkt": pid, "menge": 1, "angabe": "123456", "zustimmung": True}
        r = a.post("/api/shop/bestellen", json=daten)   # der Test-Browser schickt das Kundenkonto mit (X-Konto)
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(A.bestellung_finden(r.json["bestellung"]["id"])["konto"], "kunde@example.com")
        self.assertEqual(len(a.get("/api/shop").json["bestellungen"]), 1)
        # nur Admin, kein Kundenkonto: klare Meldung
        a.environ_base.pop("HTTP_X_KONTO", None)
        r = a.post("/api/shop/bestellen", json=daten)
        self.assertEqual(r.status_code, 422)
        self.assertIn("nur als Admin angemeldet", r.json["fehler"])
