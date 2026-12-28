#!/usr/bin/env bash
set -euo pipefail
docker run --rm --network none --env CITY --env BATCH --env PART \
  --shm-size=512m --entrypoint bash \
  --hostname osm-tiles --add-host osm-tiles:127.0.0.1 \
  -v "$RUNNER_TEMP/region.osm.pbf:/data/region.osm.pbf:ro" \
  -v "$RUNNER_TEMP/coast:/coast:ro" \
  -v "$PWD:/job/scripts:ro" \
  -v "$GITHUB_WORKSPACE/cities:/job/cities:ro" -v "$GITHUB_WORKSPACE/lowzoom.json:/job/lowzoom.json:ro" \
  -v "$OUTPUT:/output" \
  "$IMAGE" /job/scripts/render.sh "$(id -u):$(id -g)"
