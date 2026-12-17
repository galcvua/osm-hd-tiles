"""Run with python3 -m unittest from scripts."""

import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

with patch.dict(os.environ, CITY="chisinau"):
    import deploy
    import tiles as chisinau


class CityTest(unittest.TestCase):
    def test_package_requires_indexed_tiles_including_small_palettes(self):
        # Only the PNG header is inspected here. The workflow runs pngcheck separately.
        with TemporaryDirectory() as directory, patch.object(chisinau, "ZOOMS", range(10, 11)):
            output = Path(directory)
            root = output / "tiles"
            paths = [root / "10" / str(x) / f"{y}.png" for x, y in chisinau.coordinates(10)]
            for path, depth in zip(paths, (1, 2, 4, 8), strict=True):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(chisinau.PNG_HEADER + bytes((depth, 3)))
            (root / "render.json").write_text('{"city": "chisinau"}')
            paths[-1].write_bytes(chisinau.PNG_HEADER + bytes((8, 6)))
            with self.assertRaisesRegex(ValueError, "indexed"):
                chisinau.package(output)

            paths[-1].write_bytes(chisinau.PNG_HEADER + bytes((8, 3)))
            chisinau.package(output)
            self.assertTrue((output / "statistics.json").is_file())

    def test_chisinau_keeps_higher_zoom_margins_in_the_import(self):
        self.assertEqual(chisinau.check_config(), 6_486)
        self.assertEqual(chisinau.coverage(10), (593, 359, 594, 360))
        west, south, east, north = chisinau.extract_extent()
        for zoom in chisinau.ZOOMS:
            x, y, right, bottom = chisinau.coverage(zoom)
            bounds = chisinau.extent(zoom, x, y, right - x + 1, bottom - y + 1)
            self.assertTrue(west <= bounds[0] and south <= bounds[1])
            self.assertTrue(east >= bounds[2] and north >= bounds[3])

    def test_renewal_and_cache_expiry_across_new_year(self):
        created = datetime(2026, 12, 31, 18, tzinfo=timezone.utc)
        self.assertEqual(deploy.tile_expiry(created), "Tue, 05 Jan 2027 00:00:00 GMT")
        with patch.object(deploy, "REFRESH_MONTHS", 3):
            self.assertEqual(deploy.renewal_month(created), datetime(2027, 3, 1, tzinfo=timezone.utc))
            self.assertEqual(deploy.tile_expiry(created), "Fri, 05 Mar 2027 00:00:00 GMT")
