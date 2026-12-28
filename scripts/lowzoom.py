"""Sparse low-zoom coverage, partitioned for independent PostGIS imports."""

import json
import math
from collections import defaultdict


def xyz(point, zoom):
    lat, lon = point
    n = 2 ** zoom
    return (math.floor(n * (lon + 180) / 360),
            math.floor(n * (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2))


def rectangle(area, zoom):
    if not area["min_zoom"] <= zoom <= area["max_zoom"]:
        return set()
    margin = area["margin"]
    if zoom == area["min_zoom"]:
        margin = area.get("min_zoom_margin", margin)
    left, top = xyz(area["north_west"], zoom)
    right, bottom = xyz(area["south_east"], zoom)
    return {(x, y) for x in range(left - margin, right + margin + 1)
            for y in range(top - margin, bottom + margin + 1)}


def plan(config, cities):
    # Subtract each map's own Workers before taking the union. A neighbouring
    # map can still need an identical XYZ from the shared Worker.
    seen = defaultdict(set)
    batches = {}
    for batch, settings in config["batches"].items():
        parts = defaultdict(lambda: defaultdict(list))
        for slug, area in settings["areas"].items():
            dedicated = [json.loads((cities / f"{city}.json").read_text()) for city in area.get("exclude", [])]
            for zoom in range(config["min_zoom"], config["max_zoom"] + 1):
                pending = rectangle(config | area, zoom)
                for worker in dedicated:
                    pending -= rectangle(worker, zoom)
                for x, y in sorted(pending - seen[zoom]):
                    # Subdivide the two regional maps on z8 tile boundaries.
                    # At z10+ these also align with the 4x4 metatile grid.
                    part = slug
                    if "partition_zoom" in settings:
                        shift = zoom - settings["partition_zoom"]
                        part = f"cell-{x >> shift}-{y >> shift}"
                    parts[part][zoom].append((x, y))
                seen[zoom].update(pending)
        if not parts:
            raise ValueError(f"No shared tiles for {batch}")
        batches[batch] = parts
    return batches, seen


def projected_extent(tiles, extent):
    # Include the label buffer at every zoom, even for disconnected edge tiles.
    boxes = []
    for zoom, coords in tiles.items():
        if coords:
            xs, ys = zip(*coords)
            boxes.append(extent(zoom, min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1))
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def write_extracts(folder, parts, extent, bbox):
    folder.mkdir(parents=True, exist_ok=True)
    extracts = [{"output": f"{part}.osm.pbf", "bbox": bbox(projected_extent(coords, extent))}
                for part, coords in parts.items()]
    # Bound the number of simultaneous Osmium node bitsets on the runner.
    for start in range(0, len(extracts), 6):
        (folder / f"extract-{start}.json").write_text(json.dumps({"extracts": extracts[start:start + 6]}))
