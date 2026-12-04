#!/usr/bin/env python3
"""Relais YouTube -> robot anti-pub (dépôt Berdg49/podcasts-sans-pub).

Tourne sur le Mac de Bertrand chaque heure (launchd). YouTube bloque les serveurs
GitHub, pas une box perso. Pour Thinkerview : si une vidéo est sortie sur YouTube
mais pas encore dans le flux audio officiel, le Mac récupère l'audio et le dépose
dans la release brouillon « relais-youtube ». Le robot le nettoie, le publie, puis efface.
"""
import datetime
import email.utils
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

REPO = "Berdg49/podcasts-sans-pub"
TAG = "relais-youtube"
CHAINES_URL = "https://raw.githubusercontent.com/Berdg49/podcasts-sans-pub/main/mac/chaines.json"
CHAINES = [  # secours si la liste en ligne est illisible
    {"slug": "thinkerview", "chaine": "UCQgWpmt02UtJkyO32HGUASQ",
     "flux_audio": "https://www.thinkerview.com/feed/podcast/"},
]
JOURS_MAX = 10          # on ne remonte pas plus loin
ATTENTE_H = 3           # on laisse 3 h au flux audio pour publier lui-même
DUREE_MIN = 30 * 60     # on ignore extraits et shorts
DOSSIER = pathlib.Path.home() / ".relais-youtube"
DOSSIER.mkdir(exist_ok=True)
DEJA = DOSSIER / "deja.txt"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")


def log(msg):
    ligne = f"[{datetime.datetime.now():%Y-%m-%d %H:%M}] {msg}"
    print(ligne, flush=True)
    with open(DOSSIER / "journal.log", "a") as f:
        f.write(ligne + "\n")


def lire(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()


def mots(titre):
    t = unicodedata.normalize("NFKD", titre.lower()).encode("ascii", "ignore").decode()
    return {w for w in re.split(r"[^a-z0-9]+", t) if len(w) >= 4 and w not in {"direct", "live", "thinkerview"}}


def meme_episode(a, b):
    x, y = mots(a), mots(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.7


def gh_token():
    return subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()


def api(url, token, data=None, method=None, ctype="application/json"):
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "Content-Type": ctype})
    return json.loads(urllib.request.urlopen(req, timeout=1800).read() or b"{}")


def boite(token):
    for r in api(f"https://api.github.com/repos/{REPO}/releases?per_page=50", token):
        if r.get("tag_name") == TAG:
            return r
    return api(f"https://api.github.com/repos/{REPO}/releases", token, method="POST", data=json.dumps({
        "tag_name": TAG, "name": "Boîte relais YouTube (brouillon privé, vidée par le robot)", "draft": True,
        "body": "Le Mac dépose ici l'audio YouTube quand le flux audio est en retard."}).encode())


def deposer(token, rel, chemin, ctype):
    url = f"https://uploads.github.com/repos/{REPO}/releases/{rel['id']}/assets?name={chemin.name}"
    api(url, token, data=chemin.read_bytes(), method="POST", ctype=ctype)


def main():
    deja = set(DEJA.read_text().split()) if DEJA.exists() else set()
    maintenant = datetime.datetime.now(datetime.timezone.utc)
    token = rel = None
    try:  # la liste des chaînes vit dans le dépôt : ajouter une chaîne ne demande rien sur le Mac
        chaines = json.loads(lire(CHAINES_URL))
    except Exception as e:
        log(f"liste des chaînes illisible ({e}), liste de secours")
        chaines = CHAINES
    for c in chaines:
        jours_max = c.get("jours_max", JOURS_MAX)
        attente_h = c.get("attente_h", ATTENTE_H)
        duree_min = c.get("duree_min_min", DUREE_MIN // 60) * 60
        ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
              "m": "http://search.yahoo.com/mrss/"}
        yt = ET.fromstring(lire(f"https://www.youtube.com/feeds/videos.xml?channel_id={c['chaine']}"))
        try:
            audio = [i.findtext("title", "") for i in ET.fromstring(lire(c["flux_audio"])).iter("item")] \
                if c.get("flux_audio") else []
        except Exception as e:
            log(f"{c['slug']} : flux audio illisible ({e}), on continue")
            audio = []
        for e in yt.findall("a:entry", ns):
            vid = e.findtext("yt:videoId", "", ns)
            titre = e.findtext("a:title", "", ns)
            pub = datetime.datetime.fromisoformat(e.findtext("a:published", "", ns))
            age_h = (maintenant - pub).total_seconds() / 3600
            if vid in deja or age_h > jours_max * 24 or age_h < attente_h:
                continue
            if any(meme_episode(titre, t) for t in audio):
                deja.add(vid)
                continue
            info = subprocess.run(["yt-dlp", "--print", "%(duration)s|%(live_status)s", "--skip-download",
                                   f"https://www.youtube.com/watch?v={vid}"], capture_output=True, text=True)
            duree, _, statut = info.stdout.strip().partition("|")
            if info.returncode or statut in ("is_live", "is_upcoming"):
                log(f"{c['slug']} : {titre[:60]} pas encore prêt ({statut or info.stderr.strip()[-120:]})")
                continue
            if float(duree or 0) < duree_min:
                deja.add(vid)
                continue
            log(f"{c['slug']} : récupération de « {titre[:70]} »")
            with tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp) / f"{c['slug']}__{vid}"
                subprocess.run(["yt-dlp", "-q", "-x", "--audio-format", "mp3", "--audio-quality", "5",
                                "-o", str(base) + ".%(ext)s", f"https://www.youtube.com/watch?v={vid}"], check=True)
                mp3 = base.with_suffix(".mp3")
                meta = base.with_suffix(".json")
                meta.write_text(json.dumps({
                    "id": vid, "titre": titre, "date": email.utils.format_datetime(pub),
                    "description": (e.findtext("m:group/m:description", "", ns) or "")[:4000],
                    "image": f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"}, ensure_ascii=False))
                token = token or gh_token()
                rel = rel or boite(token)
                deposer(token, rel, mp3, "audio/mpeg")
                deposer(token, rel, meta, "application/json")  # en dernier : le robot attend les deux
                taille = mp3.stat().st_size // 1_000_000
            deja.add(vid)
            DEJA.write_text("\n".join(sorted(deja)))
            log(f"{c['slug']} : déposé ({taille} Mo)")
    DEJA.write_text("\n".join(sorted(deja)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"ERREUR : {exc}")
        sys.exit(1)
