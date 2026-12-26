"""Contrôle des voix françaises : 75 s du milieu du dernier épisode de chaque podcast doublé,
déposées dans la boîte privée avec leur transcription."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import robot as R
import requests

state, rel, bilan = R.load_state(), R.relais_release(), {}
with tempfile.TemporaryDirectory() as d:
    for show in R.CONFIG["podcasts"]:
        sl = R.slug(show["nom"])
        items = state.get(sl, {}).get("items", [])
        if not sl.endswith("-en-francais") or not items:
            continue
        it = max(items, key=lambda i: R.date_ts(i["date"]))
        src, out = Path(d) / "a.mp3", Path(d) / f"voix-{sl}.mp3"
        R.s3.download_file(R.BUCKET, it["cle"], str(src))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(int(it["duree"] * .4)), "-t", "75",
                        "-i", str(src), "-c", "copy", str(out)], check=True)
        texte = " ".join(s["text"].strip() for s in R.morceau_en_texte(out))
        bilan[sl] = {"titre": it["titre"], "titre_fr": it.get("titre_fr"), "texte": texte}
        for a in rel["assets"]:
            if a["name"] == out.name:
                R.relais_delete({"assets": [a["id"]]})
        requests.post(f"https://uploads.github.com/repos/{R.GH_REPO}/releases/{rel['id']}/assets?name={out.name}",
                      headers={**R.GH, "Content-Type": "audio/mpeg"}, data=out.read_bytes(), timeout=120).raise_for_status()
print(json.dumps(bilan, ensure_ascii=False, indent=1))
