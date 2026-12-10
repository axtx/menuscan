"""Venue correlation for visits with no printed name (menuscan/place.py), on synthetic visits: injected Apple Maps
answers and scene vectors, so nothing leaves the machine and no Vision call is made."""
import json
import unittest
from array import array

from menuscan import db, export, kb, place, venue

BASE = [0.0] * 768
BASE[0] = 1.0


def vec(**offsets):
    v = list(BASE)
    for k, x in offsets.items():
        v[int(k[1:])] = x
    return v


SAME = vec(d1=0.3)        # 0.3 from BASE: same scene
OTHER = vec(d2=0.95)      # 0.95 from BASE: different scene
BAR = (10.00000, 20.00000)
NEAR_BAR = (10.00006, 20.00002)   # ~7 m


class PlaceTests(unittest.TestCase):
    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)
        self.n = 0

    def venue(self, name, review=0):
        return db.insert(self.c, "venue", name=name, slug=kb.slug(name), needs_review=review)

    def visit(self, start, end=None, gps=None, venue_id=None, via=None, src="exif", scene=None, lines=(), label=None):
        vid = db.insert(self.c, "visit", started_at=start, ended_at=end or start, lat=gps[0] if gps else None,
                        lon=gps[1] if gps else None, venue_id=venue_id, venue_via=via, label=label)
        self.n += 1
        aid = db.insert(self.c, "asset", visit_id=vid, kind="photo", path=f"p{self.n}", sha256=f"h{self.n}",
                        orig_name=f"IMG_{self.n}.HEIC", taken_at=start, taken_at_source=src,
                        lat=gps[0] if gps else None, lon=gps[1] if gps else None)
        if scene is not None:
            self.c.execute("INSERT INTO scene(asset_id, featureprint, border_rgb, mean_rgb) VALUES (?,?,?,?)",
                           (aid, array("f", scene).tobytes(), json.dumps([40, 30, 20]), json.dumps([90, 80, 70])))
        if lines:
            pid = db.insert(self.c, "page", asset_id=aid, page_no=1, text_source="vision_ocr")
            for i, t in enumerate(lines, 1):
                db.insert(self.c, "line", page_id=pid, line_no=i, text=t, conf=1.0)
        return vid

    def test_same_night_neighbour_that_looks_the_same_decides(self):
        known = self.venue("Halcyon Room")
        self.visit("2026-03-14T22:00:00", gps=BAR, venue_id=known, via="menu_text", scene=BASE)
        u = self.visit("2026-03-14T23:40:00", gps=NEAR_BAR, scene=SAME)
        s = place.suggest(self.c, u, places_fn=lambda *_: [])
        self.assertEqual(s["auto"]["venue_id"], known)
        self.assertEqual(s["auto"]["evidence"][0]["kind"], "session")

    def test_same_night_but_different_scene_only_suggests(self):
        known = self.venue("Halcyon Room")
        self.visit("2026-03-14T22:00:00", gps=BAR, venue_id=known, via="menu_text", scene=BASE)
        u = self.visit("2026-03-14T23:40:00", gps=NEAR_BAR, scene=OTHER)
        s = place.suggest(self.c, u, places_fn=lambda *_: [])
        self.assertIsNone(s["auto"])
        self.assertEqual(s["candidates"][0]["name"], "Halcyon Room")

    def test_no_gps_same_session_with_same_scene_decides(self):
        bar = self.venue("Bar Aurelio")
        self.visit("2026-05-01T19:00:00", venue_id=bar, via="menu_text", scene=BASE)   # cover photo, name printed
        u = self.visit("2026-05-01T20:10:00", scene=SAME)                                # later pages, no GPS
        self.assertEqual(place.suggest(self.c, u, places_fn=lambda *_: [])["auto"]["venue_id"], bar)

    def test_file_dates_never_decide(self):
        bar = self.venue("Bar Aurelio")
        self.visit("2026-05-01T19:00:00", venue_id=bar, via="menu_text", scene=BASE, src="file_mtime")
        u = self.visit("2026-05-01T19:30:00", scene=SAME)
        s = place.suggest(self.c, u, places_fn=lambda *_: [])
        self.assertIsNone(s["auto"])
        self.assertTrue(s["candidates"][0]["evidence"][0]["weak_dates"])

    def test_known_venue_nearby_on_another_day_asks(self):
        """Back on a known bar's block weeks later: a few metres away, different scene."""
        known = self.venue("Halcyon Room")
        self.visit("2026-03-14T22:49:00", gps=BAR, venue_id=known, via="item_overlap", scene=BASE)
        u = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR, scene=OTHER, lines=["WINTER MENU", "EVENING SPARROW"])
        pois = [{"name": "Halcyon Room", "distance_m": 4, "category": "MKPOICategoryNightlife"},
                {"name": "Lemon Tavern", "distance_m": 27}, {"name": "Marlowe Parlour", "distance_m": 39},
                {"name": "Corner Noodle", "distance_m": 33}, {"name": "Martini Week", "distance_m": 37}]
        s = place.suggest(self.c, u, places_fn=lambda *_: pois)
        self.assertIsNone(s["auto"])
        self.assertLessEqual(len(s["candidates"]), place.MAX_CANDIDATES)
        top = s["candidates"][0]
        self.assertEqual((top["name"], top["venue_id"]), ("Halcyon Room", known))
        self.assertEqual({e["kind"] for e in top["evidence"]}, {"nearby", "apple_maps"})  # one candidate, both reasons

    def test_printed_name_of_a_nearby_place_decides(self):
        u = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR, lines=["MARLOWE PARLOUR", "BITTERS TASTING FLIGHT 25"])
        pois = [{"name": "Halcyon Room", "distance_m": 4}, {"name": "Marlowe Parlour", "distance_m": 39}]
        s = place.suggest(self.c, u, places_fn=lambda *_: pois)
        self.assertEqual(s["auto"]["name"], "Marlowe Parlour")
        self.assertIsNone(s["auto"]["venue_id"])  # a new venue, created by assign()

    def test_generic_place_names_printed_on_a_menu_do_not_decide(self):
        u = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR, lines=["MARTINI WEEK SPECIAL", "LEMON TAVERN SOUR 14"])
        pois = [{"name": "Martini Week", "distance_m": 37}, {"name": "Lemon Tavern", "distance_m": 27}]
        self.assertIsNone(place.suggest(self.c, u, places_fn=lambda *_: pois)["auto"])

    def test_menu_kind_prefers_matching_places(self):
        u = self.visit("2026-04-11T21:54:00", gps=NEAR_BAR)
        self.c.execute("UPDATE visit SET triage = ? WHERE id = ?", (json.dumps({"menus": [{"kind": "cocktail"}]}), u))
        pois = [{"name": "Osteria Nove", "distance_m": 1, "category": "MKPOICategoryRestaurant"},
                {"name": "Paper Crane", "distance_m": 11, "category": "MKPOICategoryNightlife"},
                {"name": "Martini Week", "distance_m": 2, "category": "MKPOICategoryFoodMarket"}]
        names = [c["name"] for c in place.suggest(self.c, u, places_fn=lambda *_: pois)["candidates"]]
        self.assertEqual(names[0], "Paper Crane")
        self.assertEqual(names[-1], "Martini Week")

    def test_failed_lookup_gives_no_candidates(self):
        u = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR)
        s = place.suggest(self.c, u, places_fn=lambda *_: None)
        self.assertEqual((s["auto"], s["candidates"], s["looked_up"]), (None, [], False))

    def test_lookup_off_never_calls_apple_maps(self):
        u = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR)
        called = []
        place.vision.places, orig = (lambda *a: called.append(a) or {"ok": True, "places": []}), place.vision.places
        self.addCleanup(setattr, place.vision, "places", orig)
        place.suggest(self.c, u, lookup=False)
        self.assertEqual(called, [])

    def test_assign_files_a_same_outing_photo_and_keeps_the_evidence(self):
        known = self.venue("Halcyon Room")
        self.visit("2026-03-14T22:00:00", gps=BAR, venue_id=known, via="menu_text", scene=BASE)
        u = self.visit("2026-03-14T23:40:00", gps=NEAR_BAR, scene=SAME)
        logged = []
        self.assertEqual(venue.assign(self.c, [u], lookup=False, log=logged.append)[u], known)
        v = db.one(self.c, "SELECT venue_via, venue_evidence, suggest FROM visit WHERE id = ?", u)
        self.assertEqual(v["venue_via"], "gps_match")
        self.assertEqual(json.loads(v["venue_evidence"])[0]["kind"], "session")
        self.assertIsNone(v["suggest"])
        self.assertIn("same outing", logged[-1])
        self.assertEqual(place.unsure_visits(self.c), [])
        self.assertEqual(venue.assign(self.c, [u], lookup=False, log=lambda *_: None)[u], known)  # re-run keeps it

    def test_assign_creates_the_printed_nearby_place_and_asks_about_the_rest(self):
        named = self.visit("2026-04-18T23:40:00", gps=NEAR_BAR, lines=["MARLOWE PARLOUR", "BITTERS TASTING FLIGHT 25"])
        bare = self.visit("2026-04-20T21:00:00", gps=NEAR_BAR, scene=OTHER, lines=["EVENING SPARROW 21"])
        pois = {"ok": True, "places": [{"name": "Halcyon Room", "distance_m": 4, "category": "MKPOICategoryNightlife"},
                                       {"name": "Marlowe Parlour", "distance_m": 39}]}
        place.vision.places, orig = (lambda *a: pois), place.vision.places
        self.addCleanup(setattr, place.vision, "places", orig)
        res = venue.assign(self.c, [named, bare], log=lambda *_: None)
        self.assertEqual(db.val(self.c, "SELECT name FROM venue WHERE id = ?", res[named]), "Marlowe Parlour")
        self.assertEqual(db.val(self.c, "SELECT venue_via FROM visit WHERE id = ?", named), "gps_match")
        self.assertEqual(place.unsure_visits(self.c), [bare])  # different night, different scene: ask
        sug = json.loads(db.val(self.c, "SELECT suggest FROM visit WHERE id = ?", bare))
        top = {c["name"]: {e["kind"] for e in c["evidence"]} for c in sug["candidates"][:2]}
        self.assertEqual(top, {"Marlowe Parlour": {"nearby", "apple_maps"}, "Halcyon Room": {"apple_maps"}})

    def test_user_answer_outranks_folder_name(self):
        mine = self.venue("Bar Aurelio")
        u = self.visit("2026-05-01T19:00:00", venue_id=mine, via="user", label="Some Folder")
        self.assertEqual(venue.assign(self.c, [u], lookup=False, log=lambda *_: None)[u], mine)


if __name__ == "__main__":
    unittest.main()


class LocalityTests(unittest.TestCase):
    """City / admin area / country per venue (venue.locate, venue.set_locality), with an injected geocoder."""

    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)
        self.calls = []

    def geocode(self, answers):
        def f(lat, lon):
            self.calls.append((lat, lon))
            return answers[(lat, lon)]
        return f

    def venue_with_visits(self, name, *spots, **fields):
        ven = db.insert(self.c, "venue", name=name, slug=kb.slug(name), **fields)
        for lat, lon in spots:
            db.insert(self.c, "visit", venue_id=ven, lat=lat, lon=lon, started_at="2026-03-14T22:00:00")
        return ven

    @staticmethod
    def found(city, admin, cc):
        return {"ok": True, "found": True, "locality": city, "admin_area": admin, "country_code": cc}

    def test_agreeing_visits_set_city_and_country(self):
        ven = self.venue_with_visits("Halcyon Room", (10.00001, 20.00001), (10.00004, 20.00002), (10.2, 20.2))
        geo = self.geocode({(10.0, 20.0): self.found("Harbourside", "Eastern Province", "zz"),
                            (10.2, 20.2): self.found("Harbourside", "Eastern Province", "ZZ")})
        r = venue.locate(self.c, ven, geocode=geo)
        self.assertEqual(r["status"], "set (apple)")
        row = self.c.execute("SELECT city, admin_area, country, locality_via FROM venue WHERE id = ?", (ven,)).fetchone()
        self.assertEqual(tuple(row), ("Harbourside", "Eastern Province", "ZZ", "apple"))
        self.assertEqual(len(self.calls), 2)          # two spots after rounding to ~110 m
        venue.locate(self.c, ven, again=True, geocode=geo)
        self.assertEqual(len(self.calls), 2)          # answers are cached per spot

    def test_visits_in_two_cities_leave_it_open(self):
        ven = self.venue_with_visits("Marlowe Parlour", (10.0, 20.0), (11.0, 21.0))
        geo = self.geocode({(10.0, 20.0): self.found("Harbourside", None, "ZZ"),
                            (11.0, 21.0): self.found("Old Town", None, "ZZ")})
        r = venue.locate(self.c, ven, geocode=geo, log=lambda *_: None)
        self.assertIn("different cities", r["status"])
        self.assertIsNone(self.c.execute("SELECT locality_via FROM venue WHERE id = ?", (ven,)).fetchone()[0])

    def test_the_users_answer_is_never_overwritten(self):
        ven = self.venue_with_visits("Bar Aurelio", (10.0, 20.0))
        venue.set_locality(self.c, ven, city="Old Town", country="zz")
        r = venue.locate(self.c, ven, again=True, geocode=self.geocode({}))
        self.assertEqual(r["status"], "kept (user)")
        self.assertEqual(self.calls, [])
        row = self.c.execute("SELECT city, country, locality_via FROM venue WHERE id = ?", (ven,)).fetchone()
        self.assertEqual(tuple(row), ("Old Town", "ZZ", "user"))
        # a later visit's menu naming a city does not replace it either
        v = dict(self.c.execute("SELECT * FROM visit WHERE venue_id = ?", (ven,)).fetchone())
        venue._set(self.c, v["id"], ven, "menu_text", 1.0, v, {"place": "Harbourside"})
        self.assertEqual(self.c.execute("SELECT city FROM venue WHERE id = ?", (ven,)).fetchone()[0], "Old Town")
        with self.assertRaises(ValueError):
            venue.set_locality(self.c, ven, city="Old Town", country="Zedland")

    def test_lookup_off_makes_no_call(self):
        ven = self.venue_with_visits("Halcyon Room", (10.0, 20.0))
        r = venue.locate(self.c, ven, lookup=False, geocode=self.geocode({}))
        self.assertEqual((r["status"], self.calls), ("lookup off", []))

    def test_a_city_read_off_the_menu_is_only_a_hint(self):
        ven, _ = venue.find_or_create(self.c, "Halcyon Room", city="Harbourside")
        self.assertEqual(self.c.execute("SELECT locality_via FROM venue WHERE id = ?", (ven,)).fetchone()[0], "print")
        ven2 = db.insert(self.c, "venue", name="Marlowe Parlour", slug="marlowe-parlour")
        vid = db.insert(self.c, "visit", started_at="2026-03-14T22:00:00")
        v = dict(self.c.execute("SELECT * FROM visit WHERE id = ?", (vid,)).fetchone())
        venue._set(self.c, vid, ven2, "menu_text", 1.0, v, {"place": "Old Town"})
        row = self.c.execute("SELECT city, locality_via FROM venue WHERE id = ?", (ven2,)).fetchone()
        self.assertEqual(tuple(row), ("Old Town", "print"))

    def test_older_databases_gain_the_columns_and_keep_their_cities_as_hints(self):
        db.insert(self.c, "venue", name="Halcyon Room", slug="halcyon-room", city="Harbourside")
        db.insert(self.c, "venue", name="Bar Aurelio", slug="bar-aurelio")
        self.c.execute("ALTER TABLE venue DROP COLUMN locality_via")
        self.c.execute("ALTER TABLE venue DROP COLUMN admin_area")
        db.migrate(self.c)
        rows = dict(self.c.execute("SELECT slug, locality_via FROM venue").fetchall())
        self.assertEqual(rows, {"halcyon-room": "print", "bar-aurelio": None})
        db.migrate(self.c)  # idempotent: the backfill runs only when the column is added
        self.assertEqual(dict(self.c.execute("SELECT slug, locality_via FROM venue").fetchall()), rows)

    def test_export_keeps_its_shape_and_no_coordinates(self):
        ven = self.venue_with_visits("Halcyon Room", (10.0, 20.0), lat=10.0, lon=20.0)
        venue.set_locality(self.c, ven, city="Harbourside", country="ZZ", admin_area="Eastern Province")
        v = export.export(self.c, ven)["venues"][0]
        self.assertEqual(set(v), {"id", "name", "city", "country", "currency", "url", "needs_review", "menus"})
        self.assertEqual((v["city"], v["country"]), ("Harbourside", "ZZ"))
