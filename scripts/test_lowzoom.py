"""Checks for the shared Worker and sparse coverage."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import lowzoom

with patch.dict(os.environ, CITY="chisinau"):
    import deploy
    import tiles


class LowZoomTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = json.loads((tiles.CITIES.parent / "lowzoom.json").read_text())
        cls.areas, cls.coords = lowzoom.plan(cls.config, tiles.CITIES)

    def test_unique_individual_tiles_under_the_worker_limit(self):
        assigned = {(z, x, y) for area in self.areas.values()
                    for z, coords in area.items() for x, y in coords}
        self.assertEqual(assigned, {(z, x, y) for z, coords in self.coords.items() for x, y in coords})
        self.assertEqual({z: len(coords) for z, coords in self.coords.items()},
                         {9: 66, 10: 167, 11: 1081, 12: 3089, 13: 10263})
        self.assertLess(len(assigned), tiles.MAX_FILES)
        self.assertIsNone(self.config.get("sprite_min_zoom"))

    def test_city_coverage_is_subtracted_before_merging_areas(self):
        for slug in ("lviv", "stryi"):
            city = json.loads((tiles.CITIES / f"{slug}.json").read_text())
            self.assertNotIn(lowzoom.xyz(city["land_point"], 13), self.coords[13])
        self.assertIn(lowzoom.xyz((50.45, 30.52), 13), self.coords[13])
        self.assertIn(lowzoom.xyz((49.75, 23.95), 9), self.coords[9])
        self.assertNotIn(lowzoom.xyz((50.45, 30.52), 9), self.coords[9])
        # One city has a dedicated Worker. Another needs the same XYZ.
        area = {"min_zoom": 11, "north_west": [50.85, 30.5], "south_east": [50.7, 30.6]}
        config = {"min_zoom": 11, "max_zoom": 11, "margin": 0, "areas": {
            "first": dict(area, exclude=["city"]), "second": area,
        }}
        with TemporaryDirectory() as folder:
            Path(folder, "city.json").write_text(json.dumps(dict(area, max_zoom=11, margin=0)))
            areas, coords = lowzoom.plan(config, Path(folder))
        self.assertEqual(set(areas), {"second"})
        self.assertEqual(areas["second"][11], coords[11])

    def test_clip_boxes_cover_each_tile_and_its_label_buffer(self):
        coverage = lowzoom.coverage_geojson(self.areas, tiles.extent, tiles.extract_bbox)
        self.assertEqual(len(coverage["features"]), len(self.config["areas"]))
        for feature in coverage["features"]:
            slug = feature["properties"]["city"]
            ring = feature["geometry"]["coordinates"][0]
            (west, south), (east, north) = ring[0], ring[2]
            for z, coords in self.areas[slug].items():
                for x, y in coords:
                    w, s, e, n = tiles.extract_bbox(tiles.extent(z, x, y, 1, 1))
                    self.assertTrue(west <= w + 1e-8 and south <= s + 1e-8)
                    self.assertTrue(east >= e - 1e-8 and north >= n - 1e-8)

    def test_shared_country_keys_match_city_downloads(self):
        regions, consumers = tiles.input_catalog()
        inputs = tiles.shared_inputs(regions, consumers, "2026-12")
        keys = {item["name"]: item["key"] for item in inputs}
        self.assertEqual(len(keys), len(self.config["extracts"]))
        for country, city, field in [
            ("moldova", "chisinau", "sources"), ("romania", "iasi", "sources"),
            ("slovakia", "uzhhorod", "neighbor_sources"), ("hungary", "budapest", "sources"),
            ("lithuania", "vilnius", "sources"), ("czech-republic", "prague", "sources"),
        ]:
            config = json.loads((tiles.CITIES / f"{city}.json").read_text())
            self.assertEqual(keys[country], tiles.shared_cache_keys(config, consumers, "2026-12")[field])
        self.assertEqual(keys["ukraine"], "")
        self.assertNotIn("oblast", regions["ukraine"][0])
        self.assertEqual(keys["malopolskie"], "")

    def test_every_extract_has_a_source_outside_geofabrik(self):
        regions, _ = tiles.input_catalog()
        for region in self.config["extracts"]:
            with self.subTest(region=region):
                urls = regions[region]
                self.assertTrue(any("download.geofabrik.de/" not in url for url in urls))
                if "/" in region:
                    self.assertEqual(urls[0], f"https://data.bbbike.org/osm/pbf/region/europe/{region}.osm.pbf")
                    self.assertGreaterEqual(len(urls), 2)
        self.assertIn("https://download.openstreetmap.fr/extracts/europe/poland/kujawsko_pomorskie-latest.osm.pbf",
                      regions["poland/kujawsko-pomorskie"])

    def test_shared_package_rejects_a_missing_tile(self):
        with (TemporaryDirectory() as folder, patch.object(tiles, "SHARED", True),
              patch.object(tiles, "ALL_TILES", {11: {(1200, 689)}}, create=True),
              patch.object(tiles, "ZOOMS", [11])):
            root = Path(folder) / "tiles"
            root.mkdir()
            (root / "render.json").write_text(json.dumps({"city": tiles.CITY}))
            with self.assertRaises(FileNotFoundError):
                tiles.package(Path(folder))

    def test_shared_domains_and_quarterly_renewal(self):
        with (patch.object(deploy, "CITY", "lowzoom"),
              patch.object(deploy, "REFRESH_MONTHS", self.config["refresh_months"]),
              patch.dict(os.environ, TILE_ZONE_DEFAULT="a.example", TILE_ZONE_KHARKIV="b.example",
                         TILE_ZONE_INTERNATIONAL="c.example")):
            self.assertEqual(set(deploy.tile_hosts()), {f"osmhd-lowzoom.{s}.example" for s in "abc"})
            self.assertEqual(deploy.tile_expiry(deploy.datetime(2026, 12, 28)), "Fri, 05 Mar 2027 00:00:00 GMT")
            with patch.dict(os.environ, TILE_ZONE_DEFAULT="b.example"):
                with self.assertRaisesRegex(ValueError, "distinct"):
                    deploy.tile_hosts()

    def test_publish_attaches_three_custom_domains_to_one_worker(self):
        with (TemporaryDirectory() as folder, patch.object(deploy, "CITY", "lowzoom"),
              patch.object(deploy, "NAME", "test-lowzoom"),
              patch.dict(os.environ, RUNNER_TEMP=folder, OUTPUT=folder, TILE_ZONE_DEFAULT="a.example",
                         TILE_ZONE_KHARKIV="b.example", TILE_ZONE_INTERNATIONAL="c.example"),
              patch.object(deploy, "prepare_assets"), patch.object(deploy, "summary"),
              patch.object(deploy.subprocess, "run") as wrangler,
              patch.object(deploy, "custom_domain", return_value={"enabled": True, "previews_enabled": False}) as domain,
              patch.object(deploy, "cloudflare", return_value={"enabled": False, "previews_enabled": False}),
              patch.object(deploy, "active_version", return_value="v1")):
            Path(folder, "wrangler-upload.ndjson").write_text(json.dumps({
                "type": "deploy", "worker_name": "test-lowzoom", "version_id": "v1",
            }))
            deploy.publish()
            wrangler.assert_called_once()
            config = json.loads(Path(folder, "wrangler.json").read_text())
            self.assertEqual(config["name"], "test-lowzoom")
            self.assertFalse(config["workers_dev"])
            self.assertFalse(config["preview_urls"])
            self.assertEqual(config["routes"], [
                {"pattern": host, "custom_domain": True, "enabled": True, "previews_enabled": False}
                for host in deploy.tile_hosts()
            ])
            self.assertCountEqual([call.args[0] for call in domain.call_args_list], deploy.tile_hosts())
