# Relais YouTube (Mac)

YouTube bloque les serveurs GitHub. Ce script tourne sur le Mac chaque heure (launchd,
`~/Library/LaunchAgents/com.bebou.relais-youtube.plist`) et dépose l'audio des vidéos
Thinkerview absentes du flux audio dans la release brouillon `relais-youtube`.
Le robot les nettoie, les publie dans le flux « Thinkerview (sans pub) », puis efface.

Besoins : python3, yt-dlp, ffmpeg, gh connecté (`gh auth login`).
Journal : `~/.relais-youtube/journal.log`.
