"""Writes cards.json: the chart cards of the generated dashboard, with the smoke test's demo entities.

The JS smoke test renders them, so it tests the charts the dashboard really writes. Run it with the test venv's Python
from the repository root after changing the charts in dashboard.py (tests/test_dashboard.py checks it is current):

    python tests/frontend/gen_cards.py
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
CARDS = Path(__file__).with_name("cards.json")
DEMO = "sensor.degree_dealer_demo_"


def chart_cards() -> list[dict]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from custom_components.degree_dealer import dashboard as dd

    sensors = {key: f"{DEMO}{key}" for key in dd.SENSOR_KEYS}
    plant = {"supply": f"{DEMO}supply_temperature", "return": f"{DEMO}return_temperature", "outdoor": f"{DEMO}outdoor_temperature", "reference": None}
    rooms = [{"area_id": "stue", "name": "Stue", "climate_entity_ids": ["climate.degree_dealer_demo_room"], "valve_entity_ids": [f"{DEMO}valve"]}]
    config = dd.build_dashboard(dd.load_texts("da"), sensors, plant, rooms, "DKK", "supply")
    cards = [card for view in config["views"] for section in view.get("sections", []) for card in section["cards"]]
    return [{"src": f"dashboard {card['graph_span']}", "card": card} for card in cards if card["type"] == "custom:degree-dealer-chart-card"]


def text() -> str:
    return json.dumps(chart_cards(), ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    CARDS.write_text(text(), encoding="utf-8", newline="\n")
    print(f"wrote {CARDS}")
