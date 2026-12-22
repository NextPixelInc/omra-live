#!/usr/bin/env python3
"""Relevé d'affluence au Mataf : capture le direct télévisé de Makkah, fait estimer la foule sur les images, met à jour live.json.

Lancé toutes les 10 min par GitHub Actions (.github/workflows/releve.yml), sans aucun ordinateur allumé. `check.py --dry` : live.json n'est pas modifié.
Chaque relevé est aussi envoyé au serveur de l'app (`keep`), qui le garde pour toujours : live.json ne contient que le jour en cours.
live.json : {"now": dernier relevé, "day": {"date", "points": [{"min", "level"}]}, "imams": {"date", "fajr", …, "isha"}} — les formes que lit web/index.html (obs, obsDay, imamDay).
"""
import datetime, html, json, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.request

HERE = pathlib.Path(__file__).parent
OUT = HERE / "live.json"
DIRECT = "https://cdn-globecast.akamaized.net/live/eds/saudi_quran/hls_roku/index.m3u8"  # Quran TV, direct de la Mosquée sacrée (diffusion Globecast ; l'ancien flux m.live.net.sa répond 404 depuis le 10 déc. 2026)
YOUTUBE = "https://www.youtube.com/channel/UCos52azQNBgW63_9uDJoPDA/live"  # la même chaîne, en secours : YouTube refuse les machines des hébergeurs
IMAMS = "https://thegatetoharamain.com/weekly-schedule-for-the-imams-of-the-two-holy-mosques-in-makkah-and-madina/"  # planning des imams de la semaine, avec le tableau du jour
SERVER = "https://mataf-next-pixel-9213f6cb206c.herokuapp.com"  # serveur de l'app : garde tous les relevés, jour par jour (POST /crowd/readings, clé CROWD_KEY)
UNSENT = HERE / ".unsent.json"  # relevés entiers que le serveur n'a pas encore reçus (hors git)
FRAMES = 6  # une image toutes les 10 s : la régie change de caméra, plusieurs plans valent mieux qu'un
tool = lambda name: shutil.which(name) or "/opt/homebrew/bin/" + name  # launchd (Mac) n'a pas le PATH du terminal

PROMPT = """Lis les images frame-1.jpg à frame-%d.jpg de ce dossier : ce sont des captures du direct télévisé de la Mosquée sacrée de Makkah, prises à 10 secondes d'écart.
Estime l'affluence sur le Mataf (l'esplanade autour de la Ka‘bah) à partir des seules images où on le voit vraiment (ignore les gros plans, l'imam, les cartons de texte, les plans d'autres lieux).
Échelle de 0 à 1 : 0,20 = Mataf clairsemé, dalles bien visibles ; 0,55 = foule autour de la Ka‘bah mais premiers plans et bords dégagés ; 0,72 = dense, bords plus lâches ; 0,80 = plein jusqu'aux bords ; 0,95 = saturé, étages compris.
rings : même échelle près de la Ka‘bah (inner), à mi-distance (middle) et sur les bords (outer) ; null pour un anneau qu'aucune image ne montre.
usable : nombre d'images où le Mataf est visible. Si usable vaut 0, mets level à null.
note : une phrase courte en français décrivant ce qu'on voit (ex. « Mataf dense, bords plus fluides »), sans chiffre inventé.
prayer : true si les fidèles sont alignés en rangs de prière (la foule ne tourne pas)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "usable": {"type": "integer"},
        "level": {"type": ["number", "null"]},
        "rings": {"type": "object", "properties": {k: {"type": ["number", "null"]} for k in ("inner", "middle", "outer")}, "required": ["inner", "middle", "outer"]},
        "note": {"type": "string"},
        "prayer": {"type": "boolean"},
    },
    "required": ["usable", "level", "rings", "note", "prayer"],
}


def youtube():
    """Adresse du flux YouTube, ou celle du diffuseur si YouTube refuse (ou sans yt-dlp)."""
    try:
        return subprocess.run([tool("yt-dlp"), "--no-warnings", "-g", "-f", "best[height<=720]/best", YOUTUBE], capture_output=True, text=True, timeout=120, check=True).stdout.strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return DIRECT


def capture(dir):
    """Enregistre frame-1.jpg … frame-n.jpg et renvoie n. Une prise qui se bloque est abandonnée (le flux se fige parfois) et on passe sur YouTube."""
    url, n = DIRECT, 0
    for i in range(FRAMES):
        if i:
            time.sleep(10)
        try:
            # une image à la fois, prise à la fin du direct : en continu ffmpeg reste bloqué sur la liste de lecture
            subprocess.run([tool("ffmpeg"), "-loglevel", "error", "-y", "-live_start_index", "-1", "-i", url, "-vf", "scale=960:-2", "-frames:v", "1", str(dir / f"frame-{n + 1}.jpg")], timeout=20, check=True)
            n += 1
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            url = youtube()
    return n


class Refus(Exception):
    """Claude n'a pas analysé les images ; le texte dit pourquoi (limite atteinte, clé refusée…)."""


def reason(code, out, err):
    """Raison d'un échec de `claude -p`, lue dans sa réponse JSON (`result`), sinon dans ce qu'il a écrit. Journal public : ni clé ni adresse e-mail."""
    try:
        d = json.loads(out)
        text = " ".join(str(x) for x in (d.get("api_error_status"), d.get("result") or d.get("subtype")) if x)
    except (ValueError, AttributeError):
        text = ""
    text = re.sub(r"\s+", " ", text or err or out).strip() or "aucun message"
    text = re.sub(r"sk-[\w-]+", "sk-…", re.sub(r"[\w.+-]+@[\w.-]+", "…@…", text))
    return f"code {code} : {text[:300]}"


def analyse(dir, n):
    try:
        r = claude(dir, n)
    except subprocess.TimeoutExpired:
        raise Refus("pas de réponse en 5 min")
    try:
        if r.returncode == 0:
            return json.loads(r.stdout)["structured_output"]
    except (ValueError, KeyError):
        pass
    raise Refus(reason(r.returncode, r.stdout, r.stderr))


def claude(dir, n):
    return subprocess.run(
        [tool("claude"), "-p", PROMPT % n, "--model", "sonnet", "--tools", "Read", "--allowedTools", "Read", "--strict-mcp-config", "--disable-slash-commands",
         "--no-session-persistence", "--setting-sources", "project", "--output-format", "json", "--json-schema", json.dumps(SCHEMA)],
        cwd=dir, capture_output=True, text=True, timeout=300)


def parse_imams(page, date):
    """Imams du jour à la Mosquée sacrée, lus dans le tableau « Fajr <nom> 5:14 AM Dhuhr <nom> … » ; `None` si le tableau n'y est pas en entier."""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[\s\S]*?</\1>", "", page))))
    # la prière en cours et la suivante portent une étiquette avant le nom (« Fajr Next Sheikh … », « Isha Current Sheikh … », depuis fin nov. 2026)
    tag = r"(?: (?!Sheikh)[A-Za-z]+)?"
    first = re.search("Fajr" + tag + " Sheikh", text)
    if not first:
        return None
    # la date écrite juste au-dessus du tableau : une page encore à la veille ne doit pas passer pour celle du jour
    shown = re.findall(r"\b(\d{1,2} [A-Z][a-z]{2} \d{4})\b", text[max(0, first.start() - 300):first.start()])
    if shown and shown[-1] != "{0.day} {0:%b %Y}".format(datetime.date.fromisoformat(date)):
        return None
    text = text[first.start():].split("Madinah")[0]  # la page enchaîne sur la mosquée du Prophète
    out = {"date": date, "source": "The Gate to Haramain"}
    for key, label in (("fajr", "Fajr"), ("dhuhr", "Dhuhr"), ("asr", "Asr"), ("maghrib", "Maghrib"), ("isha", "Isha")):
        m = re.findall(label + tag + r" (Sheikh [^0-9]{1,80}?) \d{1,2}:\d{2} [AP]M", text)
        if not m:
            return None
        out[key] = m[0].strip()
    return out


def imams(old, date):
    """Les imams du jour, relus une fois par jour ; ceux d'hier restent si la page ne répond pas (l'app n'affiche que ceux datés d'aujourd'hui)."""
    if old.get("imams", {}).get("date") == date:
        return old["imams"]
    # par le serveur de l'app d'abord : le site ne répond pas aux machines de GitHub (constaté le 22 déc. 2026) ; en direct sinon (sans clé, ou serveur en panne)
    key = os.environ.get("CROWD_KEY")
    ways = [urllib.request.Request(SERVER + "/crowd/imams-page", headers={"X-Crowd-Key": key})] if key else []
    ways.append(urllib.request.Request(IMAMS, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}))
    for req in ways:
        try:
            page = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "ignore")
        except OSError as e:
            print("imams : page indisponible,", e, flush=True)
            continue
        found = parse_imams(page, date)
        print("imams :", "relus" if found else "tableau du jour non trouvé", flush=True)
        return found or old.get("imams")
    return old.get("imams")


def merge(old, a, start, end):
    """Nouveau contenu de live.json d'après l'analyse `a` d'images prises entre `start` et `end` (heure de Makkah) ; `None` si rien d'exploitable."""
    if not a["usable"] or a["level"] is None:
        return None
    clamp = lambda v: None if v is None else round(min(1, max(0.05, v)), 2)
    hm = lambda t: t.strftime("%H:%M")
    date, minute = end.strftime("%Y-%m-%d"), end.hour * 60 + end.minute
    now = {"date": date, "min": minute, "level": clamp(a["level"]), "from": hm(start), "to": hm(end), "frames": a["usable"],
           "rings": {k: clamp(v) for k, v in a["rings"].items() if v is not None}, "note": a["note"][:160], "prayer": a["prayer"], "source": "direct Quran TV"}
    day = old.get("day", {}) if old.get("day", {}).get("date") == date else {"date": date, "points": []}
    day["points"] = [p for p in day["points"] if p["min"] != minute] + [{"min": minute, "level": now["level"]}]
    return {"now": now, "day": day}


def batch(new, unsent):
    """Ce qu'on envoie au serveur : les relevés entiers en attente et celui du moment, puis la courbe du jour en simples points (le serveur ne s'en sert que pour les minutes qu'il n'a pas)."""
    full = {(r["date"], r["min"]): r for r in unsent + ([new["now"]] if new.get("now") else [])}
    day = new.get("day") or {}
    return list(full.values()), [{"date": day["date"], "min": p["min"], "level": p["level"]} for p in day.get("points", []) if (day["date"], p["min"]) not in full]


def keep(new, post=None):
    """Envoie les relevés au serveur de l'app. Un envoi manqué n'arrête rien : les relevés entiers attendent dans UNSENT et repartent au passage suivant."""
    key = os.environ.get("CROWD_KEY")
    if not key and not post:
        return print("affluence : CROWD_KEY absente, relevé non gardé sur le serveur")
    try:
        unsent = json.loads(UNSENT.read_text())
    except (OSError, ValueError):
        unsent = []
    full, points = batch(new, unsent)
    if not full and not points:
        return
    def send(readings):
        req = urllib.request.Request(SERVER + "/crowd/readings", json.dumps({"readings": readings}).encode(), {"Content-Type": "application/json", "X-Crowd-Key": key})
        return json.loads(urllib.request.urlopen(req, timeout=60).read())
    try:
        r = (post or send)(full + points)
        print("affluence gardée :", r.get("saved"), "nouveau(x),", r.get("total"), "en tout", flush=True)
        UNSENT.unlink(missing_ok=True)
    except (OSError, ValueError) as e:
        print("affluence : envoi au serveur manqué,", e, flush=True)
        UNSENT.write_text(json.dumps(full[-2000:], ensure_ascii=False))


def beat(error=None):
    """Signe de vie envoyé au serveur à chaque passage, relevé réussi ou non : sans lui pendant 25 min, le serveur relance le robot (`watchRobot`).
    Avec `error`, la raison d'un relevé manqué : le serveur la met dans son e-mail d'alerte après une heure sans relevé (`watchReadings`)."""
    key = os.environ.get("CROWD_KEY")
    if not key:
        return
    try:
        urllib.request.urlopen(urllib.request.Request(SERVER + "/crowd/beat", json.dumps({"error": error}).encode(), {"Content-Type": "application/json", "X-Crowd-Key": key}), timeout=15)
    except OSError as e:
        print("signe de vie non envoyé,", e, flush=True)


def self_check():
    t = datetime.datetime(2026, 11, 13, 13, 30)
    a = {"usable": 4, "level": 0.74, "rings": {"inner": 0.9, "middle": 0.7, "outer": None}, "note": "Mataf dense", "prayer": False}
    old = {"day": {"date": "2026-11-13", "points": [{"min": 780, "level": 0.6}]}}
    m = merge(old, a, t - datetime.timedelta(minutes=1), t)
    assert m["now"]["min"] == 810 and m["now"]["from"] == "13:29" and m["now"]["rings"] == {"inner": 0.9, "middle": 0.7} and len(m["day"]["points"]) == 2
    assert merge({"day": {"date": "2026-11-12", "points": [{"min": 1, "level": 1}]}}, a, t, t)["day"]["points"] == [{"min": 810, "level": 0.74}]  # nouveau jour : on repart de zéro
    assert merge(old, dict(a, usable=0, level=None), t, t) is None
    page = "<p>Makkah & Madinah. Fajr 5:14 AM To be led by Sheikh X</p><td>Fajr</td><td>Sheikh Dr. Al-Waleed Al-Shamsan</td><td>5:14 AM</td> Dhuhr Sheikh A Khayyat 12:06 PM Asr Sheikh B Baleelah 3:16 PM Maghrib Sheikh C 5:38 PM Isha Sheikh D 7:08 PM Madinah Fajr Sheikh Autre 5:20 AM"
    assert parse_imams(page, "2026-11-18") == {"date": "2026-11-18", "source": "The Gate to Haramain", "fajr": "Sheikh Dr. Al-Waleed Al-Shamsan", "dhuhr": "Sheikh A Khayyat", "asr": "Sheikh B Baleelah", "maghrib": "Sheikh C", "isha": "Sheikh D"}
    assert parse_imams("Fajr Sheikh Seul 5:14 AM", "2026-11-18") is None
    tagged = "22 Dec 2026 Next Prayer Fajr 5:33 AM To be led by Sheikh J Fajr Next Sheikh J 5:33 AM Dhuhr Sheikh T 12:19 PM Asr Sheikh Y 3:23 PM Maghrib Sheikh F 5:44 PM Isha Current Sheikh T 7:14 PM"
    assert parse_imams(tagged, "2026-12-22")["fajr"] == "Sheikh J" and parse_imams(tagged, "2026-12-22")["isha"] == "Sheikh T"
    assert parse_imams(tagged, "2026-12-23") is None  # page restée à la veille
    assert reason(1, '{"is_error":true,"api_error_status":429,"result":"You have hit your limit, a@b.fr"}', "") == "code 1 : 429 You have hit your limit, …@…"
    assert reason(1, "", "clé sk-ant-abc refusée") == "code 1 : clé sk-… refusée" and reason(1, "", "") == "code 1 : aucun message"
    waiting = dict(m["now"], date="2026-11-12", min=5)
    full, points = batch(m, [waiting, m["now"]])
    assert full == [waiting, m["now"]] and points == [{"date": "2026-11-13", "min": 780, "level": 0.6}]  # le relevé du moment n'est pas envoyé deux fois
    assert batch({}, []) == ([], [])


def main():
    self_check()
    if "--dry" not in sys.argv:
        beat()
    makkah = lambda: datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
    dir = pathlib.Path(tempfile.mkdtemp(prefix="omra-live-"))
    try:
        for attempt in range(2):
            start = makkah()
            n = capture(dir)
            end = makkah()
            if n < 3:
                print(end.strftime("%Y-%m-%d %H:%M"), "direct indisponible :", n, "image(s)", flush=True)
                if "--dry" not in sys.argv:
                    beat(f"direct vidéo indisponible ({n} image(s) sur {FRAMES})")
                return 2  # la boucle de releve.yml compte ces échecs : trois de suite et elle repart sur une autre machine
            try:
                a = analyse(dir, n)
            except Refus as e:
                print(end.strftime("%Y-%m-%d %H:%M"), "analyse refusée par Claude,", e, flush=True)
                if "--dry" not in sys.argv:
                    beat(f"analyse refusée par Claude, {e}")
                return 3
            print(end.strftime("%Y-%m-%d %H:%M"), json.dumps(a, ensure_ascii=False), flush=True)
            if a["usable"] or attempt:
                break
            time.sleep(180)  # la régie montre parfois le ciel ou la ville pendant une minute : un second essai un peu plus tard
        try:
            old = json.loads(OUT.read_text()) if OUT.exists() else {}
        except ValueError:  # fichier abîmé (marques d'un conflit git) : on repart de zéro plutôt que de ne plus rien relever
            print("live.json illisible, on repart d'un fichier vide", flush=True)
            old = {}
        who = imams(old, end.strftime("%Y-%m-%d"))
        # aucune image du Mataf : on garde le relevé précédent, l'app retombe d'elle-même sur l'estimation après 2 h
        new = merge(old, a, start, end) or {k: old[k] for k in ("now", "day") if k in old}
        if who:
            new["imams"] = who
        if "--dry" in sys.argv:
            return
        keep(new)  # même sans rien de neuf : c'est là que repartent les relevés qu'un passage précédent n'a pas pu envoyer
        if new == old:
            return
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(json.dumps(new, ensure_ascii=False, indent=1) + "\n")
        pub = HERE.parent / "publish.sh"  # sur le Mac seulement ; sur GitHub, c'est releve.yml qui publie
        if pub.exists():
            subprocess.run([str(pub)], cwd=HERE.parent, timeout=120, check=True)
    finally:
        if "--keep" in sys.argv:
            print(dir)
        else:
            shutil.rmtree(dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main() or 0)
