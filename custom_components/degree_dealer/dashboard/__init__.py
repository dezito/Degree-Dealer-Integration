"""Generated sidebar dashboard: a short overview, the settings in groups, and the analysis behind them.

The overview and the settings are in plain words (the texts easy_*); the tables, the detailed graphs, the rooms and
the full explanations (help_*) are on the analysis page.

It uses Degree Dealer's own cards (frontend/degree-dealer-cards.js, served by cards.py):
headings, markdown, status rows and charts in the style of the sister projects.

The dashboard is built from the entry's options (rooms, plant sensors) and the texts in
texts/<language>.json (Home Assistant's language, English as fallback). It is served as a
Lovelace dashboard that can be edited in the UI: once the user saves it, the saved copy is
shown instead of the generated one until it is deleted in the raw configuration editor.
"""
from .charts import _house_chart
from .views import (
    ADVICE,
    HEALTH,
    HISTORY,
    MODEL,
    MOULD,
    NIGHTS,
    OUTLOOK_REASONS,
    REASONS,
    RETURN,
    ROOM,
    SETBACK,
    SETTINGS_ENTITIES,
    SUGGESTIONS,
    build_dashboard,
    _fill,
    _suggestion_texts,
)
from .setup import (
    LANGUAGES,
    SENSOR_KEYS,
    TEXTS_DIR,
    DegreeDealerDashboard,
    async_remove_dashboard,
    async_reset_dashboard,
    async_setup_dashboard,
    dashboard_language,
    dashboard_url,
    load_texts,
)

__all__ = [
    "ADVICE",
    "HEALTH",
    "HISTORY",
    "LANGUAGES",
    "MODEL",
    "MOULD",
    "NIGHTS",
    "OUTLOOK_REASONS",
    "REASONS",
    "RETURN",
    "ROOM",
    "SENSOR_KEYS",
    "SETBACK",
    "SETTINGS_ENTITIES",
    "SUGGESTIONS",
    "TEXTS_DIR",
    "DegreeDealerDashboard",
    "async_remove_dashboard",
    "async_reset_dashboard",
    "async_setup_dashboard",
    "build_dashboard",
    "dashboard_language",
    "dashboard_url",
    "_fill",
    "_house_chart",
    "load_texts",
    "_suggestion_texts",
]
