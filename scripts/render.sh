#!/usr/bin/env bash
# Run inside the disposable tile-server image. Only /output leaves the container.
set -euo pipefail

echo "Disk space before PostgreSQL import"
df -h /data /output

# Skip the global downloader. Coastal builds import the mounted water data in tiles.py.
mv /home/renderer/src/openstreetmap-carto-backup/external-data.yml /tmp/
THREADS=2 OSM2PGSQL_EXTRA_ARGS="--drop --cache 1024" /run.sh import
echo "Disk space after PostgreSQL import"
df -h /data /output
service postgresql start
cd /data/style
# Mapnik ignores this SVG property but logs a parsing error when it sees it.
find symbols -type f -name '*.svg' -exec sed -i \
    -e 's/ enable-background="[^"]*"//g' -e 's/;enable-background:accumulate//g' {} +

read -ra selected <<< "$RESOLUTIONS"
chown renderer /output
sudo -u renderer env CITY="$CITY" python3 "$(dirname "$0")/tiles.py" render /output "${selected[@]}"
chown -R "$1" /output
