-- menuscan schema. Three layers, never overwritten:
--   printed  : asset -> page -> line (immutable text + boxes)
--   parsed   : capture, section, item, observation, price, component, prep, obs_entity, extra, cite
--   resolved : entity, entity_alias, entity_rel (knowledge base with provenance)
-- Boxes are normalized 0..1, origin top-left of the upright page.
-- cite.char_* index into line.text; component.char_* index into observation.text_verbatim.

PRAGMA foreign_keys = ON;

-- ───────────────────────── SOURCE ─────────────────────────
CREATE TABLE IF NOT EXISTS venue (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  kind TEXT,                                   -- bar, restaurant, cafe ...
  city TEXT, country TEXT, address TEXT,
  lat REAL, lon REAL,
  currency TEXT,                               -- ISO code when known; NULL = unknown
  url TEXT,
  ext TEXT CHECK (ext IS NULL OR json_valid(ext)),   -- aliases, external ids
  needs_review INTEGER NOT NULL DEFAULT 0,
  notes TEXT,
  admin_area TEXT,                             -- the level above city (Tokyo for Shinjuku); from Apple or the user
  locality_via TEXT CHECK (locality_via IN ('print','apple','user'))   -- print: city read off the menu (a hint)
);

CREATE TABLE IF NOT EXISTS visit (               -- one trip / one drop of files
  id INTEGER PRIMARY KEY,
  venue_id INTEGER REFERENCES venue(id),
  started_at TEXT, ended_at TEXT,
  lat REAL, lon REAL,
  source_dir TEXT,
  label TEXT,
  venue_via TEXT CHECK (venue_via IN ('flag','folder','filename','menu_text','gps_match','item_overlap','web','user')),
  venue_conf REAL,
  triage TEXT CHECK (triage IS NULL OR json_valid(triage)),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  venue_evidence TEXT CHECK (venue_evidence IS NULL OR json_valid(venue_evidence)),  -- why this venue (place.py)
  suggest TEXT CHECK (suggest IS NULL OR json_valid(suggest))                       -- candidates when unsure
);

-- Scene signature of a photo (is this the same table / room / light as another photo?). Local Vision, free.
CREATE TABLE IF NOT EXISTS scene (
  asset_id INTEGER PRIMARY KEY REFERENCES asset(id) ON DELETE CASCADE,
  featureprint BLOB NOT NULL,                  -- float32 vector (Vision VNFeaturePrint)
  border_rgb TEXT NOT NULL CHECK (json_valid(border_rgb)),
  mean_rgb TEXT NOT NULL CHECK (json_valid(mean_rgb)),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- Apple Maps answers for "what food/drink places are near this spot" (coordinates rounded to ~11 m).
-- Only successful answers are stored; a failed lookup is retried next time.
CREATE TABLE IF NOT EXISTS place_lookup (
  id INTEGER PRIMARY KEY,
  lat REAL NOT NULL, lon REAL NOT NULL, radius_m INTEGER NOT NULL,
  places TEXT NOT NULL CHECK (json_valid(places)),
  fetched_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  UNIQUE (lat, lon, radius_m)
);

-- Apple reverse geocoding: which city / admin area / country a spot is in (coordinates rounded to ~110 m, so a
-- venue's visits share one row). Only answers are stored; a failed lookup is retried next time.
CREATE TABLE IF NOT EXISTS geo_lookup (
  lat REAL NOT NULL, lon REAL NOT NULL,
  result TEXT NOT NULL CHECK (json_valid(result)),
  fetched_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  PRIMARY KEY (lat, lon)
);

CREATE TABLE IF NOT EXISTS asset (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER REFERENCES visit(id),
  kind TEXT NOT NULL,
  path TEXT NOT NULL,                          -- archived original, relative to data dir
  orig_path TEXT,                              -- where it came from
  orig_name TEXT,
  sha256 TEXT NOT NULL UNIQUE,
  source_url TEXT,
  taken_at TEXT, taken_at_source TEXT,
  document_date TEXT, document_date_source TEXT,
  lat REAL, lon REAL,
  role TEXT NOT NULL DEFAULT 'unknown' CHECK (role IN ('menu','non_menu','unknown')),
  triage TEXT CHECK (triage IS NULL OR json_valid(triage)),
  meta TEXT CHECK (meta IS NULL OR json_valid(meta)),
  duplicate_of INTEGER REFERENCES asset(id),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  CONSTRAINT asset_kind CHECK (kind IN ('photo','screenshot','pdf','text','structured'))
);

CREATE TABLE IF NOT EXISTS page (                -- one coordinate space: an image or one PDF page
  id INTEGER PRIMARY KEY,
  asset_id INTEGER NOT NULL REFERENCES asset(id),
  page_no INTEGER NOT NULL DEFAULT 1,
  image_path TEXT,                             -- upright JPEG for display / model (relative to data dir)
  width_px INTEGER, height_px INTEGER,
  text_source TEXT NOT NULL,
  engine TEXT,
  rotation TEXT,                               -- quarter turn applied before OCR, if any
  role TEXT NOT NULL DEFAULT 'unknown' CHECK (role IN ('menu','section_title','cover','intro','non_menu','blank','unknown')),
  triage TEXT CHECK (triage IS NULL OR json_valid(triage)),
  UNIQUE (asset_id, page_no),
  CONSTRAINT page_text_source CHECK (text_source IN ('vision_ocr','pdf_text','pasted','structured'))
);

CREATE TABLE IF NOT EXISTS line (                -- THE verbatim layer
  id INTEGER PRIMARY KEY,
  page_id INTEGER NOT NULL REFERENCES page(id),
  line_no INTEGER NOT NULL,                    -- page-local, reading order; what the model cites
  text TEXT NOT NULL,
  x REAL, y REAL, w REAL, h REAL,
  conf REAL,
  block INTEGER,                               -- reading-order block (column) id
  fix TEXT, fix_by TEXT,                       -- correction of an OCR misread; text never changes
  UNIQUE (page_id, line_no)
);
CREATE TRIGGER IF NOT EXISTS line_immutable BEFORE UPDATE OF page_id, line_no, text, x, y, w, h ON line
BEGIN SELECT RAISE(ABORT, 'line text/geometry is immutable; put corrections in line.fix'); END;

-- ───────────────────────── MENU ─────────────────────────
CREATE TABLE IF NOT EXISTS menu (                -- persistent logical menu at a venue
  id INTEGER PRIMARY KEY,
  venue_id INTEGER NOT NULL REFERENCES venue(id),
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'other',
  notes TEXT,
  UNIQUE (venue_id, name),
  CONSTRAINT menu_kind CHECK (kind IN ('cocktail','food','wine','coffee','beer','spirits','tea','dessert','mixed','other'))
);

CREATE TABLE IF NOT EXISTS capture (             -- one dated sighting of a menu
  id INTEGER PRIMARY KEY,
  menu_id INTEGER NOT NULL REFERENCES menu(id),
  visit_id INTEGER REFERENCES visit(id),
  title TEXT,                                  -- title / edition as printed ("AUTUMN/WINTER 2025")
  menu_via TEXT CHECK (menu_via IN ('new','title','item_overlap','only_of_kind','user')),
  menu_conf REAL,
  observed_at TEXT,
  observed_at_source TEXT NOT NULL DEFAULT 'unknown',
  document_date TEXT,
  document_date_source TEXT CHECK (document_date_source IN ('filename','printed','pdf_meta','user')),
  ingested_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  when_date TEXT GENERATED ALWAYS AS (COALESCE(document_date, observed_at)) VIRTUAL,
  sort_key TEXT GENERATED ALWAYS AS (COALESCE(document_date, observed_at, ingested_at)) VIRTUAL,
  coverage TEXT NOT NULL DEFAULT 'unknown',
  coverage_via TEXT CHECK (coverage_via IN ('user')),  -- 'user' = set by `menuscan coverage`; rebuilds keep it
  ref TEXT,                                    -- visit-local menu ref from triage (m1, m2 ...)
  status TEXT NOT NULL DEFAULT 'extracted' CHECK (status IN ('pending','extracted','normalized','failed')),
  notes TEXT,
  CONSTRAINT capture_date_source CHECK (observed_at_source IN ('exif','filename','file_mtime','download','user','unknown')),
  CONSTRAINT capture_date_known  CHECK ((observed_at IS NULL) = (observed_at_source = 'unknown')),
  CONSTRAINT capture_coverage    CHECK (coverage IN ('full','partial','unknown'))
);
CREATE INDEX IF NOT EXISTS capture_menu ON capture(menu_id);

CREATE TABLE IF NOT EXISTS capture_page (        -- which pages make up a capture (a PDF can hold several menus)
  capture_id INTEGER NOT NULL REFERENCES capture(id) ON DELETE CASCADE,
  page_id INTEGER NOT NULL REFERENCES page(id),
  seq INTEGER NOT NULL,
  PRIMARY KEY (capture_id, page_id)
);

CREATE TABLE IF NOT EXISTS section (             -- a heading as printed in one capture
  id INTEGER PRIMARY KEY,
  capture_id INTEGER NOT NULL REFERENCES capture(id) ON DELETE CASCADE,
  parent_id INTEGER REFERENCES section(id),
  seq INTEGER NOT NULL,
  name_verbatim TEXT NOT NULL,
  entity_id INTEGER REFERENCES entity(id),
  link_via TEXT CHECK (link_via IN ('cache','model','user')),
  link_conf REAL
);

-- ───────────────────────── REGISTRY ─────────────────────────
CREATE TABLE IF NOT EXISTS item_type (code TEXT PRIMARY KEY, label TEXT NOT NULL, menu_kind TEXT);
CREATE TABLE IF NOT EXISTS field_spec (
  item_type TEXT NOT NULL REFERENCES item_type(code),
  key TEXT NOT NULL,
  json_type TEXT NOT NULL CHECK (json_type IN ('text','integer','real','boolean','array')),
  enum TEXT CHECK (enum IS NULL OR json_valid(enum)),
  unit TEXT,
  entity_kind TEXT,                            -- non-NULL: value is also linked to a KB entity (obs_entity)
  filled_by TEXT NOT NULL CHECK (filled_by IN ('extract','normalize')),
  description TEXT,
  PRIMARY KEY (item_type, key)
) WITHOUT ROWID;

-- ───────────────────────── KNOWLEDGE BASE ─────────────────────────
CREATE TABLE IF NOT EXISTS entity (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  slug TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ok',
  tried TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tried)),   -- resolution methods already attempted
  detail TEXT CHECK (detail IS NULL OR json_valid(detail)),     -- short description, notes
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  UNIQUE (kind, slug),
  CONSTRAINT entity_kind CHECK (kind IN ('ingredient','brand','product','technique','course','dish','drink',
                                         'place','variety','style','descriptor','producer')),
  CONSTRAINT entity_status CHECK (status IN ('ok','stub','not_found','ignored'))
);
CREATE TABLE IF NOT EXISTS entity_alias (        -- surface form -> entity: the resolution cache
  id INTEGER PRIMARY KEY,
  entity_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
  alias TEXT NOT NULL,
  alias_norm TEXT NOT NULL,
  method TEXT NOT NULL,
  source TEXT,
  conf REAL NOT NULL DEFAULT 1.0,
  UNIQUE (alias_norm, entity_id),
  CONSTRAINT alias_method CHECK (method IN ('seed','model','web','user','menu'))
);
CREATE INDEX IF NOT EXISTS entity_alias_norm ON entity_alias(alias_norm);
CREATE TABLE IF NOT EXISTS entity_rel (          -- sourced edge
  id INTEGER PRIMARY KEY,
  subject_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
  predicate TEXT NOT NULL,
  object_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
  method TEXT NOT NULL,
  source TEXT,
  conf REAL NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  UNIQUE (subject_id, predicate, object_id),
  CONSTRAINT rel_predicate   CHECK (predicate IN ('is_a','part_of','made_by','from_place','grape','contains','riff_on')),
  CONSTRAINT rel_method      CHECK (method IN ('seed','model','web','user','menu')),
  CONSTRAINT rel_web_has_url CHECK (method <> 'web' OR source IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS entity_rel_object ON entity_rel(object_id, predicate);
CREATE INDEX IF NOT EXISTS entity_rel_subject ON entity_rel(subject_id, predicate);

-- ───────────────────────── ITEMS ─────────────────────────
CREATE TABLE IF NOT EXISTS item (                -- persistent identity of one orderable thing on one menu
  id INTEGER PRIMARY KEY,
  menu_id INTEGER NOT NULL REFERENCES menu(id),
  item_type TEXT NOT NULL REFERENCES item_type(code),
  name TEXT NOT NULL,
  match_key TEXT NOT NULL,
  UNIQUE (menu_id, item_type, match_key)
);

CREATE TABLE IF NOT EXISTS observation (         -- an item as seen in one capture
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES item(id),
  capture_id INTEGER NOT NULL REFERENCES capture(id) ON DELETE CASCADE,
  section_id INTEGER REFERENCES section(id) ON DELETE SET NULL,
  seq INTEGER NOT NULL,
  name_verbatim TEXT,
  text_verbatim TEXT NOT NULL,                 -- winning cited lines joined by \n
  text_key TEXT NOT NULL,                      -- folded text without prices; change detection
  detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail) AND json_type(detail) = 'object'),
  match_via TEXT NOT NULL CHECK (match_via IN ('new','exact','fuzzy','user')),
  match_conf REAL,
  normalized_at TEXT,
  normalize_from INTEGER REFERENCES observation(id) ON DELETE SET NULL,   -- composition copied from an identical earlier sighting
  extract_model TEXT, extract_rung TEXT,
  extract TEXT CHECK (extract IS NULL OR json_valid(extract)),   -- the item as extracted (strings, notes, markers, cut)
  needs_review INTEGER NOT NULL DEFAULT 0,
  review_note TEXT,
  UNIQUE (item_id, capture_id)
);
CREATE INDEX IF NOT EXISTS observation_capture ON observation(capture_id);
CREATE INDEX IF NOT EXISTS observation_item ON observation(item_id);

CREATE TRIGGER IF NOT EXISTS observation_detail_ins BEFORE INSERT ON observation BEGIN
  SELECT RAISE(ABORT, 'observation.detail: key/type/enum not allowed by field_spec for this item_type')
  WHERE EXISTS (
    SELECT 1 FROM json_each(NEW.detail) j
    LEFT JOIN field_spec f ON f.key = j.key AND f.item_type = (SELECT item_type FROM item WHERE id = NEW.item_id)
    WHERE f.key IS NULL
       OR NOT (j.type = f.json_type OR (f.json_type = 'real' AND j.type = 'integer')
               OR (f.json_type = 'boolean' AND j.type IN ('true','false')))
       OR (f.enum IS NOT NULL AND j.type <> 'array' AND j.atom NOT IN (SELECT value FROM json_each(f.enum))));
END;
CREATE TRIGGER IF NOT EXISTS observation_detail_upd BEFORE UPDATE OF detail, item_id ON observation BEGIN
  SELECT RAISE(ABORT, 'observation.detail: key/type/enum not allowed by field_spec for this item_type')
  WHERE EXISTS (
    SELECT 1 FROM json_each(NEW.detail) j
    LEFT JOIN field_spec f ON f.key = j.key AND f.item_type = (SELECT item_type FROM item WHERE id = NEW.item_id)
    WHERE f.key IS NULL
       OR NOT (j.type = f.json_type OR (f.json_type = 'real' AND j.type = 'integer')
               OR (f.json_type = 'boolean' AND j.type IN ('true','false')))
       OR (f.enum IS NOT NULL AND j.type <> 'array' AND j.atom NOT IN (SELECT value FROM json_each(f.enum))));
END;

CREATE TABLE IF NOT EXISTS price (
  id INTEGER PRIMARY KEY,
  observation_id INTEGER NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL DEFAULT 1,
  label_verbatim TEXT,
  serve TEXT NOT NULL DEFAULT 'default',
  volume_ml REAL,
  price_verbatim TEXT NOT NULL,
  amount_x100 INTEGER,
  kind TEXT NOT NULL DEFAULT 'fixed',
  currency TEXT,                               -- only if printed
  scope TEXT NOT NULL DEFAULT 'item' CHECK (scope IN ('item','section_note','menu_note')),
  UNIQUE (observation_id, serve),
  CONSTRAINT price_kind   CHECK (kind IN ('fixed','market','from','supplement','unreadable')),
  CONSTRAINT price_amount CHECK ((amount_x100 IS NULL) = (kind IN ('market','unreadable')))
);

CREATE TABLE IF NOT EXISTS prep (                -- a technique on a component, or the whole item (component_id NULL)
  id INTEGER PRIMARY KEY,
  observation_id INTEGER NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
  component_id INTEGER REFERENCES component(id) ON DELETE CASCADE,
  technique_id INTEGER NOT NULL REFERENCES entity(id),
  text_verbatim TEXT,                          -- the cue: 'infused', 'distillate', 'milk-washed'
  basis TEXT NOT NULL CHECK (basis IN ('stated','implied','inferred')),
  house_made INTEGER CHECK (house_made IN (0,1)),
  detail TEXT CHECK (detail IS NULL OR json_valid(detail)),
  method TEXT NOT NULL CHECK (method IN ('model','web','user','rule')),
  source TEXT,
  conf REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS component (           -- one printed ingredient / note / garnish span
  id INTEGER PRIMARY KEY,
  observation_id INTEGER NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
  prep_id INTEGER REFERENCES prep(id) ON DELETE CASCADE,   -- set = nested material of that prep
  seq INTEGER NOT NULL,
  role TEXT NOT NULL DEFAULT 'ingredient',
  text_verbatim TEXT NOT NULL,
  char_start INTEGER, char_end INTEGER,
  entity_id INTEGER REFERENCES entity(id),     -- generic ingredient
  entity_basis TEXT CHECK (entity_basis IN ('printed','inferred')),
  brand_id INTEGER REFERENCES entity(id),      -- brand / product as printed
  qualifier TEXT,                              -- printed modifier not captured elsewhere ('house', 'fresh', '12yr')
  link_via TEXT CHECK (link_via IN ('cache','model','user')),
  link_conf REAL,
  CONSTRAINT component_role CHECK (role IN ('ingredient','note','garnish','base','modifier'))
);
CREATE INDEX IF NOT EXISTS component_obs ON component(observation_id);
CREATE INDEX IF NOT EXISTS component_entity ON component(entity_id);
CREATE INDEX IF NOT EXISTS component_brand ON component(brand_id);
CREATE INDEX IF NOT EXISTS prep_obs ON prep(observation_id);
CREATE INDEX IF NOT EXISTS prep_technique ON prep(technique_id);

CREATE TABLE IF NOT EXISTS obs_entity (          -- entity link for non-ingredient fields (origin, variety, producer, riff_on)
  id INTEGER PRIMARY KEY,
  observation_id INTEGER NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
  key TEXT NOT NULL,
  value TEXT,
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  link_via TEXT NOT NULL CHECK (link_via IN ('cache','model','user')),
  link_conf REAL
);
CREATE INDEX IF NOT EXISTS obs_entity_obs ON obs_entity(observation_id);
CREATE INDEX IF NOT EXISTS obs_entity_entity ON obs_entity(entity_id);

CREATE TABLE IF NOT EXISTS extra (               -- free-form field; item-level if observation_id set, else whole-menu
  id INTEGER PRIMARY KEY,
  capture_id INTEGER NOT NULL REFERENCES capture(id) ON DELETE CASCADE,
  observation_id INTEGER REFERENCES observation(id) ON DELETE CASCADE,
  key TEXT NOT NULL,
  label_verbatim TEXT,
  value_verbatim TEXT NOT NULL,
  value_json TEXT CHECK (value_json IS NULL OR json_valid(value_json))
);
CREATE INDEX IF NOT EXISTS extra_key ON extra(key);
CREATE INDEX IF NOT EXISTS extra_capture ON extra(capture_id);

CREATE TABLE IF NOT EXISTS cite (                -- provenance: parsed thing -> source line (or part of it)
  id INTEGER PRIMARY KEY,
  line_id INTEGER NOT NULL REFERENCES line(id),
  observation_id INTEGER REFERENCES observation(id) ON DELETE CASCADE,
  section_id INTEGER REFERENCES section(id) ON DELETE CASCADE,
  extra_id INTEGER REFERENCES extra(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  char_start INTEGER, char_end INTEGER,
  part TEXT CHECK (part IN ('name','ingredients','description','price','other')),
  used INTEGER NOT NULL DEFAULT 1 CHECK (used IN (0,1)),
  CHECK ((observation_id IS NOT NULL) + (section_id IS NOT NULL) + (extra_id IS NOT NULL) = 1)
);
CREATE INDEX IF NOT EXISTS cite_obs ON cite(observation_id);
CREATE INDEX IF NOT EXISTS cite_line ON cite(line_id);
CREATE INDEX IF NOT EXISTS cite_extra ON cite(extra_id);
CREATE INDEX IF NOT EXISTS cite_section ON cite(section_id);

-- ───────────────────────── STAGING ─────────────────────────
CREATE TABLE IF NOT EXISTS page_extract (        -- validated extraction output per page; persisted into rows later
  page_id INTEGER PRIMARY KEY REFERENCES page(id),
  menu_ref TEXT,
  item_type TEXT,
  rung TEXT, model TEXT,
  ok INTEGER NOT NULL DEFAULT 0,
  problems TEXT CHECK (problems IS NULL OR json_valid(problems)),
  result TEXT CHECK (result IS NULL OR json_valid(result)),
  version TEXT,                                -- extract.version(): prompt + schema + validator
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- ───────────────────────── OPS ─────────────────────────
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  finished_at TEXT,
  command TEXT, input_path TEXT, status TEXT,
  summary TEXT CHECK (summary IS NULL OR json_valid(summary))
);
CREATE TABLE IF NOT EXISTS llm_call (
  id INTEGER PRIMARY KEY,
  run_id INTEGER REFERENCES run(id),
  ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  stage TEXT, subject TEXT, model TEXT, effort TEXT, rung TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
  web_searches INTEGER, cost_usd REAL, duration_ms INTEGER,
  ok INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS llm_cache (           -- identical request -> stored response (idempotent re-runs)
  key TEXT PRIMARY KEY,
  stage TEXT,
  response TEXT NOT NULL CHECK (json_valid(response)),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- ───────────────────────── VIEWS ─────────────────────────
DROP VIEW IF EXISTS entity_up;
CREATE VIEW entity_up AS                         -- self + everything reached via is_a / part_of
WITH RECURSIVE up(entity_id, ancestor_id, depth) AS (
  SELECT id, id, 0 FROM entity
  UNION
  SELECT up.entity_id, r.object_id, up.depth + 1
  FROM up JOIN entity_rel r ON r.subject_id = up.ancestor_id
  WHERE r.predicate IN ('is_a','part_of') AND up.depth < 8)
SELECT entity_id, ancestor_id, MIN(depth) AS depth FROM up GROUP BY entity_id, ancestor_id;

DROP VIEW IF EXISTS v_brand_member;
CREATE VIEW v_brand_member AS                    -- a brand/producer and the products it makes
SELECT id AS brand_id, id AS member_id FROM entity WHERE kind IN ('brand','product','producer')
UNION SELECT object_id, subject_id FROM entity_rel WHERE predicate = 'made_by';

DROP VIEW IF EXISTS v_obs;
CREATE VIEW v_obs AS                             -- observation with its full association chain
SELECT o.id AS observation_id, o.item_id, i.item_type, i.name AS item, o.name_verbatim, o.text_verbatim, o.detail,
       s.name_verbatim AS section, o.section_id, o.needs_review,
       c.id AS capture_id, c.title AS capture_title, c.observed_at, c.observed_at_source,
       c.document_date, c.when_date, c.sort_key, c.ingested_at, c.coverage,
       m.id AS menu_id, m.name AS menu, m.kind AS menu_kind,
       v.id AS venue_id, v.name AS venue, v.slug AS venue_slug, v.city, v.currency
FROM observation o
JOIN item i ON i.id = o.item_id
JOIN capture c ON c.id = o.capture_id
JOIN menu m ON m.id = c.menu_id
JOIN venue v ON v.id = m.venue_id
LEFT JOIN section s ON s.id = o.section_id;

DROP VIEW IF EXISTS v_mention;
CREATE VIEW v_mention AS                         -- every place an observation points at a KB entity
SELECT observation_id, entity_id, 'generic' AS site, id AS site_id, text_verbatim AS text FROM component WHERE entity_id IS NOT NULL
UNION ALL SELECT observation_id, brand_id, 'brand', id, text_verbatim FROM component WHERE brand_id IS NOT NULL
UNION ALL SELECT observation_id, technique_id, 'technique', id, text_verbatim FROM prep
UNION ALL SELECT observation_id, entity_id, key, id, value FROM obs_entity
UNION ALL SELECT o.id, s.entity_id, 'section', s.id, s.name_verbatim
          FROM observation o JOIN section s ON s.id = o.section_id WHERE s.entity_id IS NOT NULL;

DROP VIEW IF EXISTS v_component;
CREATE VIEW v_component AS                       -- brand and generic side by side
SELECT c.id AS component_id, c.observation_id, c.prep_id, c.seq, c.role, c.text_verbatim, c.qualifier,
       b.name AS brand, b.id AS brand_id, g.name AS generic, g.id AS generic_id,
       CASE WHEN c.entity_id IS NOT NULL THEN COALESCE(c.entity_basis, 'printed')
            WHEN g.id IS NOT NULL THEN 'kb' END AS generic_origin,
       r.method AS kb_method, r.conf AS kb_conf, r.source AS kb_source, c.link_via, c.link_conf
FROM component c
LEFT JOIN entity b ON b.id = c.brand_id
LEFT JOIN (SELECT u.entity_id, u.ancestor_id,
                  ROW_NUMBER() OVER (PARTITION BY u.entity_id ORDER BY u.depth) AS rn
           FROM entity_up u JOIN entity e ON e.id = u.ancestor_id AND e.kind = 'ingredient') n
       ON n.entity_id = c.brand_id AND n.rn = 1 AND c.entity_id IS NULL
LEFT JOIN entity g ON g.id = COALESCE(c.entity_id, n.ancestor_id)
LEFT JOIN entity_rel r ON r.id = (SELECT r2.id FROM entity_rel r2
                                   WHERE c.entity_id IS NULL AND r2.subject_id = c.brand_id AND r2.predicate = 'is_a'
                                   ORDER BY r2.conf DESC LIMIT 1);

DROP VIEW IF EXISTS v_base_spirit;
CREATE VIEW v_base_spirit AS                     -- top-level ingredients that roll up to 'spirit'
SELECT c.observation_id, c.id AS component_id, c.seq, c.text_verbatim, fam.name AS base_spirit, fam.id AS spirit_id,
       CASE WHEN MAX(u.entity_id = c.entity_id AND COALESCE(c.entity_basis,'printed') = 'printed') = 1 THEN 'printed'
            WHEN MAX(u.entity_id = c.entity_id) = 1 THEN 'inferred'
            ELSE 'kb' END AS origin
FROM component c
JOIN entity_up u ON (u.entity_id = c.entity_id OR u.entity_id = c.brand_id)
JOIN entity_rel r ON r.subject_id = u.ancestor_id AND r.predicate = 'is_a'
JOIN entity sp ON sp.id = r.object_id AND sp.kind = 'ingredient' AND sp.slug = 'spirit'
JOIN entity fam ON fam.id = u.ancestor_id
WHERE c.prep_id IS NULL AND c.role IN ('ingredient','base')
GROUP BY c.id, fam.id;

DROP VIEW IF EXISTS v_price;
CREATE VIEW v_price AS
SELECT p.id AS price_id, p.observation_id, p.seq, p.serve, p.label_verbatim, p.price_verbatim, p.kind, p.scope,
       p.amount_x100 / 100.0 AS amount, COALESCE(p.currency, o.currency) AS currency,
       CASE WHEN p.currency IS NOT NULL THEN 'printed' WHEN o.currency IS NOT NULL THEN 'venue_default' END AS currency_origin
FROM price p JOIN v_obs o ON o.observation_id = p.observation_id;

DROP VIEW IF EXISTS v_item;
CREATE VIEW v_item AS                            -- item lifetime
WITH latest AS (
  SELECT c.id, c.menu_id, c.coverage,
         ROW_NUMBER() OVER (PARTITION BY c.menu_id ORDER BY c.sort_key DESC, c.id DESC) AS rn
  FROM capture c)
SELECT i.id AS item_id, i.menu_id, i.item_type, i.name,
       MIN(c.when_date) AS first_seen, MAX(c.when_date) AS last_seen,
       COUNT(*) AS n_captures, SUM(c.when_date IS NULL) AS n_undated,
       CASE WHEN MAX(o.capture_id = lc.id) = 1 THEN 1 WHEN lc.coverage = 'full' THEN 0 END AS is_current,
       (SELECT o2.id FROM observation o2 JOIN capture c2 ON c2.id = o2.capture_id WHERE o2.item_id = i.id
         ORDER BY c2.sort_key DESC, c2.id DESC LIMIT 1) AS last_observation_id
FROM item i
JOIN observation o ON o.item_id = i.id
JOIN capture c ON c.id = o.capture_id
LEFT JOIN latest lc ON lc.menu_id = i.menu_id AND lc.rn = 1
GROUP BY i.id;

DROP VIEW IF EXISTS v_highlight;
CREATE VIEW v_highlight AS                       -- cite -> line -> page -> asset, ready to draw
SELECT ci.observation_id, ci.section_id, ci.extra_id, ci.used, ci.seq, ci.part, ci.char_start, ci.char_end,
       a.id AS asset_id, a.kind AS asset_kind, a.path, a.orig_name, pg.id AS page_id, pg.page_no, pg.image_path,
       pg.width_px, pg.height_px, pg.text_source,
       l.id AS line_id, l.line_no, COALESCE(l.fix, l.text) AS text, l.x, l.y, l.w, l.h
FROM cite ci
JOIN line l ON l.id = ci.line_id
JOIN page pg ON pg.id = l.page_id
JOIN asset a ON a.id = pg.asset_id;

DROP VIEW IF EXISTS v_resolve_queue;
CREATE VIEW v_resolve_queue AS                   -- enrichment work list, most-mentioned first
SELECT e.id AS entity_id, e.kind, e.name, e.status, e.tried,
       COUNT(m.observation_id) AS mentions, MIN(m.text) AS example
FROM entity e LEFT JOIN v_mention m ON m.entity_id = e.id
WHERE e.status = 'stub'
GROUP BY e.id
ORDER BY mentions DESC, e.name;

DROP VIEW IF EXISTS v_cocktail;
CREATE VIEW v_cocktail AS
SELECT o.observation_id, o.venue, o.menu, o.section, o.item, o.when_date,
       o.detail ->> '$.tagline' AS tagline, o.detail ->> '$.non_alcoholic' AS non_alcoholic,
       o.detail ->> '$.abv' AS abv,
       (SELECT group_concat(c.text_verbatim, ', ') FROM component c
         WHERE c.observation_id = o.observation_id AND c.prep_id IS NULL ORDER BY c.seq) AS components,
       (SELECT group_concat(DISTINCT b.base_spirit) FROM v_base_spirit b WHERE b.observation_id = o.observation_id) AS base_spirits
FROM v_obs o WHERE o.item_type = 'cocktail';

DROP VIEW IF EXISTS v_coffee;
CREATE VIEW v_coffee AS
SELECT o.observation_id, o.venue, o.item, o.when_date,
       o.detail ->> '$.farm' AS farm, o.detail ->> '$.origin_country' AS origin_country, o.detail ->> '$.region' AS region,
       o.detail ->> '$.producer' AS producer, o.detail -> '$.variety' AS variety, o.detail ->> '$.process' AS process,
       o.detail ->> '$.altitude_masl' AS altitude_masl, o.detail ->> '$.roast' AS roast, o.detail ->> '$.roaster' AS roaster,
       (SELECT group_concat(c.text_verbatim, ', ') FROM component c
         WHERE c.observation_id = o.observation_id AND c.role = 'note') AS notes
FROM v_obs o WHERE o.item_type = 'coffee';

DROP VIEW IF EXISTS v_wine;
CREATE VIEW v_wine AS
SELECT o.observation_id, o.venue, o.item, o.when_date,
       o.detail ->> '$.vintage' AS vintage, o.detail ->> '$.producer' AS producer, o.detail ->> '$.wine' AS wine,
       o.detail ->> '$.appellation' AS appellation, o.detail ->> '$.region' AS region,
       o.detail ->> '$.country' AS country, o.detail ->> '$.color' AS color
FROM v_obs o WHERE o.item_type = 'wine';

DROP VIEW IF EXISTS v_food;
CREATE VIEW v_food AS
SELECT o.observation_id, o.venue, o.menu, o.section, o.item, o.when_date, o.text_verbatim,
       (SELECT group_concat(DISTINCT a.name) FROM v_mention m
          JOIN entity_up u ON u.entity_id = m.entity_id JOIN entity a ON a.id = u.ancestor_id
         WHERE m.observation_id = o.observation_id AND a.kind IN ('course','dish')) AS categories
FROM v_obs o WHERE o.item_type = 'food';

-- ───────────────────────── SEARCH ─────────────────────────
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
  name, body, tags, kind UNINDEXED, ref UNINDEXED,
  tokenize = 'unicode61 remove_diacritics 2');

CREATE TABLE IF NOT EXISTS job (                 -- `menuscan api` work queue: one row per request, run in id order
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  started_at TEXT,
  finished_at TEXT,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
  request TEXT NOT NULL CHECK (json_valid(request)),     -- options, saved file paths, urls
  summary TEXT CHECK (summary IS NULL OR json_valid(summary)),   -- visit ids, cost, skipped files, errors
  error TEXT
);
