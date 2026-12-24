# Kriha Creator Search Automation

## Setup

From this directory, install the automation dependencies and Chromium:

```sh
python3 -m pip install -r requirements.txt
python3 -m playwright install chromium
```

## Search history and database

The runner stores search progress and attempt history in
`kriyah_search_progress.sqlite3`. Each generated combination is inserted as
`PENDING` before searching. Attempts transition through `IN_PROGRESS` to
`COMPLETED_WITH_RESULTS`, `COMPLETED_NO_RESULTS`, or `FAILED`. A retry creates
a new history record, leaving prior attempts and timestamps intact.

Creator profiles are stored separately in `creator_profiles`; all search
combinations and attempts are stored in `creator_search_history`.

The normal search run retains its existing two-search default and large-run
confirmation:

```sh
python3 main.py --mode search
```

Use `--rerun-mode` to choose among `skip` (default), `all`, `zero-results`, or
`failed`. Increase `--max-searches` for a larger run; runs above the existing
test limit still require `--confirm-large-run`.

The runner discovers platform options and includes each platform in the
combination sweep. If platform discovery has not been run, discover just that
filter without repeating location and niche discovery:

```sh
python3 main.py --mode platform-discovery
```

The verified combination filters are Country, State, City, Niche, Platform,
and Follower Range. Sub-niche selection is not exposed by the current Kriha UI.

## Manual location sweep

The manual-location workflow verifies the existing Country, State, and City
selection without selecting or resetting the location. It detects a visible
pending location update, prompts you to click the visible `Apply filters`
button when needed, and waits for the update to finish before validating the
applied Location control. Hidden or collapsed status text is not treated as an
active update. It discovers niches, the five follower presets, and platforms
from the live Creator Search controls and searches each individual platform ×
niche × follower-range combination. It resumes completed combinations from
`kriyah_search_progress.sqlite3`.

To process every discovered niche against Nano, Micro, Mid, Macro, and Mega:

```sh
python3 main.py --mode manual-location-search --all-manual-combinations --confirm-large-run
```

Log in manually, then select the country, state, and city in Kriha when
prompted. If a visible pending-update message appears, click its exact
`Apply filters` button and press Enter after the update finishes. Verification
reads the selected Country/State/City label from the applied Location control;
available options inside the open dropdown are not treated as selections.
Before accepting a result, the workflow also requires the current
creator-search request to match the selected location, individual platform,
niche, and follower preset, including nonempty state/city IDs when the request
provides them.

Search completion waits for the current matching creator request, any discovery
continuation requests, loading indicators, and the terminal result state to
settle. A visible offline banner is accepted as stale only when `navigator.onLine`
is true and the current matching request and stable result state independently
succeed. A genuinely offline or ambiguous search remains failed/pending and is
never added to the zero-result CSV.

The result wait defaults to 120 seconds and can be configured from 5 to 900
seconds with `KRIYAH_SEARCH_TIMEOUT_SECONDS`. Completed UI results must remain
stable for six seconds after relevant network activity stops. Failed attempts
are retried on resume up to three total attempts; failed searches are never
marked completed.

The workflow stops if it cannot verify the applied location, discover all
options, or verify each applied filter and completed result. Failed searches
are recorded in SQLite and receive local screenshot/JSON diagnostics; only
verified zero-creator results are appended to the CSV.

`no_creator_combinations.csv` uses the columns `Country`, `State`, `City`,
`Niche`, `Follower Range`, and `Search Date`. Existing supported CSV schemas
are migrated without dropping their records; duplicate combinations are not
appended again.

## Dashboard and exports

Run the local read-only dashboard after a search:

```sh
python3 main.py --mode dashboard
```

It binds to `127.0.0.1:8765` by default. Use `--dashboard-database PATH` to
view a location-specific database. The dashboard's main report contains only
the latest verified zero-result combination for each search; successful
combinations are excluded. Failed searches appear in a separate `SEARCH FAILED`
table. CSV and Excel exports contain zero-result rows only, with the columns
`CITY`, `NICHE`, `FOLLOWERS RANGE`, and `CREATORS NOT FOUND`.

