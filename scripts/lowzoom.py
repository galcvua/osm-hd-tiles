"""Sparse low-zoom coverage for a single PostGIS import."""

import json
import math
from collections import defaultdict


def xyz(point, zoom):
    lat, lon = point
    n = 2 ** zoom
    return (math.floor(n * (lon + 180) / 360),
            math.floor(n * (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2))


def bounds_at(area, zoom):
    extended = area.get("extended_bounds")
    return extended if extended and zoom >= extended["min_zoom"] else area


def rectangle(area, zoom):
    if not area["min_zoom"] <= zoom <= area["max_zoom"]:
        return set()
    margin = area["margin"]
    if zoom == area["min_zoom"]:
        margin = area.get("min_zoom_margin", margin)
    area = bounds_at(area, zoom)
    left, top = xyz(area["north_west"], zoom)
    right, bottom = xyz(area["south_east"], zoom)
    return {(x, y) for x in range(left - margin, right + margin + 1)
            for y in range(top - margin, bottom + margin + 1)}


def plan(config, cities):
    # Subtract each map's own Workers before taking the union. A neighbouring
    # map can still need an identical XYZ from the shared Worker.
    areas = {}
    tiles = defaultdict(set)
    for slug, area in config["areas"].items():
        dedicated = [json.loads((cities / f"{city}.json").read_text()) for city in area.get("exclude", [])]
        coords = {}
        for zoom in range(config["min_zoom"], config["max_zoom"] + 1):
            pending = rectangle(config | area, zoom)
            for worker in dedicated:
                pending -= rectangle(worker, zoom)
            if pending:
                coords[zoom] = pending
                tiles[zoom].update(pending)
        if coords:
            areas[slug] = coords
    return areas, tiles


def projected_extent(tiles, extent):
    # Include the label buffer at every zoom, even for disconnected edge tiles.
    boxes = []
    for zoom, coords in tiles.items():
        if coords:
            xs, ys = zip(*coords)
            boxes.append(extent(zoom, min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1))
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def coverage_geojson(areas, extent, bbox):
    # Dissolve overlapping boxes before clipping so intersections stay filled.
    features = []
    for slug, coords in areas.items():
        w, s, e, n = bbox(projected_extent(coords, extent))
        ring = [[w, s], [e, s], [e, n], [w, n], [w, s]]
        features.append({"type": "Feature", "properties": {"city": slug},
                         "geometry": {"type": "Polygon", "coordinates": [ring]}})
    return {"type": "FeatureCollection", "features": features}
