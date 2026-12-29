"""Mesure le débit de parole (mots par minute) des doublages français et de vrais podcasts français.
Lecture seule. Détail déposé dans la release brouillon (privée), jamais dans le journal public."""
import json, os, re, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import robot as R

REFERENCES = ["Génération Do It Yourself", "Fleurons", "Thinkerview", "Sismique", "Vlan"]
EXTRAIT_S = 45


def mesurer(tache):
    sl, it, genre = tache
    lien = R.s3.generate_presigned_url("get_object", Params={"Bucket": R.BUCKET, "Key": it["cle"]}, ExpiresIn=900)
    mots = parole = total = 0
    with tempfile.TemporaryDirectory() as d:
        for n, part in enumerate((.2, .45, .7)):
            f = Path(d) / f"{n}.mp3"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(int(it["duree"] * part)), "-t", str(EXTRAIT_S),
                            "-i", lien, "-ac", "1", "-ar", "16000", "-b:a", "32k", str(f)], check=True, stderr=subprocess.DEVNULL)
            for s in R.morceau_en_texte(f):
                mots += len(re.findall(r"[a-zà-ÿœ0-9]+", s["text"].lower()))
            sil = subprocess.run(["ffmpeg", "-i", str(f), "-af", "silencedetect=n=-35dB:d=0.25", "-f", "null", "-"],
                                 capture_output=True, text=True).stderr
            total += EXTRAIT_S
            parole += EXTRAIT_S - sum(map(float, re.findall(r"silence_duration: ([\d.]+)", sil)))
    return {"podcast": sl, "genre": genre, "titre": it.get("titre_fr") or it["titre"], "duree": it["duree"],
            "mots_min": round(mots / total * 60), "mots_min_sans_pauses": round(mots / parole * 60),
            "vitesse": it.get("vitesse", 1)}


def main():
    state, taches = R.load_state(), []
    refs = {R.slug(n) for n in REFERENCES}
    for sl, st in state.items():
        if sl.startswith("_"):
            continue
        items = sorted(st.get("items", []), key=lambda i: R.date_ts(i["date"]), reverse=True)
        if sl.endswith("-en-francais") or sl == "lex-fridman-podcast":
            taches += [(sl, i, "doublage") for i in items]
        elif sl in refs:
            taches += [(sl, i, "reference") for i in items[:2]]
    with ThreadPoolExecutor(6) as pool:
        bilan = list(pool.map(mesurer, taches))
    rel = R.relais_release()
    r = requests.post(f"https://uploads.github.com/repos/{R.GH_REPO}/releases/{rel['id']}/assets",
                      params={"name": f"debit-{os.environ['GITHUB_RUN_ID']}.json"},
                      headers={**R.GH, "Content-Type": "application/json"},
                      data=json.dumps(bilan, ensure_ascii=False).encode(), timeout=60)
    r.raise_for_status()
    print(len(bilan), "épisodes mesurés, bilan déposé")


main()
