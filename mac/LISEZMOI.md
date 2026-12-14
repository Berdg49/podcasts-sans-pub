# Relais YouTube (Mac)

YouTube bloque les serveurs GitHub. Ce script tourne sur le Mac toutes les 15 min (launchd,
`~/Library/LaunchAgents/com.bebou.relais-youtube.plist`) et dépose l'audio des vidéos
Thinkerview absentes du flux audio dans la release brouillon `relais-youtube`.
Le robot les nettoie, les publie dans le flux « Thinkerview (sans pub) », puis efface.

Ausha refuse souvent GitHub : le Mac dépose aussi les épisodes Ausha de moins de 3 jours
(liste dans `ausha.json`). Un dépôt que le robot n'a pas pris en 48 h est retiré.
Au réveil, si le Wi-Fi n'est pas prêt, le script réessaie 1 min après.

Besoins : python3, yt-dlp, ffmpeg, gh connecté (`gh auth login`).
Journal : `~/.relais-youtube/journal.log`.
