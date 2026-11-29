# Podcasts sans pub

Toutes les 15 min, un robot GitHub regarde si tes podcasts ont un nouvel épisode.
Si oui : il le transcrit en texte (seulement pour savoir OÙ sont les pubs),
Claude repère les pubs, le robot coupe ces passages dans le VRAI son d'origine,
et le dépose dans ton flux privé Overcast. Aucune voix de synthèse.

## Installation (une fois, ~25 min)

1. **GitHub** : dépôt `Berdg49/podcasts-sans-pub`, en **Public** (calcul gratuit illimité ;
   tes clés et tes flux restent secrets). Dépose les fichiers DÉZIPPÉS, pas le .zip.
   Le dossier `.github` est caché sur Mac : Cmd + Maj + point pour le voir.
2. **Cloudflare R2** (le placard à MP3, 10 Go gratuits) : bucket `podcasts`,
   adresse publique `r2.dev` activée, jeton « Object Read & Write ».
3. **Clé Claude** : console.anthropic.com > API Keys. 5 $ de crédit.
4. **Clé Groq** (transcription rapide) : console.groq.com > API Keys. Quelques $ de crédit.
5. **Secrets GitHub** (Settings > Secrets and variables > Actions) :
   ANTHROPIC_API_KEY, GROQ_API_KEY, R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
   R2_SECRET_ACCESS_KEY, R2_BUCKET (= podcasts), R2_PUBLIC_URL (https://pub-xxxx.r2.dev),
   FEED_SECRET (un mot long au hasard).
6. **Premier lancement** : Actions > Robot anti-pub > Run workflow.
7. **Overcast** : ouvre `R2_PUBLIC_URL/FEED_SECRET/mes-flux.txt`, puis + > Add URL pour chaque flux.

## Coût estimé

- 70 h d'audio / mois. Transcription Groq ≈ 0,04 $/h [à vérifier] ≈ 3 $.
- Claude ≈ 1 $. GitHub (public) et Cloudflare : 0 €.
- **Total ≈ 4 €/mois.**

Usage strictement perso : ne partage jamais tes adresses de flux.
