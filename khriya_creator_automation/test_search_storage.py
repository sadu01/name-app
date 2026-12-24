import csv
import io
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict
from urllib.request import urlopen

from main import (
    _begin_search_attempt,
    _build_search_combinations,
    _combination_id,
    _finish_search_attempt,
    _open_search_checkpoint,
)
from search_storage import (
    dashboard_summary,
    create_dashboard_server,
    failed_search_history,
    export_csv,
    export_xlsx,
    search_history,
)


def _discovery_data() -> list:
    return [
        {
            "country": "India",
            "discovery_status": "completed",
            "state_options": ["Telangana"],
            "completed_states": {
                "Telangana": {
                    "status": "completed",
                    "cities": ["Hyderabad"],
                    "city_count": 1,
                }
            },
        },
        {
            "status": "completed",
            "scrolling_completed": True,
            "niches": ["Beauty"],
        },
        {
            "status": "completed",
            "scrolling_completed": True,
            "presets": [{
                "name": "Nano",
                "min_followers": 0,
                "max_followers": 10_000,
                "max_is_open_ended": False,
                "evidence": {"option_text": "Nano 0–10K"},
            }],
        },
    ]


def _no_result_evidence() -> Dict[str, Any]:
    return {
        "search_completed": True,
        "filters_verified": True,
        "filter_summary_matches": True,
        "failed_search_requests": False,
        "offline_banner_visible": False,
        "terminal_kind": "no_match",
        "terminal_text": "No matches found",
    }


def _creator_evidence() -> Dict[str, Any]:
    return {
        "search_completed": True,
        "filters_verified": True,
        "filter_summary_matches": True,
        "failed_search_requests": False,
        "offline_banner_visible": False,
        "terminal_kind": "creators_found",
        "creator_count": 2,
        "terminal_text": "Showing 2 creators",
        "creator_profiles": [{
            "profile_key": "creator-one",
            "platform": "Instagram",
            "handle": "creator_one",
            "display_name": "Creator One",
            "profile_url": "https://example.test/creator_one",
            "follower_count": 1234,
            "profile_data": {"socialAccountId": "creator-one"},
        }],
    }


class CreatorSearchStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.combinations = _build_search_combinations(*_discovery_data())
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "search.sqlite3"
        self.connection = _open_search_checkpoint(
            self.database_path,
            self.combinations,
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.temp_dir.cleanup()

    def test_pending_zero_result_and_failed_searches_are_persisted_separately(self) -> None:
        pending = self.connection.execute(
            "SELECT search_status FROM creator_search_history"
        ).fetchall()
        self.assertEqual([row["search_status"] for row in pending], ["PENDING"])

        completed = _begin_search_attempt(
            self.connection,
            self.combinations[0]["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            completed["combination_id"],
            "no_match",
            None,
            _no_result_evidence(),
        )
        failed = _begin_search_attempt(
            self.connection,
            self.combinations[0]["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            failed["combination_id"],
            "error",
            "Temporary API failure",
            {"search_completed": False},
        )

        rows = self.connection.execute(
            """SELECT attempt_number, total_creators_found, search_status,
                      search_date, last_updated, error_message
               FROM creator_search_history
               ORDER BY attempt_number"""
        ).fetchall()
        self.assertEqual(
            [row["search_status"] for row in rows],
            ["COMPLETED_NO_RESULTS", "FAILED"],
        )
        self.assertEqual(rows[0]["total_creators_found"], 0)
        self.assertIsNone(rows[1]["total_creators_found"])
        self.assertIsNone(rows[0]["error_message"])
        self.assertEqual(rows[1]["error_message"], "Temporary API failure")
        self.assertTrue(rows[0]["search_date"])
        self.assertTrue(rows[0]["last_updated"])
        self.assertEqual(dashboard_summary(self.connection)["failed_searches"], 1)

        self.connection.close()
        self.connection = _open_search_checkpoint(
            self.database_path,
            self.combinations,
        )
        persisted_rows = self.connection.execute(
            """SELECT attempt_number, search_status
               FROM creator_search_history ORDER BY attempt_number"""
        ).fetchall()
        self.assertEqual(
            [(row["attempt_number"], row["search_status"]) for row in persisted_rows],
            [(1, "COMPLETED_NO_RESULTS"), (2, "FAILED")],
        )

    def test_creator_records_and_repeated_attempts_are_retained(self) -> None:
        first = _begin_search_attempt(
            self.connection,
            self.combinations[0]["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            first["combination_id"],
            "creators_found",
            None,
            _creator_evidence(),
        )
        second = _begin_search_attempt(
            self.connection,
            self.combinations[0]["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            second["combination_id"],
            "no_match",
            None,
            _no_result_evidence(),
        )

        history = self.connection.execute(
            """SELECT attempt_number, total_creators_found, search_status
               FROM creator_search_history ORDER BY attempt_number"""
        ).fetchall()
        self.assertEqual(
            [(row["attempt_number"], row["search_status"]) for row in history],
            [(1, "COMPLETED_WITH_RESULTS"), (2, "COMPLETED_NO_RESULTS")],
        )
        self.assertEqual(history[0]["total_creators_found"], 2)
        self.assertEqual(history[1]["total_creators_found"], 0)
        profiles = self.connection.execute(
            """SELECT platform, handle, display_name, profile_url,
                      follower_count, profile_data_json
               FROM creator_profiles"""
        ).fetchone()
        self.assertEqual(profiles["handle"], "creator_one")
        self.assertEqual(profiles["platform"], "Instagram")
        self.assertEqual(profiles["follower_count"], 1234)
        self.assertIn("socialAccountId", profiles["profile_data_json"])

        third = _begin_search_attempt(
            self.connection,
            second["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            third["combination_id"],
            "creators_found",
            None,
            _creator_evidence(),
        )
        self.assertEqual(search_history(self.connection, {}), [])
        self.assertEqual(
            export_csv(self.connection).decode("utf-8-sig").splitlines(),
            ["CITY,NICHE,FOLLOWERS RANGE,CREATORS NOT FOUND"],
        )

    def test_report_and_exports_contain_only_latest_zero_result_combinations(self) -> None:
        original = self.combinations[0]
        successful = dict(original)
        successful["niche"] = "Fitness"
        successful["combination_id"] = _combination_id(
            successful["country"],
            successful["state"],
            successful["city"],
            successful["niche"],
            successful["follower_preset"],
            successful["platform"],
        )
        failed = dict(original)
        failed["city"] = "Mumbai"
        failed["niche"] = "Food"
        failed["combination_id"] = _combination_id(
            failed["country"],
            failed["state"],
            failed["city"],
            failed["niche"],
            failed["follower_preset"],
            failed["platform"],
        )
        self.connection.close()
        self.combinations.extend([successful, failed])
        self.connection = _open_search_checkpoint(
            self.database_path,
            self.combinations,
        )
        for combination, status, evidence, error_message in (
            (original, "no_match", _no_result_evidence(), None),
            (successful, "creators_found", _creator_evidence(), None),
            (failed, "error", {"search_completed": False}, "API timeout"),
        ):
            attempt = _begin_search_attempt(
                self.connection,
                combination["combination_id"],
            )
            _finish_search_attempt(
                self.connection,
                attempt["combination_id"],
                status,
                error_message,
                evidence,
            )
        filtered = search_history(
            self.connection,
            {"city": ["Hyderabad"]},
        )
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["total_creators_found"], 0)
        self.assertEqual(
            [row["city"] for row in failed_search_history(self.connection, {})],
            ["Mumbai"],
        )
        summary = dashboard_summary(self.connection)
        self.assertEqual(summary["total_search_combinations"], 3)
        self.assertEqual(summary["zero_result_searches"], 1)
        self.assertEqual(
            summary["filter_options"]["niche"],
            ["Beauty", "Food"],
        )

        csv_rows = list(csv.DictReader(io.StringIO(
            export_csv(self.connection).decode("utf-8-sig")
        )))
        self.assertEqual(
            list(csv_rows[0]),
            ["CITY", "NICHE", "FOLLOWERS RANGE", "CREATORS NOT FOUND"],
        )
        self.assertEqual(
            csv_rows,
            [{
                "CITY": "Hyderabad",
                "NICHE": "Beauty",
                "FOLLOWERS RANGE": "0–10K",
                "CREATORS NOT FOUND": "YES",
            }],
        )
        workbook_bytes = export_xlsx(self.connection)
        from openpyxl import load_workbook

        workbook = load_workbook(io.BytesIO(workbook_bytes), read_only=True)
        sheet = workbook["Creators Not Found"]
        rows = list(sheet.values)
        self.assertEqual(rows[0], (
            "CITY",
            "NICHE",
            "FOLLOWERS RANGE",
            "CREATORS NOT FOUND",
        ))
        self.assertEqual(rows[1], ("Hyderabad", "Beauty", "0–10K", "YES"))
        workbook.close()

    def test_local_dashboard_serves_history_and_both_exports(self) -> None:
        attempt = _begin_search_attempt(
            self.connection,
            self.combinations[0]["combination_id"],
        )
        _finish_search_attempt(
            self.connection,
            attempt["combination_id"],
            "no_match",
            None,
            _no_result_evidence(),
        )
        server = create_dashboard_server(self.database_path, port=0)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}"
            with urlopen(f"{base_url}/") as response:
                self.assertEqual(response.status, 200)
                page = response.read()
                self.assertIn(b"Kriha Creators Not Found", page)
                self.assertIn(b"SEARCH FAILED", page)
            with urlopen(
                f"{base_url}/api/history?city=Hyderabad"
            ) as response:
                self.assertEqual(response.status, 200)
                result_rows = response.read()
                self.assertIn(b'"CREATORS NOT FOUND": "YES"', result_rows)
                self.assertNotIn(b"COMPLETED_WITH_RESULTS", result_rows)
            with urlopen(f"{base_url}/export.csv") as response:
                self.assertIn("attachment;", response.headers["Content-Disposition"])
                csv_content = response.read().decode("utf-8-sig")
                self.assertEqual(
                    csv_content.splitlines(),
                    [
                        "CITY,NICHE,FOLLOWERS RANGE,CREATORS NOT FOUND",
                        "Hyderabad,Beauty,0–10K,YES",
                    ],
                )
            retry = _begin_search_attempt(
                self.connection,
                self.combinations[0]["combination_id"],
            )
            _finish_search_attempt(
                self.connection,
                retry["combination_id"],
                "error",
                "API timeout",
                {"search_completed": False},
            )
            with urlopen(
                f"{base_url}/api/failed?city=Hyderabad"
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertIn(b'"STATUS": "SEARCH FAILED"', response.read())
            with urlopen(f"{base_url}/export.xlsx") as response:
                self.assertTrue(response.read().startswith(b"PK"))
        finally:
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
