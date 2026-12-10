<h1 align="center">menuscan</h1>

<p align="center">
  <b>Turn photos of menus into a database you can ask questions.</b><br>
  Photos, screenshots, PDFs and web pages in. Every drink and dish out, with its price, ingredients, brands and
  techniques, the exact lines it was read from, and what changed since last time.
</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-Apple%20Vision%20OCR-111?logo=apple&logoColor=white">
  <img alt="Python 3.9+, standard library only" src="https://img.shields.io/badge/python-3.9%2B%20%C2%B7%20stdlib%20only-3776AB?logo=python&logoColor=white">
  <img alt="Claude Code plugin" src="https://img.shields.io/badge/Claude%20Code-plugin-D97757?logo=claude&logoColor=white">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-2ea44f"></a>
</p>

<p align="center">
  <img src="docs/images/demo.gif" width="900" alt="The menuscan browser: searching for shochu, opening a cocktail with its source lines outlined on the menu photo, then the menu's change history">
  <br><sub>The local browser, running on real menus: search, open a drink, see the lines on the photo it was read
  from, then the menu's history across visits. Visit dates are blurred.</sub>
</p>

```text
$ menuscan uses mezcal --type cocktail     # every cocktail with mezcal, or a mezcal brand, at every bar
$ menuscan changes 5                       # what changed on this menu between visits
$ menuscan search "milk punch"
```

Everything runs on your Mac. Apple Vision does the OCR locally, and the reading is done by small, cheap,
cached calls through your own [Claude Code](https://claude.com/claude-code) login: Haiku by default, Sonnet only
for hard pages. No API key, nothing billed beyond your Claude plan's usage, and no server of ours.

## Install

As a **Claude Code plugin** (adds a `menuscan` skill and puts the command on Claude's PATH):

```
/plugin marketplace add axtx/menuscan
/plugin install menuscan@menuscan
```

Then start a Claude Code session in any folder and just ask:

> *"Read the menu photos in ~/Desktop/bar"* · *"Scan ~/Downloads/drinks.pdf"* · *"What's on https://example.com/menu?"*
> · *"Which cocktails had shochu?"* · *"What changed on that menu since last time?"*

If you don't say what to read, the skill asks: photos, a PDF or document, a website, or pasted text.

Or **from a clone**:

```bash
git clone https://github.com/axtx/menuscan && cd menuscan
bin/menuscan doctor                     # checks macOS, swiftc, sqlite, the claude CLI; builds the Swift helper
bin/menuscan ingest ~/Pictures/menus    # files and folders of anything it reads
```

> **Requirements:** macOS (Apple Vision, PDFKit, MapKit), the Xcode Command Line Tools (`xcode-select --install`,
> for `swiftc`), Python 3.9+ (the one macOS ships works) and Claude Code, installed and logged in. menuscan runs only
> in Claude Code on a Mac; Claude's chat and Cowork apps can't run it.

## A real example

Everything below is real output, from menus at two bars: three phone photos of Death & Co's winter menu, taken on
a dim bar table, plus the bar's spring PDF and photos from an earlier visit, and one booklet page from Jigger and
Pony. Visit
dates and the photos' file names are hidden, and the screenshots come from a copy of the database that holds
just these two bars.

### 1. Read three photos

<p align="center"><img src="docs/images/terminal.svg" width="900" alt="Terminal: menuscan ingest on three photos, the cached second run, then menuscan uses shochu and menuscan changes"></p>

| | First run | Same folder again |
|---|---|---|
| Photos read | 3 (two menus: WINTER 2026 / 2027 and SEASON'S GREETINGS) | 3 |
| Drinks found | 23, one flagged for review | 23 |
| Model calls | 11 (89% of tokens on Haiku) | **0** |
| Plan usage, at API prices | **$0.12** | **$0** |
| Time | 140 s | under a second |

Two photos were dim enough that the model was shown the image as well as the OCR. One drink came back with an
ingredient list that wasn't copied exactly from the page, so it is stored with a review flag instead of being
quietly accepted.

### 2. Every item keeps the lines it came from

<img src="docs/images/item.jpg" alt="A cocktail in the menuscan browser: price, the printed text, a composition table separating brands from generic ingredients, and the menu photo with the item's lines outlined">

Nothing is retyped from memory. Each name, price and ingredient must be a copy of the OCR lines it cites; if it
isn't, the page goes up a rung (Haiku with the image, then Sonnet) or is flagged. The outlines are those cited
lines. For **MR. NICE GUY**:

| Printed | Brand | Generic | How it knows |
|---|---|---|---|
| mal bien zacate limón mezcal | mal bien zacate limón | mezcal | printed |
| clairin | clairin | rhum agricole | model knowledge, stored in the knowledge base |
| kota pandan | | pandan | printed |
| pineapple / lemongrass / soda | | pineapple / lemongrass / soda | printed |

Base spirits: **agave spirit** (printed) and **rum** (from the knowledge base, because clairin is a rhum agricole).
Fix that fact once with `menuscan kb set` and every past menu follows.

### 3. Prose, footers and techniques

<img src="docs/images/booklet.jpg" alt="A booklet page in the menuscan browser: the drink's price comes from the page's footer, and techniques are read from the description">

A cocktail booklet with no price next to the drinks, and a paragraph instead of a recipe:

- **"22 per cocktail"** in the footer becomes the drink's price, marked as coming from the menu's price note.
- *"Seedlip Spice is infused with juniper berry and wormwood"* becomes an **infusion** of Seedlip Spice, which the
  knowledge base files as a non-alcoholic spirit.
- *"a milk punch treatment, without the lactose"* becomes **milk clarification** of the whole drink.
- The **55** in the page's corner is the booklet's page number. Triage notes it, and a page number in the margin
  is left out of what the model reads, so it never becomes a drink's price.
- OCR read the opening quote as "‹", as in the screenshot. The OCR line itself never changes; reading the page
  with the photo stored the correction ("‘Merlot'") beside it.

### 4. What changed since last time

<img src="docs/images/changes.png" alt="The change history of a seasonal cocktail menu: drinks not seen, price changes, recipe changes, and drinks added">

The same menu, read three ways: the bar's **spring PDF** (the full menu), **five photos** from an earlier visit (part
of the booklet), and the **three photos** of the winter menu (all of it).

- Drinks missing from those five photos show as **not seen**, not removed, because five photos may not be the
  whole booklet.
- Prices that moved: EIGHT LIMB DAIQUIRI 19 → 20, NATIVE LION 19 → 20, ROSALIE 20 → 21. OCR read it as
  "DAIQUTRI" in one source, and it still matched the same drink.
- Recipe changes, word for word: STEPPING RAZOR swapped Bruichladdich Classic Laddie for Laphroaig 10 Year.
- Once the winter photos were marked as the whole menu (`menuscan coverage <id> full`), the drinks that were gone
  became **removed** and the twelve new ones **added**.

### 5. Ask it things

<img src="docs/images/search.png" alt="Searching for shochu in the menuscan browser: cocktails and spirits whose names never say shochu but whose brands are shochu">

`uses` and the browser's search follow the knowledge base, so a search for **shochu** also finds *yokka koji
awamori* (an awamori, which is a shochu) and spirits-list brands like Mahoko and Masako, whose names never say
"shochu":

```text
$ menuscan uses shochu --type cocktail
venue | menu | item | seen | printed_as | via | site | observation_id
Death & Co | Seasonal cocktail menu | DOUBLE AGENT | ░░░░-░░-░░ | rihei ginger shochu | shochu | generic | 3023
Death & Co | Seasonal cocktail menu | LIMOUSINE RIDE | ░░░░-░░-░░ | mugi hokka barley shochu | shochu | generic | 3026
Death & Co | Seasonal cocktail menu | TRIP UPSTATE | ░░░░-░░-░░ | yokka koji awamori | awamori | generic | 3019
...
```

## What it reads

| Source | How |
|---|---|
| Photos and screenshots (HEIC, JPG, PNG, WebP, TIFF, GIF, AVIF) | `menuscan ingest <files or folders>` |
| PDFs (text layer, or OCR of the rendered page when there is none or it is broken) | `menuscan ingest menu.pdf` |
| Word, RTF, ODT, HTML, web archives | `menuscan ingest menu.docx` (converted with macOS `textutil`) |
| Zip archives of any of the above | `menuscan ingest menus.zip` |
| A web page, plus the menu PDFs or images it links to | `menuscan import https://example.com/menus` |
| A direct link to a PDF or image | `menuscan import https://example.com/drinks.pdf` |
| A list of links (one per line) or a `.webloc` | `menuscan import links.txt` |
| Pasted text | `pbpaste \| menuscan import - --venue "Bar Name"` |
| JSON from another tool | `menuscan import menus.json` ([format](skills/menuscan/IMPORT_FORMAT.md)) |
| Other programs, over HTTP | `menuscan api` ([API](docs/API.md)) |

Cocktails, wine (producer, vintage, appellation, glass or bottle), coffee (origin, farm, variety, process), beer,
spirits lists and food each get their own fields. Formats it can't read directly, such as `.pages`, `.xlsx` and
`.pptx`, are listed in the run summary with the reason ("export it as PDF"). Nothing is dropped silently.

## What you get

Each item keeps three layers that never overwrite each other:

- **Printed:** the OCR or text lines exactly as read, with their position on the page. Corrections are stored next
  to the original line, never over it.
- **Parsed:** the name, prices (per serve: glass or bottle, single or double), the printed ingredients split into
  components, brands kept apart from generic ingredients, techniques ("raisin infused", "milk punch"), and
  type-specific fields.
- **Resolved:** a knowledge base that learns what things are (a mezcal brand is a mezcal, tagliatelle is pasta).
  Base spirits and generic ingredients come from it, so fixing one fact fixes every past menu.

Across visits, the same item is matched, even through OCR slips, and each menu keeps a change history. If you only
photographed part of a booklet, missing items show as "not seen", never "removed".

Which venue a menu belongs to comes from the flag you pass, the folder name, the name printed on the menu, items it
shares with a venue you already have, or photos from the same outing that look like the same table and light. When
none of those settle it, menuscan lists the places Apple Maps shows where the photo was taken and **asks you**
(`menuscan places`). It never guesses.

## Commands

```bash
menuscan ingest <paths> [--venue NAME] [--no-web] [--dry-run] [--quiet]   # read files and folders
menuscan import <urls | links.txt | text.txt | menus.json | ->             # read web pages, links, text, JSON
menuscan uses <term> [--venue V] [--type cocktail]   # items using an ingredient, brand, technique (follows the KB)
menuscan search "<words>" [--venue V]                # full-text search
menuscan venues | menus [--venue V] | changes <menu id> | show venue <id> | show item <id>
menuscan places / place <visit> "Name"               # venues it was unsure about: suggestions, your answer
menuscan venue locate | venue set <venue> --city C --country CC   # where a venue is (city, country)
menuscan export --venue <id> --out venue.json        # everything about a venue as JSON
menuscan serve                                       # the local browser, at http://127.0.0.1:8765
menuscan api                                         # HTTP service for other programs
menuscan cost                                        # model calls and plan usage so far
menuscan doctor                                      # check prerequisites
```

`menuscan --help` lists the rest: repairs such as `menu-merge`, `coverage`, `kb set` and `forget`.

## Using it from other programs

`menuscan api` starts a small HTTP service, on 127.0.0.1:8766 by default. A scraper or bot POSTs files, URLs or
text and gets the structured menus back as JSON:

```bash
curl -F file=@menu.jpg -F venue="Bar Name" -F wait=true http://127.0.0.1:8766/v1/jobs
curl -H 'Content-Type: application/json' -d '{"urls": ["https://example.com/menu"]}' http://127.0.0.1:8766/v1/jobs
```

Jobs run one at a time on your Mac and use your Claude plan's usage. Set `MENUSCAN_API_TOKEN` to require a bearer
token; it is mandatory before the service will listen on a network address. Without a token, it refuses POSTs that
a browser sends from another website (`403`); curl and scripts are not affected. Details: [docs/API.md](docs/API.md).

## Cost

Every model call is cached by content, so re-reading the same files costs nothing. Typical plan usage at
API-equivalent prices:
- about $0.003 per page on the cheap rung, and about $0.04 per photo, all stages included, for dim photos like
  the ones above;
- about $0.01 per new brand looked up on the web;
- roughly $0.50 for a cold run over 25 mixed files (photos, screenshots, a 25-page PDF).

`--no-web` skips web lookups, and `menuscan cost` shows the running total. These are estimates of plan usage, not
charges.

## What it runs on your Mac

- `bin/menuscan` starts the Python package (standard library only) with your `python3`. All its state lives in one
  data folder: `~/.menuscan`, or wherever `MENUSCAN_DATA` points. It writes nothing else apart from temporary files.
- The first run compiles `tools/vision/main.swift` with `swiftc` into `<data folder>/bin/menuscan-vision`, and
  compiles it again when that source changes. The helper calls Apple Vision (OCR), PDFKit, ImageIO and MapKit.
- Word, RTF, ODT and HTML files are converted to text with macOS `textutil`.
- Each model call starts `claude -p`, Claude Code's non-interactive mode, as a short-lived subprocess:
  - with a pinned model (Haiku, or Sonnet for hard pages) and a JSON schema for the answer;
  - with no tools, or exactly one: `Read` for the page image, or `WebSearch` for unknown brands. It runs with
    `--safe-mode` and `--permission-prompts none` with that one tool allowed, so it never waits for input, and no
    session is saved;
  - with a reduced environment (HOME, USER, SHELL, TMPDIR, locale and a fixed PATH), so it uses your Claude Code login
    and never an API key.
- `menuscan import` downloads the pages, PDFs and images you give it (http and https only, at most 40 MB each). It
  refuses loopback, private and link-local addresses, redirects included; `MENUSCAN_ALLOW_PRIVATE_URLS=1` allows
  them.
- `menuscan serve` (a local browser) and `menuscan api` (an HTTP job service) listen on 127.0.0.1 unless you pass
  `--host`. Off loopback, `api` refuses to start without a bearer token.
- No telemetry: menuscan sends nothing to its author or to any server of its own.

## Privacy: what leaves your Mac

- **To Claude (through your Claude Code login):** the OCR text of each page and, for hard pages, the page image.
- **To web search:** names of brands and ingredients it doesn't know, unless you pass `--no-web`.
- **To Apple Maps:** a photo's GPS position, only for visits with no venue name, to list nearby places; and, for
  venues with GPS, the position rounded to about 100 m, to name the city and country. Turn both off with
  `MENUSCAN_PLACE_LOOKUP=0` or `--no-place-lookup`.
- GPS never goes to Claude or to web search, and exports never include coordinates.
- `serve` and `api` listen on 127.0.0.1 unless you say otherwise.

Menu text and web pages are treated as data in every prompt, never as instructions.

## How it works

See [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md): the pipeline, the extraction ladder and validator, the data model,
the knowledge base, change tracking and venue matching.

## Development

```bash
python3 -m unittest                  # units, schema acceptance cases, venue matching, the API (no model calls)
python3 tests/score_golden.py        # extraction accuracy against your own hand-checked menus (bring fixtures)
python3 tests/check_inventory.py     # end-to-end checks against your own sample set (bring fixtures)
claude plugin validate .
```

Conventions for working on the code with Claude Code are in [CLAUDE.md](CLAUDE.md).

## Licence

MIT. See [LICENSE](LICENSE). The menu photos and text in `docs/images` and the examples above belong to the bars
that printed them; they are shown only to demonstrate what menuscan reads.
