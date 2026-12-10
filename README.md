# NewsPulse

A lightweight, configurable news-feed platform for studying how people browse and read news. Participants see a paginated feed of story cards, and the platform records what they open, how long they read, how long each page is shown, and how they move the mouse.

![NewsPulse feed with outlet labels](docs/screenshot.png)

![A story opened from the feed](docs/screenshot_story.png)

## Features

- **Paginated feed** of story cards (9 per page).
- **Auto-refresh**: each page moves on to the next one after a random 35–40 seconds. If a story is open when the page changes, it stays open on the next page and its reading time keeps counting.
- **Per-participant randomization**: each participant gets their own story order, stored so it stays the same across reloads.
- **Study arms with balanced assignment**: load one or more story feeds and optionally show or hide outlet labels. New participants go to whichever arm has the fewest people.
- **Outlet labels**: when on, each card shows an outlet name and logo, spread evenly across the feed and not repeated on adjacent cards.
- **Reading logs**: which stories each participant opens, how long they keep each one open, and how long each page is shown.
- **Mouse tracking**: records the cursor position every 20 ms, along with the story card and part of the card (outlet label, section, headline, button) under the cursor.
- **SQLite storage**: all data is saved in two local database files.
- **Hidden story IDs**: the IDs in your story files are replaced with random-looking codes before they reach the browser.
- **Admin endpoints**: URLs for checking how many participants are in each arm and what each participant saw, protected by a token.

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5001/?user_id=demo`. Each distinct `user_id` is treated as a new participant.

## Story format

Feeds are JSONL files, one story per line:

```json
{"id": "s01", "topic": "Health and healthcare", "section": "Health", "issue": "Rising healthcare costs", "headline": "...", "description": "..."}
```

| Field | Use |
|---|---|
| `id` | Any unique string. Replaced with an opaque ID before it reaches the browser. |
| `section` | Label shown above the headline. |
| `headline` | Card title. |
| `description` | Text shown when the story is opened. |
| `topic`, `issue` | Optional. Stored with each story and returned by the admin endpoints, for use in analysis. They don't affect what participants see: every participant gets the full feed in a random order. |

`data/sample_feed.jsonl` contains 10 example stories.

## Configuration

All settings are environment variables.

| Variable | Default | Description |
|---|---|---|
| `FEED_FILES` | `data/sample_feed.jsonl` | Comma-separated feed files. Each file is one feed; with several, participants are assigned to one. |
| `OUTLET_LABEL_ARMS` | `on,off` | `on,off` randomizes outlet labels. `on` or `off` fixes them for everyone. |
| `DATABASE_URL` | `events.db` | SQLite file for event logs. |
| `STATE_DATABASE_URL` | `state.db` | SQLite file for arm assignments and story orders. |
| `ADMIN_TOKEN` | *(unset)* | A token you choose for the admin endpoints. If it isn't set, the admin endpoints are switched off. |
| `ID_SALT` | `newspulse` | Secret text mixed into the hidden story IDs. Without your own value, anyone with this code and your story file could work out which code belongs to which story. |
| `PAGE_SIZE` | `9` | Stories per page. |
| `PORT` | `5001` | Port for `python app.py`. |

Every combination of feed × outlet-label setting is one arm. For example, two feed files with `OUTLET_LABEL_ARMS=on,off` give four arms.

Keep study feeds outside the repository, or in a git-ignored folder, and point `FEED_FILES` at them.

### Setting the admin token and ID salt

Pick a long random value for each. To generate one:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set them before starting the app:

```bash
# macOS / Linux
export ADMIN_TOKEN=your-token
export ID_SALT=your-salt
python app.py
```

```powershell
# Windows PowerShell
$env:ADMIN_TOKEN = "your-token"
$env:ID_SALT = "your-salt"
python app.py
```

On a host such as Render, add them as environment variables in the service settings.
Keep `ID_SALT` the same for the whole study: changing it changes every story ID.

## Data

**`events.db`**

| Table | One row per |
|---|---|
| `events` | story opened and closed (`item_id`, `page`, `opened_at`, `closed_at`, `duration_ms`) |
| `page_views` | page shown before auto-advance (`page`, `loaded_at`, `refreshed_at`, `duration_ms`) |
| `mouse_events` | mouse sample (`x`, `y`, `page_x`, `page_y`, viewport size, hovered card and zone, card bounding box) |

**`state.db`** holds each participant's arm (`user_arm`), their story order (`user_final_order`, plus intermediate order tables), and the outlet shown on each story (`user_story_outlets`).

## Admin endpoints

These require `ADMIN_TOKEN`. Add it to the URL as `?token=YOUR_TOKEN`, or send it in an `X-Admin-Token` header.

| Endpoint | Returns |
|---|---|
| `GET /api/admin/arm_counts` | Participants per arm |
| `GET /api/admin/user_order/<user_id>` | A participant's arm and story order |
| `GET /api/admin/clicks/<user_id>` | A participant's story opens |

## Deploying

Any host that runs Python works. For example, on Render:

- **Build:** `pip install -r requirements.txt`
- **Start:** `gunicorn app:app`
- **Disk:** attach a persistent disk and point `DATABASE_URL` and `STATE_DATABASE_URL` at it, e.g. `/var/data/events.db`.
- **Secrets:** set `ADMIN_TOKEN` and `ID_SALT`.
