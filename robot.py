"""Robot anti-pub : toutes les 15 min, nettoie les nouveaux épisodes et publie des flux privés.

Étapes par épisode :
  1. télécharger l'audio (flux RSS ou YouTube)
  2. transcrire avec horodatage (Groq, rapide ; sinon faster-whisper, gratuit mais lent)
  3. demander à Claude où sont les pubs et les sponsors
  4. couper ces passages (ffmpeg)
  5. déposer le MP3 propre et le flux RSS privé sur Cloudflare R2
"""
from __future__ import annotations

import email.utils
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import requests
import yaml
from anthropic import Anthropic

ROOT = Path(__file__).parent
CONFIG = yaml.safe_load((ROOT / "podcasts.yaml").read_text(encoding="utf-8"))
REG = CONFIG["reglages"]

BUCKET = os.environ["R2_BUCKET"]
PUBLIC_BASE = os.environ["R2_PUBLIC_URL"].rstrip("/")  # ex. https://pub-xxxx.r2.dev
SECRET = os.environ["FEED_SECRET"]  # mot secret dans les adresses : personne ne devine tes flux

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
    aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
    region_name="auto",
)
claude = Anthropic()
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"}
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
VERSION = 4  # monter ce chiffre pour faire re-nettoyer les épisodes déjà traités


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def slug(text: str) -> str:
    text = text.lower()
    for a, b in {"à": "a", "â": "a", "é": "e", "è": "e", "ê": "e", "ë": "e", "î": "i",
                 "ï": "i", "ô": "o", "ù": "u", "û": "u", "ç": "c", "'": "-"}.items():
        text = text.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


# ---------- mémoire du robot (ce qui est déjà traité), stockée sur R2 ----------

def r2_key(*parts: str) -> str:
    return "/".join([SECRET, *parts])


def load_state() -> dict:
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=r2_key("state.json"))
        return json.loads(obj["Body"].read())
    except s3.exceptions.NoSuchKey:
        return {}


def save_state(state: dict) -> None:
    s3.put_object(Bucket=BUCKET, Key=r2_key("state.json"),
                  Body=json.dumps(state, ensure_ascii=False, indent=1).encode(),
                  ContentType="application/json")


# ---------- trouver les épisodes ----------

def find_rss(show: dict, state: dict) -> str:
    if show.get("rss"):
        return show["rss"]
    cache = state.setdefault("_flux_trouves", {})
    if show["nom"] in cache:
        return cache[show["nom"]]
    r = requests.get("https://itunes.apple.com/search", timeout=30, params={
        "term": show.get("cherche", show["nom"]), "media": "podcast", "country": "FR", "limit": 5})
    results = [x for x in r.json().get("results", []) if x.get("feedUrl")]
    if not results:
        raise RuntimeError(f"aucun flux trouvé pour {show['nom']}")
    best = results[0]
    log(f"  flux trouvé : {best['collectionName']} -> {best['feedUrl']}  [à vérifier]")
    cache[show["nom"]] = best["feedUrl"]
    return best["feedUrl"]


def episodes_from_rss(url: str) -> tuple[dict, list[dict]]:
    root = ET.fromstring(requests.get(url, headers=UA, timeout=60).content)
    ch = root.find("channel")
    img = ch.find(f"{ITUNES}image")
    meta = {
        "titre": ch.findtext("title", ""),
        "description": ch.findtext("description", ""),
        "image": img.get("href") if img is not None else (ch.findtext("image/url") or ""),
    }
    eps = []
    for it in ch.findall("item"):
        enc = it.find("enclosure")
        if enc is None or not enc.get("url"):
            continue
        eps.append({
            "id": it.findtext("guid") or enc.get("url"),
            "titre": it.findtext("title", "Sans titre"),
            "description": it.findtext("description", ""),
            "date": it.findtext("pubDate", ""),
            "audio": enc.get("url"),
            "image": (it.find(f"{ITUNES}image").get("href", "") if it.find(f"{ITUNES}image") is not None else ""),
            "source": "rss",
        })
    return meta, eps  # le plus récent en premier, comme dans tous les flux


def episodes_from_youtube(url: str, n: int) -> tuple[dict, list[dict]]:
    out = subprocess.run(
        ["yt-dlp", "--flat-playlist", "-J", "--playlist-end", str(n), url],
        capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    meta = {"titre": data.get("channel") or data.get("title", "YouTube"),
            "description": "Version audio sans pub de la chaîne YouTube",
            "image": (data.get("thumbnails") or [{}])[-1].get("url", "")}
    eps = [{"id": e["id"], "titre": e.get("title", ""), "description": e.get("description") or "",
            "date": email.utils.formatdate(time.time()), "audio": f"https://www.youtube.com/watch?v={e['id']}",
            "source": "youtube"} for e in data.get("entries", []) if e.get("id")]
    return meta, eps


# ---------- relais YouTube : audio déposé par le Mac dans une « release » brouillon (privée) ----------

GH_REPO = os.environ.get("GITHUB_REPOSITORY", "Berdg49/podcasts-sans-pub")
GH = {"Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}",
      "Accept": "application/vnd.github+json"}
RELAIS_TAG = "relais-youtube"
LOCK = threading.RLock()


_RELEASE: dict = {}


def relais_release() -> dict | None:
    """Lue une seule fois par passage (30 podcasts la consultent)."""
    with LOCK:
        if "r" not in _RELEASE:
            _RELEASE["r"] = _relais_release()
        return _RELEASE["r"]


def _relais_release() -> dict | None:
    r = requests.get(f"https://api.github.com/repos/{GH_REPO}/releases?per_page=50", headers=GH, timeout=30)
    r.raise_for_status()
    return next((x for x in r.json() if x.get("tag_name") == RELAIS_TAG), None)


def episodes_from_relais(show_slug: str) -> list[dict]:
    """Épisodes déposés par le Mac : <slug>__<id>.mp3 + <slug>__<id>.json (titre, date, image)."""
    rel = relais_release()
    if not rel:
        return []
    assets = {a["name"]: a for a in rel.get("assets", [])}
    eps = []
    for n, a in assets.items():
        if not (n.startswith(show_slug + "__") and n.endswith(".json")):
            continue
        mp3 = assets.get(n[:-5] + ".mp3")
        if not mp3:
            continue
        info = requests.get(a["url"], headers={**GH, "Accept": "application/octet-stream"}, timeout=60).json()
        eps.append({"id": "yt:" + info["id"], "titre": info["titre"], "description": info.get("description", ""),
                    "date": info["date"], "audio": mp3["url"], "image": info.get("image", ""),
                    "source": "relais", "sans_pub": info.get("sans_pub", False), "assets": [a["id"], mp3["id"]]})
    return eps


def relais_delete(ep: dict) -> None:
    for aid in ep.get("assets", []):
        requests.delete(f"https://api.github.com/repos/{GH_REPO}/releases/assets/{aid}", headers=GH, timeout=30)


def brancher_relais(show_slug: str, eps: list[dict]) -> None:
    """Hébergeur qui refuse GitHub : si le Mac a déposé <slug>__<sha1 de l'id>.mp3, on prend ce fichier."""
    rel = relais_release()
    assets = {a["name"]: a for a in (rel or {}).get("assets", []) if a.get("state") == "uploaded"}
    for e in eps:
        a = assets.get(f"{show_slug}__{hashlib.sha1(e['id'].encode()).hexdigest()[:16]}.mp3")
        if a:
            e.update(audio=a["url"], source="relais", assets=[a["id"]])


def mots(titre: str) -> set[str]:
    t = slug(titre)
    return {w for w in t.split("-") if len(w) >= 4 and w not in {"direct", "live", "thinkerview"}}


def meme_episode(a: str, b: str) -> bool:
    """Même interview, titre YouTube et titre audio rédigés différemment."""
    x, y = mots(a), mots(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.7


def date_ts(d: str) -> float:
    for f in (email.utils.parsedate_to_datetime, datetime.fromisoformat):
        try:
            return f(d).timestamp()
        except Exception:
            pass
    return 0.0


def recent(date: str, show: dict) -> bool:
    """Assez récent pour rester écoutable même si le podcast en a sorti 5 autres depuis."""
    jours = min(show.get("garder_jours", REG.get("garder_jours", 0)), JOURS["max"])
    return time.time() - date_ts(date) < jours * 86400


JOURS = {"max": 14}


def frein_stockage(state: dict, sante: dict) -> float:
    """R2 est gratuit jusqu'à 10 Go : près de la limite, on garde moins de jours (jamais sous 4).
    Le minimum de N épisodes par podcast reste toujours en place."""
    octets = sum(i["taille"] for k, v in state.items() if not k.startswith("_") for i in v.get("items", []))
    jours = sante.get("jours_max", 14)
    if octets > 9.0e9:
        jours = max(4, jours - 1)  # un jour de moins à chaque passage, jusqu'à repasser dessous
    elif octets < 7.5e9:
        jours = min(14, jours + 1)
    if jours != sante.get("jours_max", 14):
        log(f"Stockage {octets / 1e9:.1f} Go : je garde {jours} jours")
    sante["jours_max"] = JOURS["max"] = jours
    return octets


# ---------- traitement d'un épisode ----------

def download(ep: dict, folder: Path) -> Path:
    if ep["source"] == "relais":
        path = folder / "brut.mp3"
        with requests.get(ep["audio"], headers={**GH, "Accept": "application/octet-stream"},
                          stream=True, timeout=300) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        return path
    if ep["source"] == "youtube":
        subprocess.run(["yt-dlp", "-x", "--audio-format", "mp3", "-o", str(folder / "brut.%(ext)s"),
                        ep["audio"]], check=True)
        return folder / "brut.mp3"
    path = folder / "brut.audio"
    with requests.get(ep["audio"], headers=UA, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return path


GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def transcribe(path: Path, reprise: str = "") -> list[tuple[float, float, str]]:
    """Transforme le son en texte horodaté. Ce texte sert UNIQUEMENT à repérer les pubs :
    tu écoutes toujours le vrai son d'origine, juste découpé.
    Groq d'abord (rapide). Quota gratuit épuisé : Whisper tourne sur la machine GitHub (lent, sans limite)."""
    return transcribe_fast(path, reprise)


_WHISPER: dict = {}
WHISPER_LOCK = threading.Lock()  # un seul à la fois : il prend déjà tous les cœurs
DEBUT = time.time()


def whisper_local(f: Path) -> list[dict]:
    import numpy as np  # installé avec faster-whisper
    with WHISPER_LOCK:
        if time.time() - DEBUT > REG.get("secours_minutes", 45) * 60:
            raise QuotaEpuise("quota Groq épuisé, suite au prochain passage")  # laisse passer les nouvelles sorties
        if not _WHISPER:
            from faster_whisper import BatchedInferencePipeline, WhisperModel
            modele = WhisperModel(REG["modele_whisper"], device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
            _WHISPER["m"] = BatchedInferencePipeline(model=modele)
        t0 = time.time()
        # décodé par ffmpeg : le décodeur interne (PyAV) casse selon les versions
        pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(f), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                             capture_output=True, check=True).stdout
        son = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        segs, info = _WHISPER["m"].transcribe(son, batch_size=8, beam_size=1, vad_filter=True, without_timestamps=False)
        out = [{"start": s.start, "end": s.end, "text": s.text} for s in segs]
        log(f"  secours local : {info.duration / 60:.0f} min transcrites en {(time.time() - t0) / 60:.1f} min")
        return out


GROQ_MODELES = [REG.get("modele_transcription", "whisper-large-v3-turbo"), "whisper-large-v3"]
GROQ_EPUISE: dict[str, float] = {}  # modèle -> heure à laquelle son quota gratuit revient


def groq(f: Path) -> list[dict]:
    """Un morceau -> texte. Chaque modèle a son propre quota gratuit : quand l'un est épuisé, on passe à l'autre."""
    raison = ""
    for essai in range(6):
        modele = next((m for m in GROQ_MODELES if GROQ_EPUISE.get(m, 0) < time.time()), None)
        if not modele:
            break
        r = requests.post(GROQ_URL, timeout=300,
                          headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
                          files={"file": (f.name, f.read_bytes(), "audio/mpeg")},
                          data={"model": modele, "response_format": "verbose_json"})  # langue détectée seule
        if r.status_code == 413:  # morceau refusé par Groq : la machine GitHub s'en charge, l'épisode n'est pas bloqué
            log(f"  Groq {modele} refuse le morceau ({f.stat().st_size / 1e6:.0f} Mo) : {r.text[:300]}")
            raise QuotaEpuise("morceau trop gros pour Groq")
        if r.status_code != 429:
            r.raise_for_status()
            return r.json().get("segments", [])
        raison = re.sub(r"organization `[^`]*`", "", r.text)[:300]
        try:
            attente = float(r.headers.get("retry-after", 30))
        except ValueError:
            attente = 30
        if attente <= 60:  # trop de demandes d'un coup : on patiente
            time.sleep(attente + 1)
        else:
            log(f"  quota Groq {modele} épuisé pour {attente / 60:.0f} min : {raison}")
            GROQ_EPUISE[modele] = time.time() + attente
    raise QuotaEpuise(f"quota Groq épuisé : {raison}")


def morceau_en_texte(f: Path) -> list[dict]:
    if os.environ.get("GROQ_API_KEY"):
        try:
            return groq(f)
        except QuotaEpuise:
            pass
    return whisper_local(f)


class QuotaEpuise(RuntimeError):
    """Pas une vraie panne : l'épisode attend simplement le retour du quota gratuit."""


MORCEAU_S = 1200  # 20 min : à 45 min, Groq répond souvent « 413 trop gros » et l'épisode ne passe jamais


def transcribe_fast(path: Path, reprise: str = "") -> list[tuple[float, float, str]]:
    """Transcription rapide (Groq) : ~1 min pour 2 h d'audio. Découpe en morceaux de 20 min
    pour rester sous la limite de taille des fichiers. « reprise » : fichier R2 où garder les morceaux
    déjà transcrits si le quota s'épuise au milieu, pour ne pas les repayer au passage suivant."""
    tmp = path.parent / "morceaux"
    tmp.mkdir(exist_ok=True)
    chunk = MORCEAU_S
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
                    "-b:a", "32k", "-f", "segment", "-segment_time", str(chunk), str(tmp / "m%03d.mp3")], check=True)
    faits: list = []
    if reprise:
        try:
            faits = json.loads(s3.get_object(Bucket=BUCKET, Key=reprise)["Body"].read())
        except Exception:
            faits = []
    for i, f in enumerate(sorted(tmp.glob("m*.mp3"))):
        if i < len(faits):
            continue
        try:  # jamais de bout non transcrit en silence : des pubs resteraient dans l'épisode
            faits.append([(i * chunk + s["start"], i * chunk + s["end"], s["text"].strip())
                          for s in morceau_en_texte(f)])
        except QuotaEpuise:
            if reprise and faits:
                s3.put_object(Bucket=BUCKET, Key=reprise, Body=json.dumps(faits, ensure_ascii=False).encode(),
                              ContentType="application/json")
            raise
    return [tuple(s) for morceau in faits for s in morceau]


PROMPT = """Tu es un monteur radio. Voici la transcription horodatée d'un épisode du podcast « {show} ».
Ton travail : trouver TOUT ce qui n'est pas le contenu de l'émission, pour que l'auditeur n'entende AUCUNE pub.

À couper, sans exception :
- les pubs insérées par l'hébergeur (voix, ton ou sujet qui change d'un coup, souvent en tout début,
  au milieu et à la fin ; « ce podcast vous est proposé par », jingles d'annonceurs)
- les sponsors lus par l'animateur, même glissés dans la conversation (« merci à X », « X, c'est… »,
  « rendez-vous sur », « avec le code », offres, réductions, liens)
- l'autopromo commerciale : newsletter, formation, offre payante, autre podcast du même label,
  « abonnez-vous », « laissez 5 étoiles », appels aux dons
Coupe du premier mot de la pub jusqu'au retour franc au contenu ; mieux vaut couper 2 secondes de trop
que laisser une pub. Une même émission peut contenir 5 à 15 passages de ce type.

À garder : la conversation, l'intro qui présente l'invité, la conclusion.
NE COUPE JAMAIS l'interview elle-même : si l'invité parle de SA propre entreprise, de son livre ou de
son produit pendant l'échange, c'est du contenu, pas une pub. Ne coupe que les annonces adressées à
l'auditeur (codes, offres, liens, « rendez-vous sur »), lues hors de la conversation.

Indice précieux : voici la description officielle de l'épisode. Les marques citées comme sponsors,
partenaires, codes promo ou « merci à » y sont presque toujours lues à l'antenne : cherche chacune
d'elles dans la transcription (orthographe approximative possible) et coupe chaque passage où elle est vantée.
Description :
{desc}

Réponds uniquement en JSON : {{"pubs": [{{"debut": secondes, "fin": secondes, "resume": "3 mots"}}]}}

Transcription :
{text}"""


def demander_claude(prompt: str) -> str:
    """Avec CLAUDE_CODE_OAUTH_TOKEN : passe par Claude Code et ton abonnement (0 € en plus).
    Sinon : clé API Anthropic (payante, facturée à part)."""
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # jamais la clé payante
        r = subprocess.run(["claude", "-p", "--model", REG.get("modele_abonnement", "sonnet"),
                            "--output-format", "text", "--max-turns", "1"],
                           input=prompt, capture_output=True, text=True, timeout=900, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"Claude (abonnement) : {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout
    msg = claude.messages.create(model=REG["modele_claude"], max_tokens=8000,
                                 messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def find_ads(show: str, segs: list[tuple[float, float, str]], desc: str = "", max_s: int = 360) -> list[dict]:
    text = "\n".join(f"[{a:.0f}-{b:.0f}] {t}" for a, b, t in segs)
    prompt = PROMPT.format(show=show, text=text, desc=re.sub(r"<[^>]+>", " ", html.unescape(desc))[:6000])
    for attempt in range(2):  # une réponse illisible : on redemande une fois
        raw = demander_claude(prompt)
        try:  # lit le premier objet JSON, même s'il y a du texte après
            data, _ = json.JSONDecoder().raw_decode(raw[raw.index("{"):])
            ads = data.get("pubs", [])
            break
        except ValueError:
            if attempt:
                raise RuntimeError("réponse de Claude illisible")
    # garde-fou : on ignore toute "pub" de plus de 6 minutes (sûrement une erreur), sauf réglage « pub_max_min »
    trop = [a for a in ads if float(a["fin"]) - float(a["debut"]) > max_s]
    for a in trop:
        log(f"  pub ignorée, trop longue ({show}) : {float(a['debut']):.0f}-{float(a['fin']):.0f} s, {a.get('resume')}")
    return [a for a in ads if 0 <= float(a["debut"]) < float(a["fin"]) and a not in trop]


def cut(src: Path, ads: list[dict], dst: Path, vitesse: float = 1) -> float:
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(src)], capture_output=True, text=True).stdout)
    keep, cursor = [], 0.0
    for a in sorted(ads, key=lambda x: float(x["debut"])):
        s, e = float(a["debut"]), float(a["fin"])
        if s > cursor:
            keep.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < dur:
        keep.append((cursor, dur))
    sel = "+".join(f"between(t,{s:.2f},{e:.2f})" for s, e in keep) or "1"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
                    "-af", f"aselect='{sel}',asetpts=N/SR/TB" + (f",atempo={vitesse}" if vitesse != 1 else ""),
                    "-ac", "1", "-b:a", "64k", str(dst)], check=True)
    return sum(e - s for s, e in keep) / vitesse


def ralentir(jobs: list[dict], state: dict) -> None:
    """« vitesse » dans podcasts.yaml : les épisodes déjà en ligne sont remis au bon débit, une seule fois.
    Même adresse : un épisode dans la file d'écoute reste lisible."""
    def un(tache: tuple[dict, dict]) -> str:
        job, item = tache
        cible = job["show"].get("vitesse", 1)
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "avant.mp3", Path(tmp) / "apres.mp3"
            # vitesse notée aussi sur le fichier : un passage coupé au milieu ne ralentit jamais deux fois
            faite = s3.head_object(Bucket=BUCKET, Key=item["cle"]).get("Metadata", {}).get("vitesse")
            actuelle = float(faite or item.get("vitesse", 1))
            s3.download_file(BUCKET, item["cle"], str(src))
            if actuelle == cible:
                out, duree = src, cut(src, [], out)
            else:
                duree = cut(src, [], out, round(cible / actuelle, 4))
                s3.upload_file(str(out), BUCKET, item["cle"],
                               ExtraArgs={"ContentType": "audio/mpeg", "Metadata": {"vitesse": str(cible)}})
            with LOCK:  # taille et durée notées aussitôt : sinon le contrôle croirait l'audio abîmé
                item.update(vitesse=cible, taille=out.stat().st_size, duree=duree)
                save_state(state)
        return f"  vitesse {cible} : {item['titre'][:60]}"

    a_faire = [(j, i) for j in jobs if j["ok"] for i in j["st"]["items"]
               if i.get("vitesse", 1) != j["show"].get("vitesse", 1)]
    with ThreadPoolExecutor(4) as pool:
        for t, f in [(t, pool.submit(un, t)) for t in a_faire]:
            try:
                log(f.result())
            except Exception as e:  # on réessaie au passage suivant
                log(f"  ERREUR vitesse ({t[1]['titre'][:60]}) : {e}")


# ---------- titres anglais traduits en français ----------

PROMPT_TITRES = """Traduis en français ces titres d'épisodes de podcast, pour un auditeur français.
- Français naturel et vivant, comme un titre de podcast français. Jamais de mot à mot ni de québécois.
- Garde les noms de personnes, de marques et de produits, les numéros (#507) et les séparateurs « | ».
- Garde les mots anglais que les Français de la tech emploient vraiment (startup, IA pour AI, scaling…).
- Majuscule au premier mot et aux noms propres seulement, pas à chaque mot.
- « [SNIPPET] » devient « [EXTRAIT] ». N'ajoute aucune information.
- Un titre déjà en français : rends-le à l'identique.
Réponds uniquement en JSON : {{"titres": ["...", ...]}}, autant de titres que reçus, dans le même ordre.

Titres :
{titres}"""


def traduire_titres(show: dict, items: list[dict]) -> None:
    """Podcasts « titres_fr: true » : ajoute titre_fr. Le titre d'origine reste la référence anti-doublon.
    Si ça rate, le titre anglais reste affiché et on réessaie au passage suivant."""
    if not show.get("titres_fr"):
        return
    a_faire = [i for i in items if not i.get("titre_fr")]
    if not a_faire:
        return
    try:
        raw = demander_claude(PROMPT_TITRES.format(titres=json.dumps([i["titre"] for i in a_faire], ensure_ascii=False)))
        titres = json.JSONDecoder().raw_decode(raw[raw.index("{"):])[0]["titres"]
        if len(titres) != len(a_faire) or not all(isinstance(t, str) and t.strip() for t in titres):
            raise ValueError("nombre de titres différent")
    except Exception as e:
        log(f"  titres non traduits ({show['nom']}) : {e}")
        return
    for i, t in zip(a_faire, titres):
        i["titre_fr"] = t.strip()
        log(f"  titre : {i['titre'][:70]} => {i['titre_fr'][:90]}")


# ---------- flux RSS privé ----------

def write_feed(show_slug: str, meta: dict, items: list[dict]) -> None:
    esc = html.escape
    # titre traduit mais audio en anglais : on le dit dans le titre, sinon on croit l'épisode en français
    anglais = any(p.get("audio_anglais") and slug(p["nom"]) == show_slug for p in CONFIG["podcasts"])
    body = "".join(f"""
  <item>
    <title>{'[EN] ' if anglais and not i['guid'].startswith('yt:') else ''}{esc(i.get('titre_fr') or i['titre'])}</title>
    <description>{esc(i['description'][:4000])}</description>
    <guid isPermaLink="false">{esc(i['guid'])}</guid>
    <pubDate>{esc(i['date'])}</pubDate>
    <enclosure url="{esc(i['url'])}" length="{i['taille']}" type="audio/mpeg"/>
    <itunes:duration>{int(i['duree'])}</itunes:duration>
    <itunes:image href="{esc(i.get('image') or meta['image'])}"/>
  </item>""" for i in items)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel>
  <title>{esc(meta['titre'])} (sans pub)</title>
  <description>{esc(meta['description'][:4000])}</description>
  <link>{PUBLIC_BASE}</link>
  <language>fr</language>
  <itunes:block>Yes</itunes:block>
  <itunes:image href="{esc(meta['image'])}"/>{body}
</channel>
</rss>"""
    s3.put_object(Bucket=BUCKET, Key=r2_key("flux", f"{show_slug}.xml"), Body=xml.encode(),
                  ContentType="application/rss+xml; charset=utf-8", CacheControl="max-age=300")


def purger_retires(state: dict) -> None:
    """Podcasts retirés par Bertrand (reglages.retires) : efface leur audio et leur flux, une seule fois."""
    actifs = {slug(p["nom"]) for p in CONFIG["podcasts"]}
    for sl in REG.get("retires", []):
        if sl in actifs or sl not in state:
            continue
        for i in state[sl].get("items", []):
            s3.delete_object(Bucket=BUCKET, Key=i["cle"])
        s3.delete_object(Bucket=BUCKET, Key=r2_key("flux", f"{sl}.xml"))
        del state[sl]
        log(f"Podcast retiré : {sl}")


def cleanup(state: dict) -> None:
    """Désactivé : effacer après 30 jours faisait croire au robot que l'épisode était nouveau,
    et il le re-nettoyait (et repayait). On garde simplement les N plus récents par podcast."""
    if not REG.get("jours_conservation"):
        return
    limit = datetime.now(timezone.utc) - timedelta(days=REG["jours_conservation"])
    # « historique: true » : on garde tout, sinon chaque épisode serait effacé puis refait en boucle
    tout_garder = {slug(p["nom"]) for p in CONFIG["podcasts"] if p.get("historique")}
    for show_slug, show in state.items():
        if show_slug.startswith("_") or show_slug in tout_garder:
            continue
        for i in list(show.get("items", [])):
            if datetime.fromisoformat(i["traite_le"]) < limit:
                s3.delete_object(Bucket=BUCKET, Key=i["cle"])
                show["items"].remove(i)




def preparer(show: dict, state: dict) -> dict | None:
    """Lit le flux d'un podcast et liste les épisodes à nettoyer (rapide, fait en parallèle)."""
    name, sl = show["nom"], slug(show["nom"])
    out = [f"== {name}"]
    try:
        if show.get("type") == "relais":  # chaîne YouTube seule : tout vient du Mac
            meta = {"titre": show["nom"], "description": show.get("description", ""),
                    "image": show.get("image", "")}
            eps = []
        elif show.get("type") == "youtube":
            meta, eps = episodes_from_youtube(show["url"], REG["garder"])
        else:
            meta, eps = episodes_from_rss(find_rss(show, state))
    except Exception as e:  # un podcast en panne ne bloque pas les autres
        out.append(f"  ERREUR lecture : {e}")
        return {"log": out, "ok": False, "show": show}
    with LOCK:
        st = state.setdefault(sl, {"items": []})
    if show.get("relais_youtube"):  # épisodes sortis sur YouTube avant le flux audio
        try:
            relais = episodes_from_relais(sl)
        except Exception as e:
            out.append(f"  ERREUR relais : {e}")
            relais = []
        deja = [i["titre"] for i in st["items"]]
        for r_ep in list(relais):  # déjà publié (par le flux audio ou un passage précédent)
            if any(meme_episode(r_ep["titre"], t) for t in deja + [e["titre"] for e in eps]):
                out.append(f"  relais inutile, déjà là : {r_ep['titre'][:60]}")
                relais_delete(r_ep)
                relais.remove(r_ep)
        relais_titres = [i["titre"] for i in st["items"] if i.get("source") == "relais"]
        eps = [e for e in eps if not any(meme_episode(e["titre"], t) for t in relais_titres)]
        eps = sorted(relais + eps, key=lambda e: date_ts(e["date"]), reverse=True)
    if show.get("filtre"):  # ex. ne garder que les épisodes du lundi
        eps = [e for e in eps if re.search(show["filtre"], e["titre"], re.I)]
    historique = show.get("historique", False)
    garder = 10_000 if historique else show.get("garder", REG["garder"])
    # « vus » : tout ce qui a déjà été nettoyé, même s'il n'est plus dans le flux. Jamais refait.
    ver = show.get("version", VERSION)  # « version » plus haute dans podcasts.yaml = refaire ce podcast
    done = {i["guid"] for i in st["items"] if i.get("v", 1) >= ver}
    if ver <= VERSION:
        done |= set(st.get("vus", []))
    first = not st["items"] and not st.get("vus")  # podcast tout neuf : seulement le dernier épisode
    if historique:  # tout l'historique, par petits paquets, du plus récent au plus ancien
        try:
            brancher_relais(sl, eps)
        except Exception as e:
            out.append(f"  ERREUR relais : {e}")
        todo = [e for e in eps if e["id"] not in done]
        todo.sort(key=lambda e: e["source"] != "relais")  # d'abord ceux déposés par le Mac
        todo = todo[: REG.get("historique_par_passage", 4)]
    else:
        candidats = eps[: REG["premier_passage"]] if first else \
            [e for n, e in enumerate(eps) if n < garder or recent(e["date"], show)]
        todo = [e for e in candidats if e["id"] not in done]
        # un épisode plus vieux que les N déjà gardés serait effacé aussitôt, puis refait à chaque passage
        if len(st["items"]) >= garder:
            seuil = sorted((date_ts(i.get("date", "")) for i in st["items"]), reverse=True)[garder - 1]
            todo = [e for e in todo if date_ts(e["date"]) > seuil or recent(e["date"], show)]
        todo.reverse()
        try:  # hébergeur qui refuse GitHub (Ausha) : prendre l'audio déposé par le Mac s'il existe
            brancher_relais(sl, todo)
        except Exception as e:
            out.append(f"  ERREUR relais : {e}")
    return {"log": out, "ok": True, "show": show, "name": name, "sl": sl, "meta": meta,
            "eps": eps, "todo": todo, "garder": garder, "st": st}


def nettoyer(job: dict, ep: dict, state: dict) -> str:
    """Un épisode : télécharger, transcrire, trouver les pubs, couper, déposer."""
    name, sl, st = job["name"], job["sl"], job["st"]
    titre = f"{name[:20]} | {ep['titre'][:60]}"
    if min([GROQ_EPUISE.get(m, 0) for m in GROQ_MODELES]) > time.time() and \
            time.time() - DEBUT > REG.get("secours_minutes", 45) * 60:
        return f"  -> {titre}\n     EN ATTENTE : quota Groq épuisé"  # inutile de télécharger
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = download(ep, tmp)
            reprise = r2_key("textes", f"{sl}-{hashlib.sha1(ep['id'].encode()).hexdigest()[:16]}-{MORCEAU_S}.json")
            if ep.get("sans_pub"):  # épisode fabriqué par nous (ci/assembler.py) : rien à couper
                ads = []
            else:
                segs = transcribe(src, reprise)
                ads = find_ads(name, segs, ep.get("description", ""), int(job["show"].get("pub_max_min", 6) * 60))
            out = tmp / "propre.mp3"
            vitesse = job["show"].get("vitesse", 1)
            duree = cut(src, ads, out, vitesse)
            if ep.get("sans_pub"):  # on garde l'original en stéréo, à sa vitesse (cut sert ici à lire la durée)
                out, duree = src, duree * vitesse
            coupe = sum(float(a["fin"]) - float(a["debut"]) for a in ads)
            key = r2_key("audio", sl, hashlib.sha1(ep["id"].encode()).hexdigest()[:16] + ".mp3")
            s3.upload_file(str(out), BUCKET, key,
                           ExtraArgs={"ContentType": "audio/mpeg", "Metadata": {"vitesse": str(vitesse)}})
            taille = out.stat().st_size
        s3.delete_object(Bucket=BUCKET, Key=reprise)
        nouveau = {"titre": ep["titre"]}
        traduire_titres(job["show"], [nouveau])
        with LOCK:
            for old in [i for i in st["items"] if i["guid"] == ep["id"]]:
                st["items"].remove(old)  # ancienne version moins bien nettoyée
                if old["cle"] != key:
                    s3.delete_object(Bucket=BUCKET, Key=old["cle"])
            st["items"].insert(0, {"v": job["show"].get("version", VERSION),
                "guid": ep["id"], **nouveau, "description": ep["description"],
                "date": ep["date"], "url": f"{PUBLIC_BASE}/{key}", "cle": key,
                "taille": taille, "duree": duree, "vitesse": vitesse,
                "pubs": ads, "source": ep["source"],
                "traite_le": datetime.now(timezone.utc).isoformat()})
            vus = st.setdefault("vus", [])
            if ep["id"] not in vus:
                vus.append(ep["id"])
                del vus[:-1000]
            save_state(state)  # on sauvegarde après chaque épisode
            write_feed(sl, job["meta"], sorted(st["items"], key=lambda i: date_ts(i["date"]), reverse=True))  # en ligne tout de suite
        if ep["source"] == "relais":
            relais_delete(ep)
        return f"  -> {titre}\n     {len(ads)} pub(s) coupée(s), {coupe/60:.1f} min retirées"
    except QuotaEpuise as e:
        return f"  -> {titre}\n     EN ATTENTE : {e}"
    except Exception as e:
        return f"  -> {titre}\n     ERREUR : {e}"


def main() -> None:
    state = load_state()
    sante = state.setdefault("_sante", {"lecture": {}, "echecs": {}, "jour": "", "episodes_jour": 0})
    frein_stockage(state, sante)
    with ThreadPoolExecutor(8) as pool:  # lire les 30 flux en même temps
        jobs = list(pool.map(lambda sh: preparer(sh, state), CONFIG["podcasts"]))
    for j in jobs:
        for line in j["log"]:
            log(line)
    for j in jobs:  # flux illisibles plusieurs fois de suite
        n = j["show"]["nom"]
        sante["lecture"][n] = 0 if j["ok"] else sante["lecture"].get(n, 0) + 1
    taches = [(j, ep) for j in jobs if j["ok"] for ep in j["todo"]]
    # quota gratuit limité : d'abord les chouchous, puis les sorties les plus récentes
    chouchous = REG.get("chouchous", [])
    taches.sort(key=lambda t: (t[0]["name"] not in chouchous, -date_ts(t[1]["date"])))
    GROQ_EPUISE.update({m: t for m, t in sante.get("groq", {}).items() if t > time.time()})
    aujourdhui = datetime.now(timezone.utc).date().isoformat()
    if sante["jour"] != aujourdhui:
        sante["jour"], sante["episodes_jour"] = aujourdhui, 0
    reste = max(0, REG.get("max_episodes_jour", 80) - sante["episodes_jour"])  # frein en cas de boucle
    bloque = len(taches) > reste
    taches = taches[:reste]
    log(f"{len(taches)} épisode(s) à nettoyer")
    with ThreadPoolExecutor(REG.get("en_parallele", 4)) as pool:  # plusieurs épisodes à la fois
        for (j, ep), res in zip(taches, pool.map(lambda t: nettoyer(t[0], t[1], state), taches)):
            log(res)
            cle = f"{j['name']} | {ep['titre'][:60]}"
            if "EN ATTENTE" in res:
                sante.setdefault("attente", {}).setdefault(cle, time.time())
            elif "ERREUR" in res:
                sante["echecs"][cle] = sante["echecs"].get(cle, 0) + 1
                if sante["echecs"][cle] >= 24 and ep["id"] in sante.get("repares", []):
                    j["st"].setdefault("vus", []).append(ep["id"])  # réparation impossible : on arrête d'insister
                    sante["echecs"].pop(cle)
            else:
                sante["echecs"].pop(cle, None)
                sante["episodes_jour"] += 1
            if "EN ATTENTE" not in res:
                sante.get("attente", {}).pop(cle, None)
    sante["groq"] = GROQ_EPUISE  # le passage suivant n'insiste pas avant le retour du quota
    links = []
    for j in jobs:
        if not j["ok"]:
            continue
        st, garder = j["st"], j["garder"]
        # on garde les N plus RÉCENTS par date de sortie (pas les derniers traités) :
        # sinon un vieil épisode retraité pousse dehors un épisode neuf et efface son audio
        st["items"].sort(key=lambda i: date_ts(i.get("date", "")), reverse=True)
        # Au-delà de N épisodes, on n'efface que les vieux : un extrait par jour poussait dehors
        # l'interview encore dans la file d'écoute (« fichier indisponible » dans Pocket Casts).
        vieux = [i for i in st["items"][garder:] if not recent(i.get("date", ""), j["show"])]
        if j["show"].get("seulement_mac"):  # Lex : Bertrand ne veut que les doublages français déposés par le Mac
            vieux = [i for i in st["items"] if not i["guid"].startswith("yt:") or i in vieux]
        for old in vieux:
            s3.delete_object(Bucket=BUCKET, Key=old["cle"])
        st["items"] = [i for i in st["items"] if i not in vieux]
        imgs = {e["id"]: e.get("image") for e in j["eps"] if e.get("image")}
        for i in st["items"]:  # pochette propre à chaque épisode, comme sur Spotify
            if imgs.get(i["guid"]):
                i["image"] = imgs[i["guid"]]
        links.append((j["name"], f"{PUBLIC_BASE}/{r2_key('flux', j['sl'] + '.xml')}"))
    for j in jobs:  # rattrape les titres pas encore traduits
        if j["ok"]:
            traduire_titres(j["show"], j["st"]["items"])
    ralentir(jobs, state)
    with ThreadPoolExecutor(8) as pool:  # écrire les 30 flux en même temps
        list(pool.map(lambda j: write_feed(j["sl"], j["meta"], j["st"]["items"]), [j for j in jobs if j["ok"]]))
    purger_retires(state)
    cleanup(state)
    save_state(state)
    # page récap : la liste de tes flux
    page = "\n".join(f"{n} : {u}" for n, u in links)
    s3.put_object(Bucket=BUCKET, Key=r2_key("mes-flux.txt"), Body=page.encode(), ContentType="text/plain; charset=utf-8")
    # ---------- alertes : lues chaque matin par Claude, qui prévient Bertrand dans le fil podcasts ----------
    alertes = [f"Flux illisible depuis {n} passages : {k}" for k, n in sante["lecture"].items() if n >= 8]
    alertes += [f"Épisode en échec {n} fois : {k}" for k, n in sante["echecs"].items() if n >= 24]
    noms = {f"{j['name']} | {ep['titre'][:60]}" for j, ep in taches}
    sante["attente"] = {k: t for k, t in sante.get("attente", {}).items() if k in noms}
    alertes += [f"Attend le quota Groq depuis plus de 24 h : {k}" for k, t in sante["attente"].items()
                if time.time() - t > 24 * 3600]
    octets = sum(i["taille"] for j in jobs if j["ok"] for i in j["st"]["items"])
    if octets > 9.3e9:  # Cloudflare R2 : gratuit jusqu'à 10 Go
        alertes.append(f"Stockage : {octets / 1e9:.1f} Go sur 10 gratuits, baisser garder_jours")
    if bloque:
        alertes.append(f"Frein : déjà {sante['episodes_jour']} épisodes nettoyés aujourd'hui, boucle ?")
    if time.time() - sante.get("controle_ts", 0) > 3600:  # une fois par heure
        try:
            bilan = controle(jobs, sante)
            ecrire_boite("controle.json", {**bilan, "alertes": alertes, "stockage_go": round(octets / 1e9, 2)})
            sante["controle_ts"] = time.time()
            log(f"Contrôle : {len(bilan['manquants'])} manquant(s), {len(bilan['reparations'])} réparation(s)")
        except Exception as e:
            log(f"Contrôle raté, on réessaie au prochain passage : {e}")
    sante["alertes"] = alertes
    save_state(state)
    s3.put_object(Bucket=BUCKET, Key=r2_key("sante.txt"), ContentType="text/plain; charset=utf-8",
                  Body=("\n".join(alertes) or "Tout va bien").encode())
    for a in alertes:
        log(f"ALERTE : {a}")
    log("Terminé.")


# ---------- contrôle : les sorties officielles sont-elles bien dans tes flux ? ----------

CONTROLE_JOURS = 10     # on vérifie les épisodes sortis depuis moins de 10 jours
CONTROLE_DELAI_H = 24   # et depuis plus de 24 h : avant, c'est peut-être juste en route


def lire_boite(nom: str) -> dict:
    """Petit fichier privé échangé avec le Mac dans la release brouillon."""
    a = next((x for x in (relais_release() or {}).get("assets", []) if x["name"] == nom), None)
    if not a:
        return {}
    r = requests.get(a["url"], headers={**GH, "Accept": "application/octet-stream"}, timeout=60)
    r.raise_for_status()
    return r.json()


def ecrire_boite(nom: str, contenu: dict) -> None:
    rel = relais_release()
    if not rel:
        return
    for a in rel.get("assets", []):
        if a["name"] == nom:
            relais_delete({"assets": [a["id"]]})
    requests.post(f"https://uploads.github.com/repos/{GH_REPO}/releases/{rel['id']}/assets?name={nom}",
                  headers={**GH, "Content-Type": "application/json"}, timeout=60,
                  data=json.dumps(contenu, ensure_ascii=False).encode()).raise_for_status()


def audio_absent(item: dict) -> bool:
    try:
        return s3.head_object(Bucket=BUCKET, Key=item["cle"])["ContentLength"] != item["taille"]
    except Exception as e:  # seul un vrai « introuvable » compte, pas une coupure réseau
        return getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")


def controle(jobs: list[dict], sante: dict) -> dict:
    """Compare les sorties officielles et tes flux, répare une fois ce qui manque, note le reste."""
    now = time.time()
    repares = sante.setdefault("repares", [])
    manquants, redeposer, reparations = [], [], []

    def refaire(st: dict, guid: str, quoi: str) -> None:
        if guid in repares:  # une seule tentative par épisode : jamais de boucle
            return
        repares.append(guid)
        del repares[:-500]
        st["items"] = [i for i in st["items"] if i["guid"] != guid]
        st["vus"] = [v for v in st.get("vus", []) if v != guid]
        reparations.append(quoi)

    def attendu(date: str) -> bool:
        return CONTROLE_DELAI_H * 3600 < now - date_ts(date) < CONTROLE_JOURS * 86400

    try:
        mac = lire_boite("etat-mac.json")
    except Exception as e:
        log(f"  état du Mac illisible : {e}")
        mac = {}
    for j in (j for j in jobs if j["ok"]):
        st, sl, garder = j["st"], j["sl"], j["garder"]
        with ThreadPoolExecutor(8) as pool:  # l'audio annoncé est-il bien en ligne, entier ?
            absents = [i for i, ko in zip(st["items"], pool.map(audio_absent, st["items"])) if ko]
        for i in absents:
            manquants.append({"podcast": j["name"], "titre": i["titre"], "date": i["date"], "cause": "audio absent"})
            refaire(st, i["guid"], f"{j['name']} : {i['titre'][:60]}")
        # un épisode plus vieux que les N gardés est normal hors du flux
        dates = sorted((date_ts(i["date"]) for i in st["items"]), reverse=True)
        seuil = dates[garder - 1] if len(dates) >= garder else 0
        la = {i["guid"] for i in st["items"]}
        for n, e in enumerate(j["eps"]):
            if e["id"] in la or not attendu(e["date"]):
                continue
            if not recent(e["date"], j["show"]) and (n >= garder or date_ts(e["date"]) <= seuil):
                continue
            if any(m["titre"] == e["titre"] and m["podcast"] == j["name"] for m in manquants):
                continue
            manquants.append({"podcast": j["name"], "titre": e["titre"], "date": e["date"], "cause": "pas dans ton flux"})
            redeposer.append(f"{sl}__{hashlib.sha1(e['id'].encode()).hexdigest()[:16]}")
            if e["id"] in st.get("vus", []):
                refaire(st, e["id"], f"{j['name']} : {e['titre'][:60]}")
        for v in mac.get("videos", []):  # sorties YouTube vues par le Mac (GitHub ne peut pas les voir)
            if v["slug"] != sl or not attendu(v["date"]):
                continue
            if not recent(v["date"], j["show"]) and date_ts(v["date"]) <= seuil:
                continue
            if "yt:" + v["id"] in la or any(meme_episode(v["titre"], i["titre"]) for i in st["items"]):
                continue
            manquants.append({"podcast": j["name"], "titre": v["titre"], "date": v["date"], "cause": "sorti sur YouTube, pas dans ton flux"})
            redeposer.append(v["id"])
            if "yt:" + v["id"] in st.get("vus", []):
                refaire(st, "yt:" + v["id"], f"{j['name']} : {v['titre'][:60]}")
    return {"fait_le": datetime.now(timezone.utc).isoformat(), "manquants": manquants, "redeposer": redeposer,
            "reparations": reparations, "mac_vu_le": mac.get("vu_le"), "mac_erreurs": mac.get("erreurs", [])}


if __name__ == "__main__":
    main()
