import re
from datetime import datetime, timedelta

import pytest
from flask import template_rendered

from betworld.app import create_app, WEEKLY_MATCHES


@pytest.fixture()
def app():
    app = create_app()
    app.config.update({
        "TESTING": True,
    })
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


class TemplateCapture:
    def __init__(self):
        self.recorded = []

    def __call__(self, sender, template, context, **extra):  # pragma: no cover - glue
        self.recorded.append((template, context))


@pytest.fixture()
def captured_templates(app):
    cap = TemplateCapture()
    template_rendered.connect(cap, app)
    try:
        yield cap
    finally:
        template_rendered.disconnect(cap, app)


def _compute_expected_display_date(target_idx: int, today: datetime) -> str:
    today_idx = today.weekday()
    selected_date_obj = today + timedelta(days=(target_idx - today_idx))
    return selected_date_obj.strftime("%A, %B %d")


# 1. Should render index.html on GET /

def test_index_renders_index_template(client, captured_templates):
    resp = client.get("/")
    assert resp.status_code == 200
    assert captured_templates.recorded, "No template was rendered"
    tpl, ctx = captured_templates.recorded[-1]
    assert tpl.name == "index.html"


# 2. Should render about_us.html on GET /about_us

def test_about_us_renders_template(client, captured_templates):
    resp = client.get("/about_us")
    assert resp.status_code == 200
    assert captured_templates.recorded, "No template was rendered"
    tpl, ctx = captured_templates.recorded[-1]
    assert tpl.name == "about_us.html"


# 3. Should render tips for today when no day_index is provided and mark the correct buttons

def test_tips_default_today_logic(client, captured_templates):
    resp = client.get("/tips")
    assert resp.status_code == 200

    tpl, ctx = captured_templates.recorded[-1]
    assert tpl.name == "tips.html"

    days = ctx["days"]
    assert isinstance(days, list) and len(days) == 7

    # Exactly one is_today and one is_active, and they are the same index
    today_flags = [d["is_today"] for d in days]
    active_flags = [d["is_active"] for d in days]

    assert sum(1 for f in today_flags if f) == 1
    assert sum(1 for f in active_flags if f) == 1

    today_idx = today_flags.index(True)
    active_idx = active_flags.index(True)
    assert today_idx == active_idx

    # Display date must match today's date representation used by the view
    expected_display = _compute_expected_display_date(today_idx, datetime.now())
    assert ctx["display_date"] == expected_display

    # Matches should correspond to the computed index
    assert ctx["matches"] == WEEKLY_MATCHES.get(today_idx, [])


# 4. Should render tips for a specific day index and compute display date relative to today

def test_tips_for_specific_day(client, captured_templates):
    # Pick a concrete index regardless of today's weekday
    target_idx = 3  # Thursday
    resp = client.get(f"/tips/{target_idx}")
    assert resp.status_code == 200

    tpl, ctx = captured_templates.recorded[-1]
    assert tpl.name == "tips.html"

    days = ctx["days"]
    assert days[target_idx]["is_active"] is True

    expected_display = _compute_expected_display_date(target_idx, datetime.now())
    assert ctx["display_date"] == expected_display

    assert ctx["matches"] == WEEKLY_MATCHES.get(target_idx, [])


# 5. Should handle out-of-range day index by returning empty matches but still render successfully

def test_tips_out_of_range_index_returns_empty_matches(client, captured_templates):
    target_idx = 99
    resp = client.get(f"/tips/{target_idx}")
    assert resp.status_code == 200

    tpl, ctx = captured_templates.recorded[-1]
    assert tpl.name == "tips.html"

    assert ctx["matches"] == []

    # Days data should still be seven buttons with one 'is_today' marked
    days = ctx["days"]
    assert isinstance(days, list) and len(days) == 7
    assert sum(1 for d in days if d["is_today"]) == 1


# 6. Should format day buttons with correct labels and date string like 'Jan 01'

def test_day_buttons_have_expected_format(client, captured_templates):
    resp = client.get("/tips")
    assert resp.status_code == 200

    tpl, ctx = captured_templates.recorded[-1]
    days = ctx["days"]

    expected_labels = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
    assert [d["label"] for d in days] == expected_labels

    # Ensure the date strings look like 'Jan 01'
    for d in days:
        assert re.match(r"^[A-Z][a-z]{2} \d{2}$", d["date_str"]) is not None


# 7. Known VIP tips are flagged in sample data for days with entries

def test_vip_flags_exist_in_sample_matches():
    # Only check days with data in WEEKLY_MATCHES
    for day_idx, matches in WEEKLY_MATCHES.items():
        for m in matches:
            assert "vip" in m
