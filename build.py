"""Build guia.json: what is on now and next on each channel of the Televisión app, from public programme guides.

Run every 30 minutes by .github/workflows/guia.yml. Standard library only.
- Channels are found by their names in each guide (canales.json), never by a fixed id, so a guide that renumbers or
  renames its ids is followed by itself.
- A guide that does not answer keeps the programmes it gave last time (from the published guia.json), while they last.
- Every programme carries its start and end, so the TV picks the one on now by its own clock.
"""
import datetime as dt
import gzip
import io
import json
import pathlib
import re
import sys
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "guia.json"
MEXICO = dt.timezone(dt.timedelta(hours=-6))  # central Mexico, no daylight saving since 2022
BEFORE, AHEAD = dt.timedelta(hours=2), dt.timedelta(hours=24)  # a day ahead: the TV still has a guide if a few runs are missed

XMLTV = {
    "roku": "https://i.mjh.nz/Roku/all.xml.gz",
    "samsung-us": "https://i.mjh.nz/SamsungTVPlus/us.xml.gz",
    "pluto-mx": "https://i.mjh.nz/PlutoTV/mx.xml.gz",
    "mx": "https://epgshare01.online/epgshare01/epg_ripper_MX1.xml.gz",
}
# i.mjh.nz sends its files from GitHub's raw server, which now and then answers "busy" (503): the same files are
# asked again there directly and then from the jsDelivr copy of the same repository.
MIRRORS = {"https://i.mjh.nz/": ["https://raw.githubusercontent.com/matthuisman/i.mjh.nz/master/",
                                 "https://cdn.jsdelivr.net/gh/matthuisman/i.mjh.nz@master/"]}
AGENT = "guia-tv/1.0 (+https://github.com/jgavila01/guia-tv)"
ONCE = "https://canaloncetv.s3.amazonaws.com/REST/data/mdb/ec2/cartelera_mensual.json"
CATORCE = "https://canalcatorce.tv/api/cms/programacion-hoy?limit=10"


# Text in English (the US copies of her ViX channels on Roku and Samsung) is kept off her TV: the same programme in
# Spanish from another of the channel's guides replaces it; else an English synopsis is dropped, and so is an English
# title (the TV then shows what the channel is about). Titles from the Mexican broadcast guides stay as Mexico names
# them ("The Loud House").
ENGLISH = set("""the and of with in on is are was were to for an his her their from by at this that these those who what
    when where how she they it its be been has have had but not after before must while into about as or don doesn
    isn wasn won can you your my we our will would should could than there season episode
    love heart hearts wild head over heels night day days life dream dreams destiny passion secret secrets soul souls
    fire sweet bitter beautiful rich poor girl girls woman women man men mother daughter sister brother family home
    house time world way road sky star stars sun moon rain blood war game true lies truth betrayal revenge forbidden
    eternal forever always never only first last little big black white blue gold golden silver dark light power
    queen king prince princess lady lord devil heaven hell kiss desire promise hope faith fate story tale legend
    mystery shadow shadows mask crown diamond flower garden storm sea ocean river island city street school death born
    lost found broken hidden stolen crazy strong brave free alone together without beyond under against again twice
    divine silent heels who knows mess angel's""".split())
SPANISH = set("""el la los las de del y en con por para que un una unos unas su sus es al lo se como mas este esta estos
    estas pero sin sobre entre cuando donde muy le les ya hay ser son fue tiene tienen hasta desde todo toda""".split())
BROADCAST = {"mx", "once", "catorce"}


def english(text):
    """Is TEXT in English? Counts the little words each language cannot do without; accents count for Spanish."""
    words = plain(text).split()
    spanish = sum(w in SPANISH for w in words) + (2 if re.search(r"[áéíóúñ¿¡]", str(text or "").lower()) else 0)
    return sum(w in ENGLISH for w in words) > spanish


def in_spanish(programmes, titles_too):
    out = []
    for start, stop, title, sub, desc in programmes:
        if " / " in title:  # "School Of Roars / Escuela De Rugidos": its Spanish half
            title = next((half for half in reversed(title.split(" / ")) if not english(half)), title)
        if english(desc):
            desc = ""
        if titles_too and english(title):
            continue
        out.append([start, stop, title, "" if english(sub) else sub, desc])
    return out


def plain(text):
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def get(url):
    """The body of URL, gunzipped. A server that fails is asked again a little later, and so are its mirrors."""
    addresses = [url] + [m + url[len(p):] for p, copies in MIRRORS.items() if url.startswith(p) for m in copies]
    last = None
    for attempt, address in enumerate(addresses * 2):
        if attempt:
            time.sleep(min(20, 5 * attempt))
        try:
            request = urllib.request.Request(address, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(request, timeout=90) as reply:
                data = reply.read()
            return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
        except Exception as error:  # noqa: BLE001 - any failure: next address
            last = error
    raise last


def when(stamp):
    """XMLTV time '20261224143000 -0600' as epoch milliseconds."""
    moment = dt.datetime.strptime(stamp.strip()[:14], "%Y%m%d%H%M%S")
    offset = stamp.strip()[15:]
    sign = -1 if offset.startswith("-") else 1
    tz = dt.timezone(sign * dt.timedelta(hours=int(offset[1:3] or 0), minutes=int(offset[3:5] or 0))) if offset else dt.timezone.utc
    return int(moment.replace(tzinfo=tz).timestamp() * 1000)


def short(text, most=160):
    text = " ".join(str(text or "").split())
    return text if len(text) <= most else text[:most - 1].rsplit(" ", 1)[0] + "…"


def pick(names, keys):
    """The channel id whose name has every word of one of KEYS; the shortest such name wins (the plain channel, not its
    time-shifted copies). Names with 'hora(s)' only match a key that says so."""
    best = None
    for cid, name in names.items():
        words = set(name.split())
        if ("hora" in words or "horas" in words) and not any("hora" in k.split() for k in keys):
            continue
        for key in keys:
            if set(key.split()) <= words and (best is None or len(name) < len(names[best])):
                best = cid
    return best


def xmltv(raw, wanted, now):
    """Programmes of the WANTED channels (id -> list of keys) from one XMLTV file, read as a stream (Roku's is ~40 MB)."""
    names, found = {}, {}
    window = (now - BEFORE.total_seconds() * 1000, now + AHEAD.total_seconds() * 1000)
    for _, el in ET.iterparse(io.BytesIO(raw), events=("end",)):
        if el.tag == "channel":
            names[el.get("id")] = plain(" ".join(d.text or "" for d in el.findall("display-name")))
            el.clear()
        elif el.tag == "programme":
            cid = el.get("channel")
            try:
                start, stop = when(el.get("start")), when(el.get("stop"))
            except (TypeError, ValueError):
                el.clear()
                continue
            if stop > window[0] and start < window[1]:
                title = re.sub(r"\s*[-–]?\s*\b(Season|Temporada)\s+\d+\b.*$|\s+LATAM$", "", (el.findtext("title") or "").strip(), flags=re.I).rstrip(". ")
                sub = (el.findtext("sub-title") or "").strip()
                desc = (el.findtext("desc") or "").strip()
                if plain(title) == names.get(cid):  # the title only repeats the channel's name:
                    title, sub = (f"«{sub}»", "") if sub else ("", "")  # one show all day (its episode says what is on), else a placeholder
                if title:
                    found.setdefault(cid, []).append([start, stop, short(title, 80), short(sub, 60), short(desc)])
            el.clear()
    result = {}
    for channel, keys in wanted.items():
        cid = pick(names, keys)
        if cid and found.get(cid):
            result[channel] = sorted(found[cid])
    return result


def canal_once(raw, now):
    rows = json.loads(raw)
    out = []
    for r in rows:
        if str(r.get("n_tipo_senal")) != "1":
            continue
        try:
            day = dt.date.fromisoformat(r["fecha"])
            start = dt.datetime.combine(day, dt.time.fromisoformat(r["h_inicio"]), MEXICO)
            stop = dt.datetime.combine(day, dt.time.fromisoformat(r["h_termino"]), MEXICO)
        except (KeyError, ValueError):
            continue
        if stop <= start:
            stop += dt.timedelta(days=1)
        s, e = int(start.timestamp() * 1000), int(stop.timestamp() * 1000)
        if e > now - BEFORE.total_seconds() * 1000 and s < now + AHEAD.total_seconds() * 1000:
            series, episode = (r.get("barra") or "").strip().title(), (r.get("titulo") or "").strip().capitalize()
            out.append([s, e, short(series or episode, 80), short(episode if series else "", 60), short(r.get("txt_sinopsis_sap"))])
    return sorted(out)


def canal_catorce(raw, now):
    rows = json.loads(raw)
    items = []
    for r in rows:
        try:
            day = dt.datetime.strptime(r["fecha"], "%d-%m-%Y").date()
            start = dt.datetime.combine(day, dt.time.fromisoformat(r["hora"]), MEXICO)
        except (KeyError, ValueError):
            continue
        items.append((int(start.timestamp() * 1000), (r.get("programa") or "").strip().title(),
                      (r.get("capitulo") or "").strip(), (r.get("sinopsis") or "").strip()))
    items.sort()
    out = []
    for i, (s, title, episode, desc) in enumerate(items):
        e = items[i + 1][0] if i + 1 < len(items) else s + 3600000  # the next programme's start ends this one
        if title and e > now - BEFORE.total_seconds() * 1000 and s < now + AHEAD.total_seconds() * 1000:
            out.append([s, e, short(title, 80), short(episode, 60), short(desc)])
    return out


def main():
    now = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    wanted = json.loads((HERE / "canales.json").read_text(encoding="utf-8"))
    previous = {}
    if OUT.exists():
        try:
            previous = json.loads(OUT.read_text(encoding="utf-8")).get("ch", {})
        except ValueError:
            previous = {}
    status, by_source = {}, {}
    for source, url in XMLTV.items():
        ask = {c["id"]: [plain(k) for k in keys] for c in wanted for s, keys in c["from"] if s == source}
        if not ask:
            continue
        try:
            by_source[source] = xmltv(get(url), ask, now)
            status[source] = f"ok {len(by_source[source])}/{len(ask)}"
        except Exception as error:  # a guide that does not answer: what it gave last time is kept below
            status[source] = f"failed: {str(error)[:120]}"
    for source, url, read in (("once", ONCE, canal_once), ("catorce", CATORCE, canal_catorce)):
        try:
            programmes = read(get(url), now)
            status[source] = f"ok {len(programmes)}"
            if programmes:
                by_source[source] = {c["id"]: programmes for c in wanted if any(s == source for s, _ in c["from"])}
        except Exception as error:
            status[source] = f"failed: {str(error)[:120]}"
    guide = {}
    for c in wanted:  # each channel lists its best guide first
        for source, _ in c["from"]:
            if by_source.get(source, {}).get(c["id"]):
                guide[c["id"]] = by_source[source][c["id"]]
                break
    for c in wanted:  # a programme in English: the same one (same start, within 90 s) from another of its guides
        mine = guide.get(c["id"])
        others = [by_source[s][c["id"]] for s, _ in c["from"] if by_source.get(s, {}).get(c["id"]) and by_source[s][c["id"]] is not mine]
        for p in (mine or []) if others else []:
            if english(p[2]) or english(p[4]):
                for q in (q for lst in others for q in lst if abs(q[0] - p[0]) <= 90000):
                    if english(p[2]) and q[2] and not english(q[2]):
                        p[2], p[3] = q[2], q[3]
                    if english(p[4]) and q[4] and not english(q[4]):
                        p[4] = q[4]
                    break
    for c in wanted:  # a copy shifted in time (Azteca Uno -1 hora on Samsung TV Plus)
        if c.get("shift") and c.get("like") in guide:
            m = int(c["shift"]) * 60000
            guide[c["id"]] = [[s + m, e + m, t, u, d] for s, e, t, u, d in guide[c["like"]]]
    kept = []
    for channel, programmes in previous.items():  # what a silent guide gave last time, while it lasts
        if channel not in guide:
            still = [p for p in programmes if p[1] > now]
            if still:
                guide[channel] = still
                kept.append(channel)
    if kept:
        status["kept"] = kept
    source = {c["id"]: (c["from"][0][0] if c["from"] else None) for c in wanted}
    for c in wanted:
        source[c["id"]] = source[c["id"]] or source.get(c.get("like"))
    for channel in list(guide):
        guide[channel] = in_spanish(guide[channel], source.get(channel) not in BROADCAST)
        if not guide[channel]:
            del guide[channel]
    if len(guide) < 5 and previous:
        print("too little came back; the published guide stays as it is", status, file=sys.stderr)
        return 0
    OUT.write_text(json.dumps({"updated": now, "status": status, "ch": guide}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(guide)} channels", status)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # the job never fails: the published guide stays, and the next run tries again
        print("build failed; the published guide stays as it is:", repr(error), file=sys.stderr)
        sys.exit(0)
