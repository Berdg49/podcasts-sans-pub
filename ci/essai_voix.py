"""Contrôle de la langue : pour chaque épisode publié des podcasts censés être en français (doublages),
4 extraits de 25 s répartis dans l'épisode, retranscrits. Signale ceux qui sont en anglais."""
import json, re, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import robot as R

FR = set("le la les un une des et est que qui dans pour pas vous nous je il elle ce c'est du au sur avec on".split())
EN = set("the a an and is that which in for not you we i he she this it's of to on with was are they".split())


def langue(texte):
    mots = re.findall(r"[a-zà-ÿ']+", texte.lower())
    f, e = sum(m in FR for m in mots), sum(m in EN for m in mots)
    return "fr" if f > 1.5 * e else "en" if e > 1.5 * f else "?"


bilan = []
with tempfile.TemporaryDirectory() as d:
    for sl, st in R.load_state().items():
        for it in (st.get("items", []) if isinstance(st, dict) else []):
            if not (sl.endswith("-en-francais") or "en français" in it["titre"]):
                continue
            src, out = Path(d) / "a.mp3", Path(d) / "x.mp3"
            R.s3.download_file(R.BUCKET, it["cle"], str(src))
            extraits = []
            for part in (.01, .3, .6, .9):
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(int(it["duree"] * part)), "-t", "25",
                                "-i", str(src), "-c", "copy", str(out)], check=True)
                texte = " ".join(s["text"].strip() for s in R.morceau_en_texte(out))
                extraits.append([langue(texte), texte[:140]])
            bilan.append({"podcast": sl, "titre": it["titre"][:80], "langues": [x[0] for x in extraits], "extraits": extraits})
            print(json.dumps(bilan[-1], ensure_ascii=False), flush=True)
