"""Checks for direct sprite selection and the archive format consumed by worker.mjs."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import lowzoom
import packs

with patch.dict(os.environ, CITY="chisinau"):
    import deploy


class PackTest(unittest.TestCase):
    def test_region_fills_only_gaps_in_city_coverage(self):
        cities = Path(__file__).resolve().parents[1] / "cities"
        config = json.loads((cities / "lviv-region.json").read_text())
        _, coords = lowzoom.plan(dict(config, areas={"region": config}), cities)
        sprites = {z: {(x // 2, y // 2) for x, y in points} for z, points in coords.items()}
        self.assertEqual({z: len(points) for z, points in sprites.items()}, {14: 5098, 15: 19775, 16: 77719})
        self.assertEqual(packs.minimum_files(sprites, 15), 6802)
        for city in config["exclude"]:
            worker = json.loads((cities / f"{city}.json").read_text())
            for z in coords:
                self.assertFalse(coords[z] & lowzoom.rectangle(worker, z))

    def test_sparse_index_and_promotion_under_a_tight_budget(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            points = {14: [(1, 2)], 15: [(1, 2), (2, 2), (7, 7)], 16: [(8, 8), (15, 15)]}
            for z, coords in points.items():
                for x, y in coords:
                    path = root / "tiles" / str(z) / str(x) / f"{y}.png"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(bytes([x]) * x)
            stats = packs.package(root, points, 15, 4)
            self.assertEqual(stats["asset_count"], 4)
            self.assertEqual(stats["direct_by_zoom"], {14: 1, 15: 1})
            self.assertTrue((root / "tiles/14/1/2.png").is_file())
            self.assertTrue((root / "tiles/15/7/7.png").is_file())
            for z, coords in points.items():
                for x, y in coords:
                    if (root / f"tiles/{z}/{x}/{y}.png").exists():
                        continue
                    px, py, index = packs.address(x, y)
                    data = (root / f"packs/{z}/{px}/{py}.bin").read_bytes()
                    offsets = packs.INDEX.unpack_from(data)
                    self.assertEqual(data[offsets[index]:offsets[index + 1]], bytes([x]) * x)

    def test_promote_from_an_oversized_pack_before_filling_spare_slots(self):
        with TemporaryDirectory() as directory, patch.object(packs, "MAX_BYTES", packs.INDEX.size + 8):
            root = Path(directory)
            directory = root / "tiles/16/1"
            directory.mkdir(parents=True)
            for y in range(3):
                (directory / f"{y}.png").write_bytes(bytes(3 + y))
            coords = {16: [(1, y) for y in range(3)]}
            with self.assertRaisesRegex(ValueError, "Too many assets"):
                packs.package(root, coords, 15, 1)
            stats = packs.package(root, coords, 15, 2)
            self.assertEqual(stats["direct_by_zoom"], {16: 1})
            self.assertTrue((directory / "2.png").is_file())
            self.assertLessEqual((root / "packs/16/0/0.bin").stat().st_size, packs.MAX_BYTES)

    def test_deployment_keeps_static_tiles_first_and_protects_packs(self):
        with (TemporaryDirectory() as folder,
              patch.dict(os.environ, OUTPUT=folder, RUNNER_TEMP=folder, TILE_ZONE_DEFAULT="tiles.example"),
              patch.object(deploy, "CITY", "lviv-region"), patch.object(deploy, "NAME", "map-lviv-region"),
              patch.object(deploy, "CONFIG", {"archive_min_zoom": 15}),
              patch.object(deploy, "ZOOMS", range(14, 17)), patch.object(deploy, "PNG_COUNT", 3),
              patch.object(deploy, "asset_bounds", return_value=(100, 110, 120, 130)),
              patch.object(deploy, "PUBLIC", Path(folder) / "public"),
              patch.object(deploy.subprocess, "run"), patch.object(deploy, "summary"),
              patch.object(deploy, "custom_domain"), patch.object(deploy, "check_routes"),
              patch.object(deploy, "active_version", return_value="v1")):
            root = Path(folder)
            for name in ("tiles/a.png", "packs/b.bin"):
                (root / name).parent.mkdir()
                (root / name).touch()
            (root / "statistics.json").write_text(json.dumps({
                "city": "lviv-region", "asset_count": 2, "png_count": 3, "tile_size": 512,
            }))
            (root / "wrangler-upload.ndjson").write_text(json.dumps({
                "type": "deploy", "worker_name": "map-lviv-region", "version_id": "v1",
            }))
            deploy.publish()
            config = json.loads((root / "wrangler.json").read_text())
            self.assertEqual(config["routes"][0]["pattern"], "osmhd-lviv-region.tiles.example")
            self.assertTrue(Path(config["main"]).is_file())
            self.assertEqual(config["assets"]["binding"], "ASSETS")
            self.assertEqual(config["assets"]["run_worker_first"], ["/packs/*"])
            self.assertEqual(set(config["vars"]["PACK_BOUNDS"]), {"15", "16"})
            self.assertIn(config["vars"]["TILE_EXPIRES"], (deploy.PUBLIC / "_headers").read_text())
