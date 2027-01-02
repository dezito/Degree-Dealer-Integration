# JavaScript tests of the dashboard cards

Each `*_test.js` loads the integration's cards file (`custom_components/degree_dealer/frontend/degree-dealer-cards.js`) in a stubbed DOM (no browser) and checks what the cards render. The tests get the card file and `cards.json` as arguments: `node <test> <card file> <cards.json>`. `html_text.js` is the shared helper that turns rendered HTML into text for a test's output.

`cards.json` is a fixture: the chart cards the generated dashboard writes (the house over four days, the heat per day of 30 days, a room over 72 hours), written by `gen_cards.py` from `dashboard.build_dashboard` with the demo entities of `smoke_test.js`. After changing a chart in `dashboard/charts.py`, run `python tests/frontend/gen_cards.py` from the repository root with the test venv's Python; `tests/test_dashboard.py` fails while the fixture is out of date. The card file's `DD_HOUSE`, `DD_ROOM` and `DD_ENERGY` are the debug tab's demo charts, not the fixture.

## Running

pytest runs every script with Node (`tests/test_frontend_js.py`; set `CARDS_JS_RUNTIME` to a Node or Electron executable when Node is not installed). On Windows without Node:

```powershell
.\run_tests.ps1                # all tests
.\run_tests.ps1 smoke status   # only tests whose name contains one of the words
.\run_tests.ps1 -ShowOutput    # also print each test's output
```

The script uses `node` when it is installed. Otherwise it runs VS Code's Electron as Node (`ELECTRON_RUN_AS_NODE=1`). A test fails on a non-zero exit code or a failure marker in its output (`FAIL`, `PROBLEMS`, `THROW`, `Error:`, …).

## What each test covers

| Test | Covers |
|---|---|
| `load_test.js` | Every element is defined with the `degree-dealer-` prefix (and no calendar); the card picker's entries; the helper object has the four chart presets; the card picker's suggestion is only for this integration's sensors; the debug tab shows the hint when its switch is off and the demo when on; the heading card's two styles; the markdown card with and without Home Assistant's card helpers |
| `smoke_test.js` | The dashboard's chart cards render with made-up states and history (in Home Assistant's compressed history format) (no NaN, undefined or failed series); a chart without `preset:` draws its series; a config without series is refused |
| `status_test.js` | Status card: plain sensor rows with no battery gauge; tonight's night setback and the supply advice in English and Danish; the return limit advice (its own label, for `return_limit_advice`); learning ("what is missing": the real keys in plain words, an unknown key as itself) and no-setback texts; a preview's note (fixed an hour before the night) and a test-mode note; a tile only for a sensor that the card shows as a row; the sensors are found by the entity registry (not by entity id), a sensor of another integration is not used, missing sensors and attributes give no tile and no error; `insights: false`; thermostats and window contacts; the demo entities |
| `preset_test.js` | The four chart presets (`house`, `heat_per_day`, `room`, `year_return`): each expands from the registry-found sensors and its options (a missing sensor is left out, a room needs its thermostat, a foreign sensor is refused); each renders as a chart; the visual editor lists the presets and their options; a thermostat's history is cached per entity for five minutes (one request for its series, none on a second regeneration, a new one after five minutes or for an earlier window) |
| `registry_swap_test.js` | Home Assistant frontends that replace `window.customElements` after the cards load: the elements are defined again in the new registry (for a minute at most) |

## Notes

- The insight tiles read the integration's sensors from `hass.entities` (platform `degree_dealer`, and the translation key or the unique id `<entry_id>_<key>`). Without a registry entry a sensor is not found; the demo entities are found by their id.
- Text tables are checked in `tests/test_frontend_cards.py` (every language, the same keys and placeholders).
