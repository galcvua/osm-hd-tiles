#!/usr/bin/env bash
# Download on the runner. The rendering container has no network access.
set -euo pipefail
source_file="$RUNNER_TEMP/source.osm.pbf"
compact_file="$RUNNER_TEMP/compact.osm.pbf"
config="$(dirname "$0")/../cities/$CITY.json"

download() {
    curl -fsSL --retry 3 --retry-all-errors --connect-timeout 15 \
        --max-time 600 --retry-max-time 180 --remove-on-error -o "$2" "$1"
}

extract_region() {
    # Osmium sizes its extraction bitsets by the highest node ID.
    # Compact only the disposable snapshot, including references to those nodes.
    osmium renumber --object-type node "$source_file" --overwrite -o "$compact_file" &&
        osmium extract --bbox "$BBOX" --strategy smart \
            "$compact_file" --overwrite -o "$RUNNER_TEMP/region.osm.pbf"
}

download_region() {
    while read -r url; do
        echo "Downloading $url"
        if download "$url" "$source_file" && extract_region; then
            echo "Map data from $url" >> "$GITHUB_STEP_SUMMARY"
            return 0
        fi
        echo "::warning::Could not download or extract $url"
    done < <(jq -r '.sources[]' "$config")
    echo "::error::No usable map extract for $CITY."
    return 1
}

download_region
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
