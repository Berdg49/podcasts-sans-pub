"""Vérifie la clé ElevenLabs sans dépenser de crédit (lectures seules).
Rien de personnel dans le journal public : le détail part dans la release brouillon."""
import json, os, requests

CLE = os.environ.get("ELEVENLABS_API_KEY", "").strip()
API = "https://api.elevenlabs.io"
GH = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}"
GH_H = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}


def lire(chemin, **params):
    r = requests.get(API + chemin, headers={"xi-api-key": CLE}, params=params, timeout=60)
    try:
        return {"code": r.status_code, "corps": r.json()}
    except ValueError:
        return {"code": r.status_code, "corps": r.text[:300]}


def main():
    print("clé présente :", bool(CLE))
    if not CLE:
        raise SystemExit("secret ELEVENLABS_API_KEY absent ou vide")
    bilan = {
        "abonnement": lire("/v1/user/subscription"),
        "modeles": lire("/v1/models"),
        "voix": lire("/v2/voices", page_size=100),
        "sophie": lire("/v1/shared-voices", search="Sophie Moreau", page_size=10),
        "gaspard": lire("/v1/shared-voices", search="Gaspard Vasseur", page_size=10),
        "fr_femmes": lire("/v1/shared-voices", language="fr", gender="female", page_size=40),
        "fr_hommes": lire("/v1/shared-voices", language="fr", gender="male", page_size=40),
    }
    for nom, b in bilan.items():
        print(nom, b["code"])
    rel = next(r for r in requests.get(GH + "/releases", headers=GH_H, params={"per_page": 100}, timeout=60).json()
               if r["tag_name"] == "relais-youtube" and r["draft"])
    r = requests.post(rel["upload_url"].split("{")[0], headers={**GH_H, "Content-Type": "application/json"},
                      params={"name": f"verif-voix-{os.environ['GITHUB_RUN_ID']}.json"},
                      data=json.dumps(bilan, ensure_ascii=False).encode(), timeout=120)
    print("dépôt", r.status_code)


main()
