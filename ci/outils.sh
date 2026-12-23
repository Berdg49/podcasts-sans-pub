#!/usr/bin/env bash
# Installe ffmpeg sans dépendre d'un serveur lent ou en panne.
# 1) paquets gardés d'un passage précédent (aucun réseau) ; 2) sinon Ubuntu, 3 essais bornés dans le temps.
set -u
D="$HOME/apt-ffmpeg"
mkdir -p "$D/partial"

installer() { timeout 120 sudo apt-get install -y -qq "$D"/*.deb >/dev/null && ffmpeg -version >/dev/null && ffprobe -version >/dev/null; }

if ls "$D"/*.deb >/dev/null 2>&1 && installer; then echo "ffmpeg : paquets en réserve"; exit 0; fi

# le dépôt Microsoft ne sert à rien ici, et ses pannes (403) faisaient échouer le robot
for f in $(grep -rl packages.microsoft.com /etc/apt/sources.list.d 2>/dev/null); do sudo mv "$f" /tmp/; done

NET="-o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 -o Acquire::Retries=2"
for essai in 1 2 3; do
  if timeout 60 sudo apt-get update -qq $NET &&
     timeout 120 sudo apt-get install -y -qq --download-only $NET -o Dir::Cache::archives="$D" ffmpeg &&
     installer; then
    sudo chown -R "$USER" "$D"
    echo "ffmpeg : installé depuis Ubuntu (essai $essai)"
    exit 0
  fi
  echo "ffmpeg : essai $essai raté"
  sleep 5
done
exit 1
