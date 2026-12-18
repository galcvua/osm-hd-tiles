#!/usr/bin/env bash
# Download on the runner. The rendering container has no network access.
set -euo pipefail
source_file="$RUNNER_TEMP/source.osm.pbf"
neighbor_file="$RUNNER_TEMP/neighbor.osm.pbf"
compact_file="$RUNNER_TEMP/compact.osm.pbf"
config="$(dirname "$0")/../cities/$CITY.json"
needs_neighbor=$(jq 'has("neighbor_sources")' "$config")

download() {
    local url=$1 target=$2 start=$SECONDS
    # Different providers publish different snapshots. Never resume a previous source.
    rm -f -- "$target" "$target.aria2" || return 1
    echo "Downloading $url"
    timeout 1800 aria2c --no-conf --dir="${target%/*}" --out="${target##*/}" \
        --split=4 --max-connection-per-server=4 --min-split-size=8M \
        --auto-file-renaming=false --file-allocation=none --connect-timeout=15 \
        --timeout=60 --max-tries=4 --retry-wait=5 --summary-interval=30 \
        --show-console-readout=false --enable-color=false "$url" || return 1
    echo "Downloaded ${target##*/} in $((SECONDS - start))s"
}

compact_region() {
    # Osmium sizes its extraction bitsets by the highest node ID.
    if [[ "$needs_neighbor" == true ]]; then
        # Keep original IDs through the merge. Overlapping extracts can have
        # different versions of the same feature, so keep only the latest.
        osmium merge --with-history "$source_file" "$neighbor_file" -f osh.pbf |
            osmium time-filter -F osh.pbf - -f pbf |
            osmium renumber -F pbf - --object-type node --overwrite -o "$compact_file"
    else
        osmium renumber --object-type node "$source_file" --overwrite -o "$compact_file"
    fi
}

extract_region() {
    compact_region && osmium extract --bbox "$BBOX" --strategy smart \
        "$compact_file" --overwrite -o "$RUNNER_TEMP/region.osm.pbf"
}

check_neighbor() {
    local nodes
    nodes=$(osmium fileinfo -e -g data.count.nodes "$neighbor_file") && ((nodes > 0))
}

download_extract() {
    local field=$1 target=$2 process=$3 url
    while read -r url; do
        if download "$url" "$target" && "$process"; then
            echo "Map data from $url" >> "$GITHUB_STEP_SUMMARY"
            return 0
        fi
        echo "::warning::Could not download or extract $url"
    done < <(jq -r --arg field "$field" '.[$field][]' "$config")
    echo "::error::No usable map extract in $field for $CITY."
    return 1
}

if [[ "$needs_neighbor" == true ]]; then
    download_extract neighbor_sources "$neighbor_file" check_neighbor
fi
download_extract sources "$source_file" extract_region
if [[ "$needs_neighbor" == true ]]; then rm "$neighbor_file"; fi
rm "$source_file" "$compact_file"
mkdir -p "$RUNNER_TEMP/coast"
if [[ "$COASTAL" == true ]]; then
    download https://osmdata.openstreetmap.de/download/water-polygons-split-3857.zip "$RUNNER_TEMP/water.zip"
    # Read the world dataset once, directly from the archive. Keep only local
    # polygons on disk for the offline rendering containers.
    shape=$(unzip -Z1 "$RUNNER_TEMP/water.zip" '*/water_polygons.shp')
    IFS=, read -ra bounds <<< "$BBOX"
    ogr2ogr -f "ESRI Shapefile" "$RUNNER_TEMP/coast/water_polygons.shp" \
        "/vsizip/$RUNNER_TEMP/water.zip/$shape" -spat_srs EPSG:4326 -spat "${bounds[@]}"
    rm "$RUNNER_TEMP/water.zip"
fi
