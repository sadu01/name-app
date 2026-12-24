import csv
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, Mock, call, patch

from main import (
    CREATOR_SEARCH_URL,
    FOLLOWER_PRESETS_JSON_PATH,
    LOGIN_URL,
    NICHES_JSON_PATH,
    PLATFORMS_JSON_PATH,
    RESULTS_JSON_PATH,
    SearchAttemptError,
    SEARCH_CSV_COLUMNS,
    _begin_search_attempt,
    _build_search_combinations,
    _checkpoint_record,
    _checkpoint_run_candidates,
    _classify_search_outcome,
    _combination_id,
    _capture_search_terminal_markers,
    _finish_search_attempt,
    _apply_filter_popup,
    _build_manual_location_combinations,
    _execute_search_combination,
    _extract_creator_profile_records,
    _location_apply_filters_button,
    _location_values_match,
    _location_pending_filter_status,
    _pending_filter_status_if_visible,
    _confirm_manual_location_apply,
    _location_popup_trigger,
    _NetworkDiagnostics,
    _open_search_checkpoint,
    _identify_niche_popup,
    _capture_offline_diagnostic_snapshot,
    _parse_search_terminal_markers,
    _parse_applied_location_label,
    _rebuild_no_match_csv,
    _read_no_creator_csv_keys,
    _search_request_filter_match,
    _creator_search_response_text_evidence,
    _search_result_timeout_seconds,
    _is_creator_search_post_request,
    _is_creator_search_results_request,
    _select_india_and_check_state_search,
    _select_single_filter_option,
    _select_verified_button,
    _run_filter_verification_steps,
    _run_offline_diagnostics_entrypoint,
    _save_search_failure_diagnostics,
    _small_test_is_completed,
    _load_search_combinations,
    main as run_main,
)


class _FakeButton:
    def __init__(
        self,
        text: str,
        *,
        visible: bool = True,
        enabled: bool = True,
        aria_label: str = "",
        on_click: Any = None,
        attributes: Optional[Dict[str, str]] = None,
    ) -> None:
        self.text = text
        self.visible = visible
        self.enabled = enabled
        self.aria_label = aria_label
        self.on_click = on_click
        self.attributes = attributes or {}
        self.click_count = 0
        self.scroll_count = 0

    def inner_text(self) -> str:
        return self.text

    def get_attribute(self, name: str) -> str:
        if name in self.attributes:
            return self.attributes[name]
        return {
            "aria-label": self.aria_label,
            "class": "popup-action",
        }.get(name, "")

    def is_visible(self) -> bool:
        return self.visible

    def is_enabled(self) -> bool:
        return self.enabled

    def click(self) -> None:
        self.click_count += 1
        if self.on_click is not None:
            self.on_click()

    def scroll_into_view_if_needed(self) -> None:
        self.scroll_count += 1

    def evaluate(self, script: str) -> str:
        if "tagName" in script:
            return "button"
        return self.attributes.get("outerHTML", "<button></button>")


class _FakeButtonList:
    def __init__(self, buttons: List[_FakeButton]) -> None:
        self.buttons = buttons

    def count(self) -> int:
        return len(self.buttons)

    def nth(self, index: int) -> _FakeButton:
        return self.buttons[index]


class _FakeOptionsContainer:
    def __init__(self, buttons: List[_FakeButton]) -> None:
        self.button_list = _FakeButtonList(buttons)
        self.selector = ""

    def locator(self, selector: str) -> _FakeButtonList:
        self.selector = selector
        if selector != "button":
            raise AssertionError(f"Unexpected options child selector: {selector}")
        return self.button_list


class _FakeStatusRegion:
    def __init__(
        self,
        text: str,
        buttons: List[_FakeButton],
        *,
        visible: bool = True,
        pending_text_visible: Optional[bool] = None,
    ) -> None:
        self.text = text
        self.button_list = _FakeButtonList(buttons)
        self.visible = visible
        self.pending_text_visible = (
            visible if pending_text_visible is None else pending_text_visible
        )
        self.selector = ""
        self.waited_for = ""

    def locator(self, selector: str) -> _FakeButtonList:
        self.selector = selector
        if selector != "button":
            raise AssertionError(f"Unexpected status child selector: {selector}")
        return self.button_list

    def get_by_role(
        self,
        role: str,
        *,
        name: str,
        exact: bool,
    ) -> _FakeButtonList:
        if role != "button" or name != "Apply filters" or exact is not True:
            raise AssertionError("Unexpected accessible button locator.")
        matches = [
            button
            for button in self.button_list.buttons
            if (button.aria_label or " ".join(button.inner_text().split())) == name
        ]
        return _FakeButtonList(matches)

    def inner_text(self) -> str:
        return self.text

    def is_visible(self) -> bool:
        return self.visible

    def get_attribute(self, name: str) -> str:
        return {
            "role": "status",
            "class": "pending-filter-status",
        }.get(name, "")

    def evaluate(self, _script: str) -> bool:
        return self.pending_text_visible

    def wait_for(self, state: str, timeout: int) -> None:
        self.waited_for = state
        if state == "hidden" and self.visible:
            raise AssertionError("The fake pending status should be hidden.")


class _FakeStatusList:
    def __init__(self, statuses: List[_FakeStatusRegion]) -> None:
        self.statuses = statuses

    def filter(self, *, has_text: Any) -> "_FakeStatusList":
        return _FakeStatusList([
            status
            for status in self.statuses
            if has_text.search(status.inner_text())
        ])

    def count(self) -> int:
        return len(self.statuses)

    def nth(self, index: int) -> _FakeStatusRegion:
        return self.statuses[index]


class _FakeStatusPage:
    def __init__(self, statuses: List[_FakeStatusRegion]) -> None:
        self.statuses = _FakeStatusList(statuses)
        self.requested_roles: List[str] = []

    def get_by_role(self, role: str) -> _FakeStatusList:
        self.requested_roles.append(role)
        if role != "status":
            raise AssertionError(f"Unexpected page-wide role locator: {role}")
        return self.statuses


class _FakePopupRoot:
    def __init__(self, visible: bool = True) -> None:
        self.visible = visible
        self.waited_for = ""

    def is_visible(self) -> bool:
        return self.visible

    def wait_for(self, state: str, timeout: int) -> None:
        self.waited_for = state
        if state == "hidden" and self.visible:
            raise AssertionError("The fake popup should be hidden.")


class _FakeKeyboard:
    def __init__(self, popup: _FakePopupRoot) -> None:
        self.popup = popup
        self.pressed: List[str] = []

    def press(self, key: str) -> None:
        self.pressed.append(key)
        if key == "Escape":
            self.popup.visible = False


class _FakeApplyPage:
    def __init__(
        self,
        popup: _FakePopupRoot,
        status: _FakeStatusRegion,
    ) -> None:
        self.keyboard = _FakeKeyboard(popup)
        self.status = status
        self.waited_for_message = ""

    def wait_for_function(
        self,
        _expression: str,
        *,
        arg: str,
        timeout: int,
    ) -> None:
        self.waited_for_message = arg
        normalized_text = " ".join(self.status.inner_text().split())
        if (
            self.status.is_visible() and
            arg in normalized_text
        ):
            raise AssertionError("The fake pending message should be cleared.")


class _FakeStateSearchInput:
    def evaluate(self, _script: str) -> Dict[str, Any]:
        return {
            "type": "text",
            "placeholder": "Search state…",
            "aria_label": "",
            "value": "",
            "visible": True,
            "outer_html": '<input placeholder="Search state…">',
        }


class _FakeStateSection:
    def __init__(self) -> None:
        self.html_read_count = 0
        self.inputs = _FakeButtonList([_FakeStateSearchInput()])

    def evaluate(self, _script: str) -> str:
        self.html_read_count += 1
        return f"state-section-{self.html_read_count}"

    def locator(self, selector: str) -> _FakeButtonList:
        if selector != "input":
            raise AssertionError(f"Unexpected state-section selector: {selector}")
        return self.inputs


class _FakeParagraph:
    def __init__(self, parent: _FakeStateSection) -> None:
        self.parent = parent

    def locator(self, selector: str) -> _FakeStateSection:
        if selector != "xpath=..":
            raise AssertionError(f"Unexpected paragraph parent selector: {selector}")
        return self.parent


class _FakeCountryDialog:
    def __init__(self, india_button: _FakeButton) -> None:
        self.india_buttons = _FakeButtonList([india_button])

    def get_by_role(self, role: str, *, name: str, exact: bool) -> _FakeButtonList:
        if role != "button" or name != "India" or exact is not True:
            raise AssertionError("Unexpected India locator.")
        return self.india_buttons


class _FakeNetworkDiagnosticsPage:
    def __init__(self) -> None:
        self.listeners: Dict[str, List[Any]] = {}

    def on(self, event_name: str, listener: Any) -> None:
        self.listeners.setdefault(event_name, []).append(listener)

    def remove_listener(self, event_name: str, listener: Any) -> None:
        self.listeners[event_name].remove(listener)

    def evaluate(self, _expression: str) -> bool:
        return True


class _FakeTextCandidate:
    def __init__(self, text: str, visible: bool = True) -> None:
        self.text = text
        self.visible = visible

    def is_visible(self) -> bool:
        return self.visible

    def inner_text(self, *, timeout: int) -> str:
        if timeout != 2000:
            raise AssertionError("Unexpected offline notice read timeout.")
        return self.text


class _FakeTextMatches:
    def __init__(self, matches: List[_FakeTextCandidate]) -> None:
        self.matches = matches

    def count(self) -> int:
        return len(self.matches)

    def nth(self, index: int) -> _FakeTextCandidate:
        return self.matches[index]


class _FakeOfflineDiagnosticPage:
    def __init__(self, matches: List[_FakeTextCandidate]) -> None:
        self.matches = _FakeTextMatches(matches)

    def evaluate(self, expression: str) -> str:
        if expression != "() => document.readyState":
            raise AssertionError("Unexpected passive page evaluation.")
        return "complete"

    def get_by_text(self, text: str, *, exact: bool) -> _FakeTextMatches:
        if (
            text != "You're offline. Check your internet connection" or
            exact is not False
        ):
            raise AssertionError("Unexpected offline notice locator.")
        return self.matches


def _discovery_data() -> List[Dict[str, Any]]:
    return [
        {
            "country": "India",
            "discovery_status": "completed",
            "state_options": ["Karnataka"],
            "completed_states": {
                "Karnataka": {
                    "status": "completed",
                    "cities": ["Mysuru"],
                    "city_count": 1,
                }
            },
        },
        {
            "status": "completed",
            "scrolling_completed": True,
            "niches": ["Food", "Travel"],
        },
        {
            "status": "completed",
            "scrolling_completed": True,
            "presets": [
                {
                    "name": "Nano",
                    "min_followers": 0,
                    "max_followers": 10_000,
                    "max_is_open_ended": False,
                    "evidence": {"option_text": "Nano 0–10K"},
                }
            ],
        },
    ]


def _verified_no_match_evidence() -> Dict[str, Any]:
    return {
        "search_completed": True,
        "filters_verified": True,
        "filter_summary_matches": True,
        "failed_search_requests": False,
        "offline_banner_visible": False,
        "terminal_kind": "no_match",
        "terminal_text": "No matches found",
    }


def _verified_creator_evidence() -> Dict[str, Any]:
    return {
        "search_completed": True,
        "filters_verified": True,
        "filter_summary_matches": True,
        "failed_search_requests": False,
        "offline_banner_visible": False,
        "terminal_kind": "creators_found",
        "creator_count": 24,
        "terminal_text": "Showing 24 creators",
    }


class SearchRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.combinations = _build_search_combinations(*_discovery_data())

    def test_combination_id_is_stable_and_uses_every_filter(self) -> None:
        identity = ("India", "Karnataka", "Mysuru", "Food", "Nano")
        first = _combination_id(*identity)
        self.assertEqual(first, _combination_id(*identity))
        self.assertNotEqual(
            first,
            _combination_id("India", "Karnataka", "Mysuru", "Travel", "Nano"),
        )

    def test_combinations_follow_state_city_niche_preset_order(self) -> None:
        self.assertEqual(len(self.combinations), 2)
        self.assertEqual(
            [
                (
                    item["country"],
                    item["state"],
                    item["city"],
                    item["niche"],
                    item["follower_preset"],
                )
                for item in self.combinations
            ],
            [
                ("India", "Karnataka", "Mysuru", "Food", "Nano"),
                ("India", "Karnataka", "Mysuru", "Travel", "Nano"),
            ],
        )

    def test_manual_location_combinations_use_live_niches_and_exact_five_ranges(self) -> None:
        follower_results = {
            "status": "completed",
            "scrolling_completed": True,
            "duplicates_found": False,
            "presets": [
                {
                    "name": name,
                    "min_followers": minimum,
                    "max_followers": maximum,
                    "max_is_open_ended": open_ended,
                    "evidence": {"option_text": option_text},
                }
                for name, minimum, maximum, open_ended, option_text in (
                    ("Nano", 0, 10_000, False, "Nano 0–10K"),
                    ("Micro", 10_000, 100_000, False, "Micro 10K–100K"),
                    ("Mid", 100_000, 500_000, False, "Mid 100K–500K"),
                    ("Macro", 500_000, 1_000_000, False, "Macro 500K–1M"),
                    ("Mega", 1_000_000, None, True, "Mega 1M+"),
                )
            ],
        }
        niches = {
            "status": "completed",
            "scrolling_completed": True,
            "duplicates_found": False,
            "niches": ["Food", "Travel"],
        }
        combinations = _build_manual_location_combinations(
            "India",
            "Karnataka",
            "Mysuru",
            niches,
            follower_results,
            None,
        )
        self.assertEqual(len(combinations), 10)
        self.assertEqual(
            [
                (item["niche"], item["follower_preset"])
                for item in combinations[:5]
            ],
            [
                ("Food", "Nano"),
                ("Food", "Micro"),
                ("Food", "Mid"),
                ("Food", "Macro"),
                ("Food", "Mega"),
            ],
        )
        self.assertTrue(all(item["platform"] is None for item in combinations))

    def test_manual_location_combinations_reject_incomplete_live_discovery(self) -> None:
        follower_results = _discovery_data()[2]
        with self.assertRaisesRegex(ValueError, "exactly Nano"):
            _build_manual_location_combinations(
                "India",
                "Karnataka",
                "Mysuru",
                _discovery_data()[1],
                follower_results,
                None,
            )

    def test_manual_location_combinations_include_all_verified_platforms(self) -> None:
        _, niches, follower_results = _discovery_data()
        follower_presets = (
            ("Nano", 0, 10_000, False, "Nano 0–10K"),
            ("Micro", 10_000, 100_000, False, "Micro 10K–100K"),
            ("Mid", 100_000, 500_000, False, "Mid 100K–500K"),
            ("Macro", 500_000, 1_000_000, False, "Macro 500K–1M"),
            ("Mega", 1_000_000, None, True, "Mega 1M+"),
        )
        follower_results["presets"] = [
            {
                "name": name,
                "min_followers": minimum,
                "max_followers": maximum,
                "max_is_open_ended": open_ended,
                "evidence": {"option_text": option_text},
            }
            for name, minimum, maximum, open_ended, option_text in follower_presets
        ]
        combinations = _build_manual_location_combinations(
            "India",
            "Andaman and Nicobar Islands",
            "Port Blair",
            niches,
            follower_results,
            None,
            ["Instagram", "YouTube"],
            ["platform-1", "platform-2"],
        )

        self.assertEqual(
            len(combinations),
            len(niches["niches"]) * 5 * 2,
        )
        self.assertEqual(combinations[0]["platform"], "Instagram")
        self.assertEqual(combinations[0]["platforms"], ["Instagram"])
        self.assertEqual(
            combinations[0]["platform_ids"],
            ["platform-1"],
        )
        self.assertEqual(combinations[1]["platform"], "YouTube")
        self.assertEqual(combinations[1]["platform_ids"], ["platform-2"])
        self.assertEqual(
            len({item["combination_id"] for item in combinations}),
            len(combinations),
        )
        self.assertNotEqual(
            combinations[0]["combination_id"],
            _combination_id(
                "India",
                "Andaman and Nicobar Islands",
                "Port Blair",
                "Food",
                "Nano",
                "YouTube",
            ),
        )

    def test_search_failure_saves_redacted_diagnostic_and_screenshot(self) -> None:
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = (
            "https://app.kriyah.ai/creators?token=secret"
            "&city=Hyderabad"
        )
        combination = {
            "combination_id": "a" * 64,
            "country": "India",
            "state": "Telangana",
            "city": "Hyderabad",
            "niche": "Fitness",
            "follower_preset": "Micro",
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            result = _save_search_failure_diagnostics(
                page,
                combination,
                "HTTP 503 for https://app.kriyah.ai/search?token=secret",
                Path(temporary_directory),
            )
            diagnostic = json.loads(
                Path(result["diagnostic_path"]).read_text(encoding="utf-8")
            )
            self.assertTrue(result["screenshot_path"].endswith(".png"))
            page.screenshot.assert_called_once()
            self.assertEqual(diagnostic["status"], "FAILED")
            self.assertEqual(diagnostic["city"], "Hyderabad")
            self.assertNotIn("secret", json.dumps(diagnostic))

    def test_platforms_expand_each_niche_and_follower_range_combination(self) -> None:
        combinations = _build_search_combinations(
            *_discovery_data(),
            {
                "status": "completed",
                "scrolling_completed": True,
                "platforms": ["Instagram", "YouTube"],
            },
        )
        self.assertEqual(len(combinations), 4)
        self.assertEqual(
            [item["platform"] for item in combinations],
            ["Instagram", "YouTube", "Instagram", "YouTube"],
        )
        self.assertEqual(
            len({item["combination_id"] for item in combinations}),
            4,
        )

    def test_platform_discovery_is_required_before_production_search(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            missing_platforms = Path(temporary_directory) / "platforms.json"
            with patch("main.PLATFORMS_JSON_PATH", missing_platforms):
                with self.assertRaisesRegex(ValueError, "platform"):
                    _load_search_combinations()

    def test_checkpoint_creation_resume_skip_and_error_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM search_combinations"
                ).fetchone()[0],
                2,
            )
            completed = _begin_search_attempt(
                connection,
                self.combinations[0]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                completed["combination_id"],
                "no_match",
                None,
                _verified_no_match_evidence(),
            )
            interrupted = _begin_search_attempt(
                connection,
                self.combinations[1]["combination_id"],
            )
            connection.close()

            resumed = _open_search_checkpoint(checkpoint, self.combinations)
            self.assertEqual(
                _checkpoint_record(
                    resumed,
                    completed["combination_id"],
                )["status"],
                "no_match",
            )
            self.assertEqual(
                _checkpoint_record(
                    resumed,
                    interrupted["combination_id"],
                )["status"],
                "error",
            )
            candidates, skipped = _checkpoint_run_candidates(
                resumed,
                self.combinations,
            )
            self.assertEqual(skipped, 1)
            self.assertEqual(
                [item["combination_id"] for item in candidates],
                [interrupted["combination_id"]],
            )
            retried = _begin_search_attempt(
                resumed,
                interrupted["combination_id"],
            )
            self.assertEqual(retried["attempt_count"], 2)
            _finish_search_attempt(
                resumed,
                retried["combination_id"],
                "error",
                "Simulated transient failure",
                {"search_completed": False},
            )
            final_attempt = _begin_search_attempt(
                resumed,
                retried["combination_id"],
            )
            self.assertEqual(final_attempt["attempt_count"], 3)
            _finish_search_attempt(
                resumed,
                final_attempt["combination_id"],
                "error",
                "Retry limit reached",
                {"search_completed": False},
            )
            candidates, skipped = _checkpoint_run_candidates(
                resumed,
                self.combinations,
            )
            self.assertEqual(candidates, [])
            self.assertEqual(skipped, 2)
            self.assertEqual(
                _checkpoint_record(
                    resumed,
                    final_attempt["combination_id"],
                )["status"],
                "error",
            )
            resumed.close()

            reopened = _open_search_checkpoint(checkpoint, self.combinations)
            self.assertEqual(
                reopened.execute(
                    "SELECT COUNT(*) FROM search_combinations"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                _checkpoint_record(
                    reopened,
                    interrupted["combination_id"],
                )["attempt_count"],
                3,
            )
            reopened.close()

    def test_checkpoint_records_complete_platform_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            combination = dict(self.combinations[0])
            combination["platform_scope"] = '["Instagram","YouTube"]'
            combination["combination_id"] = _combination_id(
                combination["country"],
                combination["state"],
                combination["city"],
                combination["niche"],
                combination["follower_preset"],
                combination["platform_scope"],
            )
            connection = _open_search_checkpoint(checkpoint, [combination])
            stored_scope = connection.execute(
                "SELECT platform FROM search_combinations WHERE combination_id = ?",
                (combination["combination_id"],),
            ).fetchone()
            self.assertEqual(stored_scope["platform"], '["Instagram","YouTube"]')
            connection.close()

    def test_rerun_modes_select_only_the_requested_saved_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            first = _begin_search_attempt(
                connection,
                self.combinations[0]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                first["combination_id"],
                "no_match",
                None,
                _verified_no_match_evidence(),
            )
            second = _begin_search_attempt(
                connection,
                self.combinations[1]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                second["combination_id"],
                "creators_found",
                None,
                _verified_creator_evidence(),
            )

            zero_results, _ = _checkpoint_run_candidates(
                connection,
                self.combinations,
                "zero-results",
            )
            failures, _ = _checkpoint_run_candidates(
                connection,
                self.combinations,
                "failed",
            )
            all_results, _ = _checkpoint_run_candidates(
                connection,
                self.combinations,
                "all",
            )
            self.assertEqual(
                [item["combination_id"] for item in zero_results],
                [self.combinations[0]["combination_id"]],
            )
            self.assertEqual(failures, [])
            self.assertEqual(len(all_results), 2)
            connection.close()

    def test_creator_profile_extraction_keeps_supported_profile_fields(self) -> None:
        profiles = _extract_creator_profile_records({
            "creators": [{
                "socialAccountId": "account-7",
                "handle": "sample_creator",
                "profileUrl": "https://example.test/sample_creator",
                "displayName": "Sample Creator",
                "platform": "Instagram",
                "followers": 12345,
            }],
        })
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["profile_key"], "account-7")
        self.assertEqual(profiles[0]["platform"], "Instagram")
        self.assertEqual(profiles[0]["handle"], "sample_creator")
        self.assertEqual(profiles[0]["display_name"], "Sample Creator")
        self.assertEqual(profiles[0]["follower_count"], 12345)

    def test_large_run_gate_requires_two_verified_initial_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            self.assertFalse(_small_test_is_completed(connection))
            first = _begin_search_attempt(
                connection,
                self.combinations[0]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                first["combination_id"],
                "no_match",
                None,
                _verified_no_match_evidence(),
            )
            self.assertFalse(_small_test_is_completed(connection))
            second = _begin_search_attempt(
                connection,
                self.combinations[1]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                second["combination_id"],
                "creators_found",
                None,
                _verified_creator_evidence(),
            )
            self.assertTrue(_small_test_is_completed(connection))
            connection.close()

    def test_csv_contains_only_verified_no_match_records_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            csv_path = Path(temporary_directory) / "no_creators.csv"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            no_match = _begin_search_attempt(
                connection,
                self.combinations[0]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                no_match["combination_id"],
                "no_match",
                None,
                _verified_no_match_evidence(),
            )
            failed = _begin_search_attempt(
                connection,
                self.combinations[1]["combination_id"],
            )
            _finish_search_attempt(
                connection,
                failed["combination_id"],
                "error",
                "Simulated search failure",
                {"search_completed": False},
            )

            follower_presets = _discovery_data()[2]["presets"]
            _rebuild_no_match_csv(connection, csv_path, follower_presets)
            _rebuild_no_match_csv(connection, csv_path, follower_presets)
            with csv_path.open(encoding="utf-8", newline="") as input_file:
                reader = csv.DictReader(input_file)
                rows = list(reader)
                self.assertEqual(reader.fieldnames, list(SEARCH_CSV_COLUMNS))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["Niche"], "Food")
            self.assertEqual(rows[0]["Follower Range"], "Nano")
            self.assertRegex(rows[0]["Search Date"], r"^\d{4}-\d{2}-\d{2}$")
            connection.close()

    def test_no_creator_csv_preserves_existing_rows_and_appends_missing_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            csv_path = Path(temporary_directory) / "no_creator_combinations.csv"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            for combination in self.combinations:
                attempt = _begin_search_attempt(
                    connection,
                    combination["combination_id"],
                )
                _finish_search_attempt(
                    connection,
                    attempt["combination_id"],
                    "no_match",
                    None,
                    _verified_no_match_evidence(),
                )

            existing_row = {
                "Country": "India",
                "State": "Karnataka",
                "City": "Mysuru",
                "Niche": "Food",
                "Follower Range": "Nano",
                "Search Date": "2026-01-02",
            }
            with csv_path.open("w", encoding="utf-8", newline="") as output_file:
                writer = csv.DictWriter(
                    output_file,
                    fieldnames=SEARCH_CSV_COLUMNS,
                )
                writer.writeheader()
                writer.writerow(existing_row)

            follower_presets = _discovery_data()[2]["presets"]
            _rebuild_no_match_csv(connection, csv_path, follower_presets)
            _rebuild_no_match_csv(connection, csv_path, follower_presets)

            with csv_path.open(encoding="utf-8", newline="") as input_file:
                reader = csv.DictReader(input_file)
                rows = list(reader)
                self.assertEqual(reader.fieldnames, list(SEARCH_CSV_COLUMNS))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], existing_row)
            self.assertEqual(
                [row["Niche"] for row in rows],
                ["Food", "Travel"],
            )
            connection.close()

    def test_csv_rebuild_is_scoped_to_the_current_location_combinations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            csv_path = Path(temporary_directory) / "no_creator_combinations.csv"
            other_city = dict(self.combinations[0])
            other_city["city"] = "Bengaluru"
            other_city["combination_id"] = _combination_id(
                other_city["country"],
                other_city["state"],
                other_city["city"],
                other_city["niche"],
                other_city["follower_preset"],
            )
            combinations = [self.combinations[0], other_city]
            connection = _open_search_checkpoint(checkpoint, combinations)
            for combination in combinations:
                attempt = _begin_search_attempt(
                    connection,
                    combination["combination_id"],
                )
                _finish_search_attempt(
                    connection,
                    attempt["combination_id"],
                    "no_match",
                    None,
                    _verified_no_match_evidence(),
                )
            _rebuild_no_match_csv(
                connection,
                csv_path,
                _discovery_data()[2]["presets"],
                [self.combinations[0]],
            )
            with csv_path.open(encoding="utf-8", newline="") as input_file:
                rows = list(csv.DictReader(input_file))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["City"], "Mysuru")
            connection.close()

    def test_legacy_csv_migration_preserves_records_in_required_schema(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            csv_path = Path(temporary_directory) / "no_creator_combinations.csv"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            csv_path.write_text(
                "country,state,city,niche,follower_preset,min_followers,"
                "max_followers,status,searched_at\n"
                "India,Karnataka,Mysuru,Food,Nano,0,10000,no_creators,"
                "2026-01-02T03:04:05+00:00\n",
                encoding="utf-8",
            )
            keys = _read_no_creator_csv_keys(
                csv_path,
                _discovery_data()[2]["presets"],
            )
            with csv_path.open(encoding="utf-8", newline="") as input_file:
                reader = csv.DictReader(input_file)
                rows = list(reader)
            self.assertEqual(reader.fieldnames, list(SEARCH_CSV_COLUMNS))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["Follower Range"], "Nano")
            self.assertEqual(rows[0]["Search Date"], "2026-01-02")
            self.assertIn(("india", "karnataka", "mysuru", "food", "nano"), keys)
            connection.close()

    def test_no_creator_csv_with_unexpected_header_is_preserved_and_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkpoint = Path(temporary_directory) / "checkpoint.sqlite3"
            csv_path = Path(temporary_directory) / "no_creator_combinations.csv"
            connection = _open_search_checkpoint(checkpoint, self.combinations)
            original_content = "old,header\nkeep,this\n"
            csv_path.write_text(original_content, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected header"):
                _rebuild_no_match_csv(
                    connection,
                    csv_path,
                    _discovery_data()[2]["presets"],
                )
            self.assertEqual(
                csv_path.read_text(encoding="utf-8"),
                original_content,
            )
            connection.close()

    def test_exact_no_match_and_creator_results_classify_safely(self) -> None:
        no_match_markers = _parse_search_terminal_markers(
            ["No matches found"],
            [],
        )
        self.assertEqual(no_match_markers, (True, None, False))
        no_match = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=no_match_markers[0],
            creator_count=no_match_markers[1],
            failed_search_requests=False,
            offline_banner_visible=False,
        )
        self.assertEqual(no_match[0], "no_match")

        offline_no_match = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=True,
            creator_count=None,
            failed_search_requests=False,
            offline_banner_visible=True,
        )
        self.assertEqual(offline_no_match[0], "error")

        creator_markers = _parse_search_terminal_markers(
            [],
            ["Showing 24 creators"],
        )
        self.assertEqual(creator_markers, (False, 24, False))
        creators_found = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=creator_markers[0],
            creator_count=creator_markers[1],
            failed_search_requests=False,
            offline_banner_visible=False,
        )
        self.assertEqual(creators_found[0], "creators_found")

    def test_location_label_requires_applied_country_state_and_city(self) -> None:
        expected = ("India", "Telangana", "Hyderabad")

        self.assertIsNone(_parse_applied_location_label("India"))
        self.assertIsNone(
            _parse_applied_location_label(
                "Hyderabad, Telangana, India Not applied yet"
            )
        )
        self.assertFalse(_location_values_match(None, expected))
        self.assertFalse(_location_values_match(
            ("India", "Andaman and Nicobar Islands", "Port Blair"),
            expected,
        ))
        self.assertTrue(_location_values_match(
            _parse_applied_location_label("Hyderabad, Telangana, India"),
            expected,
        ))

    def test_creator_search_request_filters_match_exact_location_and_range(self) -> None:
        combination = {
            "country": "India",
            "state": "Andaman and Nicobar Islands",
            "city": "Port Blair",
            "niche": "Finance & Economics",
            "follower_preset": "Mega",
        }
        parameters = {
            "country": ["IN"],
            "state": ["Andaman and Nicobar Islands"],
            "city": ["Port Blair"],
            "stateid": ["state-1"],
            "cityid": ["city-1"],
            "nicheids": ["niche-9"],
            "sizetiers": ["MEGA"],
        }

        matched, evidence = _search_request_filter_match(
            parameters,
            combination,
        )
        self.assertTrue(matched)
        self.assertTrue(evidence["location_ids_present_and_consistent"])

        with_ids = {
            **combination,
            "state_id": "state-1",
            "city_id": "city-1",
        }
        self.assertTrue(_search_request_filter_match(parameters, with_ids)[0])
        self.assertFalse(_search_request_filter_match(
            parameters,
            {**with_ids, "city_id": "different-city"},
        )[0])
        self.assertFalse(_search_request_filter_match(
            {**parameters, "__unexpected_keys__": ["verified"]},
            combination,
        )[0])

        wrong_location = dict(parameters, city=["Hyderabad"])
        matched, evidence = _search_request_filter_match(
            wrong_location,
            combination,
        )
        self.assertFalse(matched)
        self.assertFalse(evidence["location_matches"]["city"])

    def test_creator_search_request_must_match_all_selected_platforms(self) -> None:
        combination = {
            "country": "India",
            "state": "Andaman and Nicobar Islands",
            "city": "Port Blair",
            "niche": "Beauty",
            "follower_preset": "Nano",
            "platforms": ["Instagram", "YouTube"],
            "platform_ids": ["platform-1", "platform-2"],
        }
        parameters = {
            "country": ["IN"],
            "state": ["Andaman and Nicobar Islands"],
            "city": ["Port Blair"],
            "stateid": ["state-1"],
            "cityid": ["city-1"],
            "nicheids": ["niche-9"],
            "sizetiers": ["NANO"],
            "platforms": ["Instagram", "YouTube"],
        }
        self.assertTrue(_search_request_filter_match(parameters, combination)[0])
        self.assertTrue(_search_request_filter_match(
            {**parameters, "platforms": ["platform-1", "platform-2"]},
            combination,
        )[0])
        numeric_id_combination = {
            **combination,
            "platforms": ["A", "B"],
            "platform_ids": ["1", "2"],
        }
        self.assertTrue(_search_request_filter_match(
            {**parameters, "platforms": ["[1,2]"]},
            numeric_id_combination,
        )[0])
        self.assertFalse(_search_request_filter_match(
            {**parameters, "platforms": ["Instagram"]},
            combination,
        )[0])

    def test_primary_creator_request_is_distinct_from_discovery_continuation(self) -> None:
        primary = Mock(
            url=(
                "https://app.kriyah.ai/workspace/creators?"
                "country=India&state=Telangana&city=Hyderabad&"
                "nicheIds=beauty&sizeTiers=Nano"
            ),
            method="POST",
        )
        continuation = Mock(
            url=(
                "https://app.kriyah.ai/api/workspaces/workspace/"
                "creators/discovery/continue"
            ),
            method="POST",
        )

        self.assertTrue(_is_creator_search_results_request(primary))
        self.assertFalse(_is_creator_search_post_request(primary))
        self.assertTrue(_is_creator_search_post_request(continuation))
        self.assertFalse(_is_creator_search_results_request(continuation))

    def test_response_body_diagnostics_keep_only_result_markers(self) -> None:
        evidence = _creator_search_response_text_evidence(
            "RSC payload: No matches found; private creator data omitted."
        )
        self.assertTrue(evidence["available"])
        self.assertTrue(evidence["explicit_no_result_phrase"])
        self.assertNotIn("private creator data", json.dumps(evidence))

    def test_http_success_zero_requires_settled_current_request_and_ui(self) -> None:
        required = {
            "browser_connected": True,
            "page_connected": True,
            "timed_out": False,
            "search_completed": True,
            "filters_match": True,
            "no_match_heading": True,
            "creator_count": None,
            "failed_search_requests": False,
            "offline_banner_visible": False,
            "response_result": {
                "http_status": 200,
                "classification": "unknown",
                "http_response_completed": True,
                "response_body_evidence": {
                    "available": True,
                    "explicit_no_result_phrase": True,
                },
            },
            "require_api_response": True,
            "browser_online": True,
            "current_search_request_completed": True,
            "request_filters_match": True,
            "loading_complete": True,
            "result_state_stable": True,
        }
        status, _, evidence = _classify_search_outcome(**required)
        self.assertEqual(status, "no_match")
        self.assertTrue(evidence["current_search_request_completed"])

        loading = _classify_search_outcome(
            **{**required, "loading_complete": False}
        )
        self.assertEqual(loading[0], "error")

    def test_http_201_continuation_is_not_a_completed_creator_search(self) -> None:
        response = {
            "http_status": 201,
            "classification": "unknown",
            "http_response_completed": True,
        }
        status, _, _ = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=True,
            creator_count=None,
            failed_search_requests=False,
            offline_banner_visible=False,
            response_result=response,
            require_api_response=True,
            browser_online=True,
            current_search_request_completed=False,
            request_filters_match=False,
            loading_complete=True,
            result_state_stable=True,
        )
        self.assertEqual(status, "error")

    def test_genuine_offline_and_stale_offline_warning_are_distinguished(self) -> None:
        shared = {
            "browser_connected": True,
            "page_connected": True,
            "timed_out": False,
            "search_completed": True,
            "filters_match": True,
            "no_match_heading": True,
            "creator_count": None,
            "failed_search_requests": False,
            "offline_banner_visible": True,
            "response_result": {
                "http_status": 200,
                "classification": "unknown",
                "http_response_completed": True,
            },
            "require_api_response": True,
            "current_search_request_completed": True,
            "request_filters_match": True,
            "loading_complete": True,
            "result_state_stable": True,
            "stale_offline_notice_verified": True,
        }
        offline = _classify_search_outcome(
            **{**shared, "browser_online": False}
        )
        self.assertEqual(offline[0], "error")

        stale = _classify_search_outcome(
            **{**shared, "browser_online": True}
        )
        self.assertEqual(stale[0], "no_match")

        unverified_stale = _classify_search_outcome(
            **{
                **shared,
                "browser_online": True,
                "failed_search_requests": True,
            }
        )
        self.assertEqual(unverified_stale[0], "error")

    def test_actual_creator_count_is_accepted_only_after_stable_search(self) -> None:
        outcome = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=False,
            creator_count=12,
            failed_search_requests=False,
            offline_banner_visible=False,
            response_result={
                "http_status": 200,
                "classification": "unknown",
                "http_response_completed": True,
            },
            require_api_response=True,
            browser_online=True,
            current_search_request_completed=True,
            request_filters_match=True,
            loading_complete=True,
            result_state_stable=True,
        )
        self.assertEqual(outcome[0], "creators_found")
        self.assertEqual(outcome[2]["creator_count"], 12)

    def test_search_timeout_is_configurable_and_timeout_is_not_zero_results(self) -> None:
        with patch.dict(os.environ, {"KRIYAH_SEARCH_TIMEOUT_SECONDS": "45"}):
            self.assertEqual(_search_result_timeout_seconds(), 45)
        with patch.dict(os.environ, {"KRIYAH_SEARCH_TIMEOUT_SECONDS": "4"}):
            with self.assertRaisesRegex(ValueError, "between 5 and 900"):
                _search_result_timeout_seconds()

        outcome = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=True,
            search_completed=False,
            filters_match=True,
            no_match_heading=True,
            creator_count=None,
            failed_search_requests=False,
            offline_banner_visible=False,
            response_result={
                "http_status": 200,
                "classification": "unknown",
                "http_response_completed": True,
            },
            require_api_response=True,
            browser_online=True,
            current_search_request_completed=True,
            request_filters_match=True,
            loading_complete=False,
            result_state_stable=False,
        )
        self.assertEqual(outcome[0], "error")

    def test_popular_niche_links_are_not_creator_results(self) -> None:
        markers = _parse_search_terminal_markers(
            [],
            ["Popular niches", "Explore more niches"],
        )
        self.assertEqual(markers, (False, None, False))
        outcome = _classify_search_outcome(
            browser_connected=True,
            page_connected=True,
            timed_out=False,
            search_completed=True,
            filters_match=True,
            no_match_heading=markers[0],
            creator_count=markers[1],
            failed_search_requests=False,
            offline_banner_visible=False,
        )
        self.assertEqual(outcome[0], "error")

    def test_offline_timeout_and_summary_mismatch_are_errors(self) -> None:
        shared = {
            "browser_connected": True,
            "page_connected": True,
            "timed_out": False,
            "search_completed": True,
            "filters_match": True,
            "no_match_heading": True,
            "creator_count": None,
            "failed_search_requests": False,
            "offline_banner_visible": False,
        }
        cases = [
            ("offline request", {"failed_search_requests": True}),
            ("offline banner", {"offline_banner_visible": True}),
            ("unknown offline status", {"offline_banner_visible": None}),
            ("timeout", {"timed_out": True}),
            ("summary mismatch", {"filters_match": False}),
            ("page disconnect", {"page_connected": False}),
        ]
        for label, overrides in cases:
            with self.subTest(label=label):
                outcome = _classify_search_outcome(
                    **{**shared, **overrides}
                )
                self.assertEqual(outcome[0], "error")

    def test_terminal_marker_capture_does_not_read_creator_card_text(self) -> None:
        page = Mock()
        headings = Mock()
        headings.count.return_value = 2
        headings.nth.side_effect = [
            Mock(is_visible=Mock(return_value=True)),
            Mock(is_visible=Mock(return_value=False)),
        ]
        creator_markers = Mock()
        creator_markers.count.return_value = 2
        creator_markers.nth.side_effect = [
            Mock(
                is_visible=Mock(return_value=True),
                inner_text=Mock(return_value=" Showing 24 creators "),
            ),
            Mock(
                is_visible=Mock(return_value=False),
                inner_text=Mock(return_value="Showing 12 creators"),
            ),
        ]
        page.get_by_role.return_value = headings
        page.get_by_text.return_value = creator_markers

        markers = _capture_search_terminal_markers(page)

        self.assertEqual(markers, {
            "heading_texts": ["No matches found"],
            "visible_texts": ["Showing 24 creators"],
        })
        page.get_by_role.assert_called_once_with(
            "heading",
            name="No matches found",
            exact=True,
        )
        text_pattern = page.get_by_text.call_args.args[0]
        self.assertIsNotNone(text_pattern.fullmatch("Showing 24 creators"))
        page.locator.assert_not_called()

    def test_network_diagnostics_capture_failures_responses_and_redact_secrets(self) -> None:
        page = _FakeNetworkDiagnosticsPage()
        diagnostics = _NetworkDiagnostics(page)
        failed_request = Mock(
            url=(
                "https://app.kriyah.ai/abcdefghijklmnopqrstuvwx/creators"
                "?country=IN&access_token=request-secret"
            ),
            method="GET",
            resource_type="fetch",
            failure="net::ERR_ABORTED",
        )
        response_request = Mock(
            url="https://app.kriyah.ai/api/search?city=Port+Blair",
            method="GET",
            resource_type="xhr",
        )
        response = Mock(
            request=response_request,
            url=response_request.url,
            status=503,
            status_text="Service Unavailable",
            headers={"content-type": "application/json"},
        )
        console_message = Mock(
            type="error",
            text=(
                "Request failed at https://app.kriyah.ai/creators"
                "?session_id=console-secret; "
                "Authorization: Bearer bearer-secret; password=hunter2; "
                "Cookie: sid=cookie-secret; refresh=refresh-secret"
            ),
            location={
                "url": "https://app.kriyah.ai/assets/app.js?token=source-secret",
                "lineNumber": 7,
                "columnNumber": 3,
            },
        )
        with patch("builtins.print"):
            diagnostics.start()
            page.listeners["request"][0](failed_request)
            page.listeners["requestfailed"][0](failed_request)
            page.listeners["response"][0](response)
            page.listeners["console"][0](console_message)
            page.listeners["console"][0](Mock(type="log"))
            page.listeners["request"][0](
                Mock(
                    url="https://example.com/creators",
                    method="GET",
                    resource_type="fetch",
                )
            )
            diagnostics.stop()

        self.assertEqual(
            [event["event"] for event in diagnostics.events],
            ["request", "requestfailed", "response", "console"],
        )
        self.assertEqual(
            diagnostics.events[0]["url"],
            "https://app.kriyah.ai/[REDACTED]/creators",
        )
        self.assertEqual(
            diagnostics.events[1]["failure"],
            "net::ERR_ABORTED",
        )
        self.assertEqual(
            diagnostics.events[1]["failure_kind"],
            "requestfailed",
        )
        self.assertEqual(diagnostics.events[2]["status"], 503)
        self.assertTrue(diagnostics.events[2]["failure"])
        self.assertEqual(
            diagnostics.events[2]["failure_kind"],
            "http_status",
        )
        self.assertEqual(
            diagnostics.events[2]["content_type"],
            "application/json",
        )
        self.assertEqual(
            diagnostics.events[3]["line"],
            7,
        )
        serialized_events = json.dumps(diagnostics.events)
        for secret in (
            "request-secret",
            "console-secret",
            "bearer-secret",
            "hunter2",
            "source-secret",
            "cookie-secret",
            "refresh-secret",
        ):
            self.assertNotIn(secret, serialized_events)
        self.assertEqual(page.listeners, {
            "request": [],
            "response": [],
            "requestfailed": [],
            "console": [],
        })

    def test_offline_diagnostic_snapshot_reports_ready_state_and_visible_notice(self) -> None:
        notice_text = (
            "You're offline. Check your internet connection — "
            "everything will pick back up as soon as you're back."
        )
        page = _FakeOfflineDiagnosticPage([
            _FakeTextCandidate(notice_text, visible=False),
            _FakeTextCandidate(f"  {notice_text}  "),
        ])
        with patch("builtins.print"):
            snapshot = _capture_offline_diagnostic_snapshot(page, True)
            absent_snapshot = _capture_offline_diagnostic_snapshot(
                _FakeOfflineDiagnosticPage([
                    _FakeTextCandidate(notice_text, visible=False),
                ]),
                True,
            )

        self.assertEqual(snapshot["navigator_onLine"], True)
        self.assertEqual(snapshot["document_readyState"], "complete")
        self.assertTrue(snapshot["offline_notice_visible"])
        self.assertEqual(snapshot["offline_notice_texts"], [notice_text])
        self.assertIsNone(snapshot["ready_state_error"])
        self.assertFalse(absent_snapshot["offline_notice_visible"])
        self.assertEqual(absent_snapshot["offline_notice_texts"], [])

    def test_offline_diagnostic_mode_does_not_navigate_or_interact_after_login(self) -> None:
        playwright = Mock()
        browser = Mock()
        page = Mock()
        context_manager = MagicMock()
        diagnostics = Mock()
        context_manager.__enter__.return_value = playwright
        context_manager.__exit__.return_value = False
        playwright.chromium.launch.return_value = browser
        browser.new_page.return_value = page
        browser.is_connected.return_value = True
        page.is_closed.return_value = False
        page.url = f"{CREATOR_SEARCH_URL}?private=query-value"
        diagnostics.navigator_on_line = True

        with patch(
            "main.sync_playwright",
            return_value=context_manager,
        ), patch(
            "main._NetworkDiagnostics",
            return_value=diagnostics,
        ), patch(
            "main._capture_offline_diagnostic_snapshot",
        ) as capture_snapshot, patch(
            "main._wait_for_offline_diagnostics_to_stop",
        ) as wait_for_stop, patch(
            "builtins.input",
            return_value="",
        ), patch("builtins.print"):
            _run_offline_diagnostics_entrypoint()

        page.goto.assert_called_once_with(
            LOGIN_URL,
            wait_until="domcontentloaded",
        )
        page.reload.assert_not_called()
        page.click.assert_not_called()
        diagnostics.start.assert_called_once_with(report_online=False)
        diagnostics.stop.assert_called_once()
        capture_snapshot.assert_called_once_with(page, True)
        wait_for_stop.assert_called_once_with(page, browser)

    def test_main_dispatches_offline_diagnostics_mode(self) -> None:
        with patch("main._run_offline_diagnostics_entrypoint") as run_diagnostics:
            run_main(["--mode", "offline-diagnostics"])
        run_diagnostics.assert_called_once_with()

    def test_conflicting_terminal_markers_are_ambiguous(self) -> None:
        markers = _parse_search_terminal_markers(
            ["No matches found", "No matches found"],
            ["Showing 24 creators"],
        )
        self.assertTrue(markers[2])

    def test_location_trigger_uses_verified_india_popover_when_label_changes(self) -> None:
        india = _FakeButton(
            "India",
            aria_label="India Not applied yet",
            attributes={
                "data-slot": "popover-trigger",
                "aria-haspopup": "dialog",
                "outerHTML": (
                    '<button data-slot="popover-trigger" '
                    'aria-haspopup="dialog">India</button>'
                ),
            },
        )
        page = Mock()
        page.get_by_role.side_effect = [
            _FakeButtonList([]),
            _FakeButtonList([india]),
        ]

        trigger, description = _location_popup_trigger(page)

        self.assertIs(trigger, india)
        self.assertEqual(description, "India Location")
        self.assertEqual(page.get_by_role.call_count, 2)

    def test_location_trigger_supports_applied_state_city_country_label(self) -> None:
        india = _FakeButton(
            "Port Blair, Andaman and Nicobar Islands, India",
            aria_label=(
                "Port Blair, Andaman and Nicobar Islands, India "
                "Not applied yet"
            ),
            attributes={
                "data-slot": "popover-trigger",
                "aria-haspopup": "dialog",
            },
        )
        page = Mock()
        page.get_by_role.side_effect = [
            _FakeButtonList([]),
            _FakeButtonList([india]),
        ]

        trigger, description = _location_popup_trigger(page)

        self.assertIs(trigger, india)
        self.assertEqual(description, "India Location")

    def test_location_trigger_rejects_ambiguous_india_popovers(self) -> None:
        first = _FakeButton(
            "India",
            attributes={
                "data-slot": "popover-trigger",
                "aria-haspopup": "dialog",
            },
        )
        duplicate = _FakeButton(
            "India",
            attributes={
                "data-slot": "popover-trigger",
                "aria-haspopup": "dialog",
            },
        )
        wrong_type = _FakeButton(
            "India",
            attributes={
                "data-slot": "button",
                "aria-haspopup": "dialog",
            },
        )
        for candidates in ([first, duplicate], [wrong_type]):
            with self.subTest(candidate_count=len(candidates)):
                page = Mock()
                page.get_by_role.side_effect = [
                    _FakeButtonList([]),
                    _FakeButtonList(candidates),
                ]
                with self.assertRaisesRegex(
                    SearchAttemptError,
                    "India Location",
                ):
                    _location_popup_trigger(page)

    def test_pending_filter_status_is_uniquely_scoped_by_role_and_message(self) -> None:
        offline = _FakeStatusRegion(
            "You're offline. Check your internet connection",
            [],
            visible=False,
        )
        pending = _FakeStatusRegion(
            "1 filter change not applied yet Reset Apply filters",
            [],
        )
        page = _FakeStatusPage([offline, pending])
        selected = _location_pending_filter_status(page)
        self.assertIs(selected, pending)
        self.assertEqual(page.requested_roles, ["status"])

    def test_pending_filter_status_rejects_missing_or_duplicate_regions(self) -> None:
        for statuses in (
            [
                _FakeStatusRegion("You're offline", []),
                _FakeStatusRegion(
                    "1 filter change not applied yet",
                    [],
                    visible=False,
                ),
            ],
            [
                _FakeStatusRegion("1 filter change not applied yet", []),
                _FakeStatusRegion("1 filter change not applied yet", []),
            ],
        ):
            with self.subTest(status_count=len(statuses)):
                with self.assertRaises(SearchAttemptError):
                    _location_pending_filter_status(_FakeStatusPage(statuses))

    def test_collapsed_pending_text_inside_visible_status_is_not_active(self) -> None:
        collapsed = _FakeStatusRegion(
            "1 filter change not applied yet",
            [],
            visible=True,
            pending_text_visible=False,
        )
        self.assertIsNone(
            _pending_filter_status_if_visible(
                _FakeStatusPage([collapsed])
            )
        )

    def test_manual_location_apply_prompts_only_for_visible_pending_update(self) -> None:
        status = _FakeStatusRegion(
            "1 filter change not applied yet",
            [_FakeButton("Apply filters")],
        )
        page = _FakeStatusPage([status])
        button = status.button_list.nth(0)
        with patch(
            "main._pending_filter_status_if_visible",
            side_effect=[status, None],
        ), patch(
            "main._location_apply_filters_button",
            return_value=button,
        ), patch(
            "main._wait_for_pending_filter_status_clear",
        ) as wait_for_clear, patch(
            "builtins.input",
            return_value="",
        ) as prompt:
            self.assertTrue(_confirm_manual_location_apply(page))

        prompt.assert_called_once()
        wait_for_clear.assert_called_once()
        self.assertEqual(
            wait_for_clear.call_args.kwargs["timeout_ms"],
            120000,
        )

    def test_manual_location_apply_does_not_prompt_for_hidden_or_absent_status(self) -> None:
        page = _FakeStatusPage([
            _FakeStatusRegion(
                "1 filter change not applied yet",
                [],
                visible=True,
                pending_text_visible=False,
            )
        ])
        with patch("builtins.input") as prompt:
            self.assertFalse(_confirm_manual_location_apply(page))
        prompt.assert_not_called()

    def test_apply_locator_uses_exact_button_inside_pending_status(self) -> None:
        status = _FakeStatusRegion(
            "1 filter change not applied yet Reset Apply filters",
            [
                _FakeButton("Reset"),
                _FakeButton("Apply filters", visible=False),
                _FakeButton(" Apply   filters "),
            ],
        )
        selected = _location_apply_filters_button(status)
        self.assertIs(selected, status.button_list.nth(2))
        self.assertEqual(status.selector, "button")

    def test_apply_locator_rejects_missing_duplicate_hidden_and_disabled_controls(self) -> None:
        cases = [
            [_FakeButton("Reset")],
            [
                _FakeButton("Apply filters"),
                _FakeButton("Apply filters"),
            ],
            [_FakeButton("Apply filters", visible=False)],
            [_FakeButton("Apply filters", enabled=False)],
            [_FakeButton("Apply filters", aria_label="Apply selected filters")],
            [_FakeButton("Apply filters now")],
        ]
        for buttons in cases:
            with self.subTest(button_count=len(buttons)):
                status = _FakeStatusRegion(
                    "1 filter change not applied yet",
                    buttons,
                )
                with self.assertRaises(SearchAttemptError):
                    _location_apply_filters_button(status)

    def test_apply_workflow_clicks_page_status_action_and_closes_popup(self) -> None:
        popup = _FakePopupRoot()
        status = _FakeStatusRegion(
            "1 filter change not applied yet",
            [],
        )
        page = _FakeApplyPage(popup, status)
        button = _FakeButton(
            "Apply filters",
            on_click=lambda: setattr(status, "text", "Reset Apply filters"),
        )
        with patch(
            "main._location_pending_filter_status",
            return_value=status,
        ), patch(
            "main._location_apply_filters_button",
            return_value=button,
        ):
            _apply_filter_popup(page, popup, "Location")
        self.assertEqual(button.click_count, 1)
        self.assertTrue(status.is_visible())
        self.assertEqual(
            page.waited_for_message,
            "1 filter change not applied yet",
        )
        self.assertEqual(page.keyboard.pressed, ["Escape"])
        self.assertEqual(popup.waited_for, "hidden")

    def test_india_already_selected_is_not_clicked_and_section_is_verified(self) -> None:
        result, button = self._run_india_selection_test(
            "border-primary bg-brand-soft text-primary",
            "border-primary bg-brand-soft text-primary",
        )
        self.assertEqual(result, ("Yes", True, True))
        self.assertEqual(button.click_count, 0)

    def test_unselected_india_is_clicked_once_then_verified(self) -> None:
        result, button = self._run_india_selection_test(
            "border-border bg-card text-muted-foreground",
            "border-primary bg-brand-soft text-primary",
        )
        self.assertEqual(result, ("Yes", True, True))
        self.assertEqual(button.click_count, 1)

    def _run_india_selection_test(
        self,
        before_class: str,
        after_class: str,
    ) -> Any:
        button = _FakeButton("India")
        state_section = _FakeStateSection()
        paragraph = _FakeParagraph(state_section)
        dialog = _FakeCountryDialog(button)
        evidence = lambda class_name: {
            "class": class_name,
            "selected_status": "Yes" if "border-primary" in class_name else "No",
            "outer_html": "<button>India</button>",
        }
        with patch("builtins.print"), patch(
            "main._ensure_location_dialog",
            return_value=dialog,
        ), patch(
            "main._country_section_evidence",
            return_value={
                "visible_india_button_count": 1,
                "candidate_count": 1,
                "candidates": [{"path": "."}],
            },
        ), patch(
            "main._india_button_dom_evidence",
            side_effect=[evidence(before_class), evidence(after_class)],
        ), patch(
            "main._visible_exact_paragraphs",
            return_value=[paragraph],
        ), patch(
            "main._wait_for_state_search_after_india",
        ):
            result = _select_india_and_check_state_search(object())
        return result, button

    def test_state_and_city_options_require_verified_selection(self) -> None:
        for option_name in ("Karnataka", "Mysuru"):
            with self.subTest(option_name=option_name):
                button = _FakeButton(option_name)
                container = _FakeOptionsContainer([button])
                with patch(
                    "main._selection_class_evidence",
                    side_effect=[{"status": "No"}, {"status": "Yes"}],
                ), patch("main._wait_for_selected_button") as wait_for_selected:
                    evidence = _select_verified_button(
                        object(),
                        container,
                        option_name,
                        option_name,
                    )
                self.assertEqual(evidence["status"], "Yes")
                self.assertEqual(button.click_count, 1)
                wait_for_selected.assert_called_once()

    def test_niche_and_follower_presets_require_one_verified_selection(self) -> None:
        cases = [
            ("Niche", "Technology & Gadgets", "Business & Careers"),
            ("Followers", "Nano 0–10K", "Micro 10K–100K"),
            ("Platform", "Instagram", "YouTube"),
        ]
        for filter_name, intended, other in cases:
            with self.subTest(filter_name=filter_name):
                options = _FakeOptionsContainer([
                    _FakeButton(intended),
                    _FakeButton(other),
                ])
                popup = _FakePopupRoot()
                page = Mock()
                with patch(
                    "main._open_search_filter_options",
                    return_value=(popup, options),
                ), patch("main._select_verified_button") as select_option, patch(
                    "main._selection_class_evidence",
                    side_effect=[{"status": "Yes"}, {"status": "No"}],
                ), patch("main._apply_filter_popup") as apply_filters:
                    _select_single_filter_option(
                        page,
                        filter_name,
                        intended,
                        intended,
                    )
                select_option.assert_called_once()
                apply_filters.assert_called_once_with(
                    page,
                    popup,
                    filter_name,
                )

    def test_niche_popup_uses_unique_dialog_and_observed_options_container(self) -> None:
        option_buttons = [Mock(), Mock()]
        for button in option_buttons:
            button.is_visible.return_value = True
        container = Mock()
        container.is_visible.return_value = True
        all_buttons = Mock()
        all_buttons.count.return_value = len(option_buttons)
        all_buttons.nth.side_effect = option_buttons
        pressed_buttons = Mock()
        pressed_buttons.count.return_value = len(option_buttons)
        container.locator.side_effect = {
            "button": all_buttons,
            "button[aria-pressed]": pressed_buttons,
        }.__getitem__
        candidate_containers = Mock()
        candidate_containers.count.return_value = 1
        candidate_containers.nth.return_value = container
        dialog = Mock()
        dialog.is_visible.return_value = True
        dialog.locator.return_value = candidate_containers
        dialogs = Mock()
        dialogs.count.return_value = 1
        dialogs.nth.return_value = dialog
        body = Mock()
        body.evaluate.return_value = [{
            "role": "dialog",
            "niche_option_containers": [{
                "button_count": 2,
                "aria_pressed_count": 2,
            }],
        }]
        page = Mock()
        page.locator.return_value = body
        page.get_by_role.return_value = dialogs

        root, options = _identify_niche_popup(page)

        self.assertIs(root, dialog)
        self.assertIs(options, container)
        dialog.locator.assert_called_once_with(
            "div.flex.flex-wrap.gap-1\\.5"
        )

    def test_niche_popup_rejects_ambiguous_dialog_or_options_container(self) -> None:
        body = Mock()
        body.evaluate.return_value = [
            {"role": "dialog", "id": "one"},
            {"role": "dialog", "id": "two"},
        ]
        page = Mock()
        page.locator.return_value = body
        ambiguous_dialogs = Mock()
        ambiguous_dialogs.count.return_value = 2
        ambiguous_dialog = Mock(is_visible=Mock(return_value=True))
        ambiguous_dialogs.nth.return_value = ambiguous_dialog
        page.get_by_role.return_value = ambiguous_dialogs

        with self.assertRaisesRegex(SearchAttemptError, "visible Niche role=dialog"):
            _identify_niche_popup(page)

        page = Mock()
        page.locator.return_value.evaluate.return_value = [{
            "role": "dialog",
            "niche_option_containers": [],
        }]
        container1 = Mock(is_visible=Mock(return_value=True))
        container2 = Mock(is_visible=Mock(return_value=True))
        candidates = Mock()
        candidates.count.return_value = 2
        candidates.nth.return_value = container1
        dialog = Mock(is_visible=Mock(return_value=True))
        dialog.locator.return_value = candidates
        dialogs = Mock()
        dialogs.count.return_value = 1
        dialogs.nth.return_value = dialog
        page.get_by_role.return_value = dialogs

        with self.assertRaisesRegex(SearchAttemptError, "Niche options container"):
            _identify_niche_popup(page)


    def test_filter_mismatch_stops_before_search_button_lookup(self) -> None:
        page = Mock()
        page.is_closed.return_value = False
        page.url = CREATOR_SEARCH_URL
        page.evaluate.return_value = True
        browser = Mock()
        browser.is_connected.return_value = True
        combination = {
            "state": "Karnataka",
            "city": "Mysuru",
            "niche": "AI",
            "follower_preset": "Nano",
            "min_followers": 0,
            "max_followers": 10_000,
        }
        follower_presets = [{
            "name": "Nano",
            "min_followers": 0,
            "max_followers": 10_000,
            "max_is_open_ended": False,
            "evidence": {"option_text": "Nano 0–10K"},
        }]
        with patch("main._creator_search_page_responsive", return_value=True), patch(
            "main._offline_message_visible",
            return_value=False,
        ), patch("main._select_location_combination"), patch(
            "main._select_single_filter_option",
        ), patch(
            "main._verify_displayed_filter_summary",
            return_value=False,
        ):
            with self.assertRaisesRegex(SearchAttemptError, "Search was not clicked"):
                _execute_search_combination(
                    page,
                    browser,
                    combination,
                    ["AI"],
                    follower_presets,
                )
        page.get_by_role.assert_not_called()

    def test_filter_request_failure_stops_before_search(self) -> None:
        page = Mock()
        page.is_closed.return_value = False
        page.url = CREATOR_SEARCH_URL
        page.evaluate.return_value = True
        listeners: Dict[str, Any] = {}

        def capture_listener(event_name: str, listener: Any) -> None:
            listeners[event_name] = listener

        page.on.side_effect = capture_listener
        browser = Mock()
        browser.is_connected.return_value = True
        combination = {
            "state": "Karnataka",
            "city": "Mysuru",
            "niche": "AI",
            "follower_preset": "Nano",
            "min_followers": 0,
            "max_followers": 10_000,
        }
        follower_presets = [{
            "name": "Nano",
            "min_followers": 0,
            "max_followers": 10_000,
            "max_is_open_ended": False,
            "evidence": {"option_text": "Nano 0–10K"},
        }]

        def fail_during_location_apply(*_args: Any) -> None:
            self.assertEqual(
                set(listeners),
                {"request", "response", "requestfailed", "console"},
            )
            listeners["requestfailed"](
                Mock(
                    url="https://app.kriyah.ai/creators?country=IN",
                    method="GET",
                    resource_type="fetch",
                    failure="net::ERR_ABORTED",
                )
            )

        with patch("builtins.print"), patch(
            "main._creator_search_page_responsive",
            return_value=True,
        ), patch(
            "main._offline_message_visible",
            return_value=False,
        ), patch(
            "main._select_location_combination",
            side_effect=fail_during_location_apply,
        ), patch(
            "main._select_single_filter_option",
        ), patch(
            "main._verify_displayed_filter_summary",
            return_value=True,
        ):
            with self.assertRaisesRegex(SearchAttemptError, "Search was not clicked"):
                _execute_search_combination(
                    page,
                    browser,
                    combination,
                    ["AI"],
                    follower_presets,
                )

        page.get_by_role.assert_not_called()

    def test_unknown_browser_connectivity_stops_before_filter_selection(self) -> None:
        page = Mock()
        page.is_closed.return_value = False
        page.url = CREATOR_SEARCH_URL
        browser = Mock()
        browser.is_connected.return_value = True
        with patch(
            "main._creator_search_page_responsive",
            return_value=True,
        ), patch(
            "main._offline_message_visible",
            return_value=True,
        ), patch(
            "main._select_location_combination",
        ) as select_location:
            with self.assertRaisesRegex(SearchAttemptError, "connectivity"):
                _execute_search_combination(
                    page,
                    browser,
                    {
                        "state": "Karnataka",
                        "city": "Mysuru",
                        "niche": "AI",
                        "follower_preset": "Nano",
                    },
                    ["AI"],
                    [],
                )
        select_location.assert_not_called()
        page.get_by_role.assert_not_called()

    def test_live_filter_verification_runs_all_filters_without_search(self) -> None:
        page = Mock()
        combination = {
            "state": "Karnataka",
            "city": "Mysuru",
            "niche": "Travel",
            "follower_preset": "Nano",
        }
        with patch("builtins.print"), patch(
            "main._select_location_combination",
        ) as select_location, patch(
            "main._select_single_filter_option",
        ) as select_filter:
            _run_filter_verification_steps(
                page,
                combination,
                "Nano 0–10K",
            )

        select_location.assert_called_once_with(page, combination)
        self.assertEqual(
            select_filter.call_args_list,
            [
                call(
                    page,
                    "Niche",
                    "Travel",
                    "Travel",
                ),
                call(
                    page,
                    "Followers",
                    "Nano 0–10K",
                    "Nano",
                ),
            ],
        )
        page.get_by_role.assert_not_called()

    def test_live_filter_verification_selects_the_requested_platform(self) -> None:
        page = Mock()
        combination = {
            "state": "Karnataka",
            "city": "Mysuru",
            "niche": "Travel",
            "follower_preset": "Nano",
            "platform": "Instagram",
        }
        with patch("builtins.print"), patch(
            "main._select_location_combination",
        ), patch("main._select_single_filter_option") as select_filter:
            _run_filter_verification_steps(
                page,
                combination,
                "Nano 0–10K",
            )
        self.assertEqual(
            [call_args.args[1] for call_args in select_filter.call_args_list],
            ["Niche", "Platform", "Followers"],
        )
        self.assertEqual(
            select_filter.call_args_list[1].args[2:4],
            ("Instagram", "Instagram"),
        )

    def test_live_filter_verification_stops_after_first_filter_error(self) -> None:
        page = Mock()
        combination = {
            "state": "Karnataka",
            "city": "Mysuru",
            "niche": "Travel",
            "follower_preset": "Nano",
        }
        with patch("builtins.print"), patch(
            "main._print_live_filter_diagnostics",
        ) as diagnostics, patch(
            "main._select_location_combination",
            side_effect=SearchAttemptError("Location verification failed."),
        ) as select_location, patch(
            "main._select_single_filter_option",
        ) as select_filter:
            with self.assertRaisesRegex(
                SearchAttemptError,
                "stopped at Location",
            ):
                _run_filter_verification_steps(
                    page,
                    combination,
                    "Nano 0–10K",
                )

        select_location.assert_called_once_with(page, combination)
        diagnostics.assert_called_once_with(page, "Location")
        select_filter.assert_not_called()
        page.get_by_role.assert_not_called()

    def test_discovery_json_files_are_read_only_during_combination_loading(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            platforms_path = Path(temporary_directory) / "platforms.json"
            platforms_path.write_text(
                json.dumps({
                    "status": "completed",
                    "scrolling_completed": True,
                    "platforms": ["Instagram", "YouTube"],
                }),
                encoding="utf-8",
            )
            with patch("main.PLATFORMS_JSON_PATH", platforms_path):
                paths = (
                    RESULTS_JSON_PATH,
                    NICHES_JSON_PATH,
                    FOLLOWER_PRESETS_JSON_PATH,
                    platforms_path,
                )
                before = {
                    path: hashlib.sha256(path.read_bytes()).digest()
                    for path in paths
                }
                combinations = _load_search_combinations()
                after = {
                    path: hashlib.sha256(path.read_bytes()).digest()
                    for path in paths
                }
            self.assertEqual(len(combinations), 101_970)
            self.assertEqual(before, after)



if __name__ == "__main__":
    unittest.main()
