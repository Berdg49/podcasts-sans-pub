"""Podcasts anglais écoutables en français, 100 % gratuit.

anglais transcrit (Groq) -> traduit en dialogue sans pub (Claude, abonnement) -> lu par des voix de
synthèse françaises (Pocket TTS de Kyutai, logiciel libre, sur le serveur GitHub) -> flux privé sur R2.
Aucune voix réelle de l'émission n'est imitée.

Usage : python doublage.py quoi     dit s'il y a un épisode à doubler (rapide)
        python doublage.py          double UN épisode, le plus récent d'abord
"""
import hashlib
import html
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import robot

DOUBLES = robot.CONFIG.get("doublages", [])
ETAT = "doublage.json"      # mémoire séparée : le robot principal écrit state.json en même temps
MAX_ECHECS = 4              # au-delà, on abandonne l'épisode
BLOC = 600                  # secondes de transcription traduites d'un coup
VOIX = {"homme": ["charles", "paul", "michael", "george"], "femme": ["estelle", "fantine", "eponine"]}
SILENCE_PHRASE, SILENCE_REPLIQUE = 0.12, 0.28

ROLES = """Voici le début de la transcription (sans noms) et la description d'un épisode du podcast anglophone « {titre} ».
{indice}
Qui parle dans l'ÉMISSION (hors pubs, hors extraits d'archives) ? Déduis-le de la description et du texte.
Réponds uniquement en JSON : {{"voix": [{{"id": "A", "nom": "...", "genre": "homme" ou "femme", "role": "animateur ou invité, 8 mots max"}}]}}
Quatre personnes au maximum, l'animateur principal en premier.

Épisode : {episode}
Description : {desc}

Transcription :
{texte}"""

TRADUIRE = """Tu doubles en français le podcast anglophone « {titre} », épisode « {episode} ».
Les personnes qui parlent :
{voix}

Voici un passage de la transcription horodatée, SANS indication de qui parle. Transforme-le en dialogue
français PARLÉ, comme si l'émission avait été enregistrée en français :
- naturel, vivant, phrases courtes, tutoiement entre eux ; garde toutes les idées, chiffres, blagues et anecdotes ; ne résume jamais
- attribue chaque réplique à la bonne personne d'après le sens (qui pose les questions, qui raconte)
- retire entièrement les pubs, sponsors, l'autopromo et les appels à s'abonner
- écris nombres, sigles et unités comme on les prononce en français ; noms propres inchangés
- si tout le passage est de la pub, renvoie une liste vide
Fin du passage précédent, déjà traduite (ne la répète pas, enchaîne) :
{avant}

Réponds uniquement en JSON : {{"dialogue": [{{"voix": "A", "texte": "..."}}]}}

Passage :
{texte}"""


# ---------- mémoire ----------

def lire(nom: str, defaut):
    try:
        return json.loads(robot.s3.get_object(Bucket=robot.BUCKET, Key=robot.r2_key(nom))["Body"].read())
    except robot.s3.exceptions.NoSuchKey:
        return defaut


def ecrire(nom: str, contenu) -> None:
    robot.s3.put_object(Bucket=robot.BUCKET, Key=robot.r2_key(nom), ContentType="application/json",
                        Body=json.dumps(contenu, ensure_ascii=False, indent=1).encode())


# ---------- choisir l'épisode ----------

def a_faire(etat: dict) -> list[tuple]:
    """Épisodes à doubler : d'abord les podcasts qui n'ont encore rien, puis le plus récent."""
    taches = []
    for show in DOUBLES:
        sl = robot.slug(show["nom"])
        st = etat["podcasts"].setdefault(sl, {"items": [], "vus": []})
        try:
            meta, eps = robot.episodes_from_rss(show["rss"])
            st["illisible"] = 0
        except Exception as e:
            st["illisible"] = st.get("illisible", 0) + 1
            robot.log(f"{show['nom']} : flux illisible : {e}")
            continue
        if show.get("filtre"):
            eps = [e for e in eps if re.search(show["filtre"], e["titre"], re.I)]
        eps.sort(key=lambda e: robot.date_ts(e["date"]), reverse=True)
        seuil = min((robot.date_ts(i["date"]) for i in st["items"]), default=0)
        for e in eps[:show["garder"] if st["items"] else 1]:
            if e["id"] in st["vus"] or etat["echecs"].get(e["id"], 0) >= MAX_ECHECS:
                continue
            if len(st["items"]) >= show["garder"] and robot.date_ts(e["date"]) < seuil:
                continue
            taches.append((bool(st["items"]), -robot.date_ts(e["date"]), show, sl, meta, e))
    return [t[2:] for t in sorted(taches, key=lambda t: t[:2])]


# ---------- traduire ----------

def claude_json(prompt: str, cle: str):
    for essai in range(3):
        try:
            brut = robot.demander_claude(prompt)
            return json.JSONDecoder().raw_decode(brut[brut.index("{"):])[0][cle]
        except Exception as e:
            if essai == 2:
                raise
            robot.log(f"  Claude, nouvel essai : {str(e)[:150]}")
            time.sleep(60 * essai + 5)


def traduire(show: dict, meta: dict, ep: dict, segs: list) -> dict:
    ligne = lambda ss: "\n".join(f"[{a:.0f}] {t}" for a, _, t in ss)
    desc = re.sub(r"<[^>]+>", " ", html.unescape(ep["description"]))[:3000]
    roles = claude_json(ROLES.format(titre=meta["titre"], episode=ep["titre"], desc=desc, indice=show.get("indice", ""),
                                     texte=ligne([s for s in segs if s[0] < 900])), "voix")[:4]
    robot.log("  voix : " + ", ".join(f"{r['id']} = {r['nom']} ({r['genre']})" for r in roles))
    qui = "\n".join(f"- {r['id']} : {r['nom']}, {r['genre']}, {r.get('role', '')}" for r in roles)
    blocs, dialogue = [[]], []
    for s in segs:
        if blocs[-1] and s[0] - blocs[-1][0][0] > BLOC:
            blocs.append([])
        blocs[-1].append(s)
    for n, b in enumerate(blocs, 1):
        avant = "\n".join(f"{r['voix']} : {r['texte']}" for r in dialogue[-6:]) or "(début de l'épisode)"
        dialogue += [r for r in claude_json(TRADUIRE.format(
            titre=meta["titre"], episode=ep["titre"], voix=qui, avant=avant, texte=ligne(b)), "dialogue")
            if str(r.get("texte", "")).strip()]
        robot.log(f"  traduit {n}/{len(blocs)}")
    return {"roles": roles, "dialogue": dialogue}


# ---------- lire à voix haute (4 processus, un par cœur) ----------

_M: dict = {}


def disponibles(modele) -> dict:
    """Voix du catalogue qui marchent vraiment (testées ici : une erreur dans un processus bloquerait tout)."""
    ok: dict = {}
    for genre, noms in VOIX.items():
        for nom in noms:
            try:
                modele.get_state_for_audio_prompt(nom)
                ok.setdefault(genre, []).append(nom)
            except Exception as e:
                robot.log(f"  voix {nom} indisponible : {str(e)[:100]}")
        ok[genre] = (ok[genre] * 4)[:4]
    return ok


def distribuer(roles: list[dict], voix: dict) -> dict:
    """Une voix différente par personne, homme ou femme."""
    libres = {g: list(v) for g, v in voix.items()}
    return {r["id"]: libres["femme" if r["genre"] == "femme" else "homme"].pop(0) for r in roles}


def demarrer(noms: list[str]) -> None:
    import torch
    torch.set_num_threads(1)
    from pocket_tts import TTSModel
    _M["tts"] = TTSModel.load_model(language="french_24l")
    _M["voix"] = {n: _M["tts"].get_state_for_audio_prompt(n) for n in noms}


def phrases(texte: str) -> list[str]:
    """La synthèse est plus stable phrase par phrase."""
    return [p.strip() for p in re.split(r"(?<=[.!?…])\s+", texte) if re.search(r"\w", p)]


def dire(tache: tuple) -> bytes:
    """Une réplique -> son brut 16 bits. Durée absurde (voix qui déraille) : on recommence la phrase."""
    import numpy as np
    nom, texte = tache
    sr, son = _M["tts"].sample_rate, []
    for p in phrases(texte):
        prevu = len(p) / 15  # environ 15 caractères par seconde à l'oral
        essais = []
        for _ in range(3):
            a = _M["tts"].generate_audio(_M["voix"][nom], p).numpy()
            essais.append(a)
            if prevu * 0.45 - 0.3 < len(a) / sr < prevu * 2 + 1.5:
                break
        else:
            a = min(essais, key=lambda x: abs(len(x) / sr - prevu))
        son += [a, np.zeros(int(sr * SILENCE_PHRASE), dtype=np.float32)]
    son.append(np.zeros(int(sr * SILENCE_REPLIQUE), dtype=np.float32))
    return (np.clip(np.concatenate(son), -1, 1) * 32767).astype("<i2").tobytes()


def synthese(texte: dict, sortie: Path) -> float:
    from pocket_tts import TTSModel
    modele = TTSModel.load_model(language="french_24l")
    sr, voix = modele.sample_rate, distribuer(texte["roles"], disponibles(modele))
    del modele
    robot.log(f"  voix choisies : {voix}")
    defaut = next(iter(voix.values()))
    taches = [(voix.get(r["voix"], defaut), r["texte"]) for r in texte["dialogue"]]
    brut, t0 = sortie.with_suffix(".raw"), time.time()
    noms = sorted(set(voix.values()))
    with multiprocessing.get_context("spawn").Pool(os.cpu_count(), demarrer, (noms,)) as pool, open(brut, "wb") as f:
        for n, son in enumerate(pool.imap(dire, taches), 1):
            f.write(son)
            if n % 100 == 0:
                robot.log(f"  lu {n}/{len(taches)} répliques")
    duree = brut.stat().st_size / 2 / sr
    robot.log(f"  synthèse : {duree / 60:.0f} min de son en {(time.time() - t0) / 60:.0f} min")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", str(brut),
                    "-af", "loudnorm=I=-16:TP=-1.5", "-ar", str(sr), "-b:a", "48k", str(sortie)], check=True)
    brut.unlink()
    return duree


def intelligible(mp3: Path, texte: dict, tmp: Path) -> float:
    """Contrôle : on re-transcrit 5 minutes du résultat et on compte les mots retrouvés."""
    bout = tmp / "controle.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-t", "300", str(bout)], check=True)
    mots = lambda t: re.findall(r"[a-z]{4,}", robot.slug(t))
    entendu = mots(" ".join(t for _, _, t in robot.transcribe(bout)))
    ecrit = set(mots(" ".join(r["texte"] for r in texte["dialogue"])))
    return sum(m in ecrit for m in entendu) / max(1, len(entendu))


# ---------- un épisode de bout en bout ----------

def doubler(show: dict, sl: str, meta: dict, ep: dict, st: dict) -> None:
    robot.log(f"{show['nom']} : {ep['titre']}")
    ref = hashlib.sha1(ep["id"].encode()).hexdigest()[:16]
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        texte = lire(f"textes/{sl}-{ref}.json", None)  # déjà traduit lors d'un passage interrompu
        if not texte:
            segs = robot.transcribe(robot.download(ep, tmp))
            robot.log(f"  transcrit : {segs[-1][1] / 60:.0f} min")
            texte = traduire(show, meta, ep, segs)
            avant, apres = sum(len(s[2].split()) for s in segs), sum(len(r["texte"].split()) for r in texte["dialogue"])
            robot.log(f"  {avant} mots anglais, {apres} mots français")
            if apres < avant * 0.5:
                raise RuntimeError("traduction trop courte, contenu perdu")
            ecrire(f"textes/{sl}-{ref}.json", texte)
        mp3 = tmp / "fr.mp3"
        duree = synthese(texte, mp3)
        clair = intelligible(mp3, texte, tmp)
        robot.log(f"  contrôle : {clair:.0%} des mots réentendus")
        if clair < 0.7:
            raise RuntimeError(f"voix peu intelligible ({clair:.0%})")
        cle = robot.r2_key("audio", sl, ref + ".mp3")
        robot.s3.upload_file(str(mp3), robot.BUCKET, cle, ExtraArgs={"ContentType": "audio/mpeg"})
        taille = mp3.stat().st_size
    st["items"].append({"guid": ep["id"], "titre": ep["titre"], "description": ep["description"], "date": ep["date"],
                        "image": ep.get("image", ""), "url": f"{robot.PUBLIC_BASE}/{cle}", "cle": cle, "taille": taille,
                        "duree": duree, "clair": round(clair, 2), "traite_le": datetime.now(timezone.utc).isoformat()})
    st["vus"] = (st["vus"] + [ep["id"]])[-500:]
    st["items"].sort(key=lambda i: robot.date_ts(i["date"]), reverse=True)
    for vieux in st["items"][show["garder"]:]:
        robot.s3.delete_object(Bucket=robot.BUCKET, Key=vieux["cle"])
    st["items"] = st["items"][:show["garder"]]
    robot.write_feed(sl, {**meta, "description": "Traduction automatique, voix de synthèse. " + meta["description"]},
                     st["items"], " (en français)")
    robot.s3.delete_object(Bucket=robot.BUCKET, Key=robot.r2_key(f"textes/{sl}-{ref}.json"))


def main() -> None:
    # autre modèle Groq que le robot : quota séparé, les podcasts français ne sont jamais freinés
    robot.REG.update(modele_transcription="whisper-large-v3", essais_transcription=16)
    etat = lire(ETAT, {})
    etat.setdefault("podcasts", {})
    etat.setdefault("echecs", {})
    taches = a_faire(etat)
    robot.log(f"{len(taches)} épisode(s) à doubler")
    etat["vu_le"] = time.time()
    if sys.argv[1:] == ["quoi"]:
        ecrire(ETAT, etat)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"reste={len(taches)}\n")
        return
    if taches:
        show, sl, meta, ep = taches[0]
        # compté en échec d'avance : si le serveur coupe le passage, l'essai compte quand même
        etat["echecs"][ep["id"]] = etat["echecs"].get(ep["id"], 0) + 1
        ecrire(ETAT, etat)
        try:
            doubler(show, sl, meta, ep, etat["podcasts"][sl])
            etat["echecs"].pop(ep["id"])
            robot.log("Terminé, publié.")
        except Exception as e:
            robot.log(f"  ERREUR : {str(e)[:500]}")
    abandon = [k for k, n in etat["echecs"].items() if n >= MAX_ECHECS]
    etat["alertes"] = [f"Doublage abandonné après {MAX_ECHECS} essais : {k}" for k in abandon[-5:]]
    ecrire(ETAT, etat)


if __name__ == "__main__":
    main()
