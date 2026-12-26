#!/usr/bin/env python3
"""Relais YouTube -> robot anti-pub (dépôt Berdg49/podcasts-sans-pub).

Tourne sur le Mac de Bertrand toutes les 15 min (launchd). YouTube bloque les serveurs
GitHub, pas une box perso. Pour Thinkerview : si une vidéo est sortie sur YouTube
mais pas encore dans le flux audio officiel, le Mac récupère l'audio et le dépose
dans la release brouillon « relais-youtube ». Le robot le nettoie, le publie, puis efface.
Ausha refuse souvent GitHub : le Mac dépose aussi les épisodes Ausha récents
(<slug>__<sha1 du guid>.mp3), que le robot prend à la place du lien Ausha.
"""
import datetime
import email.utils
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

REPO = "Berdg49/podcasts-sans-pub"
TAG = "relais-youtube"
CHAINES_URL = "https://raw.githubusercontent.com/Berdg49/podcasts-sans-pub/main/mac/chaines.json"
AUSHA_URL = "https://raw.githubusercontent.com/Berdg49/podcasts-sans-pub/main/mac/ausha.json"
AUSHA_JOURS = 3         # épisodes Ausha sortis depuis moins de 3 jours
AUSHA_GARDE_H = 48      # un dépôt Ausha que le robot n'a pas pris en 48 h est retiré de la boîte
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
SUIVI = DOSSIER / "suivi.json"   # vidéos repérées + redépôts demandés par le contrôle du robot
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")


def log(msg):
    ligne = f"[{datetime.datetime.now():%Y-%m-%d %H:%M}] {msg}"
    print(ligne, flush=True)
    with open(DOSSIER / "journal.log", "a") as f:
        f.write(ligne + "\n")


def lire(url):
    for essai in range(3):  # au réveil du Mac, le Wi-Fi n'est pas encore prêt : on réessaie 1 min après
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()
        except urllib.error.URLError as e:
            if essai == 2 or isinstance(e, urllib.error.HTTPError):
                raise
            time.sleep(60)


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
    if ctype == "audio/mpeg":  # mono 64k, comme la sortie du robot : 2 fois plus léger, envoi 2 fois plus court
        leger = chemin.with_name("leger_" + chemin.name)
        if subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(chemin), "-ac", "1", "-b:a", "64k",
                           str(leger)]).returncode == 0 and leger.stat().st_size < chemin.stat().st_size:
            leger.replace(chemin)
    for essai in range(3):  # coupure réseau ou Mac qui s'endort : on reprend
        try:
            for a in api(f"https://api.github.com/repos/{REPO}/releases/{rel['id']}/assets?per_page=100", token):
                if a["name"] == chemin.name:  # reste d'un envoi coupé : on le retire avant de renvoyer
                    api(f"https://api.github.com/repos/{REPO}/releases/assets/{a['id']}", token, method="DELETE")
            url = f"https://uploads.github.com/repos/{REPO}/releases/{rel['id']}/assets?name={chemin.name}"
            return api(url, token, data=chemin.read_bytes(), method="POST", ctype=ctype)
        except Exception:
            if essai == 2:
                raise
            time.sleep(60)


def ytdlp(*args):
    # lang=fr : sinon YouTube traduit certains titres et on ne reconnaît plus l'épisode
    r = subprocess.run(["yt-dlp", "--extractor-args", "youtube:lang=fr", *args], capture_output=True, text=True)
    if r.returncode and not r.stdout.strip():
        raise RuntimeError(r.stderr.strip()[-200:])
    return r.stdout


def videos_rss(chaine):
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "m": "http://search.yahoo.com/mrss/"}
    yt = ET.fromstring(lire(f"https://www.youtube.com/feeds/videos.xml?channel_id={chaine}"))
    return [{"id": e.findtext("yt:videoId", "", ns), "titre": e.findtext("a:title", "", ns),
             "pub": datetime.datetime.fromisoformat(e.findtext("a:published", "", ns)),
             "description": e.findtext("m:group/m:description", "", ns) or ""} for e in yt.findall("a:entry", ns)]


def videos_page(chaine):
    """Plan B : lire la page de la chaîne quand YouTube coupe sa liste RSS (erreur 503)."""
    ids, erreurs = [], []
    for onglet in ("streams", "videos"):
        try:
            ids += ytdlp("--flat-playlist", "--playlist-end", "6", "--print", "%(id)s",
                         f"https://www.youtube.com/channel/{chaine}/{onglet}").split()
        except RuntimeError as e:  # une chaîne sans direct n'a pas d'onglet « streams »
            erreurs.append(str(e))
    if not ids:
        raise RuntimeError(" / ".join(erreurs) or "page de chaîne vide")
    sortie = []
    for vid in dict.fromkeys(ids):
        if vid in deja:
            continue
        try:
            d = json.loads(ytdlp("--skip-download", "--print",
                                 "%(.{id,title,timestamp,release_timestamp,description})j",
                                 f"https://www.youtube.com/watch?v={vid}"))
        except (RuntimeError, ValueError):
            continue  # direct annoncé mais pas commencé, ou vidéo réservée aux membres
        ts = d.get("timestamp") or d.get("release_timestamp")
        if ts:
            sortie.append({"id": vid, "titre": d.get("title") or "", "description": d.get("description") or "",
                           "pub": datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)})
    return sortie


def videos(c):
    try:
        return videos_rss(c["chaine"])
    except Exception as e:
        log(f"{c['slug']} : liste RSS YouTube en panne ({e}), je lis la page de la chaîne")
        return videos_page(c["chaine"])


def ausha(token, rel):
    """Dépose les épisodes Ausha récents que GitHub n'arrive pas à télécharger."""
    try:
        flux = json.loads(lire(AUSHA_URL))
    except Exception as e:
        log(f"liste Ausha illisible ({e})")
        return token, rel
    maintenant = datetime.datetime.now(datetime.timezone.utc)
    for p in flux:
        try:
            items = ET.fromstring(lire(p["rss"])).iter("item")
        except Exception as e:
            log(f"{p['slug']} : flux Ausha illisible ({e})")
            continue
        for it in items:
            enc = it.find("enclosure")
            if enc is None or not enc.get("url"):
                continue
            try:
                age_h = (maintenant - email.utils.parsedate_to_datetime(it.findtext("pubDate", ""))).total_seconds() / 3600
            except Exception:
                continue
            if age_h > AUSHA_JOURS * 24:
                continue
            guid = it.findtext("guid") or enc.get("url")
            nom = f"{p['slug']}__{hashlib.sha1(guid.encode()).hexdigest()[:16]}"
            if nom in deja_ausha:
                continue
            token = token or gh_token()
            rel = rel or boite(token)
            if any(a["name"] == nom + ".mp3" for a in rel.get("assets", [])):
                deja_ausha.add(nom)
                continue
            log(f"{p['slug']} (Ausha) : récupération de « {it.findtext('title', '')[:70]} »")
            with tempfile.TemporaryDirectory() as tmp:
                mp3 = pathlib.Path(tmp) / (nom + ".mp3")
                subprocess.run(["curl", "-sSfL", "--retry", "3", "--max-time", "1800", "-o", str(mp3),
                                enc.get("url")], check=True)
                deposer(token, rel, mp3, "audio/mpeg")
                taille = mp3.stat().st_size // 1_000_000
            deja_ausha.add(nom)
            DEJA.write_text("\n".join(sorted(deja | deja_ausha)))
            log(f"{p['slug']} (Ausha) : déposé ({taille} Mo)")
    # ménage : un dépôt Ausha jamais pris par le robot (épisode déjà nettoyé autrement) ne reste pas
    if rel:
        slugs = tuple(p["slug"] + "__" for p in flux)
        for a in api(f"https://api.github.com/repos/{REPO}/releases/{rel['id']}/assets?per_page=100", token):
            cree = datetime.datetime.fromisoformat(a["created_at"].replace("Z", "+00:00"))
            if a["name"].startswith(slugs) and (maintenant - cree).total_seconds() > AUSHA_GARDE_H * 3600:
                api(f"https://api.github.com/repos/{REPO}/releases/assets/{a['id']}", token, method="DELETE")
                log(f"ménage : {a['name']} retiré de la boîte (pas pris en {AUSHA_GARDE_H} h)")
    return token, rel


deja: set = set()
deja_ausha: set = set()
suivi: dict = {"videos": [], "redeposes": [], "envoye": 0}


def lire_controle(token, rel):
    """Le robot dit ce qui manque dans les flux : on oublie l'avoir déposé, pour le redéposer (une seule fois)."""
    a = next((x for x in rel.get("assets", []) if x["name"] == "controle.json"), None)
    if not a:
        return
    req = urllib.request.Request(a["url"], headers={"Accept": "application/octet-stream"})
    req.add_unredirected_header("Authorization", f"Bearer {token}")  # le jeton ne suit pas la redirection
    dedans = {x["name"].rsplit(".", 1)[0].split("__")[-1] for x in rel["assets"]}
    for nom in json.loads(urllib.request.urlopen(req, timeout=60).read()).get("redeposer", []):
        if nom in suivi["redeposes"] or nom.split("__")[-1] in dedans or nom not in deja | deja_ausha:
            continue
        suivi["redeposes"] = (suivi["redeposes"] + [nom])[-300:]
        deja.discard(nom)
        deja_ausha.discard(nom)
        log(f"contrôle : {nom} manque dans le flux, je le redépose")


def envoyer_etat(token, rel, erreurs):
    """Dit au robot ce que le Mac a vu sur YouTube, au plus toutes les 3 h (ou s'il y a du nouveau)."""
    empreinte = json.dumps([suivi["videos"], erreurs], sort_keys=True)
    if empreinte == suivi.get("empreinte") and time.time() - suivi["envoye"] < 3 * 3600:
        return
    with tempfile.TemporaryDirectory() as tmp:
        f = pathlib.Path(tmp) / "etat-mac.json"
        f.write_text(json.dumps({"vu_le": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                 "videos": suivi["videos"], "erreurs": erreurs}, ensure_ascii=False))
        deposer(token, rel, f, "application/json")
    suivi.update(empreinte=empreinte, envoye=time.time())


def main():
    tout = set(DEJA.read_text().split()) if DEJA.exists() else set()
    deja.update(x for x in tout if "__" not in x)
    deja_ausha.update(x for x in tout if "__" in x)
    if SUIVI.exists():
        suivi.update(json.loads(SUIVI.read_text()))
    try:
        t = gh_token()
        lire_controle(t, boite(t))
    except Exception as e:
        log(f"contrôle du robot illisible ({e}), on continue")
    maintenant = datetime.datetime.now(datetime.timezone.utc)
    token = rel = None
    echec = False
    try:  # la liste des chaînes vit dans le dépôt : ajouter une chaîne ne demande rien sur le Mac
        chaines = json.loads(lire(CHAINES_URL))
    except Exception as e:
        log(f"liste des chaînes illisible ({e}), liste de secours")
        chaines = CHAINES
    for c in chaines:
        jours_max = c.get("jours_max", JOURS_MAX)
        attente_h = c.get("attente_h", ATTENTE_H)
        duree_min = c.get("duree_min_min", DUREE_MIN // 60) * 60
        try:  # une chaîne en panne ne bloque pas les autres
            liste = videos(c)
        except Exception as e:
            log(f"ERREUR : {c['slug']} : aucune liste de vidéos ({e})")
            echec = True
            continue
        try:
            audio = [i.findtext("title", "") for i in ET.fromstring(lire(c["flux_audio"])).iter("item")] \
                if c.get("flux_audio") else []
        except Exception as e:
            log(f"{c['slug']} : flux audio illisible ({e}), on continue")
            audio = []
        for v in liste:
            vid, titre, pub = v["id"], v["titre"], v["pub"]
            age_h = (maintenant - pub).total_seconds() / 3600
            if age_h > jours_max * 24:
                deja.add(vid)  # trop vieux : ne plus jamais le regarder
                continue
            if vid in deja or age_h < attente_h:
                continue
            if any(meme_episode(titre, t) for t in audio):
                deja.add(vid)
                continue
            info = subprocess.run(["yt-dlp", "--print", "%(duration)s|%(live_status)s", "--skip-download",
                                   f"https://www.youtube.com/watch?v={vid}"], capture_output=True, text=True)
            duree, _, statut = info.stdout.strip().partition("|")
            if info.returncode or statut in ("is_live", "is_upcoming", "post_live"):
                log(f"{c['slug']} : {titre[:60]} pas encore prêt ({statut or info.stderr.strip()[-120:]})")
                continue
            if float(duree or 0) < duree_min:
                deja.add(vid)
                continue
            piste = []
            if c.get("piste"):  # ex. « fr » : on veut la piste doublée, jamais l'audio d'origine
                piste = ["-f", f"ba[language^={c['piste']}]"]
                r = subprocess.run(["yt-dlp", "--extractor-args", f"youtube:lang={c['piste']}", *piste, "--print",
                                    "%(title)s", "--skip-download", f"https://www.youtube.com/watch?v={vid}"],
                                   capture_output=True, text=True)
                if r.returncode:  # le doublage arrive parfois quelques heures après la vidéo : on repasse
                    log(f"{c['slug']} : {titre[:60]} : piste {c['piste']} pas encore là ({r.stderr.strip()[-120:]})")
                    continue
                titre = r.stdout.strip() or titre
            if not any(x["id"] == vid for x in suivi["videos"]):
                suivi["videos"] = (suivi["videos"] + [{"slug": c["slug"], "id": vid, "titre": titre,
                                                       "date": email.utils.format_datetime(pub)}])[-40:]
            log(f"{c['slug']} : récupération de « {titre[:70]} »")
            with tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp) / f"{c['slug']}__{vid}"
                subprocess.run(["yt-dlp", "-q", *piste, "-x", "--audio-format", "mp3", "--audio-quality", "5",
                                "-o", str(base) + ".%(ext)s", f"https://www.youtube.com/watch?v={vid}"], check=True)
                mp3 = base.with_suffix(".mp3")
                meta = base.with_suffix(".json")
                meta.write_text(json.dumps({
                    "id": vid, "titre": titre, "date": email.utils.format_datetime(pub),
                    "description": v["description"][:4000],
                    "image": f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg"}, ensure_ascii=False))
                token = token or gh_token()
                rel = rel or boite(token)
                deposer(token, rel, mp3, "audio/mpeg")
                deposer(token, rel, meta, "application/json")  # en dernier : le robot attend les deux
                taille = mp3.stat().st_size // 1_000_000
            deja.add(vid)
            DEJA.write_text("\n".join(sorted(deja | deja_ausha)))
            log(f"{c['slug']} : déposé ({taille} Mo)")
    DEJA.write_text("\n".join(sorted(deja | deja_ausha)))
    if echec:
        raise RuntimeError("au moins une chaîne n'a pas pu être lue")


if __name__ == "__main__":
    # le Mac ne s'endort pas pendant un envoi (seulement le temps du script)
    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    erreurs = []
    for etape in (main, lambda: ausha(None, None)):  # une panne YouTube ne bloque pas Ausha, et inversement
        try:
            etape()
        except Exception as exc:
            log(f"ERREUR : {exc}")
            erreurs.append(str(exc)[:200])
    try:
        t = gh_token()
        envoyer_etat(t, boite(t), erreurs)
    except Exception as exc:
        log(f"état non envoyé ({exc})")
    SUIVI.write_text(json.dumps(suivi, ensure_ascii=False))
    sys.exit(1 if erreurs else 0)
