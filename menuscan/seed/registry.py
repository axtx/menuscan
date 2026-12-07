"""Item types and the per-type field registry (the "consistent format" per menu type).

filled_by='extract'   : copied as printed by the extraction pass, coerced by the script
filled_by='normalize' : read from print by the text-only normalization pass
entity_kind           : value is also linked to a knowledge-base entity (obs_entity)

Adding a type or key = add a row here (and re-run `menuscan registry sync`). No migration.
"""
from __future__ import annotations

import json

ITEM_TYPES = [
    ("cocktail", "Cocktail", "cocktail"),
    ("food", "Food", "food"),
    ("wine", "Wine", "wine"),
    ("coffee", "Coffee", "coffee"),
    ("beer", "Beer / cider", "beer"),
    ("spirit", "Spirit (by the pour / bottle)", "spirits"),
    ("tea", "Tea", "tea"),
    ("other", "Other / unknown", "other"),
]

T, I, R, B, A = "text", "integer", "real", "boolean", "array"

# (key, json_type, enum, unit, entity_kind, filled_by, description)
FIELDS = {
    "cocktail": [
        ("number", T, None, None, None, "extract", "printed menu number, e.g. '07'"),
        ("tagline", T, None, None, None, "extract", "subtitle / one-liner under the name"),
        ("abv", R, None, "%", None, "extract", "printed ABV"),
        ("non_alcoholic", B, None, None, None, "extract", "printed as zero-proof / non-alcoholic / NA"),
        ("flavor_tags", A, None, None, "descriptor", "extract", "printed flavor descriptors, e.g. FRUITY | TANGY"),
        ("style", T, None, None, None, "extract", "printed style: highball, sour, stirred, punch ..."),
        ("glass", T, None, None, None, "extract", "printed glassware"),
        ("serving_note", T, None, None, None, "extract", "e.g. 'for two', 'large format'"),
        ("allergens", A, None, None, None, "extract", "printed allergen markers / notes"),
    ],
    "coffee": [
        ("farm", T, None, None, "place", "extract", "farm / estate / washing station"),
        ("origin_country", T, None, None, "place", "extract", None),
        ("region", T, None, None, "place", "extract", None),
        ("producer", T, None, None, "producer", "extract", None),
        ("variety", A, None, None, "variety", "extract", "cultivars"),
        ("process", T, None, None, "technique", "extract", "washed, natural, honey, anaerobic ..."),
        ("altitude_masl", I, None, "m", None, "extract", "metres above sea level (lower bound if a range)"),
        ("altitude_text", T, None, None, None, "extract", "altitude as printed"),
        ("roast", T, ["light", "medium-light", "medium", "medium-dark", "dark", "omni"], None, None, "extract", None),
        ("roaster", T, None, None, "producer", "extract", None),
        ("lot", T, None, None, None, "extract", "lot / microlot name"),
        ("harvest", T, None, None, None, "extract", None),
        ("brew_methods", A, None, None, None, "extract", "espresso, pour over, batch ..."),
        ("milk_options", A, None, None, None, "extract", None),
        ("drink_style", T, None, None, None, "extract", "latte, cortado ... for drink-menu items"),
    ],
    "wine": [
        ("vintage", I, None, None, None, "extract", None),
        ("producer", T, None, None, "producer", "extract", None),
        ("wine", T, None, None, None, "extract", "cuvée / bottling name"),
        ("appellation", T, None, None, "place", "extract", None),
        ("region", T, None, None, "place", "extract", None),
        ("country", T, None, None, "place", "extract", None),
        ("grapes", A, None, None, "variety", "extract", None),
        ("color", T, ["red", "white", "rosé", "orange", "sparkling", "fortified", "dessert"], None, None, "normalize", None),
        ("bottle_size_ml", I, None, "ml", None, "extract", None),
        ("bin", T, None, None, None, "extract", "bin / list number"),
    ],
    "beer": [
        ("brewery", T, None, None, "producer", "extract", None),
        ("beer_style", T, None, None, "style", "extract", None),
        ("abv", R, None, "%", None, "extract", None),
        ("origin", T, None, None, "place", "extract", None),
        ("format", T, ["draft", "can", "bottle", "cask"], None, None, "extract", None),
        ("volume_ml", I, None, "ml", None, "extract", None),
    ],
    "spirit": [
        ("producer", T, None, None, "producer", "extract", None),
        ("expression", T, None, None, None, "extract", "bottling name"),
        ("age_statement", T, None, None, None, "extract", "e.g. 12yr"),
        ("abv", R, None, "%", None, "extract", None),
        ("proof", R, None, None, None, "extract", None),
        ("origin", T, None, None, "place", "extract", None),
        ("cask", T, None, None, None, "extract", "cask / finish as printed"),
        ("pour_sizes", A, None, None, None, "extract", "pour labels if printed (1oz, 2oz)"),
    ],
    "food": [
        ("dietary", A, None, None, None, "extract", "printed V, VG, GF, DF markers"),
        ("allergens", A, None, None, None, "extract", None),
        ("spice_level", T, None, None, None, "extract", None),
        ("portion", T, None, None, None, "extract", "printed size / count"),
        ("for_sharing", B, None, None, None, "extract", None),
    ],
    "tea": [
        ("origin_country", T, None, None, "place", "extract", None),
        ("region", T, None, None, "place", "extract", None),
        ("tea_type", T, None, None, None, "extract", "green, oolong, black ..."),
        ("producer", T, None, None, "producer", "extract", None),
        ("harvest", T, None, None, None, "extract", None),
    ],
    "other": [],
}


def load(con) -> None:
    sync(con)


def sync(con) -> None:
    for code, label, mk in ITEM_TYPES:
        con.execute(
            "INSERT INTO item_type(code, label, menu_kind) VALUES (?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET label=excluded.label, menu_kind=excluded.menu_kind",
            (code, label, mk),
        )
    for itype, fields in FIELDS.items():
        for key, jt, enum, unit, ek, fb, desc in fields:
            con.execute(
                "INSERT INTO field_spec(item_type, key, json_type, enum, unit, entity_kind, filled_by, description) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(item_type, key) DO UPDATE SET json_type=excluded.json_type, "
                "enum=excluded.enum, unit=excluded.unit, entity_kind=excluded.entity_kind, "
                "filled_by=excluded.filled_by, description=excluded.description",
                (itype, key, jt, json.dumps(enum, ensure_ascii=False) if enum else None, unit, ek, fb, desc),
            )


def specs(con, item_type: str) -> dict:
    return {r["key"]: dict(r) for r in con.execute("SELECT * FROM field_spec WHERE item_type = ?", (item_type,))}
