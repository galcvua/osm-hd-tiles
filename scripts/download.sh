#!/usr/bin/env bash
# Download on the runner. The rendering container has no network access.
set -euo pipefail
mkdir -p "$RUNNER_TEMP/tile-download" "$RUNNER_TEMP/coast"
source_file="$RUNNER_TEMP/tile-download/input.osm.pbf"
water_file="$RUNNER_TEMP/tile-download/water.zip"
neighbor_file="$RUNNER_TEMP/neighbor.osm.pbf"
compact_file="$RUNNER_TEMP/compact.osm.pbf"
config="$(dirname "$0")/../cities/$CITY.json"

# shellcheck source=download-file.sh
source "$(dirname "$0")/download-file.sh"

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
        "$compact_file" --overwrite -o "$RUNNER_TEMP/region.osm.pbf" &&
        check_nodes "$RUNNER_TEMP/region.osm.pbf"
}

check_nodes() {
    local nodes
    nodes=$(osmium fileinfo -e -g data.count.nodes "$1") && ((nodes > 0))
}

clip_source() {
    osmium extract --polygon "$work/clip.geojson" --strategy smart "$1" \
        --overwrite -o "$work/$name.osm.pbf"
}

extract_water() {
    local shape bounds
    shape=$(unzip -Z1 "$water_file" '*/water_polygons.shp') || return 1
    IFS=, read -ra bounds <<< "$BBOX"
    ogr2ogr -overwrite -f "ESRI Shapefile" "$RUNNER_TEMP/coast/water_polygons.shp" \
        "/vsizip/$water_file/$shape" -spat_srs EPSG:4326 -spat "${bounds[@]}"
}

prepare_input() {
    local target=$1 process=$2 url
    shift 2
    if [[ ${CACHE_HIT:-} == true ]]; then
        if [[ -s "$target" ]] && "$process" "$target"; then
            echo "Map data from Actions cache ($kind)" >> "$GITHUB_STEP_SUMMARY"
            return 0
        fi
        echo "::warning::Unusable cached $kind for $CITY. Trying the providers."
    fi
    for url in "$@"; do
        if download "$url" "$target" && "$process" "$target"; then
            echo "Map data from $url" >> "$GITHUB_STEP_SUMMARY"
            return 0
        fi
        echo "::warning::Could not download or extract $url"
    done
    echo "::error::No usable map extract for $CITY (${name:-$kind})."
    return 1
}

kind=$1
case "$kind" in
    neighbor_sources|sources)
        needs_neighbor=$(jq 'has("neighbor_sources")' "$config")
        mapfile -t urls < <(jq -r --arg field "$kind" '.[$field][]' "$config")
        if [[ "$kind" == neighbor_sources ]]; then
            prepare_input "$source_file" check_nodes "${urls[@]}"
        else
            prepare_input "$source_file" extract_region "${urls[@]}"
            rm -f "$neighbor_file" "$compact_file"
        fi
        ;;
    extract)
        # Save the complete source to the city cache, keeping just the clipped data locally.
        work="$RUNNER_TEMP/map-extracts"
        input=${EXTRACT_INPUT:-}
        if [[ -z "$input" ]]; then
            input=$(jq -ce --arg key "$CACHE_KEY" '.[] | select(.key == $key)' "$work/inputs.json")
        fi
        name=$(jq -r '.name' <<< "$input")
        mapfile -t urls < <(jq -r '.urls[]' <<< "$input")
        if [[ ! -s "$work/clip.geojson" ]]; then
            ogr2ogr -f GeoJSON "$work/clip.geojson" "$work/coverage.geojson" \
                -dialect SQLite -sql 'SELECT ST_Union(geometry) AS geometry FROM coverage'
        fi
        prepare_input "$source_file" clip_source "${urls[@]}"
        ;;
    water)
        prepare_input "$water_file" extract_water https://osmdata.openstreetmap.de/download/water-polygons-split-3857.zip
        ;;
    *) echo "::error::Unknown map input $kind"; exit 1 ;;
esac
