# menuscan structured import format

Other agents can hand menus to menuscan as JSON. The file skips OCR, triage and extraction and enters at the
persist stage, so its items get the same identity across time, change tracking, normalization (brand vs generic
ingredient, techniques) and knowledge-base resolution as photographed menus.

```bash
menuscan import menus.json            # or drop the .json into a folder you `ingest`
menuscan import menus.json --venue "Bar Name"   # overrides venue.name
```

```json
{
  "venue": {"name": "Bar Name", "city": "Lisbon", "currency": "EUR"},
  "menus": [
    {
      "kind": "cocktail",
      "title": "Winter 2026",
      "observed_at": "2026-03-14",
      "document_date": null,
      "coverage": "full",
      "source_url": "https://example.com/menu",
      "menu_text": [
        {"kind": "intro", "text": "A short story printed on the menu."},
        {"kind": "price_note", "text": "All cocktails 22", "price": "22", "applies_to": "all"}
      ],
      "items": [
        {
          "name": "Midnight Orchard",
          "section": "Stirred",
          "type": "cocktail",
          "prices": [{"text": "19", "label": null}],
          "ingredients_text": "Raisin infused Ron Zacapa 21, mushroom distillate, amontillado, verjus",
          "description": null,
          "fields": {"tagline": "dark and nutty"},
          "notes": [],
          "extra": [{"label": "Paired vinyl", "value": "Kind of Blue"}],
          "markers": []
        }
      ]
    }
  ]
}
```

Notes on the fields

- `kind` (menu): cocktail, food, wine, coffee, beer, spirits, tea, dessert, mixed, other.
- `type` (item): cocktail, food, wine, coffee, beer, spirit, tea, other.
- `fields`: keys allowed per item type are in `menuscan/seed/registry.py` (e.g. coffee: farm, origin_country,
  producer, variety, process, altitude_masl, roast; wine: vintage, producer, appellation, grapes). Values are
  strings as printed; the script coerces numbers ("1,930 masl" -> 1930). Unknown keys are kept as item extras.
- `notes`: printed tasting / flavor notes as a list (`["lychee", "rose"]`); they become `note` components. A
  `tasting_notes` / `flavor_notes` / `cupping_notes` key inside `fields` is accepted and treated the same.
- `prices`: as printed (`"19"`, `"$14"`, `"250 THB"`, `"MP"`), one entry per serve with an optional `label`
  (`"glass"`, `"bottle"`, `"1oz"`).
- `coverage`: `full` only if the whole menu is included; otherwise items missing since the last capture are
  reported as `not_seen`, never `removed`.
- `observed_at` is when the menu was seen; `document_date` is the edition date the menu itself claims.
- Importing the same JSON again is a no-op (content hash).

`menuscan export` writes the same per-item shape, plus the parsed and resolved layers.
