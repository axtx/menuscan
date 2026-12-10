# How menuscan works

menuscan is a small Python program (standard library only) plus a Swift helper for Apple's frameworks. The program
owns all state in one SQLite database. Language models are used as stateless workers: each call gets a pinned model,
effort, tool set and JSON schema, answers with data only, and never writes anything itself. The program checks every
answer and does all the writing.

```mermaid
flowchart LR
  A[photos · PDFs · docs · zip<br/>web pages · links · text · JSON] --> B[intake<br/>hash · archive · convert · EXIF/GPS · OCR]
  B --> C[group<br/>visits by time · place · folder]
  C --> D[triage<br/>Haiku: menus, kind, title, venue clues]
  D --> E[extract<br/>Haiku text → Haiku + image → Sonnet]
  E --> F[venue<br/>flag · folder · printed name · overlap · same outing · ask]
  F --> G[persist<br/>items · prices · cites · menu history]
  G --> H[normalize<br/>Haiku: ingredients · brands · techniques]
  H --> I[resolve<br/>knowledge base: cache → Haiku → web]
  I --> J[search index · browser · export · API]
```

Everything after *extract* can be re-run from stored rows without reading an image again.

## 1. Intake (free, local)

- Each file is hashed and archived by content, so the same file is never read twice. Inputs are expanded first:
  - Word, RTF, ODT and HTML become text through macOS `textutil`.
  - Zip archives are unpacked, with guards on size, count and paths.
  - Files with no extension are identified from their first bytes.
  - Formats it can't read are reported, never dropped.
- Photos become an upright JPEG for display. They are read by Apple Vision at full resolution into numbered lines,
  each with a position and a confidence. A nearly empty result is retried at other rotations.
- PDFs use the embedded text layer when there is one. A layer split into fragments ("Negr oni", "wit h") is detected
  by comparing it with OCR of the rendered page, and then OCR wins.
- Dates: when the menu was *seen* comes from EXIF, else a date in the filename (screenshots, `IMG_20260110_...`),
  else the download or file time. The menu's own *edition* date comes from a date in the file name, a printed date
  or PDF metadata. They are kept apart, so a March PDF downloaded in August still sorts before May photos.

## 2. Group and triage

- Files become **visits**: consecutive photos close in time and place, a folder, or one web page with its linked
  menus.
- One cheap Haiku call per visit reads the OCR text, not the images. It decides which pages are menus, how many
  distinct menus there are and in what page order, each menu's kind (cocktail, food, wine, coffee...) and title,
  whether a capture looks complete, and any venue name printed on it.

## 3. Extract: a ladder, driven by a validator

The model never transcribes pixels. It gets the numbered OCR lines and answers with items that **cite line
numbers**: name, prices, ingredients, description, type-specific fields, notes. A page number that triage noted
and that sits in the page's top or bottom margin is left out, so it cannot be taken for a price.

A deterministic validator then checks the answer:
- every string must be a span of the lines it cites;
- at least 90% of the content lines must be accounted for;
- every price-looking line must be attached to something.

If any check fails, the page climbs one rung:

1. **Text**: Haiku with the lines and their positions. This is the default and the cheapest.
2. **Image**: Haiku with the lines plus the page image. It may fix OCR misreads, which are stored as a correction
   beside the original line, never over it. Photo pages with weak OCR start here.
3. **Sonnet** with the image and the validator's list of problems.
4. Otherwise the page is marked `needs_review`.

Because items cite lines, every item can be outlined on the original photo exactly, for free.

## 4. Venue

The evidence order is:
1. the `--venue` flag;
2. your earlier answer;
3. the folder name;
4. a name printed on the menu, or the file name;
5. items shared with a venue already in the database.

For pages with no name on them (the drinks list you photographed after the cover), `place.py` looks for:
- **Same outing.** Photos within 4 hours and 60 m of a visit that already has a venue, with real timestamps, that
  also *look* like the same place. Two signals decide that: Apple Vision's image feature print, and the colour of
  the photo's border (table, wall, light). On a 24-photo calibration set, the rule matched most same-visit pairs and
  none of 241 cross-visit pairs.
- **A name printed on the menu that Apple Maps lists within 75 m** of where the photo was taken. Generic names
  ("Wine Bar") don't count.

Nothing else decides. If neither fits, the visit is filed under "Unknown venue". It gets a ranked list of
candidates: nearby places from Apple Maps, weighted by distance and by whether the category fits the menu (bars
for a cocktail list, cafés for coffee). Then you are asked. `menuscan place <visit> "Name"` re-files it from stored
rows, with no new model calls.

**City and country.** When a venue's photos carry GPS, Apple's reverse geocoding names the city, the area above it
and the country (an ISO code such as `SG`), from the position rounded to about 100 m. It is set only when every
visit with GPS agrees. Apple's "city" is sometimes a ward (Shinjuku rather than Tokyo); menuscan stores what Apple
says, and the area above it, so a reader can group them. A city the triage model read off a menu is kept only as a
hint (`locality_via = 'print'`). Your answer (`menuscan venue set`) wins over both and survives every re-run.

## 5. Persist: identity and history

- A **menu** is the persistent thing at a venue, such as "the cocktail list". A **capture** is one dated sighting
  of it.
- A new capture attaches to an existing menu when the title matches, enough items overlap, or it's the only menu of
  that kind there.
- Items are matched across captures by normalized name, then by fuzzy matching (≥ 0.88, which survives OCR slips),
  never across different numbers (Yamazaki 12 vs 18, vintages).
- Prices are stored per serve. A footer like "all cocktails 22" becomes a price on every item it covers, still
  citing the footer line.
- The change list between two captures shows `added`, `removed`, `price` and `text` changes. If the newer capture
  isn't known to be complete, missing items are `not_seen`, never `removed`. You can mark a capture complete with
  `menuscan coverage`.

## 6. Normalize and resolve: the knowledge base

- **Normalize** (Haiku, text only, 10 items per call) splits printed text into components. It keeps the brand apart
  from the generic ingredient, finds techniques and what they apply to ("raisin-infused Ron Zacapa", "mushroom
  distillate"), and fills type fields. Every span must be found in the printed text, or it is dropped. An item whose
  printed text is unchanged since an earlier sighting copies that composition instead of calling the model.
- **Resolve** puts each new term in a knowledge base of `is_a`, `made_by`, `from_place` and similar edges, trying
  the cheapest source first:
  1. Free rules: a known category in the name, or a known single-category brand.
  2. Haiku's own knowledge, 25 terms per call.
  3. Haiku with web search, one term per call and capped per run.
  4. Sonnet with web search, rarely.

  Every edge keeps its method and source URL. A term is tried once and remembered, so the next menu costs less.
- "Base spirit" and "generic ingredient" are **derived by views** from these edges, not stored per item. Fixing one
  fact (`menuscan kb set "X" is_a "aged rum"`) corrects every past menu.

## 7. Caching and cost control

- Every model call is cached by its exact input: prompt, schema, task text and image hash.
  - Re-running a command makes zero calls.
  - Changing a prompt re-runs only the calls that use it.
  - A rate limit pauses the run, and running the command again continues it.
- Workers run `claude -p` with a scrubbed environment. That means your Claude Code login (plan usage), never an API
  key. Workers get no tools beyond what their step needs: `Read` for the page image, `WebSearch` for resolve.
- `--dry-run` (ingest) shows what would be called before spending anything. `menuscan cost` breaks usage down by
  stage and model.

## 8. Data model

One SQLite file, in three layers that never overwrite each other:

| Layer | Tables | Holds |
|---|---|---|
| Source | `venue`, `visit`, `asset`, `page`, `line`, `scene`, `place_lookup`, `geo_lookup` | files as received; immutable OCR/text lines with positions; scene vectors; cached map and city lookups |
| Menu | `menu`, `capture`, `capture_page`, `section` | a menu at a venue, each dated sighting, its pages and headings |
| Items | `item`, `observation`, `price`, `cite`, `extra` | identity across time; the item as seen in one capture; prices per serve; links back to lines |
| Composition | `component`, `prep`, `obs_entity` | printed ingredients (brand and generic side by side), techniques, links to dishes and origins |
| Knowledge | `entity`, `entity_alias`, `entity_rel` | canonical things, surface forms, sourced edges; unresolved terms are stubs, so the work queue is a view |
| Registry | `item_type`, `field_spec` | which fields each item type may carry (a trigger rejects others) |
| Ops | `run`, `llm_call`, `llm_cache`, `page_extract`, `job` | resume state, the cost ledger, the cache, API jobs |

Views such as `entity_up` (taxonomy roll-up), `v_base_spirit`, `v_component`, `v_obs` and `v_mention` answer the
queries. An FTS5 index covers names, text, and every linked entity with its ancestors.

Other tools may read the database directly, read-only. [read-contract.json](read-contract.json) lists the tables,
columns, values and conventions they rely on; `tests/test_read_contract.py` fails when a change would break them.
Coordinates are not part of it.

## 9. Interfaces

- **CLI**: `menuscan ...`, with one JSON `SUMMARY` line per run for scripts and agents.
- **Claude Code skill** (`skills/menuscan/SKILL.md`). It tells the assistant to launch runs, read only the
  summaries, ask for a source when none was given, and ask you about unsure venues. It never reads images in the
  expensive main session.
- **Browser** (`menuscan serve`): a static site with venues, menus, items, search, change lists, and the photo with
  each item's lines outlined.
- **HTTP API** (`menuscan api`): a job queue for other programs; see [API.md](API.md).
- **Export** (`menuscan export`): nested JSON per venue. Its per-item shape matches the
  [import format](../skills/menuscan/IMPORT_FORMAT.md), so other tools can round-trip.

## 10. Testing

- `python3 -m unittest` makes no model calls and touches no real data. It covers:
  - schema acceptance cases: a cocktail with infusions, a coffee with origin fields, pasta under "Primi", a wine
    list, a menu three months later, a fragment completed by a second photo, unknown fields, a booklet with a
    footer price;
  - the validator, merging and diffing;
  - venue matching with synthetic scenes and map answers;
  - the HTTP API over a real socket with a stand-in job runner.
- `tests/score_golden.py` scores extraction (item recall, exact names, prices, printed ingredients, invented items)
  against hand-checked menus. `tests/check_inventory.py` checks a whole sample run against ground truth. Both need
  fixtures describing *your own* sample menus in `tests/fixtures/`. Those aren't shipped, because they describe
  personal photos. Create them from a sample set you have checked by hand.
