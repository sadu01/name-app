import csv
import json
import logging
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit


logger = logging.getLogger(__name__)

HISTORY_COLUMNS = (
    "search_id",
    "combination_id",
    "attempt_number",
    "country",
    "state",
    "city",
    "platform",
    "niche",
    "sub_niche",
    "follower_preset",
    "min_followers",
    "max_followers",
    "total_creators_found",
    "search_status",
    "search_date",
    "last_updated",
    "error_message",
)

EXPORT_COLUMNS = (
    "CITY",
    "NICHE",
    "FOLLOWERS RANGE",
    "CREATORS NOT FOUND",
)

CHECKPOINT_STATUS = {
    "pending": "PENDING",
    "running": "IN_PROGRESS",
    "no_match": "COMPLETED_NO_RESULTS",
    "creators_found": "COMPLETED_WITH_RESULTS",
    "error": "FAILED",
}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _history_values(combination: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        combination["combination_id"],
        combination["country"],
        combination["state"],
        combination["city"],
        combination.get("platform"),
        combination.get("niche"),
        combination.get("sub_niche"),
        combination["follower_preset"],
        combination["min_followers"],
        combination["max_followers"],
    )


def ensure_search_storage(
    connection: sqlite3.Connection,
    combinations: Iterable[Dict[str, Any]],
) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS creator_search_history (
            search_id TEXT PRIMARY KEY,
            combination_id TEXT NOT NULL,
            attempt_number INTEGER NOT NULL,
            country TEXT NOT NULL,
            state TEXT NOT NULL,
            city TEXT NOT NULL,
            platform TEXT,
            niche TEXT NOT NULL,
            sub_niche TEXT,
            follower_preset TEXT NOT NULL,
            min_followers INTEGER NOT NULL,
            max_followers INTEGER,
            total_creators_found INTEGER,
            search_status TEXT NOT NULL CHECK (
                search_status IN (
                    'COMPLETED_WITH_RESULTS', 'COMPLETED_NO_RESULTS',
                    'FAILED', 'PENDING', 'IN_PROGRESS', 'RETRY_PENDING'
                )
            ),
            search_date TEXT,
            last_updated TEXT NOT NULL,
            error_message TEXT,
            UNIQUE (combination_id, attempt_number)
        )"""
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS
           idx_creator_search_history_combination_attempt
           ON creator_search_history (combination_id, attempt_number DESC)"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS creator_profiles (
            profile_id TEXT PRIMARY KEY,
            search_id TEXT NOT NULL REFERENCES creator_search_history(search_id),
            platform TEXT,
            handle TEXT,
            display_name TEXT,
            profile_url TEXT,
            follower_count INTEGER,
            profile_data_json TEXT NOT NULL,
            discovered_at TEXT NOT NULL
        )"""
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_creator_profiles_search_id "
        "ON creator_profiles (search_id)"
    )

    now = _now_utc_iso()
    with connection:
        for combination in combinations:
            values = _history_values(combination)
            row = connection.execute(
                """SELECT status, attempt_count, last_attempt, completion_time,
                          error_message, search_evidence_json
                   FROM search_combinations WHERE combination_id = ?""",
                (combination["combination_id"],),
            ).fetchone()
            if row is None:
                raise RuntimeError("Search combination is missing from checkpoint.")
            existing = connection.execute(
                """SELECT 1 FROM creator_search_history
                   WHERE combination_id = ? LIMIT 1""",
                (combination["combination_id"],),
            ).fetchone()
            if existing is None:
                attempt_number = max(int(row["attempt_count"]), 0)
                search_status = CHECKPOINT_STATUS[row["status"]]
                evidence = (
                    json.loads(row["search_evidence_json"])
                    if row["search_evidence_json"]
                    else {}
                )
                creator_count = (
                    evidence.get("creator_count")
                    if search_status == "COMPLETED_WITH_RESULTS"
                    else 0
                    if search_status == "COMPLETED_NO_RESULTS"
                    else None
                )
                connection.execute(
                    """INSERT INTO creator_search_history (
                        search_id, combination_id, attempt_number, country, state,
                        city, platform, niche, sub_niche, follower_preset,
                        min_followers, max_followers, total_creators_found,
                        search_status, search_date, last_updated, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()),
                        values[0],
                        attempt_number,
                        *values[1:],
                        creator_count,
                        search_status,
                        row["last_attempt"],
                        row["completion_time"] or row["last_attempt"] or now,
                        row["error_message"],
                    ),
                )
            elif row["status"] == "error":
                connection.execute(
                    """UPDATE creator_search_history
                       SET search_status = 'FAILED',
                           error_message = ?,
                           last_updated = ?
                       WHERE combination_id = ?
                         AND attempt_number = (
                             SELECT MAX(attempt_number)
                             FROM creator_search_history
                             WHERE combination_id = ?
                         )
                         AND search_status = 'IN_PROGRESS'""",
                    (
                        row["error_message"],
                        now,
                        combination["combination_id"],
                        combination["combination_id"],
                    ),
                )


def begin_history_attempt(
    connection: sqlite3.Connection,
    combination: Dict[str, Any],
    attempt_number: int,
    started_at: str,
) -> None:
    values = _history_values(combination)
    if attempt_number == 1:
        cursor = connection.execute(
            """UPDATE creator_search_history
               SET attempt_number = 1, search_status = 'IN_PROGRESS',
                   search_date = ?, last_updated = ?, error_message = NULL,
                   total_creators_found = NULL
               WHERE combination_id = ? AND attempt_number = 0
                 AND search_status = 'PENDING'""",
            (
                started_at,
                started_at,
                combination["combination_id"],
            ),
        )
        if cursor.rowcount == 1:
            return
    connection.execute(
        """INSERT INTO creator_search_history (
            search_id, combination_id, attempt_number, country, state, city,
            platform, niche, sub_niche, follower_preset, min_followers,
            max_followers, search_status, search_date, last_updated
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'IN_PROGRESS', ?, ?)""",
        (
            str(uuid.uuid4()),
            values[0],
            attempt_number,
            *values[1:],
            started_at,
            started_at,
        ),
    )


def finish_history_attempt(
    connection: sqlite3.Connection,
    combination_id: str,
    attempt_number: int,
    checkpoint_status: str,
    error_message: Optional[str],
    evidence: Optional[Dict[str, Any]],
    completed_at: str,
) -> str:
    if checkpoint_status not in CHECKPOINT_STATUS:
        raise ValueError(f"Unknown checkpoint status: {checkpoint_status}")
    search_status = CHECKPOINT_STATUS[checkpoint_status]
    creator_count: Optional[int] = None
    if search_status == "COMPLETED_NO_RESULTS":
        creator_count = 0
    elif search_status == "COMPLETED_WITH_RESULTS":
        candidate = evidence.get("creator_count") if evidence else None
        if not isinstance(candidate, int) or isinstance(candidate, bool) or candidate <= 0:
            raise ValueError("Completed creator search is missing a verified count.")
        creator_count = candidate

    row = connection.execute(
        """SELECT search_id FROM creator_search_history
           WHERE combination_id = ? AND attempt_number = ?
             AND search_status = 'IN_PROGRESS'""",
        (combination_id, attempt_number),
    ).fetchone()
    if row is None:
        raise RuntimeError("Could not find the in-progress search history record.")
    connection.execute(
        """UPDATE creator_search_history
           SET search_status = ?, total_creators_found = ?,
               error_message = ?, last_updated = ?
           WHERE search_id = ?""",
        (
            search_status,
            creator_count,
            error_message,
            completed_at,
            row["search_id"],
        ),
    )
    if search_status == "COMPLETED_WITH_RESULTS" and evidence:
        for profile in evidence.get("creator_profiles", []):
            if not isinstance(profile, dict):
                continue
            profile_data = profile.get("profile_data")
            if not isinstance(profile_data, dict):
                continue
            profile_key = profile.get("profile_key")
            if not isinstance(profile_key, str) or not profile_key:
                continue
            connection.execute(
                """INSERT OR IGNORE INTO creator_profiles (
                    profile_id, search_id, platform, handle, display_name,
                    profile_url, follower_count, profile_data_json, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"{row['search_id']}:{profile_key}",
                    row["search_id"],
                    profile.get("platform"),
                    profile.get("handle"),
                    profile.get("display_name"),
                    profile.get("profile_url"),
                    profile.get("follower_count"),
                    json.dumps(profile_data, ensure_ascii=False, separators=(",", ":")),
                    completed_at,
                ),
            )
    return str(row["search_id"])


def _latest_history_cte() -> str:
    return """WITH latest AS (
        SELECT history.*
        FROM creator_search_history AS history
        WHERE history.attempt_number = (
            SELECT MAX(previous.attempt_number)
            FROM creator_search_history AS previous
            WHERE previous.combination_id = history.combination_id
        )
    )"""


def _dashboard_filter_options(connection: sqlite3.Connection) -> Dict[str, List[str]]:
    options: Dict[str, List[str]] = {}
    for field in (
        "country",
        "state",
        "city",
        "platform",
        "niche",
        "sub_niche",
        "follower_preset",
    ):
        rows = connection.execute(
            _latest_history_cte()
            + f""" SELECT DISTINCT {field} AS value
                FROM latest
            WHERE search_status IN ('COMPLETED_NO_RESULTS', 'FAILED')
                  AND {field} IS NOT NULL AND {field} != ''
                ORDER BY {field} COLLATE NOCASE"""
        ).fetchall()
        options[field] = [row["value"] for row in rows]
    return options


def dashboard_summary(connection: sqlite3.Connection) -> Dict[str, Any]:
    row = connection.execute(
        _latest_history_cte()
        + """ SELECT
            COUNT(*) AS total,
            SUM(search_status = 'COMPLETED_WITH_RESULTS') AS with_results,
            SUM(search_status = 'COMPLETED_NO_RESULTS') AS no_results,
            SUM(search_status = 'FAILED') AS failed,
            SUM(search_status IN (
                'PENDING', 'IN_PROGRESS', 'RETRY_PENDING', 'FAILED'
            ))
                AS remaining,
            COALESCE(SUM(total_creators_found), 0) AS creators,
            SUM(search_status = 'IN_PROGRESS') AS in_progress
        FROM latest"""
    ).fetchone()
    current = connection.execute(
        _latest_history_cte()
        + """ SELECT city, niche, follower_preset, platform, sub_niche
            FROM latest WHERE search_status = 'IN_PROGRESS'
            ORDER BY search_date DESC LIMIT 1"""
    ).fetchone()
    return {
        "total_search_combinations": row["total"] or 0,
        "successful_searches": row["with_results"] or 0,
        "zero_result_searches": row["no_results"] or 0,
        "failed_searches": row["failed"] or 0,
        "remaining_searches": row["remaining"] or 0,
        "total_creators_discovered": row["creators"] or 0,
        "current_search": dict(current) if current else None,
        "filter_options": _dashboard_filter_options(connection),
    }


def _history_filters(query: Dict[str, List[str]]) -> Tuple[str, List[str]]:
    conditions: List[str] = []
    values: List[str] = []
    for field in (
        "country",
        "state",
        "city",
        "platform",
        "niche",
        "sub_niche",
        "follower_preset",
    ):
        candidate = query.get(field, [""])[0].strip()
        if candidate:
            conditions.append(f"{field} = ?")
            values.append(candidate)
    search_date = query.get("search_date", [""])[0].strip()
    if search_date:
        conditions.append("date(search_date) = date(?)")
        values.append(search_date)
    return (
        " WHERE " + " AND ".join(conditions) if conditions else "",
        values,
    )


def search_history(
    connection: sqlite3.Connection,
    query: Dict[str, List[str]],
    *,
    limit: Optional[int] = 1000,
) -> List[Dict[str, Any]]:
    where, values = _history_filters(query)
    sql = (
        _latest_history_cte()
        + " SELECT * FROM latest WHERE search_status = 'COMPLETED_NO_RESULTS'"
    )
    if where:
        sql += " AND" + where[6:]
    sql += " ORDER BY search_date DESC, attempt_number DESC, search_id"
    if limit is not None:
        sql += " LIMIT ?"
        values.append(str(limit))
    rows = connection.execute(sql, values).fetchall()
    return [dict(row) for row in rows]


def failed_search_history(
    connection: sqlite3.Connection,
    query: Dict[str, List[str]],
    *,
    limit: Optional[int] = 1000,
) -> List[Dict[str, Any]]:
    where, values = _history_filters(query)
    sql = _latest_history_cte() + " SELECT * FROM latest WHERE search_status = 'FAILED'"
    if where:
        sql += " AND" + where[6:]
    sql += " ORDER BY search_date DESC, attempt_number DESC, search_id"
    if limit is not None:
        sql += " LIMIT ?"
        values.append(str(limit))
    return [dict(row) for row in connection.execute(sql, values).fetchall()]


def _format_follower_count(count: Optional[int]) -> str:
    if count is None:
        return ""
    if count >= 1_000_000:
        value = count / 1_000_000
        suffix = "M"
    elif count >= 1_000:
        value = count / 1_000
        suffix = "K"
    else:
        return str(count)
    return f"{value:g}{suffix}"


def _follower_range(record: Dict[str, Any]) -> str:
    minimum = record.get("min_followers")
    maximum = record.get("max_followers")
    lower = _format_follower_count(minimum)
    if maximum is None:
        return f"{lower}+"
    return f"{lower}–{_format_follower_count(maximum)}"


def _zero_result_report_row(record: Dict[str, Any]) -> Dict[str, str]:
    return {
        "CITY": str(record["city"]),
        "NICHE": str(record["niche"]),
        "FOLLOWERS RANGE": _follower_range(record),
        "CREATORS NOT FOUND": "YES",
    }


def _failed_report_row(record: Dict[str, Any]) -> Dict[str, str]:
    return {
        "CITY": str(record["city"]),
        "NICHE": str(record["niche"]),
        "FOLLOWERS RANGE": _follower_range(record),
        "STATUS": "SEARCH FAILED",
        "ERROR": str(record.get("error_message") or ""),
    }


def _spreadsheet_safe(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(connection: sqlite3.Connection) -> bytes:
    from io import StringIO

    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in search_history(connection, {}, limit=None):
        report_row = _zero_result_report_row(row)
        writer.writerow({
            key: _spreadsheet_safe(value)
            for key, value in report_row.items()
        })
    return output.getvalue().encode("utf-8-sig")


def export_xlsx(connection: sqlite3.Connection) -> bytes:
    from io import BytesIO

    try:
        from openpyxl import Workbook
    except ImportError as error:
        raise RuntimeError(
            "Excel export requires openpyxl. Install the automation dependencies."
        ) from error
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Creators Not Found"
    sheet.append(list(EXPORT_COLUMNS))
    for row in search_history(connection, {}, limit=None):
        report_row = _zero_result_report_row(row)
        sheet.append([
            _spreadsheet_safe(report_row.get(column))
            for column in EXPORT_COLUMNS
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _dashboard_page() -> bytes:
    html = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kriha Creators Not Found</title>
<style>
body{font:15px system-ui,sans-serif;margin:2rem;color:#17212b;background:#f4f6f8}
main{max-width:1400px;margin:auto}h1{margin-bottom:.3rem}.muted{color:#536273}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1rem;margin:1.5rem 0}
.card,section{background:white;border:1px solid #dfe5eb;border-radius:8px;padding:1rem}
.value{display:block;font-size:1.8rem;font-weight:650;margin-top:.4rem}
form{display:flex;flex-wrap:wrap;gap:.7rem;align-items:end}label{display:grid;gap:.25rem}
input,select,button{font:inherit;padding:.45rem;border:1px solid #b9c4cf;border-radius:5px;background:white}
button{cursor:pointer}a{margin-right:.5rem}table{border-collapse:collapse;width:100%;margin-top:1rem}
th,td{text-align:left;padding:.55rem;border-bottom:1px solid #e3e8ed;vertical-align:top}
th{position:sticky;top:0;background:#f6f8fa}.table-wrap{overflow:auto;max-height:65vh}
.failed{margin-top:1.5rem;border-color:#e3b2b2}.failed h2{color:#9e2525}
@media(max-width:600px){body{margin:1rem}th,td{padding:.35rem}}
</style></head><body><main>
<h1>Kriha Creators Not Found</h1><p class="muted">Verified zero-result combinations only. Failed searches are listed separately.</p>
<div class="cards" id="cards"></div>
<p class="muted" id="current-search">No search is currently running.</p>
<section><form id="filters">
<label>Country<select name="country"><option value="">All</option></select></label>
<label>State<select name="state"><option value="">All</option></select></label>
<label>City<select name="city"><option value="">All</option></select></label>
<label>Platform<select name="platform"><option value="">All</option></select></label>
<label>Niche<select name="niche"><option value="">All</option></select></label>
<label>Sub-niche<select name="sub_niche"><option value="">All</option></select></label>
<label>Follower range<select name="follower_preset"><option value="">All</option></select></label>
<label>Search date<input type="date" name="search_date"></label>
<button type="submit">Filter</button><button type="reset">Clear</button></form>
<p><a href="/export.csv">Export zero-result CSV</a><a href="/export.xlsx">Export zero-result Excel</a></p>
<div class="table-wrap"><table><thead><tr>
<th>CITY</th><th>NICHE</th><th>FOLLOWERS RANGE</th><th>CREATORS NOT FOUND</th></tr></thead>
<tbody id="history"></tbody></table></div></section>
<section class="failed"><h2>SEARCH FAILED</h2>
<div class="table-wrap"><table><thead><tr>
<th>CITY</th><th>NICHE</th><th>FOLLOWERS RANGE</th><th>STATUS</th><th>ERROR</th>
</tr></thead><tbody id="failures"></tbody></table></div></section></main>
<script>
const filters=document.querySelector("#filters"), body=document.querySelector("#history");
const failuresBody=document.querySelector("#failures");
const safe=value=>value==null?"":String(value);
async function load(){
 const params=new URLSearchParams(new FormData(filters));
 const [dashboard,history,failures]=await Promise.all([
  fetch("/api/dashboard").then(r=>r.json()),
  fetch("/api/history?"+params).then(r=>r.json()),
  fetch("/api/failed?"+params).then(r=>r.json())]);
 const metrics=[
  ["Total combinations",dashboard.total_search_combinations],
  ["Successful searches",dashboard.successful_searches],
  ["Zero results",dashboard.zero_result_searches],
  ["Failed",dashboard.failed_searches],
  ["Remaining",dashboard.remaining_searches],
  ["Creators discovered",dashboard.total_creators_discovered]];
 const cards=document.querySelector("#cards");cards.replaceChildren();
 for(const [label,value] of metrics){const card=document.createElement("div");card.className="card";
  card.append(document.createTextNode(label));const n=document.createElement("span");n.className="value";
  n.textContent=safe(value);card.append(n);cards.append(card);}
 const current=dashboard.current_search;
 document.querySelector("#current-search").textContent=current
  ? "Current search: "+[current.city,current.niche,current.follower_preset].filter(Boolean).join(" | ")
  : "No search is currently running.";
 for(const field of ["country","state","city","platform","niche","sub_niche","follower_preset"]){
  const select=filters.elements.namedItem(field), selected=select.value;
  select.replaceChildren(new Option("All",""));
  for(const value of dashboard.filter_options[field]||[])select.add(new Option(value,value));
  select.value=selected;}
 body.replaceChildren();
 for(const row of history){const tr=document.createElement("tr");
  const cells=[row.CITY,row.NICHE,row["FOLLOWERS RANGE"],row["CREATORS NOT FOUND"]];
  for(const value of cells){const td=document.createElement("td");td.textContent=safe(value);tr.append(td);}
  body.append(tr);}
 failuresBody.replaceChildren();
 for(const row of failures){const tr=document.createElement("tr");
  const cells=[row.CITY,row.NICHE,row["FOLLOWERS RANGE"],row.STATUS,row.ERROR];
  for(const value of cells){const td=document.createElement("td");td.textContent=safe(value);tr.append(td);}
  failuresBody.append(tr);}
}
filters.addEventListener("submit",event=>{event.preventDefault();load();});
filters.addEventListener("reset",()=>setTimeout(load,0));
load().catch(error=>{body.textContent="Could not load zero-result report: "+error.message;});
</script></body></html>"""
    return html.encode("utf-8")


def create_dashboard_server(
    database_path: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> HTTPServer:
    database_path = database_path.resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send(
            self,
            status: int,
            content_type: str,
            body: bytes,
            download_name: Optional[str] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if download_name:
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{download_name}"',
                )
            self.end_headers()
            self.wfile.write(body)

        def _connect(self) -> sqlite3.Connection:
            connection = sqlite3.connect(
                f"file:{database_path.as_posix()}?mode=ro",
                uri=True,
                timeout=5,
            )
            connection.row_factory = sqlite3.Row
            return connection

        def do_GET(self) -> None:
            path = urlsplit(self.path)
            if path.path == "/":
                self._send(200, "text/html; charset=utf-8", _dashboard_page())
                return
            try:
                with closing(self._connect()) as connection:
                    if path.path == "/api/dashboard":
                        payload = json.dumps(dashboard_summary(connection)).encode()
                        self._send(200, "application/json; charset=utf-8", payload)
                    elif path.path == "/api/history":
                        payload = json.dumps([
                            _zero_result_report_row(row)
                            for row in search_history(
                                connection,
                                parse_qs(path.query),
                            )
                        ]).encode()
                        self._send(200, "application/json; charset=utf-8", payload)
                    elif path.path == "/api/failed":
                        payload = json.dumps([
                            _failed_report_row(row)
                            for row in failed_search_history(
                                connection,
                                parse_qs(path.query),
                            )
                        ]).encode()
                        self._send(200, "application/json; charset=utf-8", payload)
                    elif path.path == "/export.csv":
                        self._send(
                            200,
                            "text/csv; charset=utf-8",
                            export_csv(connection),
                            "kriha_creators_not_found.csv",
                        )
                    elif path.path == "/export.xlsx":
                        self._send(
                            200,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            export_xlsx(connection),
                            "kriha_creators_not_found.xlsx",
                        )
                    else:
                        self._send(404, "text/plain; charset=utf-8", b"Not found")
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
                logger.exception("Could not serve creator search dashboard request")
                body = json.dumps({"detail": str(error)}).encode("utf-8")
                self._send(500, "application/json; charset=utf-8", body)

        def log_message(self, format_string: str, *args: Any) -> None:
            logger.info("Dashboard %s - %s", self.address_string(), format_string % args)

    if not database_path.is_file():
        raise FileNotFoundError(f"Search database does not exist: {database_path}")
    return HTTPServer((host, port), DashboardHandler)


def serve_dashboard(
    database_path: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    server = create_dashboard_server(database_path, host, port)
    print(f"Search dashboard: http://{host}:{server.server_port}")
    print("Press Ctrl+C to stop the dashboard.")
    try:
        server.serve_forever()
    finally:
        server.server_close()
