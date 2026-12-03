"""Holt den eigenen Stundenplan aus WebUntis und schreibt ihn als Kalenderdatei (.ics).

Braucht diese Umgebungsvariablen (bei GitHub als Secrets):
  UNTIS_SERVER    z. B. nessa.webuntis.com  (steht in der Adresszeile beim Login)
  UNTIS_SCHULE    Schulname wie in der Adresszeile (?school=...)
  UNTIS_BENUTZER  dein WebUntis-Benutzername
  UNTIS_PASSWORT  dein WebUntis-Passwort
Optional:
  AUSGABE         Pfad der .ics-Datei (Standard: public/stundenplan.ics)
  TAGE_ZURUECK    wie viele Tage rückwärts (Standard 7)
  TAGE_VOR        wie viele Tage voraus (Standard 90)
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
TAGE_VOR = int(env("TAGE_VOR", "90"))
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


def rest_stundenplan(token, typ, person_id, von, bis):
    """Neuer WebUntis-Stundenplan (REST): enthält Klassenarbeiten (EXAM), Ausfälle, Vertretungen, Events."""
    ergebnis = []
    for art in ("MY_TIMETABLE", "STANDARD"):
        try:
            d = rest("api/rest/view/v1/timetable/entries", token=token, params={
                "start": von.isoformat(), "end": bis.isoformat(), "format": 4,
                "resourceType": typ, "resources": person_id, "timetableType": art})
            tage = d["days"]
            break
        except Exception as f:
            print(f"REST-Stundenplan ({art}) nicht abrufbar: {f}")
            tage = None
    if tage is None:
        return None
    for tag in tage:
        for g in tag.get("gridEntries") or []:
            def feld(pos, typ_name):
                werte = []
                for e in g.get(pos) or []:
                    c = (e or {}).get("current") or {}
                    if c.get("type") == typ_name and c.get("status") != "REMOVED":
                        werte.append({"name": c.get("shortName") or "", "longname": c.get("longName") or c.get("shortName") or ""})
                return werte
            alle_pos = [f"position{i}" for i in range(1, 8)]
            su, ro, te = [], [], []
            for pos in alle_pos:
                su += feld(pos, "SUBJECT"); ro += feld(pos, "ROOM"); te += feld(pos, "TEACHER")
            if not su:
                for pos in alle_pos:
                    for e in g.get(pos) or []:
                        c = (e or {}).get("current") or {}
                        if c.get("type") not in ("ROOM", "TEACHER", "CLASS", "STUDENT_GROUP") and c.get("shortName"):
                            su.append({"name": c.get("shortName"), "longname": c.get("longName") or c.get("shortName")})
                            break
                    if su:
                        break
            start, ende = g["duration"]["start"], g["duration"]["end"]
            eintrag = {
                "id": "-".join(str(i) for i in g.get("ids") or []) + "-" + (g.get("type") or ""),
                "date": int(start[:10].replace("-", "")),
                "startTime": int(start[11:13]) * 100 + int(start[14:16]),
                "endTime": int(ende[11:13]) * 100 + int(ende[14:16]),
                "su": su, "ro": ro, "te": te,
            }
            status, typ_e = g.get("status"), g.get("type")
            if status == "CANCELLED":
                eintrag["code"] = "cancelled"
            elif status in ("CHANGED", "ADDITIONAL") or typ_e == "ADDITIONAL_PERIOD":
                eintrag["code"] = "irregular"
            if typ_e == "EXAM":
                eintrag["pruefung"] = True
            if typ_e == "EVENT":
                eintrag["event"] = True
            texte = [g.get("lessonInfo"), g.get("lessonText"), g.get("substitutionText"), g.get("name")]
            texte += [t if isinstance(t, str) else (t or {}).get("text") for t in g.get("texts") or []]
            texte = [t.strip() for t in texte if isinstance(t, str) and t.strip()]
            if g.get("substitutionText"):
                eintrag["substText"] = g["substitutionText"].strip()
            if texte:
                eintrag["info"] = " | ".join(dict.fromkeys(texte))
            ergebnis.append(eintrag)
    return ergebnis


def person_ueber_rest(token, person_typ, person_id):
    """Ressource für den REST-Stundenplan: Schüler selbst oder (Eltern-Account) das Kind."""
    if person_typ == 12:
        return "STUDENT", schueler_von_eltern()
    return "STUDENT", person_id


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

    heute = dt.date.today()
    von = heute - dt.timedelta(days=TAGE_ZURUECK)
    bis = heute + dt.timedelta(days=TAGE_VOR)

    stunden = None
    try:
        token = rest("api/token/new")
        typ, rid = person_ueber_rest(token, person_typ, person_id)
        stunden = rest_stundenplan(token, typ, rid, von, bis)
        if stunden is not None:
            print(f"Neuer Stundenplan: {len(stunden)} Einträge")
            person_id = rid
    except Exception as f:
        print(f"Neuer Stundenplan nicht möglich: {f}")

    if stunden is None:
        if person_typ == 12:
            person_id, person_typ = schueler_von_eltern(), 5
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

    pruefungen = [] if any(x.get("pruefung") for x in stunden) else klassenarbeiten(person_id, von, bis)
    for s in stunden:
        if s.get("lstype") == "ex":
            s["pruefung"] = True
    stunden = stunden + pruefungen

    jetzt = ics_zeit(dt.datetime.now(dt.timezone.utc))
    alle, ausfall, arbeiten = [], [], []
    for s in sorted(stunden, key=lambda x: (x["date"], x["startTime"])):
        termin = vevent(s, jetzt)
        alle += termin
        if s.get("code") in ("cancelled", "irregular") or s.get("substText"):
            ausfall += termin
        if s.get("pruefung"):
            arbeiten += termin

    ordner = os.path.dirname(AUSGABE) or "."
    os.makedirs(ordner, exist_ok=True)
    schreibe(AUSGABE, KALENDERNAME, alle)
    schreibe(os.path.join(ordner, "ausfall.ics"), KALENDERNAME.replace("Stundenplan", "Ausfall"), ausfall)
    schreibe(os.path.join(ordner, "klassenarbeiten.ics"), KALENDERNAME.replace("Stundenplan", "Klassenarbeiten"), arbeiten)
    print(f"{len(stunden)} Termine, davon {sum(1 for x in ausfall if x == 'BEGIN:VEVENT')} Ausfall/Vertretung "
          f"und {sum(1 for x in stunden if x.get('pruefung'))} Klassenarbeiten")


def klassenarbeiten(person_id, von, bis):
    """Klassenarbeiten/Tests über die Web-Schnittstelle holen; wenn die Schule das nicht freigibt: leer."""
    try:
        d = rest("api/exams", params={"studentId": person_id, "klasseId": -1,
                                      "startDate": untis_datum(von), "endDate": untis_datum(bis),
                                      "withGrades": "false"})
        liste = (d.get("data") or {}).get("exams") or []
    except Exception as f:
        print(f"Klassenarbeiten nicht abrufbar: {f}")
        return []
    ergebnis = []
    for e in liste:
        try:
            fach = e.get("subject") or ""
            art = e.get("examType") or "Klassenarbeit"
            ergebnis.append({
                "id": f"ex{e.get('id')}", "date": e["examDate"], "startTime": e["startTime"], "endTime": e["endTime"],
                "su": [{"name": fach, "longname": fach}] if fach else [],
                "ro": [{"name": r} for r in (e.get("rooms") or []) if isinstance(r, str)],
                "te": [{"name": t} for t in (e.get("teachers") or []) if isinstance(t, str)],
                "info": " ".join(x for x in (art, e.get("name") or "", e.get("text") or "") if x).strip(),
                "pruefung": True, "lstext": art,
            })
        except (KeyError, TypeError):
            continue
    return ergebnis


def vevent(s, jetzt):
    fach = namen(s.get("su", []), "longname") or namen(s.get("su", [])) or s.get("lstext") or "Termin"
    kurz = namen(s.get("su", [])) or fach
    raum = namen(s.get("ro", []))
    lehrer = namen(s.get("te", []))
    code = s.get("code", "")
    titel, farbe = fach, None
    if s.get("pruefung"):
        titel, farbe = f"🚨📝 KLASSENARBEIT: {fach}", "gold"
    elif code == "cancelled":
        titel, farbe = f"❌ ENTFÄLLT: {fach}", "red"
    elif s.get("event"):
        titel, farbe = f"📅 {fach}", "purple"
    elif code == "irregular" or s.get("substText"):
        titel, farbe = f"🔄 Vertretung: {fach}", "orange"
    if raum:
        titel += f" ({raum})"
    info = []
    if lehrer:
        info.append(f"Lehrer: {lehrer}")
    for feld in ("substText", "info", "lstext"):
        if s.get(feld) and s[feld] not in info:
            info.append(s[feld])
    uid = hashlib.sha1(f"{s.get('id')}-{s['date']}-{s['startTime']}-{kurz}".encode()).hexdigest()
    zeilen = [
        "BEGIN:VEVENT", f"UID:{uid}@stundenplan", f"DTSTAMP:{jetzt}",
        f"DTSTART:{ics_zeit(zeit(s['date'], s['startTime']))}",
        f"DTEND:{ics_zeit(zeit(s['date'], s['endTime']))}",
        f"SUMMARY:{esc(titel)}",
    ]
    if farbe:
        zeilen.append(f"COLOR:{farbe}")
    if raum:
        zeilen.append(f"LOCATION:{esc(raum)}")
    if info:
        zeilen.append(f"DESCRIPTION:{esc(chr(10).join(info))}")
    if code == "cancelled":
        zeilen += ["STATUS:CANCELLED", "TRANSP:TRANSPARENT"]
    zeilen.append("END:VEVENT")
    return zeilen


def schreibe(pfad, name, termine):
    zeilen = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//stundenplan-kalender//DE",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        f"X-WR-CALNAME:{name}", "X-WR-TIMEZONE:Europe/Berlin",
        "REFRESH-INTERVAL;VALUE=DURATION:PT30M", "X-PUBLISHED-TTL:PT30M",
    ] + termine + ["END:VCALENDAR"]
    with open(pfad, "w", encoding="utf-8", newline="") as f:
        f.write("\r\n".join(zeilen) + "\r\n")


if __name__ == "__main__":
    main()
