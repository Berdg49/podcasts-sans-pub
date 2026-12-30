"""Assemble les morceaux d'un dialogue (déjà dans la release brouillon, privée) en un épisode,
et le dépose au format du relais : le robot le met ensuite dans le bon flux.
Commande privée (jamais affichée) : {nom, depot, id, titre, description, date, image,
morceaux: [{id, pause, places: [[seconde, position de -1 à 1], ...]}]}. Aucun crédit dépensé."""
import json, os, re, subprocess
import numpy as np
import requests

DEPOT, SR = os.environ["GITHUB_REPOSITORY"], 44100
GH = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
API = f"https://api.github.com/repos/{DEPOT}/releases"
BORDS = ("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,areverse,"
         "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.15,areverse,"
         "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100,apad=pad_dur=")


def ff(args, entree=None):
    return subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", *args], input=entree,
                          capture_output=True, check=True).stdout


def placer(mp3, places):
    """Chaque voix à sa place entre gauche et droite, avec un glissement de 60 ms entre deux répliques."""
    a = np.frombuffer(ff(["-i", mp3, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]), np.float32)
    cible = np.zeros(len(a))
    for t, p in places:
        cible[int(t * SR):] = p
    m = int(.03 * SR)
    c = np.cumsum(np.concatenate([np.full(m, cible[0]), cible, np.full(m, cible[-1])]))
    q = np.resize((c[2 * m:] - c[:-2 * m]) / (2 * m), len(a))
    th = (q + 1) * np.pi / 4
    return np.stack([a * np.cos(th), a * np.sin(th)], 1).astype(np.float32).tobytes()


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        cmd = json.loads(json.load(f)["inputs"]["commande"])
    if not all(re.fullmatch(r"[A-Za-z0-9-]+", cmd[k]) for k in ("nom", "depot", "id")):
        raise SystemExit("nom refusé")
    rel = next(r for r in requests.get(API, params={"per_page": 50}, headers=GH, timeout=30).json()
               if r["tag_name"] == "relais-youtube" and r["draft"])
    fichiers, page = {}, 1
    while lot := requests.get(f"{API}/{rel['id']}/assets", params={"per_page": 100, "page": page},
                              headers=GH, timeout=30).json():
        fichiers |= {a["name"]: a for a in lot}
        page += 1
    with open("liste.txt", "w") as liste:
        for m in cmd["morceaux"]:
            r = requests.get(fichiers[f"dialogue-{cmd['nom']}-{m['id']}.mp3"]["url"], timeout=120,
                             headers={**GH, "Accept": "application/octet-stream"})
            r.raise_for_status()
            with open("brut.mp3", "wb") as f:
                f.write(r.content)
            ff(["-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-", "-af", BORDS + str(m["pause"]),
                f"{m['id']}.wav"], placer("brut.mp3", m["places"]))
            liste.write(f"file {m['id']}.wav\n")
    ff(["-f", "concat", "-safe", "0", "-i", "liste.txt", "-c:a", "libmp3lame", "-b:a", "128k", "episode.mp3"])
    with open("episode.mp3", "rb") as f:
        son = f.read()
    print(len(cmd["morceaux"]), "morceaux,", len(son), "octets")
    infos = {k: cmd[k] for k in ("id", "titre", "description", "date", "image")} | {"sans_pub": True}
    base = f"{cmd['depot']}__{cmd['id']}"
    # le .json en dernier : le robot attend les deux
    for nom, corps, genre in ((base + ".mp3", son, "audio/mpeg"),
                              (base + ".json", json.dumps(infos).encode(), "application/json")):
        requests.post(f"https://uploads.github.com/repos/{DEPOT}/releases/{rel['id']}/assets", params={"name": nom},
                      headers={**GH, "Content-Type": genre}, data=corps, timeout=300).raise_for_status()


if __name__ == "__main__":
    main()
