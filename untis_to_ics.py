"""Holt den eigenen Stundenplan aus WebUntis und schreibt ihn als Kalenderdatei (.ics).

Braucht diese Umgebungsvariablen (bei GitHub als Secrets):
  UNTIS_SERVER    z. B. nessa.webuntis.com  (steht in der Adresszeile beim Login)
  UNTIS_SCHULE    Schulname wie in der Adresszeile (?school=...)
  UNTIS_BENUTZER  dein WebUntis-Benutzername
  UNTIS_PASSWORT  dein WebUntis-Passwort
Optional:
  AUSGABE         Pfad der .ics-Datei (Standard: public/stundenplan.ics)
  TAGE_ZURUECK    wie viele Tage rückwärts (Standard 7)
  TAGE_VOR        wie viele Tage voraus (Standard 28)
"""
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Berlin")


def env(name, default=None):
    wert = os.environ.get(name, default)
    if wert is None or wert == "":
        sys.exit(f"Fehlt: {name}")
    return wert.strip()


SERVER = env("UNTIS_SERVER").replace("https://", "").strip("/")
SCHULE = env("UNTIS_SCHULE")
BENUTZER = env("UNTIS_BENUTZER")
PASSWORT = env("UNTIS_PASSWORT")
AUSGABE = env("AUSGABE", "public/stundenplan.ics")
TAGE_ZURUECK = int(env("TAGE_ZURUECK", "7"))
TAGE_VOR = int(env("TAGE_VOR", "28"))
KALENDERNAME = env("KALENDERNAME", "Stundenplan")

URL = f"https://{SERVER}/WebUntis/jsonrpc.do?school={urllib.parse.quote(SCHULE)}"
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


class RpcFehler(Exception):
    pass


def rpc(methode, params):
    body = json.dumps({"id": "1", "method": methode, "params": params, "jsonrpc": "2.0"}).encode()
    req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=30) as r:
        antwort = json.load(r)
    if "error" in antwort:
        raise RpcFehler(f"WebUntis-Fehler bei {methode}: {antwort['error']}")
    return antwort["result"]


def rest(pfad, token=None, params=None):
    url = f"https://{SERVER}/WebUntis/{pfad}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with opener.open(urllib.request.Request(url, headers=headers), timeout=30) as r:
        roh = r.read().decode()
    try:
        return json.loads(roh)
    except ValueError:
        return roh.strip().strip('"')


def schueler_von_eltern():
    """Eltern-Account (personType 12): Kind über die REST-Schnittstelle der App finden."""
    token = rest("api/token/new")
    daten = rest("api/rest/view/v1/app/data", token=token)
    kinder = (daten.get("user") or {}).get("students") or []
    if not kinder:
        sys.exit("Eltern-Account, aber kein Kind gefunden")
    wunsch = os.environ.get("SCHUELER", "").lower()
    for k in kinder:
        if wunsch and wunsch in json.dumps(k, ensure_ascii=False).lower():
            return k["id"]
    print(f"{len(kinder)} Kind(er) im Account, nehme das erste")
    return kinder[0]["id"]


def wochen_daten(element_id, element_typ, von, bis):
    """Fallback: Stundenplan wochenweise über die Web-Ansicht holen und ins getTimetable-Format bringen."""
    stunden = []
    tag = von - dt.timedelta(days=von.weekday())
    while tag <= bis:
        d = rest("api/public/timetable/weekly/data", params={
            "elementType": element_typ, "elementId": element_id,
            "date": tag.isoformat(), "formatId": 1})
        daten = d["data"]["result"]["data"]
        elemente = {(e["type"], e["id"]): e for e in daten.get("elements", [])}
        for p in daten.get("elementPeriods", {}).get(str(element_id), []):
            eintrag = {"id": p.get("lessonId"), "date": p["date"], "startTime": p["startTime"],
                       "endTime": p["endTime"], "su": [], "ro": [], "te": []}
            for ref in p.get("elements", []):
                e = elemente.get((ref["type"], ref["id"]), {})
                name = e.get("name") or e.get("displayname", "")
                if ref["type"] == 3:
                    eintrag["su"].append({"name": name, "longname": e.get("longName", name)})
                elif ref["type"] == 4:
                    eintrag["ro"].append({"name": name})
                elif ref["type"] == 2:
                    eintrag["te"].append({"name": name})
            zustand = p.get("cellState", "")
            if zustand == "CANCEL":
                eintrag["code"] = "cancelled"
            elif zustand in ("SUBSTITUTION", "ROOMSUBSTITUTION", "ADDITIONAL", "SHIFT"):
                eintrag["code"] = "irregular"
            for quelle, ziel in (("substText", "substText"), ("periodText", "info"), ("lessonText", "lstext")):
                if p.get(quelle):
                    eintrag[ziel] = p[quelle]
            stunden.append(eintrag)
        tag += dt.timedelta(days=7)
    eindeutig = {(s["id"], s["date"], s["startTime"]): s for s in stunden}
    return [s for s in eindeutig.values() if untis_datum(von) <= s["date"] <= untis_datum(bis)]


def untis_datum(d):
    return int(d.strftime("%Y%m%d"))


def zeit(datum_int, zeit_int):
    d = dt.datetime.strptime(str(datum_int), "%Y%m%d")
    return d.replace(hour=zeit_int // 100, minute=zeit_int % 100, tzinfo=TZ)


def ics_zeit(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def esc(text):
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def namen(liste, feld="name"):
    return ", ".join(x.get(feld) or x.get("name", "") for x in liste if x.get(feld) or x.get("name"))


def main():
    try:
        auth = rpc("authenticate", {"user": BENUTZER, "password": PASSWORT, "client": "stundenplan-kalender"})
    except RpcFehler as f:
        sys.exit(str(f))
    person_id, person_typ = auth["personId"], auth["personType"]
    if person_typ == 12:
        person_id, person_typ = schueler_von_eltern(), 5

    heute = dt.date.today()
    von = heute - dt.timedelta(days=TAGE_ZURUECK)
    bis = heute + dt.timedelta(days=TAGE_VOR)
    try:
        stunden = rpc("getTimetable", {"options": {
            "element": {"id": person_id, "type": person_typ},
            "startDate": untis_datum(von),
            "endDate": untis_datum(bis),
            "showInfo": True, "showSubstText": True, "showLsText": True,
            "subjectFields": ["name", "longname"],
            "roomFields": ["name"],
            "teacherFields": ["name"],
            "klasseFields": ["name"],
        }})
    except RpcFehler as f:
        print(f"{f} - versuche Web-Ansicht")
        stunden = wochen_daten(person_id, person_typ, von, bis)
    try:
        rpc("logout", {})
    except Exception:
        pass

    jetzt = ics_zeit(dt.datetime.now(dt.timezone.utc))
    zeilen = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//stundenplan-kalender//DE",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        f"X-WR-CALNAME:{KALENDERNAME}", "X-WR-TIMEZONE:Europe/Berlin",
        "REFRESH-INTERVAL;VALUE=DURATION:PT30M", "X-PUBLISHED-TTL:PT30M",
    ]
    for s in sorted(stunden, key=lambda x: (x["date"], x["startTime"])):
        fach = namen(s.get("su", []), "longname") or namen(s.get("su", [])) or s.get("lstext") or "Termin"
        kurz = namen(s.get("su", [])) or fach
        raum = namen(s.get("ro", []))
        lehrer = namen(s.get("te", []))
        code = s.get("code", "")
        titel = fach
        if code == "cancelled":
            titel = f"❌ ENTFÄLLT: {fach}"
        elif code == "irregular" or s.get("substText"):
            titel = f"🔄 Vertretung: {fach}"
        if raum:
            titel += f" ({raum})"
        info = []
        if lehrer:
            info.append(f"Lehrer: {lehrer}")
        for feld in ("substText", "info", "lstext"):
            if s.get(feld):
                info.append(s[feld])
        uid = hashlib.sha1(f"{s.get('id')}-{s['date']}-{s['startTime']}-{kurz}".encode()).hexdigest()
        zeilen += [
            "BEGIN:VEVENT", f"UID:{uid}@stundenplan", f"DTSTAMP:{jetzt}",
            f"DTSTART:{ics_zeit(zeit(s['date'], s['startTime']))}",
            f"DTEND:{ics_zeit(zeit(s['date'], s['endTime']))}",
            f"SUMMARY:{esc(titel)}",
        ]
        if raum:
            zeilen.append(f"LOCATION:{esc(raum)}")
        if info:
            zeilen.append(f"DESCRIPTION:{esc(chr(10).join(info))}")
        if code == "cancelled":
            zeilen += ["STATUS:CANCELLED", "TRANSP:TRANSPARENT"]
        zeilen.append("END:VEVENT")
    zeilen.append("END:VCALENDAR")

    os.makedirs(os.path.dirname(AUSGABE) or ".", exist_ok=True)
    with open(AUSGABE, "w", encoding="utf-8", newline="") as f:
        f.write("\r\n".join(zeilen) + "\r\n")
    print(f"{len(stunden)} Stunden geschrieben nach {AUSGABE}")


if __name__ == "__main__":
    main()
