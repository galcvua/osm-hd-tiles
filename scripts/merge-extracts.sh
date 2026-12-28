#!/usr/bin/env bash
# Clip each source before fetching the next one. Keep original OSM IDs until the merge.
set -euo pipefail
work="$RUNNER_TEMP/map-extracts"
while read -r input; do
    name=$(jq -r '.name' <<< "$input")
    if [[ ! -s "$work/$name.osm.pbf" ]]; then
        EXTRACT_INPUT="$input" bash download.sh extract
        rm -f "$RUNNER_TEMP/tile-download/input.osm.pbf"
    fi
done < <(jq -c '.[]' "$work/inputs.json")

osmium merge --with-history "$work"/*.osm.pbf -f osh.pbf |
    osmium time-filter -F osh.pbf - -f pbf |
    osmium renumber -F pbf - --object-type node -o "$RUNNER_TEMP/region.osm.pbf"
rm -- "$work"/*.osm.pbf
