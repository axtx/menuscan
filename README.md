# menuscan

Turn menus into data. Point it at photos, screenshots, PDFs, Word or HTML files, a restaurant's web page, a list
of links or pasted text. menuscan reads every item into a local SQLite database: names, prices, ingredients, brands,
techniques, base spirits, where and when you saw it, and the exact lines on the page it came from. Then ask it
things:

```
$ menuscan uses mezcal --type cocktail
$ menuscan changes 5          # what changed on this menu between visits
$ menuscan search "milk punch"
```

It runs on your Mac. OCR is local, through Apple Vision. Language-model work goes through your own
[Claude Code](https://claude.com/claude-code) login, in small, cheap, cached calls: Haiku by default, Sonnet only
when a page is hard. Nothing needs an API key, and nothing is billed beyond your Claude plan's usage.

> **Requirements:** macOS (Apple Vision, PDFKit, MapKit), the Xcode Command Line Tools (`xcode-select --install`, for
> `swiftc`), Python 3.9+ (the one macOS ships works), and Claude Code, installed and logged in. menuscan runs only in
> Claude Code on a Mac. Claude's chat and Cowork apps can't run it.

## Install

**As a Claude Code plugin.** This adds a `menuscan` skill and puts the `menuscan` command on Claude's PATH:

```
/plugin marketplace add axtx/menuscan
/plugin install menuscan@menuscan
```

Then just ask Claude: *"read this menu"*, *"scan the photos in ~/Desktop/bar"*, *"what's on
https://example.com/menu"*. If you don't say what to read, the skill asks for a source: photos, PDF or document,
website or links, or pasted text.

**From a clone:**

```bash
git clone https://github.com/axtx/menuscan && cd menuscan
bin/menuscan doctor      # checks macOS, swiftc, sqlite, the claude CLI; builds the Swift helper
bin/menuscan ingest ~/Pictures/menus --quiet
```

Your data lives in `~/.menuscan/`: the database, archived originals and rendered pages. Set `MENUSCAN_DATA` to keep
it somewhere else. Plugin updates and uninstalls never touch it.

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

Formats it can't read directly, such as `.pages`, `.xlsx` and `.pptx`, are listed in the run summary with the
reason ("export it as PDF"). Nothing is dropped silently.

## What you get

Each item keeps three layers that never overwrite each other:

- **Printed:** the OCR or text lines exactly as read, with their position on the page. Corrections are stored next
  to the original line, never over it.
- **Parsed:** the name, prices (per serve: glass or bottle, single or double), the printed ingredient list split
  into components, brands kept apart from generic ingredients ("Beefeater" vs "gin"), techniques ("raisin infused
  Ron Zacapa", "milk punch"), and type-specific fields (wine vintage and producer, coffee origin and process...).
- **Resolved:** a knowledge base that learns what things are ("Del Maguey Vida" is a mezcal, "tagliatelle" is
  pasta). Base spirits and generic ingredients come from it, so fixing one fact fixes every past menu.

Across visits, the same item is matched (even through OCR slips like DAIQUTRI vs DAIQUIRI), and each menu keeps a
change history: added, removed, price changes, recipe changes. If you only photographed part of a booklet, missing
items show as "not seen", never "removed".

Which venue a menu belongs to comes from the flag you pass, the folder name, the name printed on the menu, items it
shares with a venue you already have, or photos from the same outing that look like the same table and light. When
none of those settle it, menuscan lists the places Apple Maps shows where the photo was taken and **asks you**
(`menuscan places`). It never guesses.

There is a local browser (`menuscan serve`, then http://127.0.0.1:8765). It shows venues, menus and items, search,
the change list, and the original photo with each item's lines outlined.

## Commands

```bash
menuscan ingest <paths> [--venue NAME] [--no-web] [--dry-run] [--quiet]   # read files and folders
menuscan import <urls | links.txt | text.txt | menus.json | ->             # read web pages, links, text, JSON
menuscan uses <term> [--venue V] [--type cocktail]   # items using an ingredient, brand, technique (follows the KB)
menuscan search "<words>" [--venue V]                # full-text search
menuscan venues | menus [--venue V] | changes <menu id> | show venue <id> | show item <id>
menuscan places / place <visit> "Name"               # venues it was unsure about: suggestions, your answer
menuscan export --venue <id> --out venue.json        # everything about a venue as JSON
menuscan serve                                       # local browser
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
token; it is mandatory before the service will listen on a network address. Details: [docs/API.md](docs/API.md).

## Cost

Every model call is cached by content, so re-reading the same files costs nothing. Typical plan usage at API-equivalent
prices:
- about $0.003 per page on the cheap rung;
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
- `menuscan import` downloads the pages, PDFs and images you give it (http and https only, at most 40 MB each).
- `menuscan serve` (a local browser) and `menuscan api` (an HTTP job service) listen on 127.0.0.1 unless you pass
  `--host`. Off loopback, `api` refuses to start without a bearer token.
- No telemetry: menuscan sends nothing to its author or to any server of its own.

## Privacy: what leaves your Mac

- **To Claude (through your Claude Code login):** the OCR text of each page and, for hard pages, the page image.
- **To web search:** names of brands and ingredients it doesn't know, unless you pass `--no-web`.
- **To Apple Maps:** a photo's GPS position, only for visits with no venue name, to list nearby places. Turn it
  off with `MENUSCAN_PLACE_LOOKUP=0` or `--no-place-lookup`.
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

## License

MIT. See [LICENSE](LICENSE).
