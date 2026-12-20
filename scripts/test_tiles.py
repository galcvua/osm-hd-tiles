"""Run with python3 -m unittest from scripts."""

import os
import sqlite3
import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

with patch.dict(os.environ, CITY="chisinau"):
    import deploy
    import tiles as chisinau


class MapInputCacheTest(unittest.TestCase):
    def test_monthly_keys_follow_the_download_across_cities_and_roles(self):
        moldova = ["https://example.org/moldova.osm.pbf"]
        romania = ["https://example.org/romania.osm.pbf"]
        chisinau_config = {"sources": moldova}
        iasi = {"sources": romania, "neighbor_sources": moldova}
        cities = [chisinau_config, iasi, {"sources": romania}]
        keys = chisinau.shared_cache_keys(iasi, cities, "2026-12")
        self.assertEqual(keys["neighbor_sources"],
                         chisinau.shared_cache_keys(chisinau_config, cities, "2026-12")["sources"])
        self.assertNotEqual(keys["sources"], keys["neighbor_sources"])
        january = chisinau.shared_cache_keys(iasi, cities, "2027-01")
        self.assertTrue(set(keys.values()).isdisjoint(january.values()))

    def test_only_shared_inputs_are_cached(self):
        coastal = {"sources": ["a"], "sea_point": [1, 2]}
        inland = {"sources": ["b"], "neighbor_sources": ["c"]}
        cities = [coastal, inland]
        for city in cities:
            self.assertEqual(chisinau.shared_cache_keys(city, cities, "2026-12"), {})
        other = {"sources": ["d"], "sea_point": [3, 4]}
        cities.append(other)
        keys = chisinau.shared_cache_keys(coastal, cities, "2026-12")
        self.assertEqual(list(keys), ["water"])
        self.assertEqual(keys, chisinau.shared_cache_keys(other, cities, "2026-12"))
        self.assertEqual(chisinau.shared_cache_keys(inland, cities, "2026-12"), {})


class ZoneTest(unittest.TestCase):
    def test_zone_selection(self):
        self.assertEqual(chisinau.zone_secret({}), "TILE_ZONE_DEFAULT")
        self.assertEqual(chisinau.zone_secret({"zone": "default"}), "TILE_ZONE_DEFAULT")
        self.assertEqual(chisinau.zone_secret(chisinau.CONFIG), "TILE_ZONE_INTERNATIONAL")
        self.assertEqual(chisinau.zone_secret({"zone": "kharkiv"}), "TILE_ZONE_KHARKIV")
        with self.assertRaisesRegex(ValueError, "Unknown tile zone"):
            chisinau.zone_secret({"zone": "typo"})

    def test_route_uses_city_and_selected_suffix(self):
        with patch.dict(os.environ, TILE_ZONE="maps.example.org"):
            self.assertEqual(deploy.tile_host(), "osmhd-chisinau.maps.example.org")

    def test_invalid_suffix_fails_before_contacting_cloudflare(self):
        for suffix in ("", "https://example.org", "example.org/tiles", ".example.org", "example..org"):
            with (self.subTest(suffix=suffix), patch.dict(os.environ, TILE_ZONE=suffix),
                  patch.object(deploy, "cloudflare") as api):
                with self.assertRaisesRegex(ValueError, "TILE_ZONE_INTERNATIONAL"):
                    deploy.custom_domain()
                api.assert_not_called()


class DeploymentTest(unittest.TestCase):
    def test_only_scheduled_runs_skip_current_workers(self):
        for event, current, action in (
            ("workflow_dispatch", True, "deploy"),
            ("schedule", False, "deploy"),
            ("schedule", True, "skip"),
        ):
            with (self.subTest(event=event, current=current), TemporaryDirectory() as directory,
                  patch.dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_OUTPUT=f"{directory}/output"),
                  patch.object(deploy, "custom_domain", return_value={"enabled": True}),
                  patch.object(deploy, "active_version", return_value="v1"),
                  patch.object(deploy, "current_version", return_value=current) as check_age,
                  patch.object(deploy, "check_routes") as check_routes,
                  patch.object(deploy, "summary")):
                deploy.plan()
                self.assertEqual(Path(directory, "output").read_text(), f"action={action}\n")
                self.assertEqual(check_age.called, event == "schedule")
                self.assertEqual(check_routes.called, action == "skip")


class LabelTest(unittest.TestCase):
    def test_only_hide_nearby_residential_duplicates_at_place_zooms(self):
        query = "SELECT id FROM labels AS features WHERE feature IS NOT NULL ORDER BY id"
        style = ET.Element("Map")
        for layer in ("text-point", "amenity-points"):
            source = ET.SubElement(ET.SubElement(style, "Layer", name=layer), "Datasource")
            ET.SubElement(source, "Parameter", name="table").text = query
        with patch.object(ET, "parse", return_value=ET.ElementTree(style)):
            result = ET.fromstring(chisinau.load_style())
        self.assertEqual(result.findtext("Layer[@name='amenity-points']/Datasource/Parameter"), query)
        sql = result.findtext("Layer[@name='text-point']/Datasource/Parameter")

        # Use one-dimensional distances to exercise the renderer SQL without PostGIS.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("chr", 1, chr)
        db.create_function("ST_DWithin", 3, lambda a, b, radius: abs(a - b) <= radius)
        db.executescript("""
            CREATE TABLE planet_osm_point (place, name, way);
            INSERT INTO planet_osm_point VALUES ('quarter', 'A', 0), ('neighbourhood', 'B', 0);
            CREATE TABLE labels (id, feature, name, way, way_area);
            INSERT INTO labels VALUES
                (1, 'landuse_residential', 'A' || chr(10), 407, 100),
                (2, 'landuse_residential', 'B', 10, 100),
                (3, 'landuse_residential', 'A', 1200, 100),
                (4, 'landuse_residential', 'C', 0, 100),
                (5, 'landuse_residential', 'A', 0, NULL),
                (6, 'leisure_park', 'A', 0, 100),
                (7, 'amenity_school', 'B', 0, 100);
        """)
        for zoom in range(13, 21):
            with self.subTest(zoom=zoom):
                rows = db.execute(sql.replace("!scale_denominator!", str(559082264 / 2**zoom)))
                hidden = {1} if 14 <= zoom <= 16 else set()
                if 15 <= zoom <= 19:
                    hidden.add(2)
                self.assertEqual([row[0] for row in rows], sorted(set(range(1, 8)) - hidden))

    def test_unexpected_carto_style_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError, "text-point"):
            chisinau.filter_residential_labels(ET.Element("Map"))


class CityTest(unittest.TestCase):
    def test_sprite_grid_includes_partial_edges(self):
        self.assertEqual(chisinau.asset_bounds(15), chisinau.coverage(15))
        self.assertEqual(chisinau.asset_bounds(16), (18988, 11508, 19025, 11539))
        self.assertEqual(chisinau.asset_bounds(17), (37977, 23018, 38051, 23077))
        self.assertEqual(len(chisinau.asset_coordinates(17)), 4_500)
        with patch.object(chisinau, "SPRITE_MIN_ZOOM", None):
            self.assertEqual(chisinau.asset_count(), 24_246)
            with self.assertRaisesRegex(ValueError, "Reduce coverage"):
                chisinau.check_config()

    def test_sprite_crops_use_the_requested_zoom_and_skip_the_buffer(self):
        mapnik = Mock()
        with (TemporaryDirectory() as directory, patch.dict(sys.modules, mapnik=mapnik),
              patch.object(chisinau, "load_style", return_value="<Map/>"),
              patch.object(chisinau, "ZOOMS", range(17, 18)),
              patch.object(chisinau, "coverage", return_value=(76000, 46080, 76003, 46083))):
            output = Path(directory)
            (output / "tiles").mkdir()
            chisinau.render(output)
            mapnik.Box2d.assert_called_once_with(*chisinau.extent(17, 76000, 46080))
            view = mapnik.Image.return_value.view
            self.assertEqual(view.call_args_list, [
                call(x, y, 1024, 1024) for x in (256, 1280) for y in (256, 1280)
            ])
            self.assertEqual(view.return_value.save.call_args_list, [
                call(str(output / "tiles" / "17" / str(x) / f"{y}.png"), "png8")
                for x in (38000, 38001) for y in (23040, 23041)
            ])

    def test_package_rejects_a_single_tile_at_sprite_zoom(self):
        with (TemporaryDirectory() as directory, patch.object(chisinau, "ZOOMS", range(17, 18)),
              patch.object(chisinau, "coverage", return_value=(76000, 46080, 76001, 46081))):
            output = Path(directory)
            root = output / "tiles"
            path = root / "17" / "38000" / "23040.png"
            path.parent.mkdir(parents=True)
            (root / "render.json").write_text('{"city": "chisinau"}')
            path.write_bytes(chisinau.png_header(15) + bytes((8, 3)))
            with self.assertRaisesRegex(ValueError, "1024x1024"):
                chisinau.package(output)
            path.write_bytes(chisinau.png_header(17) + bytes((8, 3)))
            chisinau.package(output)

    def test_package_requires_indexed_tiles_including_small_palettes(self):
        # Only the PNG header is inspected here. The workflow runs pngcheck separately.
        with TemporaryDirectory() as directory, patch.object(chisinau, "ZOOMS", range(10, 11)):
            output = Path(directory)
            root = output / "tiles"
            paths = [root / "10" / str(x) / f"{y}.png" for x, y in chisinau.asset_coordinates(10)]
            for path, depth in zip(paths, (1, 2, 4, 8), strict=True):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(chisinau.png_header(10) + bytes((depth, 3)))
            (root / "render.json").write_text('{"city": "chisinau"}')
            paths[-1].write_bytes(chisinau.png_header(10) + bytes((8, 6)))
            with self.assertRaisesRegex(ValueError, "indexed"):
                chisinau.package(output)

            paths[-1].write_bytes(chisinau.png_header(10) + bytes((8, 3)))
            chisinau.package(output)
            self.assertTrue((output / "statistics.json").is_file())

    def test_chisinau_keeps_higher_zoom_margins_in_the_import(self):
        self.assertEqual(chisinau.check_config(), 7_552)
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
