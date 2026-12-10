"""NewsPulse: a configurable news-feed platform for reading-behavior studies.

Serves a paginated news feed to each participant (identified by ?user_id=),
assigns participants to study arms with balanced randomization, and logs
story opens, page dwell time and mouse movement to SQLite.
"""

import hashlib
import hmac
import itertools
import json
import os
import random
import sqlite3
from collections import defaultdict
from datetime import datetime
from functools import wraps
from typing import Dict, List, Tuple

from flask import Flask, abort, g, jsonify, render_template, request


app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Configuration (all overridable with environment variables)
# ---------------------------------------------------------------------------

# Comma-separated list of JSONL story files. Each file is one feed; with more
# than one, participants are randomly assigned to a feed.
FEED_FILES = [
    p.strip()
    for p in os.getenv(
        "FEED_FILES", os.path.join(BASE_DIR, "data", "sample_feed.jsonl")
    ).split(",")
    if p.strip()
]

# Outlet-label arms. "on,off" randomizes whether cards show an outlet name and
# logo; set to "on" or "off" to fix it for everyone.
OUTLET_LABEL_ARMS = [
    a.strip()
    for a in os.getenv("OUTLET_LABEL_ARMS", "on,off").split(",")
    if a.strip() in ("on", "off")
] or ["off"]

DATABASE_PATH = os.getenv("DATABASE_URL", os.path.join(BASE_DIR, "events.db"))
STATE_DATABASE_PATH = os.getenv("STATE_DATABASE_URL", os.path.join(BASE_DIR, "state.db"))

# Token for the read-only admin endpoints. Unset = endpoints disabled.
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

# Salt for public story IDs. Change it to make IDs unguessable from the corpus.
ID_SALT = os.getenv("ID_SALT", "newspulse")

PAGE_SIZE = int(os.getenv("PAGE_SIZE", "9"))

OUTLETS = [
    {"id": "cnn", "name": "CNN", "logo": "logos/cnn_logo.png"},
    {"id": "ft", "name": "Financial Times", "logo": "logos/ft_logo.png"},
    {"id": "fox", "name": "Fox News", "logo": "logos/fox_logo.png"},
    {"id": "nyt", "name": "The New York Times", "logo": "logos/nyt_logo.png"},
    {"id": "wsj", "name": "The Wall Street Journal", "logo": "logos/wsj_logo.png"},
]


def feed_name(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


FEEDS = {feed_name(p): p for p in FEED_FILES}

# Every combination of feed x outlet-label arm is one study arm.
ALL_ARMS: List[Tuple[str, str]] = list(itertools.product(FEEDS.keys(), OUTLET_LABEL_ARMS))


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db() -> None:
    """Create the SQLite databases and tables if they do not exist."""
    os.makedirs(os.path.dirname(DATABASE_PATH) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(STATE_DATABASE_PATH) or ".", exist_ok=True)

    with sqlite3.connect(DATABASE_PATH) as conn:
        # Story opens: one row per time a participant opens and closes a story
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                page INTEGER,
                opened_at TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                page_left_at TEXT NOT NULL,
                duration_ms INTEGER NOT NULL
            )
        """)
        # Page dwell time
        conn.execute("""
            CREATE TABLE IF NOT EXISTS page_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                page INTEGER NOT NULL,
                loaded_at TEXT NOT NULL,
                refreshed_at TEXT NOT NULL,
                duration_ms INTEGER NOT NULL
            )
        """)
        # Mouse movement samples
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mouse_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                page INTEGER NOT NULL,
                ts_ms INTEGER NOT NULL,
                x INTEGER NOT NULL,
                y INTEGER NOT NULL,
                page_x INTEGER NOT NULL,
                page_y INTEGER NOT NULL,
                viewport_w INTEGER NOT NULL,
                viewport_h INTEGER NOT NULL,
                target_card_id TEXT,
                target_zone TEXT,
                target_tag TEXT,
                target_id TEXT,
                target_class TEXT,
                target_text_snippet TEXT,
                target_box_x INTEGER,
                target_box_y INTEGER,
                target_box_w INTEGER,
                target_box_h INTEGER
            )
        """)

    with sqlite3.connect(STATE_DATABASE_PATH) as conn:
        # Arm assignment per participant
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_arm (
                user_id TEXT PRIMARY KEY,
                feed TEXT NOT NULL,
                outlet_labels TEXT NOT NULL,
                assigned_at TEXT NOT NULL
            )
        """)
        # Randomized topic order per participant
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_topic_order (
                user_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                topic TEXT NOT NULL,
                PRIMARY KEY (user_id, position)
            )
        """)
        # Randomized issue order within each topic
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_issue_order (
                user_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                position INTEGER NOT NULL,
                issue TEXT NOT NULL,
                PRIMARY KEY (user_id, topic, position)
            )
        """)
        # Randomized story order within each issue
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_story_selection (
                user_id TEXT NOT NULL,
                issue TEXT NOT NULL,
                position INTEGER NOT NULL,
                story_id TEXT NOT NULL,
                PRIMARY KEY (user_id, issue, position)
            )
        """)
        # Outlet shown on each story (outlet-label arm only)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_story_outlets (
                user_id TEXT NOT NULL,
                story_id TEXT NOT NULL,
                outlet_id TEXT NOT NULL,
                PRIMARY KEY (user_id, story_id)
            )
        """)
        # Final presentation order
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_final_order (
                user_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                story_id TEXT NOT NULL,
                PRIMARY KEY (user_id, position)
            )
        """)


def get_db() -> sqlite3.Connection:
    """Event-log database connection."""
    if not hasattr(g, "db"):
        g.db = sqlite3.connect(DATABASE_PATH)
    return g.db


def get_state_db() -> sqlite3.Connection:
    """Participant-state database connection (arms and orderings)."""
    if not hasattr(g, "state_db"):
        g.state_db = sqlite3.connect(STATE_DATABASE_PATH)
    return g.state_db


@app.teardown_appcontext
def close_db(error=None):
    for name in ("db", "state_db"):
        conn = getattr(g, name, None)
        if conn:
            conn.close()


# ---------------------------------------------------------------------------
# Stories
# ---------------------------------------------------------------------------

def public_id(source_id: str) -> str:
    """Opaque, stable ID for a story, so corpus IDs never reach the browser."""
    digest = hashlib.sha256(f"{ID_SALT}:{source_id}".encode("utf-8")).hexdigest()
    return f"s_{digest[:10]}"


def load_feed(path: str) -> List[dict]:
    """Load stories from a JSONL file, replacing each id with a public ID."""
    if not os.path.exists(path):
        return []
    stories = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            story = json.loads(line)
            story["id"] = public_id(str(story.get("id", story.get("headline", ""))))
            stories.append(story)
    return stories


def group_stories(stories: List[dict]) -> Dict[str, Dict[str, List[dict]]]:
    """Group stories as topic -> issue -> stories."""
    groups = defaultdict(lambda: defaultdict(list))
    for story in stories:
        groups[story.get("topic", "General")][story.get("issue", "General")].append(story)
    return groups


# ---------------------------------------------------------------------------
# Arm assignment (balanced randomization)
# ---------------------------------------------------------------------------

def get_arm_counts(state_db: sqlite3.Connection) -> Dict[Tuple[str, str], int]:
    """Number of participants in each arm."""
    counts = {arm: 0 for arm in ALL_ARMS}
    rows = state_db.execute(
        "SELECT feed, outlet_labels, COUNT(*) FROM user_arm GROUP BY feed, outlet_labels"
    ).fetchall()
    for feed, labels, cnt in rows:
        if (feed, labels) in counts:
            counts[(feed, labels)] = cnt
    return counts


def get_or_assign_arm(user_id: str) -> dict:
    """
    Return the participant's arm, assigning one on first visit.

    New participants go to the arm with the fewest participants so far
    (ties broken at random), which keeps arms close to equal in size.
    """
    state_db = get_state_db()
    row = state_db.execute(
        "SELECT feed, outlet_labels FROM user_arm WHERE user_id = ?", (user_id,)
    ).fetchone()

    if row and row[0] in FEEDS:
        feed, labels = row
    else:
        counts = get_arm_counts(state_db)
        fewest = min(counts.values())
        feed, labels = random.choice([arm for arm, n in counts.items() if n == fewest])
        state_db.execute(
            "INSERT OR REPLACE INTO user_arm (user_id, feed, outlet_labels, assigned_at) VALUES (?, ?, ?, ?)",
            (user_id, feed, labels, datetime.utcnow().isoformat()),
        )
        state_db.commit()

    return {"feed": feed, "outlet_labels": labels, "show_outlets": labels == "on"}


# ---------------------------------------------------------------------------
# Per-participant ordering
# ---------------------------------------------------------------------------

def get_or_create_order(table: str, key_cols: Dict[str, str], value_col: str, values: List[str]) -> List[str]:
    """Load a stored random order, or shuffle `values` and store it."""
    state_db = get_state_db()
    where = " AND ".join(f"{c} = ?" for c in key_cols)
    rows = state_db.execute(
        f"SELECT {value_col} FROM {table} WHERE {where} ORDER BY position ASC",
        tuple(key_cols.values()),
    ).fetchall()
    if rows:
        return [r[0] for r in rows if r[0] in values]

    shuffled = values[:]
    random.shuffle(shuffled)
    cols = ", ".join([*key_cols, "position", value_col])
    marks = ", ".join("?" * (len(key_cols) + 2))
    state_db.executemany(
        f"INSERT INTO {table} ({cols}) VALUES ({marks})",
        [(*key_cols.values(), idx, v) for idx, v in enumerate(shuffled)],
    )
    state_db.commit()
    return shuffled


def get_or_create_final_order(user_id: str, stories: List[dict]) -> List[str]:
    """
    Presentation order for a participant: topics, issues and stories are each
    shuffled, then the whole list is shuffled so topics are interleaved.
    """
    state_db = get_state_db()
    rows = state_db.execute(
        "SELECT story_id FROM user_final_order WHERE user_id = ? ORDER BY position ASC",
        (user_id,),
    ).fetchall()
    if rows:
        return [r[0] for r in rows]

    groups = group_stories(stories)
    selected = []
    for topic in get_or_create_order("user_topic_order", {"user_id": user_id}, "topic", list(groups)):
        issues = groups[topic]
        for issue in get_or_create_order(
            "user_issue_order", {"user_id": user_id, "topic": topic}, "issue", list(issues)
        ):
            ids = [s["id"] for s in issues[issue]]
            selected.extend(
                get_or_create_order(
                    "user_story_selection", {"user_id": user_id, "issue": issue}, "story_id", ids
                )
            )

    random.shuffle(selected)
    state_db.executemany(
        "INSERT INTO user_final_order (user_id, position, story_id) VALUES (?, ?, ?)",
        [(user_id, idx, sid) for idx, sid in enumerate(selected)],
    )
    state_db.commit()
    return selected


def spread_outlets(count: int) -> List[str]:
    """
    Sequence of outlet IDs that uses every outlet about equally and avoids
    showing the same outlet on adjacent cards where possible.
    """
    outlet_ids = [o["id"] for o in OUTLETS]
    sequence = outlet_ids * (count // len(outlet_ids))
    sequence.extend(random.sample(outlet_ids, count % len(outlet_ids)))
    random.shuffle(sequence)

    for _ in range(len(sequence) * 2):
        improved = False
        for i in range(1, len(sequence)):
            if sequence[i] != sequence[i - 1]:
                continue
            for j in range(len(sequence)):
                if j in (i - 1, i, i + 1):
                    continue
                if (j == 0 or sequence[j - 1] != sequence[i]) and (
                    j == len(sequence) - 1 or sequence[j + 1] != sequence[i]
                ):
                    sequence[i], sequence[j] = sequence[j], sequence[i]
                    improved = True
                    break
        if not improved:
            break
    return sequence


def get_or_create_story_outlets(user_id: str, story_ids: List[str]) -> Dict[str, dict]:
    """Outlet shown on each story for this participant (stored once)."""
    state_db = get_state_db()
    rows = state_db.execute(
        "SELECT story_id, outlet_id FROM user_story_outlets WHERE user_id = ?", (user_id,)
    ).fetchall()
    assigned = dict(rows)

    missing = [sid for sid in story_ids if sid not in assigned]
    if missing:
        new = list(zip(missing, spread_outlets(len(missing))))
        state_db.executemany(
            "INSERT OR IGNORE INTO user_story_outlets (user_id, story_id, outlet_id) VALUES (?, ?, ?)",
            [(user_id, sid, oid) for sid, oid in new],
        )
        state_db.commit()
        assigned.update(new)

    lookup = {o["id"]: o for o in OUTLETS}
    return {sid: lookup[oid] for sid, oid in assigned.items() if oid in lookup}


def get_user_stories(user_id: str) -> Tuple[List[dict], dict]:
    """All stories for a participant in presentation order, plus their arm."""
    arm = get_or_assign_arm(user_id)
    stories = load_feed(FEEDS[arm["feed"]])
    story_map = {s["id"]: s for s in stories}
    ordered = [story_map[sid] for sid in get_or_create_final_order(user_id, stories) if sid in story_map]

    if arm["show_outlets"]:
        outlets = get_or_create_story_outlets(user_id, [s["id"] for s in ordered])
        for story in ordered:
            outlet = outlets.get(story["id"])
            if outlet:
                story["outlet"] = outlet

    return ordered, arm


# ---------------------------------------------------------------------------
# Feed page
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    user_id = request.args.get("user_id")
    try:
        page = max(int(request.args.get("page", 0)), 0)
    except ValueError:
        page = 0

    if user_id:
        stories, arm = get_user_stories(user_id)
        show_outlets = arm["show_outlets"]
    else:
        stories = load_feed(FEED_FILES[0]) if FEED_FILES else []
        show_outlets = False

    items = [
        {
            "id": s["id"],
            "title": s.get("headline", ""),
            "summary": s.get("description", ""),
            "section": s.get("section", ""),
            "outlet": s.get("outlet") if show_outlets else None,
        }
        for s in stories
    ]

    total_pages = (len(items) + PAGE_SIZE - 1) // PAGE_SIZE if items else 0
    if total_pages and page >= total_pages:
        page = total_pages - 1
    start = page * PAGE_SIZE

    return render_template(
        "index.html",
        user_id=user_id,
        news_items=items[start:start + PAGE_SIZE],
        page=page,
        total_pages=total_pages,
        show_outlets=show_outlets,
    )


# ---------------------------------------------------------------------------
# Tracking endpoints (called by the feed page)
# ---------------------------------------------------------------------------

@app.post("/api/track")
def track_click():
    """Record one story open/close."""
    payload = request.get_json(silent=True) or {}
    user_id = payload.get("user_id")
    item_id = payload.get("item_id")
    page_num = payload.get("page")
    opened_at_raw = payload.get("opened_at")
    closed_at_raw = payload.get("closed_at")
    page_left_raw = payload.get("page_left_at") or closed_at_raw
    duration_ms = payload.get("duration_ms")

    if not user_id or not item_id or not opened_at_raw or not closed_at_raw:
        return jsonify({"error": "user_id, item_id, opened_at, closed_at required"}), 400

    try:
        opened_at = datetime.fromisoformat(opened_at_raw)
        closed_at = datetime.fromisoformat(closed_at_raw)
        page_left_at = datetime.fromisoformat(page_left_raw)
    except ValueError:
        return jsonify({"error": "Invalid ISO timestamps"}), 400

    computed = int((closed_at - opened_at).total_seconds() * 1000)
    duration_ms = duration_ms if isinstance(duration_ms, int) else computed

    db = get_db()
    db.execute(
        "INSERT INTO events (user_id, item_id, page, opened_at, closed_at, page_left_at, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, item_id, page_num, opened_at.isoformat(), closed_at.isoformat(), page_left_at.isoformat(), duration_ms),
    )
    db.commit()
    return jsonify({"status": "ok"})


@app.post("/api/track_page")
def track_page():
    """Record how long a page was shown before auto-advancing."""
    payload = request.get_json(silent=True) or {}
    user_id = payload.get("user_id")
    page = payload.get("page")
    loaded_at_raw = payload.get("loaded_at")
    refreshed_at_raw = payload.get("refreshed_at")
    duration_ms = payload.get("duration_ms")

    if not user_id or page is None or not loaded_at_raw or not refreshed_at_raw:
        return jsonify({"error": "user_id, page, loaded_at, refreshed_at required"}), 400

    try:
        loaded_at = datetime.fromisoformat(loaded_at_raw)
        refreshed_at = datetime.fromisoformat(refreshed_at_raw)
    except ValueError:
        return jsonify({"error": "Invalid ISO timestamps"}), 400

    computed = int((refreshed_at - loaded_at).total_seconds() * 1000)
    duration_ms = duration_ms if isinstance(duration_ms, int) else computed

    db = get_db()
    db.execute(
        "INSERT INTO page_views (user_id, page, loaded_at, refreshed_at, duration_ms) VALUES (?, ?, ?, ?, ?)",
        (user_id, page, loaded_at.isoformat(), refreshed_at.isoformat(), duration_ms),
    )
    db.commit()
    return jsonify({"status": "ok"})


@app.post("/api/track_mouse")
def track_mouse():
    """Record a batch of mouse-movement samples."""
    payload = request.get_json(silent=True) or {}
    user_id = payload.get("user_id")
    page = payload.get("page")
    samples = payload.get("samples") or []

    if not user_id or page is None or not isinstance(samples, list):
        return jsonify({"error": "user_id, page, samples required"}), 400

    def opt_int(v):
        return int(v) if v is not None else None

    rows = []
    for s in samples:
        if not isinstance(s, dict):
            continue
        required = (s.get("t"), s.get("x"), s.get("y"), s.get("page_x"), s.get("page_y"), s.get("vw"), s.get("vh"))
        if None in required:
            continue
        try:
            rows.append((
                user_id, int(page), *(int(v) for v in required),
                s.get("cid"), s.get("z"), s.get("tag"), s.get("tid"), s.get("cls"), s.get("txt"),
                opt_int(s.get("bx")), opt_int(s.get("by")), opt_int(s.get("bw")), opt_int(s.get("bh")),
            ))
        except (TypeError, ValueError):
            continue

    if not rows:
        return jsonify({"status": "ok", "inserted": 0})

    db = get_db()
    db.executemany(
        """
        INSERT INTO mouse_events
        (user_id, page, ts_ms, x, y, page_x, page_y, viewport_w, viewport_h,
         target_card_id, target_zone, target_tag, target_id, target_class, target_text_snippet,
         target_box_x, target_box_y, target_box_w, target_box_h)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    db.commit()
    return jsonify({"status": "ok", "inserted": len(rows)})


# ---------------------------------------------------------------------------
# Admin endpoints (require ADMIN_TOKEN)
# ---------------------------------------------------------------------------

def admin_only(view):
    """Allow the request only with a matching token; 404 if no token is set."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not ADMIN_TOKEN:
            abort(404)
        supplied = request.headers.get("X-Admin-Token") or request.args.get("token", "")
        if not hmac.compare_digest(supplied, ADMIN_TOKEN):
            abort(403)
        return view(*args, **kwargs)
    return wrapped


@app.get("/api/admin/clicks/<user_id>")
@admin_only
def admin_user_clicks(user_id):
    """Story-open summary and raw events for one participant."""
    db = get_db()
    summary = db.execute(
        """
        SELECT item_id, COUNT(*), SUM(duration_ms), AVG(duration_ms)
        FROM events WHERE user_id = ? GROUP BY item_id ORDER BY COUNT(*) DESC
        """,
        (user_id,),
    ).fetchall()
    events = db.execute(
        """
        SELECT item_id, page, opened_at, closed_at, page_left_at, duration_ms
        FROM events WHERE user_id = ? ORDER BY opened_at DESC
        """,
        (user_id,),
    ).fetchall()
    return jsonify({
        "user_id": user_id,
        "summary": [
            {"item_id": r[0], "events": r[1], "total_duration_ms": r[2], "avg_duration_ms": r[3]}
            for r in summary
        ],
        "events": [
            {"item_id": r[0], "page": r[1], "opened_at": r[2], "closed_at": r[3], "page_left_at": r[4], "duration_ms": r[5]}
            for r in events
        ],
    })


@app.get("/api/admin/user_order/<user_id>")
@admin_only
def admin_user_order(user_id):
    """Arm and full presentation order for one participant."""
    stories, arm = get_user_stories(user_id)
    order = []
    for idx, s in enumerate(stories):
        item = {
            "position": idx,
            "story_id": s["id"],
            "headline": s.get("headline", ""),
            "section": s.get("section", ""),
            "topic": s.get("topic", ""),
            "issue": s.get("issue", ""),
        }
        if "outlet" in s:
            item["outlet"] = s["outlet"]["name"]
        order.append(item)
    return jsonify({"user_id": user_id, **arm, "total_stories": len(order), "order": order})


@app.get("/api/admin/arm_counts")
@admin_only
def admin_arm_counts():
    """Participants per arm, for checking balance during data collection."""
    counts = get_arm_counts(get_state_db())
    return jsonify({
        "arms": [{"feed": f, "outlet_labels": l, "count": n} for (f, l), n in counts.items()],
        "total_users": sum(counts.values()),
    })


init_db()

if __name__ == "__main__":
    app.run(debug=True, port=int(os.getenv("PORT", "5001")))
