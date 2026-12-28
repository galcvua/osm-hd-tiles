#!/usr/bin/env bash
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
