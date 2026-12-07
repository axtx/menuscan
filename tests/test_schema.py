"""Schema acceptance cases A-H plus guards, against the amended DDL (in-memory)."""
import json
import sqlite3
import unittest

from menuscan import db, diff, kb, queries


class B:
    """Tiny row builder for schema tests."""

    def __init__(self):
        self.con = db.connect(":memory:")
        self.c = self.con

    def venue(self, name, currency="USD"):
        return db.insert(self.c, "venue", name=name, slug=kb.slug(name), currency=currency)

    def menu(self, venue, name, kind):
        return db.insert(self.c, "menu", venue_id=venue, name=name, kind=kind)

    def capture(self, menu, observed_at=None, src="unknown", coverage="unknown", document_date=None, title=None):
        return db.insert(self.c, "capture", menu_id=menu, observed_at=observed_at, observed_at_source=src,
                         coverage=coverage, document_date=document_date,
                         document_date_source="filename" if document_date else None, title=title)

    def page(self, lines, kind="photo", text_source="vision_ocr", w=3024, h=4032, name="x.jpg"):
        a = db.insert(self.c, "asset", kind=kind, path=name, orig_name=name, sha256=f"{name}-{len(lines)}-{id(lines)}")
        p = db.insert(self.c, "page", asset_id=a, page_no=1, width_px=w, height_px=h, text_source=text_source,
                      image_path=name)
        ids = {}
        for i, ln in enumerate(lines, 1):
            text, box = (ln, (0.1, 0.05 * i, 0.8, 0.02)) if isinstance(ln, str) else ln
            x, y, ww, hh = box if box else (None, None, None, None)
            ids[i] = db.insert(self.c, "line", page_id=p, line_no=i, text=text, x=x, y=y, w=ww, h=hh, conf=1.0)
        return p, ids

    def item(self, menu, itype, name, key=None):
        r = self.c.execute("SELECT id FROM item WHERE menu_id=? AND item_type=? AND match_key=?",
                           (menu, itype, key or kb.norm(name))).fetchone()
        return r["id"] if r else db.insert(self.c, "item", menu_id=menu, item_type=itype, name=name,
                                           match_key=key or kb.norm(name))

    def obs(self, item, capture, lines, text, name=None, detail=None, section=None, used=None, seq=1, via="new"):
        o = db.insert(self.c, "observation", item_id=item, capture_id=capture, section_id=section, seq=seq,
                      name_verbatim=name, text_verbatim=text, text_key=kb.norm(" ".join(
                          t for t in text.split() if not t.replace(".", "").isdigit())),
                      detail=json.dumps(detail or {}), match_via=via)
        for i, lid in enumerate(lines, 1):
            db.insert(self.c, "cite", line_id=lid, observation_id=o, seq=i,
                      used=1 if used is None else used[i - 1])
        return o

    def price(self, obs, text, amount, serve="default", label=None, kind="fixed", scope="item", seq=1):
        return db.insert(self.c, "price", observation_id=obs, price_verbatim=text,
                         amount_x100=None if amount is None else int(amount * 100), serve=serve,
                         label_verbatim=label, kind=kind, scope=scope, seq=seq)

    def ent(self, kind, name, status="ok"):
        return kb.ensure(self.c, kind, name, status=status, method="seed")[0]

    def comp(self, obs, seq, text, entity=None, brand=None, prep=None, role="ingredient", basis=None):
        return db.insert(self.c, "component", observation_id=obs, seq=seq, text_verbatim=text, entity_id=entity,
                         brand_id=brand, prep_id=prep, role=role,
                         entity_basis=basis if basis else ("printed" if entity else None))

    def prep(self, obs, technique, component=None, cue=None, basis="stated", house=1, conf=0.9):
        t = kb.best(self.c, technique, ("technique",))["id"]
        return db.insert(self.c, "prep", observation_id=obs, component_id=component, technique_id=t,
                         text_verbatim=cue, basis=basis, house_made=house, method="model", conf=conf)


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.b = B()
        self.addCleanup(self.b.con.close)
        b = self.b
        self.v1 = b.venue("Bar Kodama")
        self.m1 = b.menu(self.v1, "Cocktails", "cocktail")
        self.cap1 = b.capture(self.m1, "2026-01-17T21:04:11", "exif", "full")

    # A — cocktail with brand, infusion, implied distillation, enrichment-only base spirit
    def build_a(self):
        b = self.b
        _, L = b.page(["WINTER COCKTAILS", "Midnight Orchard 19",
                       "Raisin infused Ron Zacapa 21, mushroom distillate, Beefeater, amontillado, verjus"])
        it = b.item(self.m1, "cocktail", "Midnight Orchard")
        text = "Midnight Orchard 19\nRaisin infused Ron Zacapa 21, mushroom distillate, Beefeater, amontillado, verjus"
        o = b.obs(it, self.cap1, [L[2], L[3]], text, name="Midnight Orchard")
        b.price(o, "19", 19)
        zac = b.ent("product", "Ron Zacapa 21")
        kb.add_rel(b.c, zac, "made_by", kb.best(b.c, "Ron Zacapa", ("brand",))["id"], "model", 0.97)
        kb.add_rel(b.c, zac, "is_a", kb.best(b.c, "rum", ("ingredient",))["id"], "model", 0.97)
        c1 = b.comp(o, 1, "Raisin infused Ron Zacapa 21", brand=zac)
        c2 = b.comp(o, 2, "mushroom distillate")
        b.comp(o, 3, "Beefeater", brand=kb.best(b.c, "Beefeater", ("brand",))["id"])
        b.comp(o, 4, "amontillado", entity=kb.best(b.c, "amontillado", ("ingredient",))["id"])
        b.comp(o, 5, "verjus", entity=b.ent("ingredient", "verjus"))
        p1 = b.prep(o, "infusion", c1, "infused", "stated")
        p2 = b.prep(o, "distillation", c2, "distillate", "implied")
        b.comp(o, 1, "Raisin", entity=kb.best(b.c, "raisin", ("ingredient",))["id"], prep=p1)
        b.comp(o, 1, "mushroom", entity=kb.best(b.c, "mushroom", ("ingredient",))["id"], prep=p2)
        return o

    def test_a_cocktail(self):
        o = self.build_a()
        c = self.b.c
        rows = {r["text_verbatim"]: r for r in c.execute("SELECT * FROM v_component WHERE observation_id=?", (o,))}
        self.assertEqual(rows["Raisin infused Ron Zacapa 21"]["brand"], "Ron Zacapa 21")
        self.assertEqual(rows["Raisin infused Ron Zacapa 21"]["generic"], "rum")
        self.assertEqual(rows["Raisin infused Ron Zacapa 21"]["generic_origin"], "kb")
        self.assertEqual(rows["Beefeater"]["generic"], "london dry gin")
        self.assertIsNone(rows["mushroom distillate"]["generic"])
        self.assertEqual(rows["amontillado"]["generic_origin"], "printed")
        spirits = {(r["base_spirit"], r["origin"]) for r in
                   c.execute("SELECT * FROM v_base_spirit WHERE observation_id=?", (o,))}
        self.assertIn(("rum", "kb"), spirits)
        self.assertIn(("gin", "kb"), spirits)
        self.assertNotIn("sherry", {s for s, _ in spirits})
        # nested raisin is searchable as an ingredient
        hits = queries.items_by_ingredient(c, "raisin")
        self.assertEqual([h["item"] for h in hits], ["Midnight Orchard"])
        self.assertTrue(hits[0]["nested"])
        # every drink using a distillate
        tech = queries.items_by_technique(c, "distillation")
        self.assertEqual((tech[0]["item"], tech[0]["basis"]), ("Midnight Orchard", "implied"))
        # gin search finds Beefeater via KB only
        gin = queries.items_by_ingredient(c, "gin", top_level_only=True)
        self.assertEqual([(g["printed_as"], g["how"]) for g in gin], [("Beefeater", "kb")])
        # brand search
        self.assertEqual(queries.items_by_brand(c, "zacapa")[0]["printed_as"], "Raisin infused Ron Zacapa 21")
        # `uses`: one query across ingredients, brands (and their products) and techniques
        self.assertIn("Beefeater", [r["printed_as"] for r in queries.items_using(c, "gin")])
        self.assertIn("Raisin infused Ron Zacapa 21", [r["printed_as"] for r in queries.items_using(c, "Ron Zacapa")])
        self.assertEqual({r["item"] for r in queries.items_using(c, "distillation")}, {"Midnight Orchard"})
        self.assertEqual(queries.items_using(c, "gin", venue="no such venue"), [])

    # B — coffee with structured fields, notes, two serves
    def test_b_coffee(self):
        b = self.b
        v = b.venue("Lumen Coffee")
        m = b.menu(v, "Coffee", "coffee")
        cap = b.capture(m, "2026-02-03", "file_mtime", "full")
        _, L = b.page(["Finca El Paraiso — Colombia, Cauca",
                       "Producer Diego Bermudez. Castillo, thermal shock washed, 1,930 masl, light roast.",
                       "Lychee, rose, peach", "Pour over 9 / Espresso 6"], kind="pdf", text_source="pdf_text")
        it = b.item(m, "coffee", "Finca El Paraiso")
        detail = {"farm": "Finca El Paraiso", "origin_country": "Colombia", "region": "Cauca",
                  "producer": "Diego Bermudez", "variety": ["Castillo"], "process": "thermal shock washed",
                  "altitude_masl": 1930, "roast": "light"}
        o = b.obs(it, cap, list(L.values()), "\n".join(["x"] * 4), name="Finca El Paraiso", detail=detail)
        b.price(o, "9", 9, "pour_over", "Pour over", seq=1)
        b.price(o, "6", 6, "espresso", "Espresso", seq=2)
        for i, n in enumerate(["Lychee", "rose", "peach"], 1):
            b.comp(o, i, n, entity=b.ent("ingredient", n.lower()), role="note")
        b.prep(o, "thermal shock washed", None, "thermal shock washed")
        row = b.c.execute("SELECT * FROM v_coffee WHERE observation_id=?", (o,)).fetchone()
        self.assertEqual((row["origin_country"], row["process"], row["altitude_masl"], row["roast"]),
                         ("Colombia", "thermal shock washed", 1930, "light"))
        self.assertEqual(row["notes"], "Lychee, rose, peach")
        self.assertEqual(len(b.c.execute("SELECT * FROM price WHERE observation_id=?", (o,)).fetchall()), 2)
        self.assertTrue(queries.items_by_technique(b.c, "washed process"))

    # C — food: Tagliatelle under Primi rolls up to pasta / first course
    def test_c_food(self):
        b = self.b
        v = b.venue("Osteria Marea")
        m = b.menu(v, "Dinner", "food")
        cap = b.capture(m)  # pasted text, undated
        _, L = b.page([("Primi", None), ("Tagliatelle al ragù bianco — veal, sage, parmigiano 28", None)],
                      kind="text", text_source="pasted")
        sec = db.insert(b.c, "section", capture_id=cap, seq=1, name_verbatim="Primi",
                        entity_id=kb.best(b.c, "Primi", ("course",))["id"], link_via="cache")
        it = b.item(m, "food", "Tagliatelle al ragù bianco")
        o = b.obs(it, cap, [L[2]], "Tagliatelle al ragù bianco — veal, sage, parmigiano 28", section=sec)
        b.comp(o, 1, "Tagliatelle", entity=kb.best(b.c, "tagliatelle", ("ingredient",))["id"], role="base")
        b.comp(o, 2, "veal", entity=kb.best(b.c, "veal", ("ingredient",))["id"])
        b.comp(o, 3, "parmigiano", entity=kb.best(b.c, "parmigiano", ("ingredient",))["id"])
        cats = b.c.execute("SELECT categories FROM v_food WHERE observation_id=?", (o,)).fetchone()["categories"]
        self.assertIn("first course", cats)
        self.assertEqual([h["item"] for h in queries.items_by_ingredient(b.c, "pasta")], ["Tagliatelle al ragù bianco"])
        queries.rebuild_search(b.c)
        self.assertEqual([r["kind"] for r in queries.search(b.c, "tags:pasta")], ["item"])
        self.assertEqual([r["item"] for r in queries.items_using(b.c, "pasta", kind="food")], ["Tagliatelle al ragù bianco"])
        self.assertEqual(queries.items_using(b.c, "pasta", kind="cocktail"), [])
        self.assertIsNone(b.c.execute("SELECT first_seen FROM v_item WHERE item_id=?", (it,)).fetchone()[0])

    # D — wine row with prices per serve, brand search
    def test_d_wine(self):
        b = self.b
        v = b.venue("Osteria Marea")
        m = b.menu(v, "Wine list", "wine")
        cap = b.capture(m, "2026-02-21", "user", "partial")
        _, L = b.page(["2019 Domaine Tempier, Bandol Rosé, Provence — glass 18 / bottle 85"], kind="screenshot")
        it = b.item(m, "wine", "Domaine Tempier Bandol Rosé 2019", "domaine tempier|bandol rose|2019")
        o = b.obs(it, cap, [L[1]], "2019 Domaine Tempier, Bandol Rosé, Provence — glass 18 / bottle 85",
                  detail={"vintage": 2019, "producer": "Domaine Tempier", "wine": "Bandol Rosé",
                          "appellation": "Bandol", "region": "Provence", "color": "rosé"})
        b.price(o, "18", 18, "glass", "glass", seq=1)
        b.price(o, "85", 85, "bottle", "bottle", seq=2)
        prod = b.ent("producer", "Domaine Tempier")
        wine = b.ent("product", "Domaine Tempier Bandol Rosé")
        kb.add_rel(b.c, wine, "made_by", prod, "model", 0.9)
        kb.add_rel(b.c, wine, "is_a", kb.best(b.c, "rosé wine", ("ingredient",))["id"], "model", 0.9)
        b.comp(o, 1, "Domaine Tempier, Bandol Rosé", brand=wine)
        self.assertEqual(b.c.execute("SELECT color FROM v_wine WHERE observation_id=?", (o,)).fetchone()[0], "rosé")
        self.assertEqual(queries.items_by_brand(b.c, "Domaine Tempier")[0]["item"], "Domaine Tempier Bandol Rosé 2019")
        mp = b.price(o, "MP", None, "market", kind="market", seq=3)
        self.assertTrue(mp)

    # E — same menu three months later: removed / added / price change, no false text change
    def test_e_changes(self):
        b = self.b
        self.build_a()
        _, L1 = b.page(["Paper Lantern 18", "Tanqueray, yuzu sake, shiso, lime"])
        pl = b.item(self.m1, "cocktail", "Paper Lantern")
        o2 = b.obs(pl, self.cap1, [L1[1], L1[2]], "Paper Lantern 18\nTanqueray, yuzu sake, shiso, lime", seq=2)
        b.price(o2, "18", 18)
        cap2 = b.capture(self.m1, "2026-04-18T20:41:57", "exif", "full")
        _, L2 = b.page(["Paper Lantern 20", "Tanqueray, yuzu sake, shiso, lime", "Low Tide 19",
                        "Del Maguey Vida mezcal, manzanilla, lime"])
        o3 = b.obs(pl, cap2, [L2[1], L2[2]], "Paper Lantern 20\nTanqueray, yuzu sake, shiso, lime", via="exact")
        b.price(o3, "20", 20)
        lt = b.item(self.m1, "cocktail", "Low Tide")
        o4 = b.obs(lt, cap2, [L2[3], L2[4]], "Low Tide 19\nDel Maguey Vida mezcal, manzanilla, lime", seq=2)
        b.price(o4, "19", 19)
        ch = {(r["change"], r["item"]) for r in diff.changes(b.c, self.cap1, cap2)}
        self.assertEqual(ch, {("removed", "Midnight Orchard"), ("added", "Low Tide"), ("price", "Paper Lantern")})
        # partial newer capture -> not_seen instead of removed
        b.c.execute("UPDATE capture SET coverage='partial' WHERE id=?", (cap2,))
        self.assertIn(("not_seen", "Midnight Orchard"), {(r["change"], r["item"]) for r in diff.changes(b.c, self.cap1, cap2)})
        b.c.execute("UPDATE capture SET coverage='full' WHERE id=?", (cap2,))
        items = {r["item"]: r for r in queries.venue_items(b.c, self.v1)}
        self.assertEqual(items["Midnight Orchard"]["is_current"], 0)
        self.assertEqual(items["Paper Lantern"]["n_captures"], 2)
        self.assertEqual(items["Paper Lantern"]["last_prices"], "20")

    # F — overlapping photos: both regions kept, complete text wins
    def test_f_overlap(self):
        b = self.b
        _, L1 = b.page(["Paper Lantern 18", "Tanqueray, yuzu sake, shi"], name="IMG_1.jpg")
        _, L2 = b.page(["Paper Lantern 18", "Tanqueray, yuzu sake, shiso, lime", "Paired vinyl: Kind of Blue"],
                       name="IMG_2.jpg")
        it = b.item(self.m1, "cocktail", "Paper Lantern")
        o = b.obs(it, self.cap1, [L1[1], L1[2], L2[1], L2[2], L2[3]],
                  "Paper Lantern 18\nTanqueray, yuzu sake, shiso, lime\nPaired vinyl: Kind of Blue",
                  used=[0, 0, 1, 1, 1])
        hl = queries.highlights(b.c, o)
        self.assertEqual(len(hl), 5)
        self.assertEqual({h["path"] for h in hl if h["used"]}, {"IMG_2.jpg"})
        self.assertEqual({h["path"] for h in hl if not h["used"]}, {"IMG_1.jpg"})

    # G — menu intro paragraph and an unknown item field
    def test_g_extras(self):
        b = self.b
        _, L = b.page(["Our winter menu is inspired by", "the forests of Hokkaido...", "Paper Lantern 18",
                       "Paired vinyl: Kind of Blue"])
        x1 = db.insert(b.c, "extra", capture_id=self.cap1, key="intro",
                       value_verbatim="Our winter menu is inspired by\nthe forests of Hokkaido...")
        db.insert(b.c, "cite", line_id=L[1], extra_id=x1, seq=1)
        it = b.item(self.m1, "cocktail", "Paper Lantern")
        o = b.obs(it, self.cap1, [L[3], L[4]], "Paper Lantern 18\nPaired vinyl: Kind of Blue")
        db.insert(b.c, "extra", capture_id=self.cap1, observation_id=o, key="paired_vinyl",
                  label_verbatim="Paired vinyl", value_verbatim="Kind of Blue")
        queries.rebuild_search(b.c)
        self.assertEqual([r["kind"] for r in queries.search(b.c, "hokkaido")], ["menu"])
        self.assertEqual(queries.observation_detail(b.c, o)["extras"][0]["key"], "paired_vinyl")

    # H — booklet: footer price inherited, whole-item technique from prose, classic riff, inferred generic
    def test_h_booklet(self):
        b = self.b
        v = b.venue("Harbor & Pine", currency="SGD")
        m = b.menu(v, "Cocktails", "cocktail")
        cap = b.capture(m, coverage="partial")
        _, L = b.page(["Pear & Birch", "Seedlip Spice, pear,", "birch syrup, aquafaba",
                       "a riff on the Gin Sour", "22 per cocktail, service not included."])
        fx = db.insert(b.c, "extra", capture_id=cap, key="price_note", value_verbatim=L and "22 per cocktail")
        db.insert(b.c, "cite", line_id=L[5], extra_id=fx, seq=1)
        it = b.item(m, "cocktail", "Pear & Birch")
        o = b.obs(it, cap, [L[1], L[2], L[3], L[4]], "Pear & Birch\nSeedlip Spice, pear,\nbirch syrup, aquafaba")
        b.price(o, "22", 22, scope="menu_note")
        seed = kb.best(b.c, "Seedlip", ("brand",))["id"]
        b.comp(o, 1, "Seedlip Spice", brand=seed, entity=kb.best(b.c, "non-alcoholic spirit", ("ingredient",))["id"],
               basis="inferred")
        b.prep(o, "milk clarification", None, "milk-washed", "stated")
        sour = b.ent("drink", "Gin Sour")
        db.insert(b.c, "obs_entity", observation_id=o, key="riff_on", value="Gin Sour", entity_id=sour,
                  link_via="model")
        p = queries.observation_detail(b.c, o)
        self.assertEqual(p["prices"][0]["scope"], "menu_note")
        self.assertEqual(p["prices"][0]["currency"], "SGD")
        self.assertEqual(p["prices"][0]["amount"], 22.0)
        self.assertEqual(p["links"][0]["name"].lower(), "gin sour")
        self.assertEqual({c["text_verbatim"]: c["generic_origin"] for c in p["components"]}["Seedlip Spice"], "inferred")
        self.assertEqual(p["preps"][0]["technique"], "milk clarification")

    def test_capture_ordering_document_date(self):
        b = self.b
        pdf = b.capture(self.m1, "2026-04-02T20:34:22", "download", "full", document_date="2026-02-10")
        photo = b.capture(self.m1, "2026-03-14T22:49:46", "exif", "partial")
        order = [r["id"] for r in diff.captures_in_order(b.c, self.m1)]
        self.assertLess(order.index(pdf), order.index(photo))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.b = B()
        self.addCleanup(self.b.con.close)
        v = self.b.venue("X")
        self.m = self.b.menu(v, "Cocktails", "cocktail")
        self.cap = self.b.capture(self.m)
        self.it = self.b.item(self.m, "cocktail", "Thing")

    def obs(self, detail):
        return db.insert(self.b.c, "observation", item_id=self.it, capture_id=self.cap, seq=1, text_verbatim="t",
                         text_key="t", detail=json.dumps(detail), match_via="new")

    def test_detail_guards(self):
        self.obs({"tagline": "ok", "non_alcoholic": True, "abv": 12})
        for bad in ({"made_up": 1}, {"abv": "twelve"}, {"non_alcoholic": "yes"}):
            with self.assertRaises(sqlite3.IntegrityError):
                db.insert(self.b.c, "observation", item_id=self.b.item(self.m, "cocktail", f"T{bad}"),
                          capture_id=self.cap, seq=1, text_verbatim="t", text_key="t", detail=json.dumps(bad),
                          match_via="new")

    def test_line_immutable(self):
        _, L = self.b.page(["hello"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.b.c.execute("UPDATE line SET text='x' WHERE id=?", (L[1],))
        self.b.c.execute("UPDATE line SET fix='hello!' WHERE id=?", (L[1],))

    def test_price_and_web_guards(self):
        o = self.obs({})
        with self.assertRaises(sqlite3.IntegrityError):
            db.insert(self.b.c, "price", observation_id=o, price_verbatim="MP", amount_x100=100, kind="market")
        a, c = self.b.ent("ingredient", "aa"), self.b.ent("ingredient", "bb")
        with self.assertRaises(sqlite3.IntegrityError):
            self.b.c.execute("INSERT INTO entity_rel(subject_id,predicate,object_id,method,conf) VALUES (?,?,?,?,?)",
                             (a, "is_a", c, "web", 0.9))

    def test_merge_entity(self):
        b = self.b
        o = self.obs({})
        stub = b.ent("brand", "Beefeeter", status="stub")
        b.comp(o, 1, "Beefeeter", brand=stub)
        keep = kb.best(b.c, "Beefeater", ("brand",))["id"]
        kb.merge_entity(b.c, keep, stub)
        self.assertEqual(b.c.execute("SELECT brand_id FROM component").fetchone()[0], keep)
        self.assertEqual(kb.best(b.c, "beefeeter")["id"], keep)


if __name__ == "__main__":
    unittest.main()
