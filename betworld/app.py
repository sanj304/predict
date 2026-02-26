from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

from flask import Flask, jsonify, render_template, request

# Optional dependency: requests. If missing, endpoints will respond with 503 explaining how to configure.
try:
    import requests  # type: ignore
except Exception:  # pragma: no cover - environment fallback
    requests = None  # type: ignore


# 1) EXISTING IN-MEMORY WEEKLY DATA (kept to preserve current UI/tests)
# 0=Monday ... 6=Sunday
WEEKLY_MATCHES = {
    0: [  # Monday
        {"league": "\U0001F1EC\U0001F1E7 Premier League", "time": "15:00", "home": "Man Utd", "away": "Liverpool", "odds": "2.10", "tip": "Home Win", "vip": True}
    ],
    1: [  # Tuesday
        {"league": "\U0001F1EA\U0001F1F8 La Liga", "time": "19:00", "home": "Real Madrid", "away": "Barcelona", "odds": "2.50", "tip": "Over 2.5 Goals", "vip": True}
    ],
    2: [  # Wednesday
        {"league": "\U0001F1EE\U0001F1F9 Serie A", "time": "20:45", "home": "Juventus", "away": "AC Milan", "odds": "1.95", "tip": "Juve Win", "vip": True}
    ],
    3: [],  # Thursday
    4: [],  # Friday
    5: [],  # Saturday
    6: [],  # Sunday
}


# 2) MINIMAL SQLITE LAYER (stdlib only)

def _db_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db(db_path: str) -> None:
    conn = _db_connect(db_path)
    cur = conn.cursor()

    # teams are optional (for normalization); keep names directly on fixtures for simplicity
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fixtures (
            fixture_id INTEGER PRIMARY KEY,
            league TEXT,
            season INTEGER,
            timestamp INTEGER,
            home_team TEXT,
            away_team TEXT,
            status TEXT,
            minute INTEGER,
            home_goals INTEGER,
            away_goals INTEGER,
            last_update TEXT
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fixture_id INTEGER,
            created_at TEXT,
            home_prob REAL,
            draw_prob REAL,
            away_prob REAL,
            label TEXT,
            confidence INTEGER,
            source TEXT,
            FOREIGN KEY (fixture_id) REFERENCES fixtures(fixture_id)
        )
        """
    )

    conn.commit()
    conn.close()


# 3) PREDICTION HEURISTIC

def _compute_prediction(home_goals: int, away_goals: int, minute: int | None) -> Tuple[Dict[str, float], str, int]:
    """
    Simple transparent heuristic that yields Home/Draw/Away probabilities.
    - Start balanced priors.
    - Shift mass by goal difference.
    - Increase certainty as minute advances.
    """
    h = 0.33
    d = 0.34
    a = 0.33

    diff = (home_goals or 0) - (away_goals or 0)
    m = max(0, min(90, minute or 0))

    # base shift per goal difference
    shift_per_goal = 0.20
    if diff > 0:
        h += shift_per_goal * diff
        a -= shift_per_goal * diff
    elif diff < 0:
        a += shift_per_goal * (-diff)
        h -= shift_per_goal * (-diff)

    # minute-based certainty scaling (0 at 0', +0.5 at 90')
    certainty = 0.5 * (m / 90.0)
    # Pull probabilities towards the current leader based on certainty
    if diff > 0:
        h += certainty * 0.2
        a -= certainty * 0.2
        d -= certainty * 0.05
    elif diff < 0:
        a += certainty * 0.2
        h -= certainty * 0.2
        d -= certainty * 0.05
    else:
        # if draw late in game, increase draw probability
        d += certainty * 0.15
        h -= certainty * 0.075
        a -= certainty * 0.075

    # Clamp and normalize
    h = max(0.0, h)
    d = max(0.0, d)
    a = max(0.0, a)
    s = h + d + a
    if s <= 0:
        h, d, a = 0.33, 0.34, 0.33
        s = 1.0
    h /= s
    d /= s
    a /= s

    probs = {"home": h, "draw": d, "away": a}
    label = max(probs, key=probs.get)
    confidence = int(round(probs[label] * 100))
    return probs, label.capitalize(), confidence


# 4) API-FOOTBALL CLIENT

def _api_headers() -> Dict[str, str]:
    key = os.getenv("API_FOOTBALL_KEY")
    host = os.getenv("API_FOOTBALL_HOST", "v3.football.api-sports.io")
    if not key:
        return {}
    # Works for direct subscription (x-apisports-key) and RapidAPI (X-RapidAPI-Key)
    return {
        "x-apisports-key": key,
        "X-RapidAPI-Key": key,  # harmless if not using RapidAPI
        "X-RapidAPI-Host": host,
    }


def _fetch_live_fixtures() -> Tuple[List[Dict[str, Any]], str | None]:
    """
    Returns (fixtures, error). If error is not None, fixtures may be empty.
    """
    if requests is None:
        return [], "Python 'requests' module not available. Install requests or vendor it."

    headers = _api_headers()
    if not headers:
        return [], (
            "API key not configured. Set environment variable API_FOOTBALL_KEY. "
            "Optional: API_FOOTBALL_HOST=v3.football.api-sports.io (direct) or api-football-v1.p.rapidapi.com (RapidAPI)."
        )

    host = os.getenv("API_FOOTBALL_HOST", "v3.football.api-sports.io")
    url = f"https://{host}/v3/fixtures?live=all"

    # Optional league filter to conserve quota
    leagues = os.getenv("LEAGUES")
    if leagues:
        url += f"&league={leagues}"

    try:
        resp = requests.get(url, headers=headers, timeout=20)
        if resp.status_code >= 400:
            return [], f"Upstream error {resp.status_code}: {resp.text[:200]}"
        data = resp.json()
        fixtures = data.get("response", []) or []
        return fixtures, None
    except Exception as e:  # pragma: no cover - network
        return [], str(e)


# 5) SYNC + STORE

def _upsert_fixture(conn: sqlite3.Connection, f: Dict[str, Any]) -> None:
    fx = f.get("fixture", {})
    lig = f.get("league", {})
    teams = f.get("teams", {})
    goals = f.get("goals", {})

    fixture_id = fx.get("id")
    league = lig.get("name")
    season = lig.get("season")
    ts = fx.get("timestamp")
    status = fx.get("status", {}).get("short")
    minute = fx.get("status", {}).get("elapsed") or 0
    home_team = teams.get("home", {}).get("name")
    away_team = teams.get("away", {}).get("name")
    home_goals = goals.get("home") or 0
    away_goals = goals.get("away") or 0

    conn.execute(
        """
        INSERT INTO fixtures (fixture_id, league, season, timestamp, home_team, away_team, status, minute, home_goals, away_goals, last_update)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(fixture_id) DO UPDATE SET
            league=excluded.league,
            season=excluded.season,
            timestamp=excluded.timestamp,
            home_team=excluded.home_team,
            away_team=excluded.away_team,
            status=excluded.status,
            minute=excluded.minute,
            home_goals=excluded.home_goals,
            away_goals=excluded.away_goals,
            last_update=excluded.last_update
        """,
        (
            fixture_id,
            league,
            season,
            ts,
            home_team,
            away_team,
            status,
            minute,
            home_goals,
            away_goals,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _store_prediction(conn: sqlite3.Connection, fixture_id: int, probs: Dict[str, float], label: str, confidence: int) -> None:
    conn.execute(
        """
        INSERT INTO predictions (fixture_id, created_at, home_prob, draw_prob, away_prob, label, confidence, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fixture_id,
            datetime.now(timezone.utc).isoformat(),
            float(probs["home"]),
            float(probs["draw"]),
            float(probs["away"]),
            label,
            int(confidence),
            "heuristic:v1",
        ),
    )


def _sync_live_into_db(db_path: str) -> Tuple[List[Dict[str, Any]], str | None]:
    fixtures, err = _fetch_live_fixtures()
    if err:
        return [], err

    conn = _db_connect(db_path)
    try:
        for f in fixtures:
            _upsert_fixture(conn, f)
            fx = f.get("fixture", {})
            goals = f.get("goals", {})
            minute = fx.get("status", {}).get("elapsed") or 0
            probs, label, conf = _compute_prediction(goals.get("home") or 0, goals.get("away") or 0, minute)
            _store_prediction(conn, fx.get("id"), probs, label, conf)
        conn.commit()
    finally:
        conn.close()

    return fixtures, None


# 6) FLASK APP FACTORY

def create_app() -> Flask:
    """Application factory for testability. Adds JSON endpoints for live tips."""
    app = Flask(__name__)

    # Database setup (SQLite file next to this module)
    app.config["DB_PATH"] = os.path.join(os.path.dirname(__file__), "betworld.db")
    _init_db(app.config["DB_PATH"])  # idempotent

    # ------------------ EXISTING HTML ROUTES (unchanged) ------------------
    @app.route('/')
    def index():
        return render_template('index.html')

    @app.route('/about_us')
    def about_us():
        return render_template('about_us.html')

    @app.route('/tips')
    @app.route('/tips/<int:day_index>')
    def tips(day_index: int | None = None):
        # --- PYTHON DATE LOGIC ---
        today = datetime.now()
        today_idx = today.weekday()  # 0=Mon, 6=Sun

        if day_index is None:
            day_index = today_idx

        # Generate the 7 Day Buttons
        days_data = []
        labels = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

        for i in range(7):
            # Calculate date for each button relative to today
            diff = i - today_idx
            btn_date = today + timedelta(days=diff)

            days_data.append({
                "index": i,
                "label": labels[i],
                "date_str": btn_date.strftime("%b %d"),  # e.g. "Jan 21"
                "is_today": (i == today_idx),
                "is_active": (i == day_index)
            })

        # Get matches for the selected day
        matches = WEEKLY_MATCHES.get(day_index, []) if day_index in WEEKLY_MATCHES else []

        # Display Date Header
        selected_date_obj = today + timedelta(days=(day_index - today_idx))
        display_date = selected_date_obj.strftime("%A, %B %d")

        return render_template('tips.html', matches=matches, days=days_data, display_date=display_date)

    # ------------------ NEW JSON API ENDPOINTS ------------------

    @app.post('/api/fetch/live')
    def fetch_live():  # pragma: no cover - hits network in real use
        fixtures, err = _sync_live_into_db(app.config["DB_PATH"]) if request.method == 'POST' else ([], None)
        if err:
            return jsonify({"ok": False, "error": err}), 503
        return jsonify({"ok": True, "count": len(fixtures)})

    @app.get('/api/tips/live')
    def api_live_tips():  # pragma: no cover - hits network in real use
        fixtures, err = _sync_live_into_db(app.config["DB_PATH"])  # fetch fresh and store
        if err:
            # Provide a structured error to the frontend
            return jsonify({"ok": False, "error": err, "tips": []}), 503

        tips: List[Dict[str, Any]] = []
        for f in fixtures:
            fx = f.get("fixture", {})
            lig = f.get("league", {})
            t = f.get("teams", {})
            goals = f.get("goals", {})
            minute = fx.get("status", {}).get("elapsed") or 0
            probs, label, conf = _compute_prediction(goals.get("home") or 0, goals.get("away") or 0, minute)

            # Convert timestamp to readable local time (UTC as fallback)
            ts = fx.get("timestamp")
            if ts:
                dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
                time_str = dt.strftime("%H:%M UTC")
            else:
                time_str = fx.get("date", "-")

            tips.append({
                "fixture_id": fx.get("id"),
                "league": lig.get("name"),
                "time": time_str,
                "status": fx.get("status", {}).get("short"),
                "minute": minute,
                "home": t.get("home", {}).get("name"),
                "away": t.get("away", {}).get("name"),
                "home_goals": goals.get("home") or 0,
                "away_goals": goals.get("away") or 0,
                "probs": probs,
                "label": label,  # Home / Draw / Away
                "confidence": conf,
            })

        return jsonify({"ok": True, "tips": tips})

    @app.get('/api/fixtures/<int:fixture_id>/prediction')
    def latest_prediction(fixture_id: int):
        conn = _db_connect(app.config["DB_PATH"])
        try:
            row = conn.execute(
                """
                SELECT * FROM predictions WHERE fixture_id=? ORDER BY created_at DESC LIMIT 1
                """,
                (fixture_id,),
            ).fetchone()
            if not row:
                return jsonify({"ok": False, "error": "No prediction found"}), 404
            return jsonify({
                "ok": True,
                "fixture_id": fixture_id,
                "created_at": row["created_at"],
                "home_prob": row["home_prob"],
                "draw_prob": row["draw_prob"],
                "away_prob": row["away_prob"],
                "label": row["label"],
                "confidence": row["confidence"],
            })
        finally:
            conn.close()

    # Basic login page route to avoid broken links in templates
    @app.route('/login')
    def login():
        return render_template('login.html')

    return app


# Default application instance for running and simple importing
app = create_app()


if __name__ == '__main__':  # pragma: no cover
    # How to run:
    #   set API_FOOTBALL_KEY=your_key
    #   set API_FOOTBALL_HOST=v3.football.api-sports.io   (optional)
    #   python betworld/app.py
    app.run(debug=True)
