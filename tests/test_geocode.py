import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import geocode
import storage
import llm
from llm import EventDecision, apply_geocoded_location


class GeocodeTests(unittest.TestCase):
    def test_colloquial_object_abbreviations_are_searchable_not_business_homonyms(self):
        self.assertEqual(
            geocode.normalize_location("ТРК «Планета»"),
            "торгово-развлекательный центр Планета, Пермь",
        )
        self.assertEqual(
            geocode.normalize_location('ТЦ "Лето"'), "торговый центр Лето, Пермь"
        )
        self.assertIn("жилой комплекс", geocode.normalize_location("ЖК Каменный"))

    def test_river_and_named_natural_area_use_area_not_unknown(self):
        for category, kind in [
            ("waterway", "river"),
            ("natural", "water"),
            ("landuse", "forest"),
        ]:
            self.assertEqual(geocode._precision(category, kind), "area")

    def test_street_without_section_is_one_bounded_approximate_point(self):
        candidates = [
            geocode._candidate(
                "Ленина, Пермь", 58.01, 56.25, "street", "test", radius_m=100
            ),
            geocode._candidate(
                "Ленина, Пермь", 58.01, 56.31, "street", "test", radius_m=250
            ),
        ]
        result = apply_geocoded_location(
            EventDecision(action="create", location_kind="street"), candidates, 0, 0.9
        )
        self.assertGreaterEqual(result.radius_m, llm.RADIUS_POLICY["street"][0])
        self.assertLessEqual(result.radius_m, llm.RADIUS_POLICY["street"][1])

    def test_unrepresentable_territory_is_not_truncated_into_false_circle(self):
        self.assertIsNone(
            geocode._candidate(
                "Большая территория",
                58.01,
                56.25,
                "area",
                "test",
                bounds=[55, 59, 57, 57],
            )
        )
        result = apply_geocoded_location(
            EventDecision(action="create", location_kind="area"),
            [
                {
                    "label": "Большая территория",
                    "latitude": 58.01,
                    "longitude": 56.25,
                    "precision": "area",
                    "radius_m": 49000,
                    "source": "test",
                }
            ],
            0,
            0.7,
        )
        self.assertIsNone(result.latitude)
        self.assertTrue(result.reset_location)

    def test_cemetery_duplicate_wood_keeps_known_landmark(self):
        features = []
        for category, kind in [("natural", "wood"), ("landuse", "cemetery")]:
            features.append(
                {
                    "geometry": {"coordinates": [56.2817198, 57.9918105]},
                    "properties": {
                        "name": "Южное кладбище",
                        "city": "Пермь",
                        "osm_key": category,
                        "osm_value": kind,
                        "extent": [56.27554, 57.9953643, 56.2912224, 57.9877454],
                    },
                }
            )
        with patch.object(
            geocode, "_request_json", return_value={"features": features}
        ):
            results = geocode._dedupe(geocode._photon("Южное кладбище"))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["precision"], "poi")
        self.assertGreater(results[0]["radius_m"], 600)
        mapped = apply_geocoded_location(
            EventDecision(action="create", location_kind="poi"), results, 0
        )
        self.assertEqual(mapped.location_precision, "poi")
        self.assertEqual(mapped.radius_m, results[0]["radius_m"])

    def test_close_distinct_addresses_are_not_discarded(self):
        points = [
            geocode._candidate(label, 58.01, 56.25, "address", "test")
            for label in ["Ленина, 5", "Ленина, 7"]
        ]
        self.assertEqual(len(geocode._dedupe(points)), 2)

    def test_segments_of_same_named_river_do_not_compete_with_each_other(self):
        points = [
            geocode._candidate(
                "Данилиха, Пермь",
                lat,
                lon,
                "area",
                "test",
                feature_type="waterway/river",
                radius_m=radius,
            )
            for lat, lon, radius in [(58.001, 56.203, 191), (57.976, 56.223, 5045)]
        ]
        points.append(
            geocode._candidate("Данилиха, Пермь", 58.0, 56.2, "district", "test")
        )
        results = geocode._dedupe(points)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["precision"], "area")
        self.assertGreater(results[0]["radius_m"], 7500)
        self.assertEqual(results[1]["precision"], "district")

    def test_invalid_bounds_do_not_invent_radius_or_crash(self):
        for bounds in [
            [0, 0, "bad", 0],
            [float("nan"), 0, 56, 58],
            [56, 91, 57, 57],
            None,
        ]:
            candidate = geocode._candidate(
                "test", 58.01, 56.25, "poi", "test", bounds=bounds
            )
            self.assertNotIn("radius_m", candidate)
        self.assertIsNone(geocode._candidate("bad", float("inf"), 56, "poi", "test"))

    def test_place_type_words_do_not_hide_the_actual_name(self):
        self.assertEqual(geocode.place_tokens("деревня Лунная"), {"лунная"})
        self.assertEqual(geocode.place_tokens("трасса Пермь — Березники"), {"березники"})
        self.assertEqual(geocode.place_tokens("микрорайон Парковый"), {"парковый"})

    def test_intersection_clue_becomes_one_bounded_point(self):
        parts = geocode._intersection_parts("перекрёсток улиц Окулова и Дзержинского")
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[0].startswith("Окулова"))
        with patch.object(
            geocode,
            "_collect",
            side_effect=lambda query: [
                geocode._candidate(
                    query,
                    58.0 if "Окулова" in query else 58.002,
                    56.2 if "Окулова" in query else 56.202,
                    "street",
                    "test",
                    radius_m=1500,
                )
            ],
        ):
            item = geocode._intersection_candidate(parts)
        self.assertIsNotNone(item)
        self.assertEqual(item["precision"], "poi")
        self.assertAlmostEqual(item["latitude"], 58.001, places=4)
        self.assertAlmostEqual(item["longitude"], 56.201, places=4)
        self.assertLessEqual(item["radius_m"], 400)

    def test_far_apart_parts_are_not_an_intersection(self):
        parts = ("Ленина", "Космонавтов")
        with patch.object(
            geocode,
            "_collect",
            side_effect=lambda query: [
                geocode._candidate(
                    query,
                    58.0 if "Ленина" in query else 58.2,
                    56.2 if "Ленина" in query else 56.4,
                    "street",
                    "test",
                )
            ],
        ):
            self.assertIsNone(geocode._intersection_candidate(parts))

    def test_poi_prefix_falls_back_to_the_bare_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data.sqlite3"
            storage.init_db(path)

            def photon(query):
                if "карнавал" in query.casefold():
                    return [
                        geocode._candidate(
                            "ТЦ Карнавал, Пермь", 58.004, 56.238, "poi", "test"
                        )
                    ]
                return []

            with (
                patch.object(geocode, "_photon", side_effect=photon),
                patch.object(geocode, "_nominatim", return_value=[]),
                patch.object(geocode, "_open_meteo", return_value=[]),
            ):
                result = geocode.geocode("ТЦ Карнавал", path)
        self.assertTrue(result)
        self.assertEqual(result[0]["precision"], "poi")

    def test_settlement_clue_is_not_a_city_street_with_the_same_name(self):
        street = geocode._candidate(
            "Лунная улица, Пермь", 58.0, 56.2, "street", "test"
        )
        self.assertTrue(geocode.type_conflict("деревня Лунная, Пермь", street))
        self.assertLess(geocode.place_match_score("деревня Лунная, Пермь", street), 0.6)
        district = geocode._candidate(
            "деревня Лунная, Пермь", 58.1, 56.4, "district", "test"
        )
        self.assertFalse(geocode.type_conflict("деревня Лунная, Пермь", district))
        self.assertFalse(
            geocode.type_conflict(
                "шоссе Космонавтов, 113А",
                geocode._candidate("113А, шоссе Космонавтов, Пермь", 58.0, 56.2, "address", "test"),
            )
        )
