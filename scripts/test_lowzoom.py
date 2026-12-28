"""Checks for the shared Worker and sparse tile batches."""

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
        cls.batches, cls.coords = lowzoom.plan(cls.config, tiles.CITIES)

    def test_unique_individual_tiles_under_the_worker_limit(self):
        assigned = [(z, x, y) for parts in self.batches.values() for part in parts.values()
                    for z, coords in part.items() for x, y in coords]
        self.assertEqual(len(assigned), len(set(assigned)))
        self.assertEqual(set(assigned), {(z, x, y) for z, coords in self.coords.items() for x, y in coords})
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
        config = {"min_zoom": 11, "max_zoom": 11, "margin": 0, "batches": {
            "test": {"areas": {"first": dict(area, exclude=["city"]), "second": area}},
        }}
        with TemporaryDirectory() as folder:
            Path(folder, "city.json").write_text(json.dumps(dict(area, max_zoom=11, margin=0)))
            parts, coords = lowzoom.plan(config, Path(folder))
        self.assertEqual(set(parts["test"]), {"second"})
        self.assertEqual(set(parts["test"]["second"][11]), coords[11])

    def test_bounded_imports_cover_the_assigned_tiles_and_buffer(self):
        for parts in self.batches.values():
            for name, part in parts.items():
                with self.subTest(part=name):
                    west, south, east, north = lowzoom.projected_extent(part, tiles.extent)
                    self.assertLess(east - west, 250000)
                    self.assertLess(north - south, 250000)
                    for z, coords in part.items():
                        for x, y in coords:
                            l, t, r, b = tiles.extent(z, x, y, 1, 1)
                            self.assertTrue(west <= l + 1e-6 and south <= t + 1e-6)
                            self.assertTrue(east >= r - 1e-6 and north >= b - 1e-6)

    def test_shared_package_rejects_a_missing_batch(self):
        with (TemporaryDirectory() as folder, patch.object(tiles, "SHARED", True),
              patch.object(tiles, "SELECTED", {11: {(1200, 689)}}, create=True),
              patch.object(tiles, "ZOOMS", [11])):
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
