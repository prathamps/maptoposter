"""Run: python -m unittest"""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from shapely.geometry import LineString, Point, box

import create_map_poster as poster

FRAME = box(-10, -10, 10, 10)


class Sea(unittest.TestCase):
    def test_water_is_on_the_right_of_a_coastline(self):
        north = LineString([(0, -20), (0, 20)])
        self.assertTrue(poster.sea_from_coastline([north], FRAME).equals(box(0, -10, 10, 10)))
        self.assertTrue(poster.sea_from_coastline([north.reverse()], FRAME).equals(box(-10, -10, 0, 10)))

    def test_island_is_land(self):
        island = LineString([(-5, -5), (5, -5), (5, 5), (-5, 5), (-5, -5)])     # counter-clockwise
        sea = poster.sea_from_coastline([island], FRAME)
        self.assertFalse(sea.contains(Point(0, 0)))
        self.assertAlmostEqual(sea.area, 300)

    def test_strait_split_into_several_ways(self):
        west = [LineString([(-5, 20), (-5, 0)]).reverse(), LineString([(-5, 0), (-5, -20)]).reverse()]
        east = LineString([(5, 20), (5, -20)])
        self.assertTrue(poster.sea_from_coastline([*west, east], FRAME).equals(box(-5, -10, 5, 10)))

    def test_inland(self):
        self.assertTrue(poster.sea_from_coastline([], FRAME).is_empty)


class Map(unittest.TestCase):
    def ring(self, half, lat=60):
        return [{"lat": lat + y * half, "lon": x * half} for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1))]

    def test_projection_keeps_proportions(self):
        road = [{"lat": 60, "lon": 0}, {"lat": 60, "lon": 0.02}, {"lat": 60.01, "lon": 0.02}]
        city = poster.build_map([{"type": "way", "tags": {"highway": "primary"}, "geometry": road}], 60, 0, 5000, 5000)
        xy = city.roads[poster.ROAD_CLASS["primary"]][0]
        self.assertAlmostEqual(xy[2][0], xy[2][1], delta=0.01)      # at 60° a degree east is half as long

    def test_island_in_a_lake_stays_dry(self):
        lake = {"type": "relation", "tags": {"natural": "water"}, "members": [
            {"role": "outer", "geometry": self.ring(0.02)}, {"role": "inner", "geometry": self.ring(0.01)}]}
        city = poster.build_map([lake], 60, 0, 5000, 5000)
        self.assertFalse(city.water.contains(Point(0, 0)))
        self.assertTrue(city.water.contains(Point(0, 1700)))

    def test_points_draw_nothing(self):
        city = poster.build_map([{"type": "node", "tags": {"leisure": "park"}, "lat": 60, "lon": 0}], 60, 0, 500, 500)
        self.assertTrue(city.parks.is_empty)


class Cache(unittest.TestCase):
    def test_crops_inside_a_saved_map_need_no_download(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(poster, "CACHE_DIR", Path(folder)), \
                mock.patch.object(poster, "query_overpass", return_value=[]) as download:
            first = poster.fetch_map(-33.86, 151.2, 4000, 5000)
            self.assertEqual(poster.fetch_map(-33.86, 151.2, 4000, 5000), first)
            self.assertEqual(poster.fetch_map(-33.861, 151.202, 3000, 4000), first)     # nudged, closer
            self.assertEqual(download.call_count, 1)
            poster.fetch_map(-33.86, 151.3, 4000, 5000)                                 # elsewhere
            self.assertEqual(download.call_count, 2)

    def test_closer_views_ask_for_more_detail(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(poster, "CACHE_DIR", Path(folder)), \
                mock.patch.object(poster, "query_overpass", return_value=[]) as download:
            poster.fetch_map(0, 0, 9000, 11000)
            poster.fetch_map(0, 0, 3000, 4000)
            self.assertEqual(download.call_count, 2)

    def test_detail_levels_nest(self):
        levels = [set(poster.road_kinds(d)) for d in (30000, 20000, 8000, 5000)]
        for wide, close in zip(levels, levels[1:]):
            self.assertLess(wide, close)


class Downloads(unittest.TestCase):
    def test_cancelling_does_not_wait_for_the_server_or_block_the_next_map(self):
        answer = threading.Event()

        def cancel(text):
            raise poster.Cancelled
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(poster, "CACHE_DIR", Path(folder)), \
                mock.patch.object(poster.requests, "post", side_effect=lambda *a, **k: answer.wait(10)):
            started = time.monotonic()
            self.assertRaises(poster.Cancelled, poster.fetch_map, 0, 0, 1000, 1000, cancel)
            self.assertLess(time.monotonic() - started, 2)
            self.assertFalse(poster.DOWNLOADING.locked())
            answer.set()

    def test_busy_server_moves_on_to_the_next(self):
        busy = mock.Mock(ok=False, status_code=504, headers={"Retry-After": "60"})
        good = mock.Mock(ok=True, status_code=200, json=lambda: {"elements": [1]})
        with mock.patch.object(poster.requests, "post", side_effect=[busy, good]) as post:
            self.assertEqual(poster.query_overpass("q"), [1])
        self.assertNotEqual(post.call_args_list[0].args[0], post.call_args_list[1].args[0])


    def test_silent_server_gets_a_backup(self):
        release = threading.Event()

        def answer(url, query):
            if url == poster.OVERPASS[0]:
                release.wait(10)
            return [url], 0
        with mock.patch.object(poster, "post_query", side_effect=answer):
            self.assertEqual(poster.query_overpass("q", quiet=0.1), [poster.OVERPASS[1]])
        release.set()

    def test_gives_up_on_time(self):
        release = threading.Event()
        with mock.patch.object(poster, "post_query", side_effect=lambda *_: (release.wait(10), 0)):
            started = time.monotonic()
            self.assertRaisesRegex(poster.PosterError, "too busy", poster.query_overpass, "q", patience=0.5)
            self.assertLess(time.monotonic() - started, 3)
        release.set()


class Search(unittest.TestCase):
    def test_cities_come_first_and_repeats_are_dropped(self):
        def feature(name, value, country):
            return {"properties": {"name": name, "osm_value": value, "country": country},
                    "geometry": {"coordinates": [2, 48]}}
        places = poster.rank_places([feature("Par", "village", "Iran"), feature("Paris", "city", "France"),
                                     feature("Par", "hamlet", "Iran")])
        self.assertEqual([p["name"] for p in places], ["Paris", "Par"])
        self.assertEqual((places[0]["lat"], places[0]["lon"], places[0]["detail"]), (48, 2, "France"))


class Page(unittest.TestCase):
    def test_map_is_never_stretched(self):
        for size in poster.SIZES.values():
            _, width, height, _ = poster.layout(size)
            half_width, half_height = poster.map_extent(3000, size)
            self.assertAlmostEqual(half_width / half_height, width / height, places=3)
            self.assertEqual(min(half_width, half_height), 3000)

    def test_coordinates(self):
        self.assertEqual(poster.format_coordinates(-33.86, -122.4), "33.8600° S   122.4000° W")
        self.assertEqual(poster.format_coordinates(45, 12), "45.0000° N   12.0000° E")

    def test_center(self):
        self.assertEqual(poster.parse_center("-33.8, 151.2"), (-33.8, 151.2))
        for bad in ("", "1", "x,y", "95,0", "nan,0"):
            self.assertRaises(poster.PosterError, poster.parse_center, bad)

    def test_original_flags(self):
        args = poster.parse_args(["-c", "New York", "-C", "USA", "-t", "noir", "-d", "12000"])
        self.assertEqual((args.place, args.title, args.subtitle), ("New York, USA", "New York", "USA"))

    def test_every_theme_draws(self):
        city = poster.build_map([], 0, 0, 1000, 1000)
        for name in poster.get_available_themes():
            theme = poster.load_theme(name)
            self.assertLessEqual({"bg", "text", "water", "parks", *(c for c, _, _ in poster.ROADS)}, theme.keys())
            poster.draw_poster(city, theme, "A very long place name indeed", "", 0, 0).canvas.draw()


if __name__ == "__main__":
    unittest.main()
