"""Essai : version française parlée d'un podcast anglais, 100 % gratuite.

anglais transcrit (Groq) -> traduit en dialogue (Claude, abonnement) -> lu par des voix de synthèse
françaises (Pocket TTS de Kyutai, logiciel libre, sur le serveur GitHub).
Usage : python doublage.py <flux rss> <minutes> <fichier de sortie>
"""
import json
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import scipy.io.wavfile

import robot

CONSIGNE = """Voici la transcription horodatée d'un extrait du podcast anglophone « {titre} », sans indication de qui parle.
Transforme-la en dialogue français PARLÉ, comme si l'émission avait été enregistrée en français :
- naturel, vivant, phrases courtes, tutoiement entre animateurs ; garde toutes les idées, chiffres, blagues et anecdotes ; ne résume pas
- devine qui parle d'après le sens (deux voix, A et B) et change de voix quand l'interlocuteur change
- retire entièrement les pubs, sponsors et l'autopromo
- écris les nombres, sigles et unités comme on les prononce en français
Réponds uniquement en JSON : {{"dialogue": [{{"voix": "A", "texte": "..."}}]}}

Transcription :
{texte}"""


def traduire(titre: str, segs: list) -> list[dict]:
    texte = "\n".join(f"[{a:.0f}] {t}" for a, _, t in segs)
    for essai in range(2):
        brut = robot.demander_claude(CONSIGNE.format(titre=titre, texte=texte))
        try:
            return json.JSONDecoder().raw_decode(brut[brut.index("{"):])[0]["dialogue"]
        except (ValueError, KeyError):
            if essai:
                raise


def voix(modele) -> dict:
    """Deux voix du catalogue libre de Kyutai. Aucune voix réelle de l'émission n'est imitée."""
    etats = {}
    for role, noms in {"A": ["charles", "paul"], "B": ["estelle"]}.items():
        for nom in noms:
            try:
                etats[role] = modele.get_state_for_audio_prompt(nom)
                robot.log(f"voix {role} : {nom}")
                break
            except Exception as e:
                robot.log(f"voix {nom} indisponible : {str(e)[:150]}")
    return etats


def morceaux(texte: str) -> list[str]:
    """La synthèse est plus stable phrase par phrase."""
    return [p.strip() for p in re.split(r"(?<=[.!?…])\s+", texte) if p.strip()]


def main(rss: str, minutes: int, sortie: str) -> None:
    from pocket_tts import TTSModel
    meta, eps = robot.episodes_from_rss(rss)
    ep = eps[0]
    robot.log(f"{meta['titre']} : {ep['titre']}")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        src = robot.download(ep, tmp)
        extrait = tmp / "extrait.mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-t", str(minutes * 60),
                        "-ac", "1", "-b:a", "64k", str(extrait)], check=True)
        t0 = time.time()
        segs = robot.transcribe(extrait)
        t1 = time.time()
        dialogue = traduire(meta["titre"], segs)
        t2 = time.time()
        robot.log(f"transcription {t1 - t0:.0f} s, traduction {t2 - t1:.0f} s, {len(dialogue)} répliques")
        modele = TTSModel.load_model(language="french_24l")
        etats = voix(modele)
        sr, son = modele.sample_rate, []
        for r in dialogue:
            for p in morceaux(r["texte"]):
                son.append(modele.generate_audio(etats.get(r["voix"], etats["A"]), p).numpy())
                son.append(np.zeros(int(sr * 0.12), dtype=np.float32))
            son.append(np.zeros(int(sr * 0.25), dtype=np.float32))
        audio = np.concatenate(son)
        t3 = time.time()
        robot.log(f"synthèse : {len(audio) / sr:.0f} s de son en {t3 - t2:.0f} s "
                  f"({len(audio) / sr / (t3 - t2):.1f}x le temps réel), niveau médian "
                  f"{statistics.median(abs(audio[::1000]).tolist()):.3f}")
        wav = tmp / "fr.wav"
        scipy.io.wavfile.write(wav, sr, audio)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-af", "loudnorm=I=-16:TP=-1.5",
                        "-ar", "44100", "-ac", "1", "-b:a", "64k", sortie], check=True)
    Path(sortie).with_suffix(".json").write_text(json.dumps(dialogue, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), sys.argv[3])
