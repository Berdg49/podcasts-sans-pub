"""Mesure en LECTURE SEULE : Go par podcast sur R2, épisodes, fichiers orphelins.
Rien n'est effacé. Résultat déposé dans la release brouillon (privée), jamais dans le journal public."""
import json, os
from collections import defaultdict

import boto3
import requests

BUCKET, SECRET = os.environ["R2_BUCKET"], os.environ["FEED_SECRET"]
s3 = boto3.client("s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                  aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                  aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")

state = json.loads(s3.get_object(Bucket=BUCKET, Key=f"{SECRET}/state.json")["Body"].read())
tailles, dates = {}, {}
for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
    for o in page.get("Contents", []):
        tailles[o["Key"]] = o["Size"]
        dates[o["Key"]] = o["LastModified"].isoformat()

podcasts, connus = {}, set()
for sl, v in state.items():
    if sl.startswith("_"):
        continue
    podcasts[sl] = []
    for i in v.get("items", []):
        connus.add(i["cle"])
        podcasts[sl].append({"titre": i["titre"], "titre_fr": i.get("titre_fr"), "date": i["date"], "octets": tailles.get(i["cle"]),
                             "duree": i.get("duree"), "traite_le": i.get("traite_le")})
orphelins = [{"nom": k.replace(SECRET, "*"), "octets": n, "modifie": dates[k]}
             for k, n in tailles.items() if k not in connus]
bilan = {"total_octets": sum(tailles.values()), "jours_max": state.get("_sante", {}).get("jours_max"),
         "podcasts": podcasts, "orphelins": orphelins}

GH = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
API = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/releases"
rel = next(r for r in requests.get(API, params={"per_page": 50}, headers=GH, timeout=30).json()
           if r["tag_name"] == "relais-youtube" and r["draft"])
nom = f"inventaire-{os.environ['GITHUB_RUN_ID']}.json"
requests.post(f"https://uploads.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/releases/{rel['id']}/assets",
              params={"name": nom}, headers={**GH, "Content-Type": "application/json"},
              data=json.dumps(bilan, ensure_ascii=False).encode(), timeout=60).raise_for_status()
print("Inventaire déposé.")
