#!/usr/bin/env python3
"""Relevé d'affluence au Mataf : capture le direct télévisé de Makkah, fait estimer la foule sur les images, met à jour live.json.

Lancé toutes les 10 min par GitHub Actions (.github/workflows/releve.yml), sans aucun ordinateur allumé. `check.py --dry` : live.json n'est pas modifié.
Chaque relevé est aussi envoyé au serveur de l'app (`keep`), qui le garde pour toujours : live.json ne contient que le jour en cours.
live.json : {"now": dernier relevé, "day": {"date", "points": [{"min", "level"}]}, "imams": {"date", "fajr", …, "isha", "madinah": {"fajr", …}}} — les formes que lit web/index.html (obs, obsDay, imamDay).
"""
import contextlib, datetime, html, http.client, io, json, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request

HERE = pathlib.Path(__file__).parent
OUT = HERE / "live.json"
DIRECT = "https://cdn-globecast.akamaized.net/live/eds/saudi_quran/hls_roku/index.m3u8"  # Quran TV, direct de la Mosquée sacrée (diffusion Globecast ; l'ancien flux m.live.net.sa répond 404 depuis le 10 déc. 2026)
YOUTUBE = "https://www.youtube.com/channel/UCos52azQNBgW63_9uDJoPDA/live"  # la même chaîne, en secours : YouTube refuse les machines des hébergeurs
IMAMS = "https://thegatetoharamain.com/weekly-schedule-for-the-imams-of-the-two-holy-mosques-in-makkah-and-madina/"  # planning des imams de la semaine, avec le tableau du jour
PRESIDENCY = "https://shahdnow.sa/wp-json/wp/v2/posts?orderby=date&per_page=5&_fields=date,title,content&search="  # annonces de la Présidence des affaires religieuses reprises mot à mot par un média saoudien : semaine des imams, prédicateurs du vendredi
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


# Les imams connus des deux mosquées : nom publié dans live.json, puis comment les sources l'écrivent (site anglais, annonce arabe).
# « Ahmad » avant « Ali » : la source anglaise écrit « Ahmed bin Ali Al-Hudhaifi ».
NAMES = [
    ("Sheikh Abdul Rahman Al-Sudais", r"suda[iy]s|السديس"), ("Sheikh Saleh bin Humaid", r"huma[iy]d|حميد"), ("Sheikh Usamah Khayyat", r"kha[iy]+a+t|خياط"),
    ("Sheikh Maher Al-Muaiqly", r"mu.?a.?[iy]?ql|المعيقلي"), ("Sheikh Abdullah Al-Juhany", r"juhan|الجهني"), ("Sheikh Bandar Baleelah", r"bal[ei]+l|بليل"),
    ("Sheikh Faisal Ghazzawi", r"ghaz+aw|غزا?وا?ي"), ("Sheikh Yasser Al-Dosari", r"d[ao]w?s+a?r|الدوسري"), ("Sheikh Badr Al-Turki", r"turk|التركي"), ("Sheikh Al-Waleed Al-Shamsan", r"shams|الشمسان"),
    ("Sheikh Ahmad Al-Hudhaify", r"ahm[ae]d.*hu[dt]h?a[iy]f|أحمد.*الحذيفي"), ("Sheikh Ali Al-Hudhaify", r"ali.*hu[dt]h?a[iy]f|علي.*الحذيفي"), ("Sheikh Salah Al-Budair", r"buda[iy]+r|البدير"),
    ("Sheikh Abdul Bari Al-Thubaity", r"th?uba[iy]+t|الثبيتي"), ("Sheikh Abdul Mohsen Al-Qasim", r"qas+[ie]m|القاسم"), ("Sheikh Hussain Aal Al-Sheikh", r"hus+[ae][iy]?n|حسين"),
    ("Sheikh Abdullah Al-Buaijan", r"bu.?a[iy]+j|البعيجان"), ("Sheikh Khalid Al-Muhanna", r"muhan+a|المهنا"), ("Sheikh Muhammad Barhaji", r"barha?j|برهجي"),
    ("Sheikh Saleh Al-Maghamsi", r"magh?ams|المغامسي"), ("Sheikh Abdullah Al-Qarafi", r"qar+af|القرافي"),
]
PRAYERS = ("fajr", "dhuhr", "asr", "maghrib", "isha")
BROWSER = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}


def known(raw):
    """Le nom de la liste pour un nom écrit par une source, `None` s'il n'y est pas."""
    return next((n for n, r in NAMES if re.search(r, raw or "", re.I)), None)


def plain(page):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[\s\S]*?</\1>", "", page))))


def parse_gate(page, date):
    """The Gate to Haramain, tableaux du jour des deux mosquées : {"makkah": {"fajr": nom, …}, "madinah": {…}}, `{}` si la page ne couvre pas ce jour."""
    text, day = plain(page), datetime.date.fromisoformat(date)
    # la page met toute seule la date du jour au-dessus du tableau : seule la semaine annoncée dit si les noms sont encore bons
    week = re.search(r"(\d{1,2} [A-Z][a-z]+ \d{4}),[^.]{0,40}? to [A-Z][a-z]+, (\d{1,2} [A-Z][a-z]+ \d{4})", text)
    try:
        first, last = (datetime.datetime.strptime(x, "%d %B %Y").date() for x in week.groups())
    except (AttributeError, ValueError):
        return {}
    if not first <= day <= last:
        return {}
    # la prière en cours et la suivante portent une étiquette avant le nom (« Fajr Next Sheikh … », « Isha Current Sheikh … », depuis fin nov. 2026)
    tag = r"(?: (?!Sheikh)[A-Za-z]+)?"
    at = [m.start() for m in re.finditer("Fajr" + tag + " Sheikh", text)]
    out = {}
    for i, start in enumerate(at[:2]):
        city = "makkah" if i == 0 else "madinah"
        if i and "Nabawi" not in text[at[0]:start]:
            break
        shown = re.findall(r"\b(\d{1,2} [A-Z][a-z]{2} \d{4})\b", text[max(0, start - 300):start])
        if shown and shown[-1] != "{0.day} {0:%b %Y}".format(day):  # page gardée en mémoire depuis la veille
            continue
        block = text[start:at[i + 1] if i + 1 < len(at) else start + 1500]
        found = {k: re.search(k.capitalize() + tag + r" (Sheikh [^0-9]{1,80}?) \d{1,2}:\d{2} [AP]M", block) for k in PRAYERS}
        if all(found.values()):
            out[city] = {k: m.group(1).strip() for k, m in found.items()}
    return out


def pick(posts, start, end):
    """Le dernier article publié entre deux dates, en texte simple."""
    posts = [p for p in posts if start <= datetime.datetime.fromisoformat(p["date"]) < end]
    return plain(max(posts, key=lambda p: p["date"])["content"]["rendered"]) if posts else ""


def parse_week(posts, date):
    """Annonce hebdomadaire de la Présidence des affaires religieuses (du dimanche au samedi, publiée du samedi midi au samedi suivant)."""
    day = datetime.datetime.fromisoformat(date)
    noon = day - datetime.timedelta(days=(day.weekday() + 1) % 7 + 1) + datetime.timedelta(hours=12)  # samedi midi avant le dimanche de cette semaine
    text = pick(posts, noon, noon + datetime.timedelta(days=7))
    parts = re.split(r"أئمة المسجد (الحرام|النبوي)\s*:", text)
    out = {}
    for name, block in zip(parts[1::2], parts[2::2]):
        found = {k: re.search("صلاة " + ar + r"\s*:\s*(.{3,80}?)[\s.]*(?:•|صلاة|ثاني|ويأتي|$)", block) for k, ar in zip(PRAYERS, ("الفجر", "الظهر", "العصر", "المغرب", "العشاء"))}
        if all(found.values()):
            out["makkah" if name == "الحرام" else "madinah"] = {k: m.group(1).strip() for k, m in found.items()}
    return out


def parse_friday(posts, date):
    """Qui dirige la prière du vendredi dans chaque mosquée, d'après l'annonce de la Présidence publiée dans la semaine."""
    day = datetime.datetime.fromisoformat(date)
    text = pick(posts, day - datetime.timedelta(days=5), day + datetime.timedelta(days=1))
    return {"makkah" if m == "الحرام" else "madinah": who for who, m in re.findall(r"يتولى\s+(.{5,90}?)\s+إمامة المصلين[^.]{0,60}?(?:ب|في )المسجد (الحرام|النبوي)", text)}


def settle(gate, week, friday, date):
    """Une seule vérité à partir des sources : un nom n'est publié que si elles ne se contredisent pas. Le vendredi, Dhuhr est la Jumu‘a : le prédicateur annoncé, sinon personne."""
    out = {"date": date, "source": " + ".join(n for n, d in (("Présidence des affaires religieuses", week), ("The Gate to Haramain", gate)) if d)}
    jumua = datetime.date.fromisoformat(date).weekday() == 4
    for city in ("makkah", "madinah"):
        names = {}
        for k in PRAYERS:
            if k == "dhuhr" and jumua:
                name = known(friday.get(city))
            else:
                g, w = gate.get(city, {}).get(k), week.get(city, {}).get(k)
                a, b = known(g), known(w)
                if g and w and a != b and a:
                    print(f"imams : {city} {k}, les sources se contredisent ({g} / {w})", flush=True)
                    name = None
                else:
                    name = b or a or g  # un imam absent de la liste garde le nom écrit par le site anglais
            if name:
                names[k] = name
        # Makkah reste à la racine : c'est la forme que lisent les apps déjà installées
        out.update(names) if city == "makkah" else out.update({"madinah": names})
    return out if len(out) > 3 or out["madinah"] else None


def fetch(url, headers=BROWSER):
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=25).read().decode("utf-8", "ignore")
    except (OSError, http.client.HTTPException) as e:
        print("imams : source indisponible,", url.split("/")[2], e, flush=True)
        return ""


def announced(search):
    page = fetch(PRESIDENCY + urllib.parse.quote(search))
    try:
        return [p for p in json.loads(page) if search in p["title"]["rendered"]] if page else []
    except (ValueError, KeyError, TypeError):
        print("imams : annonces illisibles", flush=True)
        return []


def imams(old, now):
    """Les imams du jour des deux mosquées, relus toutes les six heures (toutes les heures tant qu'il manque un nom) ; ceux d'hier restent si rien ne répond (l'app n'affiche que ceux datés d'aujourd'hui)."""
    date, had = now.strftime("%Y-%m-%d"), old.get("imams") or {}
    if had.get("date") == date:
        # juste après minuit, le site anglais montre encore la page de la veille : on revient le lire dans l'heure pour comparer
        full = " + " in had.get("source", "") and all(k in had and k in had.get("madinah", {}) for k in PRAYERS)
        age = now.hour * 60 + now.minute - had.get("at", -9999)
        if age < (360 if full else 60):
            return had
    # par le serveur de l'app d'abord : le site ne répond pas à certaines machines de GitHub (constaté le 22 déc. 2026) ; en direct sinon
    key = os.environ.get("CROWD_KEY")
    page = (fetch(SERVER + "/crowd/imams-page", {"X-Crowd-Key": key}) if key else "") or fetch(IMAMS)
    friday = parse_friday(announced("خطيبي الجمعة"), date) if now.weekday() == 4 else {}
    found = settle(parse_gate(page, date), parse_week(announced("الجدول الأسبوعي"), date), friday, date)
    print("imams :", json.dumps(found, ensure_ascii=False) if found else "aucune source pour aujourd'hui", flush=True)
    if not found:
        return had or None
    return dict(found, at=now.hour * 60 + now.minute)


def refresh_imams(now):
    """Avant le relevé vidéo et sans en dépendre : une panne du direct ou de Claude ne doit pas arrêter les imams."""
    try:
        old = json.loads(OUT.read_text()) if OUT.exists() else {}
        who = imams(old, now)
        if who and who != old.get("imams") and "--dry" not in sys.argv:
            OUT.write_text(json.dumps(dict(old, imams=who), ensure_ascii=False, indent=1) + "\n")
    except Exception as e:  # rien de ce qui touche aux imams ne doit empêcher le relevé d'affluence
        print("imams : erreur,", type(e).__name__, e, flush=True)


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
    row = lambda f, t: f"{t} Next Prayer Fajr 5:33 AM To be led by Sheikh J Fajr Next Sheikh {f} 5:33 AM Dhuhr Sheikh Badr Al-Turki 12:19 PM Asr Sheikh Yasser bin Rashid Al-Dosary 3:23 PM Maghrib Sheikh Nouveau Venu 5:44 PM Isha Current Sheikh Badr Al-Turki 7:14 PM"
    page = "Imam schedule: Sunday, 20 December 2026, 11 Rajab, to Saturday, 26 December 2026, 17 Rajab 1448 <td>" + row("Dr. Abdullah bin Awad Al-Juhany", "23 Dec 2026") + "</td> Al-Masjid an-Nabawi (Madinah) " + row("Ahmed bin Ali Al-Hudhaifi", "23 Dec 2026")
    gate = parse_gate(page, "2026-12-23")
    assert gate["makkah"]["fajr"] == "Sheikh Dr. Abdullah bin Awad Al-Juhany" and known(gate["madinah"]["fajr"]) == "Sheikh Ahmad Al-Hudhaify"
    assert parse_gate(page, "2026-12-24") == {} and parse_gate(page.replace("23 Dec", "27 Dec"), "2026-12-27") == {}  # page restée à la veille ; page datée d'aujourd'hui mais semaine passée
    said = lambda n, d: {"date": d, "title": {"rendered": ""}, "content": {"rendered": "<p>أولًا: أئمة المسجد الحرام:</p>" + "".join(f"<p>• صلاة {p}: فضيلة الشيخ {n}</p>" for p in ("الفجر", "الظهر", "العصر", "المغرب", "العشاء")) + "<p>ثانيًا: أئمة المسجد النبوي:</p><p>صلاة الفجر: فضيلة الشيخ أ.د محمد برهجي .</p><p>صلاة الظهر: د. علي الحذيفي.</p><p>صلاة العصر: س</p>"}}
    posts = [said("بدر التركي", "2026-12-20T11:39:00"), said("أ.د ماهر المعيقلي", "2026-12-26T21:49:56")]
    assert known(parse_week(posts, "2026-12-20")["makkah"]["isha"]) == known(parse_week(posts, "2026-12-26")["makkah"]["fajr"]) == "Sheikh Badr Al-Turki"  # l'annonce du samedi soir est pour la semaine suivante
    assert known(parse_week(posts, "2026-12-27")["makkah"]["fajr"]) == "Sheikh Maher Al-Muaiqly" and parse_week(posts, "2027-01-03") == {} and "madinah" not in parse_week(posts, "2026-12-20")
    talk = [{"date": "2026-12-23T16:40:03", "content": {"rendered": "أعلنت رئاسة الشؤون الدينية بالمسجد الحرام والمسجد النبوي أسماء. وسيتولى فضيلة الشيخ الدكتور أسامة خياط إمامة المصلين وإلقاء خطبة الجمعة بالمسجد الحرام. فيما يتولى فضيلة الشيخ الدكتور عبدالباري الثبيتي إمامة المصلين وإلقاء الخطبة في المسجد النبوي."}}]
    friday = parse_friday(talk, "2026-12-25")
    with contextlib.redirect_stdout(io.StringIO()):  # contradiction voulue : rien dans le journal du robot
        s = settle(gate, parse_week(posts, "2026-12-25"), friday, "2026-12-25")
    assert s["dhuhr"] == "Sheikh Usamah Khayyat" and s["madinah"]["dhuhr"] == "Sheikh Abdul Bari Al-Thubaity" and s["isha"] == "Sheikh Badr Al-Turki" and "fajr" not in s and "asr" not in s  # contredits : rien
    assert "dhuhr" not in settle(gate, {}, {}, "2026-12-25") and settle(gate, {}, {}, "2026-12-23")["maghrib"] == "Sheikh Nouveau Venu" and settle({}, {}, {}, "2026-12-23") is None
    # les apps installées avant le 24 déc. 2026 reconnaissent les imams de Makkah à ces morceaux de nom (IMAM_KEYS de la page)
    assert all(re.search(r, n, re.I) for (n, _), r in zip(NAMES, ("sudai", "humai", "khayy", "mu.?a.?i?ql", "juhan", "bal[ei]+l", "ghazz", "do?ss?a?r", "turk", "shams"))) and all(known(n) == n for n, _ in NAMES)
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
    refresh_imams(makkah())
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
        # aucune image du Mataf : on garde le relevé précédent, l'app retombe d'elle-même sur l'estimation après 2 h
        new = merge(old, a, start, end) or {k: old[k] for k in ("now", "day") if k in old}
        if old.get("imams"):
            new["imams"] = old["imams"]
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
