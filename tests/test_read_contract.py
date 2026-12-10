"""docs/read-contract.json lists what other tools (menugraph) read from menus.db. A change here that breaks one of
them fails this test first: rename a column, drop a table, change an enum, kb.norm or the Unknown-venue slug."""
import json
import re
import unittest
from pathlib import Path

from menuscan import db, kb, merge, venue

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = json.loads((ROOT / "docs" / "read-contract.json").read_text())
SCHEMA = (ROOT / "menuscan" / "schema.sql").read_text()


def table_ddl(table: str) -> str:
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", SCHEMA, re.S)
    assert m, f"no CREATE TABLE for {table}"
    return m.group(1)


def check_values(table: str, col: str) -> set[str]:
    """The values a CHECK (col IN (...)) allows, from schema.sql and the column migrations."""
    texts = [table_ddl(table)] + [ddl for t, c, ddl in db.MIGRATIONS if t == table and c == col]
    found = set()
    for t in texts:
        for m in re.finditer(rf"\b{col}\s+IN\s*\(([^)]*)\)", t, re.S):
            found |= set(re.findall(r"'([^']*)'", m.group(1)))
    return found


class ReadContract(unittest.TestCase):
    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)

    def test_every_table_and_column_exists(self):
        for table, spec in CONTRACT["tables"].items():
            cols = spec["columns"] + spec.get("optional", [])
            with self.subTest(table=table):
                # SELECT, not PRAGMA table_info: that one leaves out generated columns such as capture.sort_key
                self.c.execute(f"SELECT {', '.join(cols)} FROM {table} LIMIT 0")

    def test_existing_databases_gain_the_optional_columns(self):
        migrated = {(t, c) for t, c, _ in db.MIGRATIONS}
        for table, spec in CONTRACT["tables"].items():
            for col in spec.get("optional", []):
                self.assertIn((table, col), migrated, f"{table}.{col} must be added to older databases by a migration")

    def test_enums_match_the_schema(self):
        for key, values in CONTRACT["enums"].items():
            table, col = key.split(".")
            with self.subTest(enum=key):
                self.assertEqual(check_values(table, col), set(values))

    def test_kb_norm_and_slug(self):
        for text, normed, slugged in CONTRACT["norm_vectors"]:
            with self.subTest(text=text):
                self.assertEqual(kb.norm(text), normed)
                self.assertEqual(kb.slug(text), slugged)

    def test_conventions(self):
        conv = CONTRACT["conventions"]
        self.assertEqual(conv["unknown_venue_slug_prefix"], venue.UNKNOWN_PREFIX)
        keys = {r[0] for r in self.c.execute("SELECT key FROM kv")}
        self.assertTrue(set(conv["kv_keys"]) <= keys)
        self.assertEqual(merge.match_key({"name": "Halcyon's Sour"}, "cocktail"), kb.norm("Halcyon's Sour"))

    def test_coordinates_stay_out(self):
        for table, spec in CONTRACT["tables"].items():
            self.assertFalse({"lat", "lon"} & set(spec["columns"] + spec.get("optional", [])), table)


if __name__ == "__main__":
    unittest.main()
