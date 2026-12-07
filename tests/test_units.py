"""Unit tests for the deterministic parts: price parsing, field coercion, validator spans and fixes,
fragment merge, menu attach, normalization spans, structured import layout."""
import json
import os
import tempfile
import unittest

from menuscan import db, extract, group, importer, merge, normalize
from menuscan.seed import registry


class PriceTests(unittest.TestCase):
    def p(self, t, label=None):
        return merge.parse_price(t, label)

    def test_plain_and_symbols(self):
        self.assertEqual(self.p("19")["amount_x100"], 1900)
        self.assertEqual(self.p("$14")["currency"], None)  # "$" alone: venue default, not asserted
        r = self.p("250 THB")
        self.assertEqual((r["amount_x100"], r["currency"]), (25000, "THB"))
        self.assertEqual(self.p("S$25")["currency"], "SGD")
        self.assertEqual(self.p("HK$120")["currency"], "HKD")
        self.assertEqual(self.p("12.50")["amount_x100"], 1250)

    def test_thousands_and_k(self):
        self.assertEqual(self.p("Rp 85.000")["amount_x100"], 8500000)
        self.assertEqual(self.p("85k")["amount_x100"], 8500000)
        self.assertEqual(self.p("1,200")["amount_x100"], 120000)

    def test_kinds(self):
        self.assertEqual(self.p("MP")["kind"], "market")
        self.assertIsNone(self.p("MP")["amount_x100"])
        self.assertEqual(self.p("+3")["kind"], "supplement")
        self.assertEqual(self.p("from 12")["kind"], "from")
        self.assertEqual(self.p("FROM 12")["currency"], None)  # "RM" inside FROM is not ringgit
        self.assertEqual(self.p("—")["kind"], "unreadable")

    def test_volume_from_label(self):
        self.assertAlmostEqual(self.p("17", "1oz")["volume_ml"], 29.6, places=1)
        self.assertEqual(self.p("14", "125ml")["volume_ml"], 125.0)


class CoerceTests(unittest.TestCase):
    def setUp(self):
        self.con = db.connect(":memory:")
        self.addCleanup(self.con.close)

    def spec(self, t, k):
        return registry.specs(self.con, t)[k]

    def test_types(self):
        self.assertEqual(merge.coerce(self.spec("coffee", "altitude_masl"), "1,930 masl"), (True, 1930))
        self.assertEqual(merge.coerce(self.spec("cocktail", "abv"), "14%"), (True, 14.0))
        self.assertEqual(merge.coerce(self.spec("coffee", "variety"), "Caturra, Castillo"), (True, ["Caturra", "Castillo"]))
        self.assertEqual(merge.coerce(self.spec("cocktail", "flavor_tags"), "BRIGHT | SOUR | FIZZY"), (True, ["BRIGHT", "SOUR", "FIZZY"]))
        self.assertEqual(merge.coerce(self.spec("coffee", "roast"), "Light"), (True, "light"))
        self.assertEqual(merge.coerce(self.spec("coffee", "roast"), "Nordic"), (False, None))  # -> kept as an extra
        self.assertEqual(merge.coerce(self.spec("cocktail", "non_alcoholic"), "zero proof"), (True, True))


class ValidatorTests(unittest.TestCase):
    def lines(self, *texts, conf=1.0):
        return [{"line_no": i, "text": t, "conf": conf, "fix": None} for i, t in enumerate(texts, 1)]

    def test_cross_line_spans(self):
        self.assertTrue(extract.contains_lines(["Aberlour A’Bunadh 16/30", "Cask Strength"], "Aberlour A'Bunadh Cask Strength"))
        self.assertTrue(extract.contains_lines(["Aperol, Gin,", "NIGHT SHIFT", "Lemon, Egg* 16"], "Aperol, Gin, Lemon, Egg*"))
        self.assertFalse(extract.contains_lines(["gin, lime", "soda"], "gin, tonic"))

    def test_implicit_fix_only_on_unsure_lines(self):
        res = {"items": [{"lines": [1, 2], "name": "NORTH ROAD", "name_line": 1, "type": "cocktail",
                          "prices": [{"text": "18"}], "ingredients_text": "pere magloire calvados / lemon 18"}],
               "sections": [], "menu_text": [], "ignored_lines": []}
        unsure = self.lines("NORTH ROAD", "pere magloire calvadcs / lemon 18", conf=0.5)
        self.assertEqual(extract.validate(json.loads(json.dumps(res)), unsure, {}, allow_fixes=True), [])
        sure = self.lines("NORTH ROAD", "pere magloire calvadcs / lemon 18", conf=1.0)
        self.assertTrue(extract.validate(json.loads(json.dumps(res)), sure, {}, allow_fixes=True))  # print may be right
        self.assertTrue(extract.validate(json.loads(json.dumps(res)), unsure, {}, allow_fixes=False))  # no image, no fix

    def test_joined_columns_and_leaders(self):
        line = "Garlic Bread & Herb Oil .............. 14 Mussels With Fennel Broth ... 22 Salsa Verde"
        self.assertTrue(extract.shares_line(line, "Garlic Bread & Herb Oil", "Mussels With Fennel Broth"))
        self.assertFalse(extract.shares_line(line, "Garlic Bread & Herb Oil", "Garlic Bread"))  # same place
        self.assertTrue(extract.contains_lines(["Roast Chicken Cacciatore ... 32 Pizza Bianca With Fennel Sausage ..... 21",
                                                "And Stracciatella"], "Pizza Bianca With Fennel Sausage And Stracciatella"))
        res = {"items": [{"lines": [1], "name": "Winter Squash Tortelli", "name_line": 1, "type": "food", "prices": []}],
               "sections": [], "menu_text": [], "ignored_lines": []}
        probs = extract.validate(res, self.lines("Winter Squash Tortelli..... or Swcet Pepper Pie"), {}, allow_fixes=False)
        self.assertTrue(any("dot leader" in p for p in probs))

    def test_brand_number_is_not_a_price(self):
        res = {"items": [{"lines": [1, 2, 3], "name": "STORM FRONT", "name_line": 1, "type": "cocktail", "prices": [],
                          "ingredients_text": "LEBLON CACHAÇA PISCO 100"}], "sections": [], "menu_text": [], "ignored_lines": []}
        self.assertEqual(extract.validate(res, self.lines("STORM FRONT", "LEBLON CACHAÇA", "PISCO 100"), {}, allow_fixes=False), [])
        res["items"][0]["ingredients_text"] = "LEBLON CACHAÇA"
        res["items"][0]["lines"] = [1, 2]
        probs = extract.validate(res, self.lines("STORM FRONT 19", "LEBLON CACHAÇA"), {}, allow_fixes=False)
        self.assertTrue(any("looks like a price" in p for p in probs))

    def test_price_note_rules(self):
        res = {"items": [{"lines": [1], "name": "Pear & Birch", "name_line": 1, "type": "cocktail", "prices": [{"text": "22"}]}],
               "sections": [], "ignored_lines": [],
               "menu_text": [{"kind": "price_note", "lines": [2], "price": "22", "applies_to": "all"},
                             {"kind": "price_note", "lines": [3], "price": "55", "applies_to": None}]}
        probs = extract.validate(res, self.lines("Pear & Birch", "22 per cocktail.", "55"), {}, allow_fixes=False)
        self.assertEqual(len(probs), 1)
        self.assertIn("bare number", probs[0])
        res["items"][0]["prices"] = [{"text": "24"}]  # not on its lines and not the note's price
        self.assertTrue(any("price '24'" in p for p in extract.validate(res, self.lines("Pear & Birch", "22 per cocktail.", "55"), {}, allow_fixes=False)))

    def test_page_number_is_not_a_price(self):
        def boxed(*rows):  # (text, y) with one line height of 0.025
            return [{"line_no": i, "text": t, "conf": 1.0, "fix": None, "x": 0.6, "y": y, "w": 0.2, "h": 0.025}
                    for i, (t, y) in enumerate(rows, 1)]
        page = boxed(("Pear & Birch", 0.67), ("pear, birch syrup, lemon", 0.72), ("22 per cocktail.", 0.91), ("41", 0.91))
        res = {"items": [{"lines": [1, 2, 4], "name": "Pear & Birch", "name_line": 1, "type": "cocktail",
                          "ingredients_text": "pear, birch syrup, lemon", "prices": [{"text": "41"}]}],
               "sections": [], "ignored_lines": [],
               "menu_text": [{"kind": "price_note", "lines": [3], "price": "22", "applies_to": "all"}]}
        probs = extract.validate(json.loads(json.dumps(res)), page, {"printed_page_no": "41"}, allow_fixes=False)
        self.assertEqual(len(probs), 1)
        self.assertIn("L4 '41' is the page's printed page number", probs[0])
        # unknown page number: nothing to compare with, the answer stands
        self.assertEqual(extract.validate(json.loads(json.dumps(res)), page, {}, allow_fixes=False), [])
        # the corrected answer: the number is ignored, the drink inherits the footer price
        res["items"][0].update(lines=[1, 2], prices=[])
        res["ignored_lines"] = [4]
        self.assertEqual(extract.validate(json.loads(json.dumps(res)), page, {"printed_page_no": "p. 41"}, allow_fixes=False), [])
        # a bare price printed on its own line right under the drink is a price, even when it equals the page number
        page = boxed(("Pear & Birch", 0.67), ("pear, birch syrup, lemon", 0.70), ("41", 0.73))
        res = {"items": [{"lines": [1, 2, 3], "name": "Pear & Birch", "name_line": 1, "type": "cocktail",
                          "ingredients_text": "pear, birch syrup, lemon", "prices": [{"text": "41"}]}],
               "sections": [], "ignored_lines": [], "menu_text": []}
        self.assertEqual(extract.validate(res, page, {"printed_page_no": "41"}, allow_fixes=False), [])
        self.assertEqual(extract.page_number_lines(boxed(("- 41 -", 0.95), ("41.50", 0.5), ("Page 41", 0.02)), "41"), {1, 3})

    def test_dry_run_stores_nothing(self):
        # a dry run stops at the first uncached call (empty cache: no model is ever started) and must not save a
        # half-finished ladder, or the next real run would take the page as done
        con = db.connect(":memory:")
        con.execute("INSERT INTO asset(id, kind, path, sha256) VALUES (1, 'text', 'x.txt', 'h1')")
        con.execute("INSERT INTO page(id, asset_id, page_no, text_source) VALUES (1, 1, 1, 'pasted')")
        con.execute("INSERT INTO line(page_id, line_no, text) VALUES (1, 1, 'Pear & Birch 22')")
        logged = []
        res = extract.extract_page(con, 1, {"item_type": "cocktail"}, dry_run=True, log=logged.append)
        self.assertEqual(res, {})
        self.assertIsNone(con.execute("SELECT 1 FROM page_extract WHERE page_id = 1").fetchone())
        self.assertTrue(any("dry-run" in x for x in logged))


class MergeTests(unittest.TestCase):
    def cand(self, name, asset, cut=False, length=10, conf=1.0, page_no=1):
        return {"page": {"asset_id": asset, "page_id": asset * 10 + page_no}, "item": {"name": name}, "type": "cocktail",
                "section": None, "cut": cut, "length": length, "conf": conf, "key": merge.kb.norm(name)}

    def test_fragment_merge_across_photos_only(self):
        groups = []
        merge._place(groups, self.cand("Silver Lining", 1, cut=True, length=20))
        merge._place(groups, self.cand("SILVER LINING", 2, length=30))
        merge._place(groups, self.cand("Silver Lining", 2, length=5))  # same photo again: a different item
        self.assertEqual(len(groups), 2)
        self.assertEqual(len(groups[0]["members"]), 2)
        self.assertNotEqual(groups[0]["key"], groups[1]["key"])
        self.assertEqual(merge.winner(groups[0])["page"]["asset_id"], 2)  # not cut beats cut

    def test_fragment_merge_prefers_exact_twin(self):
        groups = []
        merge._place(groups, self.cand("Yamazaki 12", 1))
        merge._place(groups, self.cand("Yamazaki 18", 1))
        merge._place(groups, self.cand("Yamazaki 18", 2))  # overlapping second photo
        self.assertEqual([len(g["members"]) for g in groups], [1, 2])

    def test_overlap_tail_is_dropped(self):
        full = self.cand("Slow Dance", 1)
        full["item"]["ingredients_text"] = "Bourbon, Black Tea, Honey, Champagne, Clarified Milk"
        tail = self.cand("Claritied Milk", 2, cut=True)
        groups = []
        merge._place(groups, full)
        merge._place(groups, tail)
        self.assertTrue(merge.overlap_tail(groups[1], groups))
        self.assertFalse(merge.overlap_tail(groups[0], groups))

    def test_fuzzy_fragment(self):
        groups = []
        merge._place(groups, self.cand("EVENING SPARROW", 1))
        merge._place(groups, self.cand("EVENING SPARRCW", 2))
        self.assertEqual(len(groups), 1)

    def test_contiguous(self):
        a = {"asset_id": 1, "page_no": 3, "printed_no": None}
        self.assertTrue(merge.contiguous(a, {"asset_id": 1, "page_no": 4, "printed_no": None}))
        self.assertFalse(merge.contiguous(a, {"asset_id": 1, "page_no": 6, "printed_no": None}))
        self.assertFalse(merge.contiguous({"asset_id": 1, "page_no": 1, "printed_no": 7}, {"asset_id": 2, "page_no": 1, "printed_no": 9}))
        self.assertTrue(merge.contiguous({"asset_id": 1, "page_no": 1, "printed_no": 7}, {"asset_id": 2, "page_no": 1, "printed_no": 8}))

    def test_menu_attach_never_merges_two_menus_of_one_visit(self):
        con = db.connect(":memory:")
        self.addCleanup(con.close)
        vid = db.insert(con, "venue", name="X", slug="x")
        m = db.insert(con, "menu", venue_id=vid, name="Cocktail menu", kind="cocktail")
        db.insert(con, "capture", menu_id=m, observed_at="2026-01-01", observed_at_source="exif", coverage="full")
        self.assertEqual(merge.choose_menu(con, vid, "cocktail", None, {"a", "b"}, taken=set())[1], "only_of_kind")
        self.assertEqual(merge.choose_menu(con, vid, "cocktail", None, {"a", "b"}, taken={m})[1], "new")
        self.assertEqual(merge.choose_menu(con, vid, "wine", None, {"a"}, taken=set())[1], "new")


class IdentityTests(unittest.TestCase):
    def test_live_item_beats_stale_typo_item(self):
        """A rebuild leaves the old capture's typo item without observations until cleanup; a fuzzy match to the
        live item must win over an exact match to that stale one."""
        con = db.connect(":memory:")
        self.addCleanup(con.close)
        vid = db.insert(con, "venue", name="X", slug="x")
        m = db.insert(con, "menu", venue_id=vid, name="Cocktail menu", kind="cocktail")
        cap = db.insert(con, "capture", menu_id=m, observed_at="2026-01-01", observed_at_source="exif", coverage="full")
        live = db.insert(con, "item", menu_id=m, item_type="cocktail", name="Copper Leaf Daiquiri", match_key="copper leaf daiquiri")
        stale = db.insert(con, "item", menu_id=m, item_type="cocktail", name="Copper Leaf Daiqutri", match_key="copper leaf daiqutri")
        db.insert(con, "observation", item_id=live, capture_id=cap, seq=1, text_verbatim="x", text_key="x", match_via="new")
        self.assertEqual(merge.identify(con, m, "cocktail", "copper leaf daiqutri", set())[:2], (live, "fuzzy"))
        self.assertEqual(merge.identify(con, m, "cocktail", "copper leaf daiqutri", {live})[:2], (stale, "new"))


    def test_twin_names_with_numbers_never_fuzzy_match(self):
        con = db.connect(":memory:")
        self.addCleanup(con.close)
        vid = db.insert(con, "venue", name="X", slug="x")
        m = db.insert(con, "menu", venue_id=vid, name="Spirits", kind="spirits")
        cap = db.insert(con, "capture", menu_id=m, observed_at="2026-01-01", observed_at_source="exif", coverage="full")
        y18 = db.insert(con, "item", menu_id=m, item_type="spirit", name="Yamazaki 18", match_key="yamazaki 18")
        db.insert(con, "observation", item_id=y18, capture_id=cap, seq=1, text_verbatim="x", text_key="x", match_via="new")
        keys = {"yamazaki 12", "yamazaki 18"}
        self.assertEqual(merge.identify(con, m, "spirit", "yamazaki 12", set(), keys)[1], "new")
        self.assertEqual(merge.identify(con, m, "spirit", "yamazaki 18", set(), keys)[:2], (y18, "exact"))
        # an OCR slip without a number difference still pairs
        self.assertFalse(merge.near("yamazaki 12", "yamazaki 18", 0.85))
        self.assertTrue(merge.near("evening sparrow", "evening sparrcw", 0.85))


class KBTests(unittest.TestCase):
    def test_rose_is_a_flower_not_rose_wine(self):
        con = db.connect(":memory:")
        self.addCleanup(con.close)
        self.assertEqual(merge.kb.best(con, "rose", ("descriptor", "ingredient"))["name"], "rose")
        self.assertEqual(merge.kb.best(con, "rosé wine", ("ingredient",))["name"], "rosé wine")

    def test_free_tiers_name_and_brand(self):
        from menuscan import resolve
        con = db.connect(":memory:")
        self.addCleanup(con.close)
        kb = merge.kb
        # a product printed after a single-category brand inherits the category and gets made_by
        pid, _ = kb.ensure(con, "product", "Del Maguey Vida")
        self.assertTrue(resolve.by_name(con, kb.get(con, pid)))
        self.assertIn("mezcal", [a["name"] for a in kb.ancestors(con, pid)])
        self.assertTrue(con.execute("SELECT 1 FROM entity_rel r JOIN entity b ON b.id = r.object_id "
                                    "WHERE r.subject_id = ? AND r.predicate = 'made_by' AND b.name = 'Del Maguey'", (pid,)).fetchone())
        # a multi-category house gives nothing (no is_a on the brand)
        kb.ensure(con, "brand", "Empirical", status="ok", method="seed")
        eid, _ = kb.ensure(con, "product", "Empirical The Plum")
        self.assertFalse(resolve.by_name(con, kb.get(con, eid)))
        # two products joined on one OCR line: the second category vetoes the brand guess
        jid, _ = kb.ensure(con, "product", "LEBLON CACHAÇA PISCO 100")
        self.assertFalse(resolve.by_name(con, kb.get(con, jid)))
        # a seeded food category catches the generic term directly
        self.assertEqual(kb.best(con, "brown rice vinegar", ("ingredient",))["name"], "rice vinegar")
        self.assertIn("sauce", [a["name"] for a in kb.ancestors(con, kb.best(con, "pesto", ("ingredient",))["id"])])


class NormalizeTests(unittest.TestCase):
    def test_find_span(self):
        tv = "MIDNIGHT ORCHARD 19\nRaisin infused Ron Zacapa 21,\nmushroom distillate"
        s = normalize.find_span(tv, "Raisin infused Ron Zacapa 21")
        self.assertEqual(tv[s[0]:s[1]], "Raisin infused Ron Zacapa 21")
        s = normalize.find_span(tv, "Zacapa 21, mushroom")  # across the line break
        self.assertIsNotNone(s)
        self.assertIsNone(normalize.find_span(tv, "Beefeater"))


class FolderHintTests(unittest.TestCase):
    def test_generic_folder_names_are_not_venues(self):
        for name in ("Drinks Menu Photos", "2026 menus", "samples", "2026"):
            self.assertTrue(group.generic_dir(name), name)
        for name in ("Harbor & Pine", "居酒屋", "Бар Москва", "Bar 1920"):
            self.assertFalse(group.generic_dir(name), name)


class WineTests(unittest.TestCase):
    def test_color_from_section_or_style_word(self):
        self.assertEqual(normalize.wine_color("White", "Sancerre Domaine Arnaud, France"), "white")
        self.assertEqual(normalize.wine_color("Rosé", "Corvina Rosato Valle"), "rosé")
        self.assertEqual(normalize.wine_color("Sparkling", "Prosecco Spumante Casa Bianca"), "sparkling")
        self.assertEqual(normalize.wine_color("After Dinner", "Tawny Port 10 Year"), "fortified")
        self.assertIsNone(normalize.wine_color("By the glass", "Côtes du Rhône Blanc Domaine Arnaud"))  # no guess from names


class ImportTests(unittest.TestCase):
    def test_layout_cites_every_string(self):
        menu = {"title": "Winter", "menu_text": [{"kind": "price_note", "text": "All cocktails 22", "price": "22", "applies_to": "all"}],
                "items": [{"name": "A", "section": "Sours", "type": "cocktail", "prices": [{"text": "19", "label": None}],
                           "ingredients_text": "gin, lime", "fields": {"tagline": "bright"}, "notes": ["citrus"]},
                          {"name": "B", "section": "Sours", "ingredients_text": "rum"}]}
        lines, res = importer._lines_for_menu(menu)
        by_no = [{"line_no": i, "text": t, "conf": 1.0, "fix": None} for i, t in enumerate(lines, 1)]
        self.assertEqual(extract.validate(res, by_no, {"role": "menu"}, allow_fixes=False), [])
        self.assertEqual([s["name"] for s in res["sections"]], ["Sours"])

    def test_tasting_notes_field_becomes_notes(self):
        menu = {"items": [{"name": "Kochere", "type": "coffee", "fields": {"tasting_notes": "jasmine, bergamot", "process": "Washed"}}]}
        lines, res = importer._lines_for_menu(menu)
        it = res["items"][0]
        self.assertEqual(it["notes"], ["jasmine", "bergamot"])
        self.assertNotIn("tasting_notes", it["fields"])
        by_no = [{"line_no": i, "text": t, "conf": 1.0, "fix": None} for i, t in enumerate(lines, 1)]
        self.assertEqual(extract.validate(res, by_no, {"role": "menu"}, allow_fixes=False), [])

    def test_html_to_text(self):
        t = importer.html_to_text("<html><script>x()</script><h2>Sours</h2><p>Gin Sour <b>14</b></p><li>Daiquiri 12</li></html>")
        self.assertEqual(t.splitlines(), ["Sours", "Gin Sour 14", "Daiquiri 12"])


if __name__ == "__main__":
    unittest.main()
