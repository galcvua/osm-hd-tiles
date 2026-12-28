#!/usr/bin/env bash
# One download per source in this batch, one disposable database per part.
set -euo pipefail
source ./download-file.sh
work="$RUNNER_TEMP/lowzoom"
mkdir -p "$work" "$OUTPUT" "$RUNNER_TEMP/coast"
python3 tiles.py extracts "$work"

sources=()
while read -r region; do
    name=${region##*/}
    file="$work/$name.osm.pbf"
    if ! download "https://download.geofabrik.de/europe/$region/$name-latest.osm.pbf" "$file"; then
        # BBBike's mirror is available for whole countries.
        [[ "$region" != */* ]] || exit 1
        download "https://data.bbbike.org/osm/pbf/region/europe/$name.osm.pbf" "$file"
    fi
    sources+=("$file")
done < <(jq -r --arg batch "$BATCH" '.batches[$batch].extracts[]' ../lowzoom.json)

compact="$work/compact.osm.pbf"
if (( ${#sources[@]} > 1 )); then
    osmium merge --with-history "${sources[@]}" -f osh.pbf |
        osmium time-filter -F osh.pbf - -f pbf |
        osmium renumber -F pbf - --object-type node -o "$compact"
else
    osmium renumber "${sources[0]}" --object-type node -o "$compact"
fi
rm -- "${sources[@]}"

for chunk in "$work"/extract-*.json; do
    osmium extract --config "$chunk" --directory "$work" --strategy smart "$compact"
    while read -r file; do
        export PART="${file%.osm.pbf}"
        echo "Rendering $BATCH/$PART"
        mv "$work/$file" "$RUNNER_TEMP/region.osm.pbf"
        bash render-container.sh
        rm "$RUNNER_TEMP/region.osm.pbf"
    done < <(jq -r '.extracts[].output' "$chunk")
done
rm "$compact"
find "$OUTPUT/tiles" -name '*.png' -print0 | xargs -0 pngcheck -q
