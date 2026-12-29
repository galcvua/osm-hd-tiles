"""Render indexed PNG tiles with Mapnik and validate the tileset on the runner."""

import argparse
import json
import math
import os
import re
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import lowzoom
import packs
from lowzoom import xyz

CITY = os.environ["CITY"]
if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", CITY):
    raise ValueError("Invalid city slug")
CITIES = Path(__file__).resolve().parents[1] / "cities"
SHARED = CITY == "lowzoom"
CONFIG = json.loads((CITIES.parent / "lowzoom.json" if SHARED else CITIES / f"{CITY}.json").read_text())
ARCHIVE_MIN_ZOOM = CONFIG.get("archive_min_zoom")
if SHARED:
    AREAS, ALL_TILES = lowzoom.plan(CONFIG, CITIES)
    SEA_POINTS = [area["sea_point"] for area in CONFIG["areas"].values() if "sea_point" in area]
else:
    SEA_POINTS = [CONFIG["sea_point"]] if CONFIG.get("sea_point") else []
    NORTH_WEST = CONFIG["north_west"]
    SOUTH_EAST = CONFIG["south_east"]
LAND_POINT = CONFIG.get("land_point")
ZOOMS = range(CONFIG["min_zoom"], CONFIG["max_zoom"] + 1)
SPRITE_MIN_ZOOM = CONFIG.get("sprite_min_zoom")
MARGIN = CONFIG["margin"]
MIN_ZOOM_MARGIN = CONFIG.get("min_zoom_margin", MARGIN)
MAX_FILES = 20_000
HALF_WORLD = math.pi * 6378137
TILE_SIZES = {"hd": 512, "low-res": 256}
# PNG color type 3 is indexed. Mapnik can use fewer bits for small palettes.
INDEXED_FORMATS = {bytes((depth, 3)) for depth in (1, 2, 4, 8)}
BLOCK = 4


def bounds(zoom, margin):
    area = lowzoom.bounds_at(CONFIG, zoom)
    left, top = xyz(area["north_west"], zoom)
    right, bottom = xyz(area["south_east"], zoom)
    return left - margin, top - margin, right + margin, bottom + margin


def coverage(zoom):
    """Inclusive XYZ bounds with the configured tile margin."""
    return bounds(zoom, MIN_ZOOM_MARGIN if zoom == ZOOMS.start else MARGIN)


def sprite_span(zoom, sprite_min_zoom):
    return 2 if sprite_min_zoom is not None and zoom >= sprite_min_zoom else 1


def span(zoom):
    return sprite_span(zoom, SPRITE_MIN_ZOOM)


def archive_plan(city, config, cities):
    # Subtract city coverage before rounding to physical PNG coordinates.
    areas, remaining = lowzoom.plan(dict(config, areas={city: config}), cities)
    assets = {}
    fixed = {}
    core = config.copy()
    extended = core.pop("extended_bounds", None)
    for z, points in remaining.items():
        scale = sprite_span(z, config.get("sprite_min_zoom"))
        assets[z] = sorted({(x // scale, y // scale) for x, y in points})
        if extended and z >= config["archive_min_zoom"]:
            fixed[z] = {(x // scale, y // scale) for x, y in lowzoom.rectangle(core, z)}
    return areas, assets, fixed


if ARCHIVE_MIN_ZOOM is not None:
    AREAS, PACKED_ASSETS, FIXED = archive_plan(CITY, CONFIG, CITIES)


def png_header(zoom, size):
    pixels = size * span(zoom)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", pixels, pixels)


def asset_bounds(zoom):
    # A sprite at (x, y) contains XYZ tiles (2x, 2y) through (2x+1, 2y+1).
    # Round out to whole sprites without extending the advertised tile coverage.
    scale = span(zoom)
    return tuple(value // scale for value in coverage(zoom))


def asset_count():
    if ARCHIVE_MIN_ZOOM is not None:
        return sum(map(len, PACKED_ASSETS.values()))
    if SHARED:
        return sum(map(len, ALL_TILES.values()))
    count = 0
    for zoom in ZOOMS:
        left, top, right, bottom = asset_bounds(zoom)
        count += (right - left + 1) * (bottom - top + 1)
    return count


def zone_secret(config):
    zone = config.get("zone", "default")
    if zone not in ("default", "international", "kharkiv"):
        raise ValueError("Unknown tile zone")
    return f"TILE_ZONE_{zone.upper()}"


def region_sources(region, cities):
    """Use a city's provider list only if its primary download covers the full extract."""
    name = region.split("/")[-1]
    geofabrik = f"https://download.geofabrik.de/europe/{region}/{name}-latest.osm.pbf"
    bbbike = f"https://data.bbbike.org/osm/pbf/region/europe/{region}.osm.pbf"
    france = f"https://download.openstreetmap.fr/extracts/europe/{region.replace('-', '_')}-latest.osm.pbf"
    for city in cities:
        for field in ("sources", "neighbor_sources"):
            urls = city.get(field)
            if urls and urls[0] in (geofabrik, france) and geofabrik in urls:
                return urls
    # Preserve the country directory for state and province extracts.
    if region.startswith("poland/"):
        return [bbbike, france, geofabrik]
    return [bbbike, geofabrik]


def input_catalog():
    cities = [json.loads(path.read_text()) for path in sorted(CITIES.glob("*.json"))]
    extracts = json.loads((CITIES.parent / "lowzoom.json").read_text())["extracts"]
    for city in cities:
        extracts.extend(city.get("extracts", []))
    regions = {region: region_sources(region, cities) for region in dict.fromkeys(extracts)}
    consumers = cities + [{"sources": regions[region]} for region in extracts]
    return regions, consumers


def shared_cache_keys(config, cities, month):
    # A primary source in one city can be a neighbouring extract in another.
    fields = ("sources", "neighbor_sources")
    keys = {}
    for field in fields:
        urls = config.get(field)
        if urls and sum(urls == city.get(other) for city in cities for other in fields) > 1:
            keys[field] = f"map-v1-{month}-" + "|".join(urls)
    if config.get("areas") or (config.get("sea_point") and sum(bool(city.get("sea_point")) for city in cities) > 1):
        keys["water"] = f"map-v1-{month}-water-polygons-split-3857"
    return keys


def shared_inputs(regions, consumers, month):
    result = []
    for region, urls in regions.items():
        keys = shared_cache_keys({"sources": urls}, consumers, month)
        result.append({"name": region.split("/")[-1], "urls": urls, "key": keys.get("sources", "")})
    return result


def check_config():
    if SHARED:
        count = asset_count()
        if not 0 < count <= MAX_FILES or SPRITE_MIN_ZOOM is not None:
            raise ValueError(f"Expected 1–{MAX_FILES:,} individual low-zoom PNGs, got {count:,}")
        return count
    north, west = NORTH_WEST
    south, east = SOUTH_EAST
    if not (-85.05 <= south < north <= 85.05 and -180 <= west < east <= 180):
        raise ValueError(f"Invalid bounds for {CITY}")
    if not ZOOMS or ZOOMS.start < 0 or ZOOMS.stop > 23 or min(MIN_ZOOM_MARGIN, MARGIN) < 0:
        raise ValueError(f"Invalid zoom range or margin for {CITY}")
    if SPRITE_MIN_ZOOM is not None and (type(SPRITE_MIN_ZOOM) is not int or SPRITE_MIN_ZOOM not in ZOOMS):
        raise ValueError(f"Invalid sprite zoom for {CITY}")
    if extended := CONFIG.get("extended_bounds"):
        top, left = extended["north_west"]
        bottom, right = extended["south_east"]
        if not (extended["min_zoom"] in ZOOMS and -85.05 <= bottom <= south < north <= top <= 85.05
                and -180 <= left <= west < east <= right <= 180):
            raise ValueError(f"Invalid extended bounds for {CITY}")
    if not CONFIG.get("sources") and not CONFIG.get("extracts"):
        raise ValueError(f"Missing download sources for {CITY}")
    if CONFIG.get("refresh_months", 1) < 1:
        raise ValueError(f"Invalid refresh interval for {CITY}")
    lat, lon = LAND_POINT
    if not (south <= lat <= north and west <= lon <= east):
        raise ValueError(f"Land point outside {CITY}")
    # A coastal tile may only be present in the lowest zoom's margin.
    for point in SEA_POINTS:
        x, y = xyz(point, ZOOMS.start)
        left, top, right, bottom = coverage(ZOOMS.start)
        if not (left <= x <= right and top <= y <= bottom):
            raise ValueError(f"Sea point outside rendered tiles for {CITY}")
    count = asset_count()
    files = count
    if ARCHIVE_MIN_ZOOM is not None:
        if ARCHIVE_MIN_ZOOM not in ZOOMS or set(PACKED_ASSETS) != set(ZOOMS):
            raise ValueError(f"Invalid archive coverage for {CITY}")
        files = packs.minimum_files(PACKED_ASSETS, ARCHIVE_MIN_ZOOM, FIXED)
    if files > MAX_FILES:
        raise ValueError(f"{CITY} requires at least {files:,} files. Reduce coverage to at most {MAX_FILES:,}.")
    return count


def asset_coordinates(zoom):
    if ARCHIVE_MIN_ZOOM is not None:
        return PACKED_ASSETS[zoom]
    if SHARED:
        return sorted(ALL_TILES.get(zoom, ()))
    left, top, right, bottom = asset_bounds(zoom)
    return [(x, y) for x in range(left, right + 1) for y in range(top, bottom + 1)]


def metatiles(zoom):
    # Mapnik always renders BLOCK x BLOCK logical tiles at the requested zoom.
    # Sprite boundaries align with the metatile grid, including at city edges.
    scale = span(zoom)
    groups = defaultdict(list)
    for x, y in asset_coordinates(zoom):
        left = x * scale // BLOCK * BLOCK
        top = y * scale // BLOCK * BLOCK
        groups[left, top].append((x, y))
    return groups


def extent(zoom, x, y, columns=BLOCK, rows=BLOCK):
    # EPSG:3857. The buffer lets symbols outside a metatile cross its edges.
    width = 2 * HALF_WORLD / 2 ** zoom
    margin = width / 2
    west, north = x * width - HALF_WORLD, HALF_WORLD - y * width
    return west - margin, north - rows * width - margin, west + columns * width + margin, north + margin


def extract_extent():
    if SHARED:
        return lowzoom.projected_extent(ALL_TILES, extent)
    if "extended_bounds" in CONFIG:
        return lowzoom.projected_extent(AREAS[CITY], extent)
    # Include the wider of the first-zoom border and the border at subsequent zooms.
    left, top, right, bottom = bounds(ZOOMS.start, max(MIN_ZOOM_MARGIN, MARGIN))
    return extent(ZOOMS.start, left, top, right - left + 1, bottom - top + 1)


def extract_bbox(box=None):
    west, south, east, north = box or extract_extent()

    def latitude(y):
        return math.degrees(math.atan(math.sinh(y * math.pi / HALF_WORLD)))

    return west * 180 / HALF_WORLD, latitude(south), east * 180 / HALF_WORLD, latitude(north)


def import_ocean():
    # Carto expects Web Mercator polygons in the PostGIS column water_polygons.way.
    subprocess.run([
        "ogr2ogr", "-f", "PostgreSQL", "PG:dbname=gis", "/coast/water_polygons.shp",
        "-spat", *map(str, extract_extent()), "-a_srs", "EPSG:3857", "-nlt", "PROMOTE_TO_MULTI",
        "-nln", "water_polygons", "-lco", "GEOMETRY_NAME=way",
    ], check=True)
    for point in SEA_POINTS:
        lat, lon = map(float, point)
        check = ("SELECT EXISTS (SELECT FROM water_polygons WHERE ST_Intersects(way, "
                 f"ST_Transform(ST_SetSRID(ST_Point({lon}, {lat}), 4326), 3857)))")
        result = subprocess.check_output(["psql", "-XAt", "-d", "gis", "-c", check], text=True)
        if result.strip() != "t":
            raise ValueError(f"Missing ocean coverage at {point} for {CITY}")


def patch_layer_query(style, layer, original, replacement):
    table = style.find(f"Layer[@name='{layer}']/Datasource/Parameter[@name='table']")
    if table is None or not table.text or table.text.count(original) != 1:
        raise ValueError(f"Unexpected Carto {layer} query")
    table.text = table.text.replace(original, replacement)


def load_style():
    style = ET.parse("mapnik.xml").getroot()
    # Leave residential fills and icons alone. Only place points label districts.
    patch_layer_query(style, "text-point", "WHERE feature IS NOT NULL", "WHERE feature <> 'landuse_residential'")
    # Carto shows quarters at z14–16. Defer neighbourhoods until z17.
    patch_layer_query(style, "placenames-small", "'quarter', 'neighbourhood'",
                      "CASE WHEN !scale_denominator! >= 5000 THEN 'quarter' ELSE 'neighbourhood' END")
    skipped = {"icesheet-poly", "icesheet-outlines", "necountries"}
    if SEA_POINTS:
        # Use the same detailed polygons for Carto's low-zoom ocean layer.
        if style.find("Layer[@name='ocean']") is None:
            raise ValueError("Missing Carto ocean layer")
        for table in style.findall("Layer[@name='ocean-lz']/Datasource/Parameter[@name='table']"):
            table.text = table.text.replace("simplified_water_polygons", "water_polygons")
    else:
        skipped.update({"ocean-lz", "ocean"})
    for layer in style.findall("Layer"):
        if layer.get("name") in skipped:
            style.remove(layer)
    return ET.tostring(style, encoding="unicode")


def render_metatiles(output, size, worker=0, workers=1):
    import mapnik

    buffer = size // 2
    side = BLOCK * size + 2 * buffer
    mapnik.register_fonts("/usr/share/fonts")
    canvas = mapnik.Map(side, side)
    mapnik.load_map_from_string(canvas, load_style(), False, str(Path.cwd()))
    detail = defaultdict(set)
    for z in ZOOMS:
        if LAND_POINT:
            sample_x, sample_y = xyz(LAND_POINT, z)
        scale = span(z)
        pixels = scale * size
        groups = metatiles(z)
        if worker == 0:
            print(f"z{z} — rendering {len(groups)} metatiles", flush=True)
        for index, ((left, top), assets) in enumerate(groups.items()):
            if index % workers != worker:
                continue
            if ARCHIVE_MIN_ZOOM is not None and index and (index // workers) % 500 == 0:
                print(f"z{z} renderer {worker + 1}/{workers} — {index // workers} metatiles done", flush=True)
            canvas.zoom_to_box(mapnik.Box2d(*extent(z, left, top)))
            image = mapnik.Image(side, side)
            mapnik.render(canvas, image, size // 256)
            if LAND_POINT and left <= sample_x < left + BLOCK and top <= sample_y < top + BLOCK:
                sample = image.view(buffer + (sample_x - left) * size, buffer + (sample_y - top) * size, size, size)
                if sample.is_solid():
                    raise ValueError(f"Blank tile at {LAND_POINT} at z{z}")
            for x, y in assets:
                path = output / "tiles" / str(z) / str(x) / f"{y}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                dx = buffer + (x * scale - left) * size
                dy = buffer + (y * scale - top) * size
                tile = image.view(dx, dy, pixels, pixels)
                if SHARED and not tile.is_solid():
                    detail[z].add((x, y))
                tile.save(str(path), "png8")

    if SHARED:
        for slug, area in AREAS.items():
            if not any(coords & detail[z] for z, coords in area.items()):
                raise ValueError(f"No detail in {slug}")


def render(output, size):
    started = time.monotonic()
    if ARCHIVE_MIN_ZOOM is None:
        render_metatiles(output, size)
    else:
        # Each process initializes its own Mapnik canvas and PostGIS connections.
        # Leave one CPU available for PostgreSQL on the hosted runner.
        from concurrent.futures import ProcessPoolExecutor
        workers = min(3, max(1, len(os.sched_getaffinity(0)) - 1))
        with ProcessPoolExecutor(max_workers=workers) as pool:
            jobs = [pool.submit(render_metatiles, output, size, i, workers) for i in range(workers)]
            for job in jobs:
                job.result()

    # The container cgroup includes both the import and PostgreSQL during rendering.
    peak = Path("/sys/fs/cgroup/memory.peak")
    path = output / "tiles" / "render.json"
    metrics = {
        "city": CITY,
        "render_seconds": round(time.monotonic() - started, 2),
        "container_peak_memory_bytes": int(peak.read_text()) if peak.exists() else None,
    }
    path.write_text(json.dumps(metrics))


def package(output, size):
    root = output / "tiles"
    metrics = root / "render.json"
    stats = json.loads(metrics.read_text())
    if stats["city"] != CITY:
        raise ValueError(f"Expected rendered tiles for {CITY}")
    counts = {}
    total = 0
    for z in ZOOMS:
        assets = asset_coordinates(z)
        counts[z] = len(assets)
        header = png_header(z, size)
        pixels = size * span(z)
        for x, y in assets:
            path = root / str(z) / str(x) / f"{y}.png"
            with path.open("rb") as stream:
                if stream.read(len(header)) != header or stream.read(2) not in INDEXED_FORMATS:
                    raise ValueError(f"Expected an indexed {pixels}x{pixels} PNG at {path}")
            total += path.stat().st_size
    count = sum(counts.values())
    if sum(1 for _ in root.rglob("*.png")) != count:
        raise ValueError("Unexpected tiles in output")
    stats.update(tile_size=size, asset_count=count, assets_by_zoom=counts,
                 pixels_per_side_by_zoom={z: size * span(z) for z in ZOOMS},
                 total_png_bytes=total, average_png_bytes=round(total / count))
    if ARCHIVE_MIN_ZOOM is not None:
        stats["png_count"] = count
        stats.update(packs.package(output, PACKED_ASSETS, ARCHIVE_MIN_ZOOM, MAX_FILES, FIXED))
    (output / "statistics.json").write_text(json.dumps(stats, indent=2) + "\n")
    metrics.unlink()


def render_all(output, resolutions):
    if SEA_POINTS:
        import_ocean()
    for resolution in resolutions:
        print(f"Rendering {CITY} ({resolution})", flush=True)
        destination = output / resolution
        (destination / "tiles").mkdir(parents=True)
        render(destination, TILE_SIZES[resolution])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("plan")
    for action in ("render", "package"):
        command = commands.add_parser(action)
        command.add_argument("output", type=Path)
        command.add_argument("resolutions", nargs="+", choices=TILE_SIZES)
    args = parser.parse_args()
    count = check_config()
    if args.action == "plan":
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        regions, consumers = input_catalog()
        print(f"{CITY} · {count:,} PNGs at z{ZOOMS.start}–{ZOOMS.stop - 1}")
        if ARCHIVE_MIN_ZOOM is not None:
            minimum = packs.minimum_files(PACKED_ASSETS, ARCHIVE_MIN_ZOOM, FIXED)
            print(f"{minimum:,} assets before promoting individual sprites, limit {MAX_FILES:,}")
        keys = shared_cache_keys(CONFIG, consumers, month)
        if CONFIG.get("extracts"):
            work = Path(os.environ["RUNNER_TEMP"]) / "map-extracts"
            work.mkdir(exist_ok=True)
            inputs = shared_inputs({r: regions[r] for r in CONFIG["extracts"]}, consumers, month)
            (work / "inputs.json").write_text(json.dumps(inputs))
            boxes = lowzoom.coverage_geojson(AREAS, extent, extract_bbox)
            (work / "coverage.geojson").write_text(json.dumps(boxes))
            keys.update({i["name"].replace("-", "_"): i["key"] for i in inputs if i["key"]})
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            print("bbox=" + ",".join(map(str, extract_bbox())), file=stream)
            print(f"coastal={str(bool(SEA_POINTS)).lower()}", file=stream)
            print(f"archives={str(ARCHIVE_MIN_ZOOM is not None).lower()}", file=stream)
            print(f"merge={str(bool(CONFIG.get('extracts'))).lower()}", file=stream)
            print(f"neighbor={str(bool(CONFIG.get('neighbor_sources'))).lower()}", file=stream)
            for field, key in keys.items():
                print(f"{field}_cache={key}", file=stream)
    elif args.action == "render":
        render_all(args.output, args.resolutions)
    else:
        for resolution in args.resolutions:
            package(args.output / resolution, TILE_SIZES[resolution])
