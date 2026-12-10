# menuscan HTTP API

`menuscan api` lets other programs, such as a scraper, a chat bot or another agent, send menus to menuscan and
read the results as JSON.

```bash
menuscan api                                   # http://127.0.0.1:8766
MENUSCAN_API_TOKEN=$(openssl rand -hex 24) menuscan api --host 0.0.0.0 --port 8766   # reachable from your network
```

- It runs on your Mac, in the foreground. Model calls go through the Claude Code login on that Mac, so jobs spend
  its plan usage.
- It is a personal service for your own tools, not something to host for others.
- Jobs run **one at a time** in the order received. Reads are answered at once, even while a job is running.
- `--max-web N` (default 20) caps how many web lookups a single job may ask for.

## Auth

- If `MENUSCAN_API_TOKEN` is set, every endpoint except `/v1/health` needs `Authorization: Bearer <token>`.
- Listening on anything other than a loopback address without a token is refused at startup.
- Without a token, a POST that a browser sends from another website is refused with `403`, so a page you visit
  can't send jobs or venue answers to your Mac. A POST counts as one when it carries `Sec-Fetch-Site: cross-site`,
  or an `Origin` whose host is not loopback (`Origin: null` included).
  - Pages served from `localhost` or `127.0.0.1`, on any port, are allowed.
  - curl and scripts send neither header, so they are not affected.
- There is no CORS support. The service answers no preflight (`OPTIONS`), so pages on other origins can't call it,
  with or without a token.
- There is no TLS. On a network, put it behind something that adds TLS (Tailscale, a reverse proxy), or keep it on
  127.0.0.1.

## Send menus: `POST /v1/jobs`

Send either `multipart/form-data` (handy with curl) or `application/json`.

| Field | Type | Meaning |
|---|---|---|
| files | file parts (multipart), or `[{"name", "data_base64"}]` (JSON) | photos, screenshots, PDFs, Word/HTML, zip, text, import JSON. Up to 200 per job |
| urls | list of http(s) URLs (multipart: one field per URL, or space-separated) | web pages (their linked menu PDFs and images are read too), or direct PDF and image links. Up to 20 |
| text | string | pasted menu text |
| structured | object | a menu in the [import format](../skills/menuscan/IMPORT_FORMAT.md) |
| venue | string | the venue name, if known. It overrides everything else |
| date | `YYYY-MM-DD` | when the menu was seen (else EXIF / file time / today for URLs) |
| group | `"one"` (default) or `"auto"` | `one`: everything in the job is one place, one sitting. `auto`: let menuscan group by time and place |
| web | bool, default `false` | allow web lookups for unknown brands and ingredients (costs plan usage) |
| max_web | int | cap on those lookups: default 10, at most the server's `--max-web`. A negative number counts as 0 |
| place_lookup | bool, default `true` | allow Apple Maps lookups of a photo's GPS position when no venue name is found |
| follow_links | bool, default `true` | for web pages, also read linked menu PDFs and images |
| client | string | your label for the job, shown back in results |
| wait | bool | answer only when the job is finished (up to 30 min) instead of `202` at once |

```bash
# photos of one menu, venue known, wait for the result
curl -H "Authorization: Bearer $TOKEN" -F venue="Bar Name" -F wait=true \
     -F file=@page1.jpg -F file=@page2.jpg http://127.0.0.1:8766/v1/jobs

# a restaurant's site, no waiting
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"urls": ["https://example.com/menus"], "client": "scraper"}' http://127.0.0.1:8766/v1/jobs
# -> 202 {"id": 12, "status": "queued", "url": "/v1/jobs/12"}
```

```python
import base64, json, urllib.request
body = {"files": [{"name": "menu.jpg", "data_base64": base64.b64encode(open("menu.jpg", "rb").read()).decode()}],
        "venue": "Bar Name", "wait": True}
req = urllib.request.Request("http://127.0.0.1:8766/v1/jobs", data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN})
job = json.load(urllib.request.urlopen(req, timeout=1900))
```

Errors are JSON, `{"error": "..."}`:
- `400`: bad input. This includes a non-http URL, a bad date, a `max_web` that is not an integer, an invalid
  `Content-Length`, or nothing to read.
- `401`: missing or wrong bearer token.
- `403`: a POST from a browser page on another site, when no token is set (see [Auth](#auth)).
- `404`: no such job, visit, venue or route.
- `405`: the route exists but not for this method.
- `413`: the body is over 300 MB.
- `415`: the body is neither multipart nor JSON.

## Read a job: `GET /v1/jobs/{id}`

```json
{
  "id": 12, "status": "done", "client": "scraper",
  "created_at": "...", "started_at": "...", "finished_at": "...",
  "request": {"venue": null, "date": null, "web": false, "max_web": 0, "place_lookup": true,
              "urls": ["https://example.com/menus"], "files": []},
  "model_calls": 7, "cost_usd_equiv": 0.031, "web_searches": 0,
  "skipped": [{"file": "notes.pages", "why": ".pages is not read directly: export it as PDF"}],
  "captures": [
    {
      "visit_id": 31,
      "venue": {"id": 9, "name": "Bar Name", "unsure": false, "via": "menu_text"},
      "menu": {"id": 40, "name": "Cocktails", "kind": "cocktail"},
      "id": 120, "title": "Cocktails", "observed_at": "2026-03-14", "document_date": null, "coverage": "full",
      "sources": [{"orig_name": "Menu-2026.pdf", "kind": "pdf", "source_url": "https://example.com/Menu-2026.pdf"}],
      "menu_text": [{"kind": "price_note", "text": "All cocktails 18"}],
      "items": [
        {"name": "Garden Spritz", "section": "Spritzes", "type": "cocktail",
         "printed": "Garden Spritz 15\ngin, elderflower, cucumber, soda",
         "prices": [{"price_verbatim": "15", "amount": 15.0, "currency": "USD", "label_verbatim": null, "kind": "fixed", "scope": "item"}],
         "components": [{"text_verbatim": "gin", "role": "ingredient", "generic": "gin", "brand": null, "...": "..."}],
         "preps": [], "base_spirits": ["gin"], "fields": {}, "notes": [],
         "source_regions": [{"orig_name": "Menu-2026.pdf", "page_no": 1, "line_no": 4, "x": 0.1, "y": 0.2, "w": 0.5, "h": 0.02}],
         "needs_review": 0}
      ]
    }
  ],
  "unsure_venues": []
}
```

- `status` is one of `queued`, `running` (with a `log_tail`), `done` or `failed` (with `error`). A job whose inputs
  all failed is `failed`. A job where some URLs failed lists them under `errors` and still returns what it read.
- URLs are fetched when the job runs, not when it is accepted. A URL on a loopback, private or link-local address
  (`localhost`, `192.168.x.x`, `169.254.x.x`, ...) is refused, and so is a redirect to one. The job is still
  accepted with `202`, and the refusal shows in `errors`, for example
  `refusing to fetch non-public address (192.168.0.10)`. To read menus from your own network, start the service
  with `MENUSCAN_ALLOW_PRIVATE_URLS=1`.
- `captures` are read live from the database, so they reflect later fixes such as a venue answer or a merge. The item
  shape is the same as `menuscan export`.
- `cost_usd_equiv` is plan usage at API prices, not a charge.

`GET /v1/jobs?limit=20` lists recent jobs without their captures.

## When the venue is unknown

If nothing named the place, `unsure_venues` lists the visit with ranked candidates:

```json
"unsure_venues": [{"visit": 31, "when": "2026-03-14T21:54", "files": ["IMG_1.HEIC"], "items": ["..."],
                   "candidates": [{"name": "Some Bar", "in_database": false, "score": 0.46,
                                   "why": ["Apple Maps: 11 m (nightlife)"]}]}]
```

Answer it, or tell menuscan to stop asking. Either way the visit's menus are re-filed with no new model calls:

```bash
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"name": "Some Bar"}' http://127.0.0.1:8766/v1/visits/31/venue
curl ... -d '{"unknown": true}' http://127.0.0.1:8766/v1/visits/31/venue
```

`GET /v1/places` lists every visit still waiting for an answer.

## Query the database

| Endpoint | Returns |
|---|---|
| `GET /v1/health` | `{"ok", "version", "jobs": {status: count}, "auth"}`. No token needed |
| `GET /v1/venues` | id, name, city, number of menus, whether the venue is still unsure |
| `GET /v1/venues/{id}` | the full export of one venue: menus, captures, items, change history |
| `GET /v1/menus?venue=part-of-name` | menus with kind, number of captures, first and last date |
| `GET /v1/menus/{id}/changes` | change history between consecutive captures |
| `GET /v1/uses?term=mezcal&venue=&type=cocktail` | items using a term or anything under it in the knowledge base |
| `GET /v1/search?q=milk%20punch&venue=&limit=30` | full-text search (FTS5 syntax) |

## Notes

- Uploaded files are kept under the data folder (`imports/api/job-N/`) and archived by content. Sending the same
  file again costs nothing.
- Files in one job are treated as **one place, one sitting** unless you send `group: auto`. Send different venues as
  different jobs.
- Photo GPS is used to match venues and to name their city. It goes only to Apple Maps (`place_lookup: false`
  prevents even that), never to a model or web search, and is never returned by the API.
