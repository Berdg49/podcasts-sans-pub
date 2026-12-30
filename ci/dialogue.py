"""Fabrique un dialogue audio avec ElevenLabs, morceau par morceau.
Le texte arrive par l'entrée du workflow (jamais dans le dépôt ni dans le journal, qui sont publics).
L'audio va dans la release brouillon (privée). Dépense des crédits : plafond obligatoire,
un morceau déjà déposé n'est jamais refait, et tout s'arrête à la première erreur."""
import json, os, re, threading
from concurrent.futures import ThreadPoolExecutor
import requests

DEPOT = os.environ["GITHUB_REPOSITORY"]
GH = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
MAX_MORCEAU = 2000  # limite conseillée par ElevenLabs
STOP = threading.Event()


def deposer(rel, nom, corps, genre):
    requests.post(f"https://uploads.github.com/repos/{DEPOT}/releases/{rel['id']}/assets", params={"name": nom},
                  headers={**GH, "Content-Type": genre}, data=corps, timeout=120).raise_for_status()


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        cmd = json.loads(json.load(f)["inputs"]["commande"])
    nom, plafond, voix = cmd["nom"], int(cmd["plafond"]), cmd["voix"]
    if not re.fullmatch(r"[a-z0-9-]+", nom):
        raise SystemExit("nom refusé")
    rel = next(r for r in requests.get(f"https://api.github.com/repos/{DEPOT}/releases", params={"per_page": 50},
                                       headers=GH, timeout=30).json() if r["tag_name"] == "relais-youtube" and r["draft"])
    deja, page = set(), 1
    while lot := requests.get(f"https://api.github.com/repos/{DEPOT}/releases/{rel['id']}/assets",
                              params={"per_page": 100, "page": page}, headers=GH, timeout=30).json():
        deja |= {a["name"] for a in lot}
        page += 1
    fichier = lambda m: f"dialogue-{nom}-{m['id']}.mp3"
    a_faire = [m for m in cmd["morceaux"] if fichier(m) not in deja]
    tailles = [sum(len(t) for _, t in m["repliques"]) for m in a_faire]
    print(len(a_faire), "morceau(x),", sum(tailles), "caractères")
    if sum(tailles) > plafond or max(tailles, default=0) > MAX_MORCEAU:
        raise SystemExit("au-dessus du plafond, rien n'est dépensé")

    def un(m):
        if STOP.is_set():
            return
        r = requests.post("https://api.elevenlabs.io/v1/text-to-dialogue", params={"output_format": "mp3_44100_128"},
                          headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"].strip()}, timeout=300,
                          json={"model_id": "eleven_v4", "language_code": "fr",
                                "settings": {"stability": cmd.get("stabilite", 0.4)},
                                "inputs": [{"text": t, "voice_id": voix[q]} for q, t in m["repliques"]]})
        print(m["id"], r.status_code, len(r.content), flush=True)
        if not r.ok:
            STOP.set()
            deposer(rel, f"dialogue-erreur-{nom}-{m['id']}-{os.environ['GITHUB_RUN_ID']}.json", r.content, "application/json")
            return
        deposer(rel, fichier(m), r.content, "audio/mpeg")

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(un, a_faire))
    raise SystemExit(1 if STOP.is_set() else 0)


main()
