import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Pattern, Set, Tuple
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import (
    Page,
    Request,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    Locator,
    sync_playwright,
)

from search_storage import (
    begin_history_attempt,
    ensure_search_storage,
    export_csv as export_search_history_csv,
    export_xlsx as export_search_history_xlsx,
    finish_history_attempt,
    serve_dashboard,
)


LOGIN_URL = "https://app.kriyah.ai/login"
CREATOR_SEARCH_URL = (
    "https://app.kriyah.ai/cmwuipfuw0c4lcvepq773lb4v/creators"
)
RESULTS_JSON_PATH = Path(__file__).with_name("india_states_cities.json")
NICHES_JSON_PATH = Path(__file__).with_name("kriyah_niches.json")
FOLLOWER_PRESETS_JSON_PATH = Path(__file__).with_name(
    "kriyah_follower_presets.json"
)
PLATFORMS_JSON_PATH = Path(__file__).with_name("kriyah_platforms.json")
SEARCH_CHECKPOINT_PATH = Path(__file__).with_name(
    "kriyah_search_checkpoint.sqlite3"
)
SEARCH_PROGRESS_PATH = Path(__file__).with_name(
    "kriyah_search_progress.sqlite3"
)
NO_MATCH_CSV_PATH = Path(__file__).with_name(
    "no_creator_combinations.csv"
)
PAGE_RESPONSIVENESS_TIMEOUT_MS = 5000
DEFAULT_SEARCH_LIMIT = 2
DEFAULT_SEARCH_DELAY_SECONDS = 5.0
CONNECTION_RECOVERY_TIMEOUT_SECONDS = 20.0
CONNECTION_ONLINE_STABILITY_SECONDS = 3.0
CONNECTION_POLL_INTERVAL_SECONDS = 0.5
CONNECTION_PAGE_LOAD_TIMEOUT_MS = 5000
FILTER_APPLY_READY_TIMEOUT_SECONDS = 10.0
FILTER_APPLY_POLL_INTERVAL_MS = 250
MANUAL_LOCATION_APPLY_TIMEOUT_MS = 120000
DEFAULT_SEARCH_RESULT_TIMEOUT_SECONDS = 120.0
SEARCH_RESULT_STABILITY_SECONDS = 6.0
SEARCH_RESULT_POLL_INTERVAL_MS = 200
MAX_SEARCH_ATTEMPTS = 3
PENDING_FILTER_STATUS_MESSAGE = "1 filter change not applied yet"
PENDING_FILTER_STATUS_PATTERN = re.compile(
    r"\b\d+\s+filter changes?\s+not applied yet\b",
    re.IGNORECASE,
)
SEARCH_CSV_COLUMNS = (
    "Country",
    "State",
    "City",
    "Niche",
    "Follower Range",
    "Search Date",
)
NO_CREATOR_CSV_KEY_COLUMNS = (
    "country",
    "state",
    "city",
    "niche",
    "follower_preset",
)
FILTER_CONTROL_ROLES = (
    "button",
    "combobox",
    "textbox",
    "searchbox",
    "option",
    "radio",
    "checkbox",
)
FILTER_NAMES = (
    "Country",
    "State",
    "City",
    "Location",
    "Niche",
    "Followers",
    "Platform",
)
MANUAL_FOLLOWER_RANGES = {
    "Nano": (0, 10_000, False),
    "Micro": (10_000, 100_000, False),
    "Mid": (100_000, 500_000, False),
    "Macro": (500_000, 1_000_000, False),
    "Mega": (1_000_000, None, True),
}


def _is_creator_search_url(url: str) -> bool:
    parsed_url = urlsplit(url)
    return (
        parsed_url.scheme == "https"
        and parsed_url.hostname == "app.kriyah.ai"
        and parsed_url.path.rstrip("/").split("/")[-1] == "creators"
    )


def _creator_search_route_evidence(url: str) -> Dict[str, Any]:
    try:
        parsed_url = urlsplit(url)
        safe_url = _safe_diagnostic_url(url)
        pathname = parsed_url.path
        safe_parsed_url = urlsplit(safe_url["url"])
        safe_path = safe_parsed_url.path
        hash_present = bool(parsed_url.fragment)
        return {
            "is_creator_search_route": _is_creator_search_url(url),
            "scheme": parsed_url.scheme,
            "hostname": parsed_url.hostname,
            "pathname": pathname,
            "safe_path": safe_path,
            "query_keys": safe_url["query_keys"],
            "hash_present": hash_present,
            "hash_value": "[REDACTED]" if hash_present else None,
        }
    except (AttributeError, ValueError) as error:
        return {
            "is_creator_search_route": False,
            "pathname": "unavailable",
            "query_keys": [],
            "hash_present": False,
            "hash_value": None,
            "error": type(error).__name__,
        }


def _wait_for_creator_search_route_settled(
    page: Page,
    timeout_ms: int = 10000,
) -> bool:
    try:
        page.wait_for_function(
            """() => {
                const pathname = location.pathname.replace(/\\/+$/, "");
                return ["interactive", "complete"].includes(document.readyState) &&
                    location.hostname === "app.kriyah.ai" &&
                    pathname.endsWith("/creators");
            }""",
            timeout=timeout_ms,
        )
        return _is_creator_search_url(page.url)
    except PlaywrightError:
        return False


def _offline_notice_evidence(page: Page) -> Dict[str, Any]:
    return page.evaluate(
        """() => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const escapeCss = value => window.CSS && CSS.escape
                ? CSS.escape(value)
                : value.replace(/[^a-zA-Z0-9_-]/g, "\\\\$&");
            const selectorFor = element => {
                if (element.id) return "#" + escapeCss(element.id);
                for (const attr of ["data-testid", "data-state", "role"]) {
                    const value = element.getAttribute(attr);
                    if (value) {
                        return `${element.tagName.toLowerCase()}[${attr}=${JSON.stringify(value)}]`;
                    }
                }
                const classes = typeof element.className === "string"
                    ? element.className.trim().split(/\\s+/)
                        .filter(Boolean).slice(0, 3)
                    : [];
                return element.tagName.toLowerCase() +
                    classes.map(name => "." + escapeCss(name)).join("");
            };
            const phrasePattern =
                /^You're offline\\. Check your internet connection(?:$|\\b)/i;
            const detailsFor = element => {
                const rect = element.getBoundingClientRect();
                let clipLeft = Math.max(0, rect.left);
                let clipTop = Math.max(0, rect.top);
                let clipRight = Math.min(window.innerWidth, rect.right);
                let clipBottom = Math.min(window.innerHeight, rect.bottom);
                let visible = element.getClientRects().length > 0 &&
                    rect.width > 0 && rect.height > 0;
                const clippingAncestors = [];
                for (
                    let current = element;
                    current instanceof HTMLElement;
                    current = current.parentElement
                ) {
                    const style = getComputedStyle(current);
                    if (
                        style.display === "none" ||
                        style.visibility === "hidden" ||
                        Number(style.opacity) === 0 ||
                        current.hidden ||
                        current.getAttribute("aria-hidden") === "true"
                    ) visible = false;
                    const overflowX = style.overflowX;
                    const overflowY = style.overflowY;
                    if (
                        ["hidden", "clip", "auto", "scroll"].includes(overflowX) ||
                        ["hidden", "clip", "auto", "scroll"].includes(overflowY)
                    ) {
                        const ancestorRect = current.getBoundingClientRect();
                        clippingAncestors.push({
                            selector: selectorFor(current),
                            class_name: typeof current.className === "string"
                                ? current.className
                                : "",
                            overflow_x: overflowX,
                            overflow_y: overflowY,
                            grid_template_rows: style.gridTemplateRows,
                            transition: style.transition,
                            animation_name: style.animationName,
                            rect: {
                                x: Math.round(ancestorRect.x),
                                y: Math.round(ancestorRect.y),
                                width: Math.round(ancestorRect.width),
                                height: Math.round(ancestorRect.height),
                            },
                        });
                        if (["hidden", "clip", "auto", "scroll"].includes(overflowX)) {
                            clipLeft = Math.max(clipLeft, ancestorRect.left);
                            clipRight = Math.min(clipRight, ancestorRect.right);
                        }
                        if (["hidden", "clip", "auto", "scroll"].includes(overflowY)) {
                            clipTop = Math.max(clipTop, ancestorRect.top);
                            clipBottom = Math.min(clipBottom, ancestorRect.bottom);
                        }
                    }
                }
                const clippedRect = {
                    x: Math.round(clipLeft),
                    y: Math.round(clipTop),
                    width: Math.max(0, Math.round(clipRight - clipLeft)),
                    height: Math.max(0, Math.round(clipBottom - clipTop)),
                };
                const clipped = clippedRect.width === 0 || clippedRect.height === 0;
                return {
                    selector: selectorFor(element),
                    tag: element.tagName.toLowerCase(),
                    id: element.id || "",
                    class_name: typeof element.className === "string"
                        ? element.className
                        : "",
                    role: element.getAttribute("role") || "",
                    aria_label: element.getAttribute("aria-label") || "",
                    text: normalize(element.innerText || ""),
                    visible: visible && !clipped,
                    visibility_reason: !visible
                        ? "hidden-by-style-or-ancestor"
                        : clipped ? "clipped-or-outside-viewport" : "visible",
                    rect: {
                        x: Math.round(rect.x),
                        y: Math.round(rect.y),
                        width: Math.round(rect.width),
                        height: Math.round(rect.height),
                    },
                    clipped_rect: clippedRect,
                    clipping_ancestors: clippingAncestors,
                };
            };
            const matches = [];
            for (const element of document.body.querySelectorAll("*")) {
                if (["SCRIPT", "STYLE", "NOSCRIPT"].includes(element.tagName)) {
                    continue;
                }
                const text = normalize(Array.from(element.childNodes)
                    .filter(node => node.nodeType === Node.TEXT_NODE)
                    .map(node => node.textContent || "")
                    .join(" "));
                if (!phrasePattern.test(text)) continue;
                matches.push(detailsFor(element));
            }
            const visibleMatches = matches.filter(match => match.visible);
            return {
                status: visibleMatches.length ? "OFFLINE" : "ONLINE",
                matching_elements: matches,
                visible_matching_elements: visibleMatches,
                document_ready_state: document.readyState,
                url: location.href,
            };
        }"""
    )


def _save_offline_diagnostic_screenshot(page: Page, status: str) -> None:
    screenshot_path = Path(__file__).with_name(
        f"kriyah_offline_{status.lower()}_{time.time_ns()}.png"
    )
    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
    except (PlaywrightError, AttributeError) as error:
        print(
            f"[Offline diagnostic] Could not save {status} screenshot "
            f"({type(error).__name__}: {error}).",
            file=sys.stderr,
        )
        return
    print(f"[Offline diagnostic] Screenshot: {screenshot_path}")


def _read_offline_notice_status(
    page: Page,
) -> Tuple[Optional[bool], Optional[Dict[str, Any]], Optional[str]]:
    try:
        evidence = _offline_notice_evidence(page)
    except PlaywrightError as error:
        return None, None, f"{type(error).__name__}: {error}"
    except (AttributeError, TypeError, ValueError) as error:
        return None, None, f"{type(error).__name__}: {error}"

    if not isinstance(evidence, dict):
        return (
            None,
            None,
            "Inspection did not return a structured element report "
            f"({type(evidence).__name__}).",
        )

    status = evidence.get("status")
    if status == "OFFLINE":
        return True, evidence, None
    if status == "ONLINE":
        return False, evidence, None
    return None, evidence, "Inspection returned an unrecognized status."


def _offline_message_visible(page: Page) -> Optional[bool]:
    offline_status, evidence, error = _read_offline_notice_status(page)
    if offline_status is True:
        print(
            "[Offline diagnostic] Offline banner is visible; this does not "
            "establish browser or Kriyah connectivity: "
            + json.dumps(
                evidence.get("visible_matching_elements", [])
                if evidence is not None
                else [],
                ensure_ascii=False,
            )
        )
        _save_offline_diagnostic_screenshot(page, "NOTICE_VISIBLE")
        return True
    if offline_status is False:
        return False

    if evidence is not None:
        detail = json.dumps(evidence, ensure_ascii=False)
    else:
        detail = error or "No diagnostic evidence was available."
    print(f"[Offline diagnostic] UNKNOWN: {detail}", file=sys.stderr)
    _save_offline_diagnostic_screenshot(page, "UNKNOWN")
    return None


def _stabilize_connection_after_login(
    page: Page,
    context: str,
) -> Optional[bool]:
    started_at = time.monotonic()
    deadline = started_at + CONNECTION_RECOVERY_TIMEOUT_SECONDS
    last_reported_status: Optional[str] = None
    last_evidence: Optional[Dict[str, Any]] = None
    no_notice_candidate_since: Optional[float] = None

    def report_transition(
        status: str,
        evidence: Optional[Dict[str, Any]],
        reason: Optional[str] = None,
    ) -> None:
        nonlocal last_reported_status, last_evidence
        last_evidence = evidence
        if status == last_reported_status:
            return
        timestamp = datetime.now(timezone.utc).isoformat(
            timespec="milliseconds"
        )
        message = f"[{timestamp}] [Connection stabilization: {context}] {status}"
        if reason:
            message += f" — {reason}"
        if evidence is not None:
            message += ": " + json.dumps(evidence, ensure_ascii=False)
        print(message)
        if status == "OFFLINE_WARNING_UNCONFIRMED":
            _save_offline_diagnostic_screenshot(page, "NOTICE_VISIBLE")
        elif status == "UNKNOWN":
            _save_offline_diagnostic_screenshot(page, status)
        last_reported_status = status

    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    print(
        f"[{timestamp}] [Connection stabilization: {context}] "
        f"Waiting for page load and app initialization "
        f"(recovery limit {CONNECTION_RECOVERY_TIMEOUT_SECONDS:g}s; "
        f"no reloads)."
    )
    load_timeout_ms = min(
        CONNECTION_PAGE_LOAD_TIMEOUT_MS,
        max(1, int((deadline - time.monotonic()) * 1000)),
    )
    try:
        page.wait_for_load_state("load", timeout=load_timeout_ms)
    except PlaywrightTimeoutError:
        timestamp = datetime.now(timezone.utc).isoformat(
            timespec="milliseconds"
        )
        print(
            f"[{timestamp}] [Connection stabilization: {context}] "
            "Load event is still pending; continuing bounded observation."
        )
    except PlaywrightError as error:
        report_transition(
            "UNKNOWN",
            None,
            f"Could not wait for page load ({type(error).__name__}: {error})",
        )
        return None

    while time.monotonic() < deadline:
        observed_at = time.monotonic()
        offline_status, evidence, error = _read_offline_notice_status(page)
        if offline_status is None:
            no_notice_candidate_since = None
            report_transition(
                "UNKNOWN",
                evidence,
                error or "Offline notice status could not be determined.",
            )
            return None

        if offline_status:
            no_notice_candidate_since = None
            report_transition(
                "OFFLINE_WARNING_UNCONFIRMED",
                evidence,
                "A visible application banner is not proof of browser "
                "connectivity loss or a failed Kriyah request.",
            )
        else:
            page_url = evidence.get("url") if evidence is not None else None
            ready_state = (
                evidence.get("document_ready_state")
                if evidence is not None
                else None
            )
            page_initialized = (
                isinstance(page_url, str) and
                _is_creator_search_url(page_url) and
                ready_state == "complete"
            )
            if not page_initialized:
                no_notice_candidate_since = None
                report_transition(
                    "UNKNOWN",
                    evidence,
                    "Creator page or document has not finished initializing.",
                )
            else:
                if no_notice_candidate_since is None:
                    no_notice_candidate_since = observed_at
                report_transition(
                    "NO_VISIBLE_NOTICE_CANDIDATE",
                    evidence,
                    "No visible offline notice; verifying continuous stability. "
                    "This does not independently confirm Kriyah connectivity.",
                )
                if (
                    observed_at - no_notice_candidate_since >=
                    CONNECTION_ONLINE_STABILITY_SECONDS
                ):
                    final_status, final_evidence, final_error = (
                        _read_offline_notice_status(page)
                    )
                    final_page_ready = (
                        final_status is False and
                        final_evidence is not None and
                        final_evidence.get("document_ready_state") == "complete" and
                        isinstance(final_evidence.get("url"), str) and
                        _is_creator_search_url(final_evidence["url"])
                    )
                    if final_page_ready:
                        report_transition(
                            "NO_VISIBLE_NOTICE_STABLE",
                            final_evidence,
                            "Offline notice remained absent for the stability "
                            "period; no claim is made from navigator.onLine alone.",
                        )
                        return False
                    if final_status is True:
                        no_notice_candidate_since = None
                        report_transition(
                            "OFFLINE_WARNING_UNCONFIRMED",
                            final_evidence,
                            "The application banner remains visible; "
                            "connectivity is not established by the banner.",
                        )
                    elif final_status is None:
                        report_transition(
                            "UNKNOWN",
                            final_evidence,
                            final_error or "Final status check was inconclusive.",
                        )
                        return None

        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                page.wait_for_timeout(
                    min(
                        CONNECTION_POLL_INTERVAL_SECONDS * 1000,
                        max(1, int(remaining * 1000)),
                    )
                )
            except PlaywrightError as error:
                report_transition(
                    "UNKNOWN",
                    last_evidence,
                    f"Page became unavailable during stabilization "
                    f"({type(error).__name__}: {error})",
                )
                return None

    final_timestamp = datetime.now(timezone.utc).isoformat(
        timespec="milliseconds"
    )
    if last_reported_status == "OFFLINE_WARNING_UNCONFIRMED":
        print(
            f"[{final_timestamp}] [Connection stabilization: {context}] "
            "Final status: UNKNOWN; the offline warning remained visible "
            "without evidence establishing whether browser connectivity "
            "or Kriyah requests failed during the "
            f"{CONNECTION_RECOVERY_TIMEOUT_SECONDS:g}s recovery window."
        )
        return None

    final_reason = (
        "Could not verify a stable online state before the recovery deadline."
    )
    report_transition("UNKNOWN", last_evidence, final_reason)
    final_timestamp = datetime.now(timezone.utc).isoformat(
        timespec="milliseconds"
    )
    print(
        f"[{final_timestamp}] [Connection stabilization: {context}] "
        f"Final status: UNKNOWN — {final_reason}"
    )
    return None


def _creator_search_page_responsive(
    page: Page,
    *,
    require_expected_url: bool = True,
    diagnostic_exception_types: Optional[List[str]] = None,
) -> bool:
    try:
        if (
            page.is_closed() or
            (
                require_expected_url and
                not _is_creator_search_url(page.url)
            )
        ):
            return False
        page.wait_for_function(
            """() => {
                const body = document.body;
                return ["interactive", "complete"].includes(document.readyState) &&
                    !!body && body.getClientRects().length > 0;
            }""",
            timeout=PAGE_RESPONSIVENESS_TIMEOUT_MS,
        )
        return True
    except PlaywrightError as error:
        if diagnostic_exception_types is None:
            print(
                f"Creator Search page responsiveness check failed: {error}",
                file=sys.stderr,
            )
        else:
            diagnostic_exception_types.append(type(error).__name__)
            print(
                "Creator Search page responsiveness check failed "
                f"({type(error).__name__}).",
                file=sys.stderr,
            )
        return False


def _location_popup_responsive(dialog: Locator) -> bool:
    try:
        if not dialog.is_visible():
            return False
        country_evidence = _country_section_evidence(dialog)
        india_buttons = dialog.get_by_role("button", name="India", exact=True)
        visible_india_buttons = [
            india_buttons.nth(index)
            for index in range(india_buttons.count())
            if india_buttons.nth(index).is_visible()
        ]
        return (
            country_evidence["visible_country_text_count"] >= 1 and
            country_evidence["candidate_count"] == 1 and
            len(visible_india_buttons) == 1 and
            visible_india_buttons[0].is_enabled()
        )
    except PlaywrightError as error:
        print(f"Location popup responsiveness check failed: {error}", file=sys.stderr)
        return False


def _location_button_responsive(page: Page) -> bool:
    try:
        buttons = page.get_by_role(
            "button",
            name=re.compile(r"\bLocation\b", re.IGNORECASE),
        )
        visible_buttons = [
            buttons.nth(index)
            for index in range(buttons.count())
            if buttons.nth(index).is_visible()
        ]
        return len(visible_buttons) == 1 and visible_buttons[0].is_enabled()
    except PlaywrightError as error:
        print(f"Location control check failed: {error}", file=sys.stderr)
        return False


def _report_offline_notice(page: Page, context: str) -> Optional[bool]:
    offline_status = _offline_message_visible(page)
    status_text = (
        "UNKNOWN" if offline_status is None
        else "BANNER_VISIBLE" if offline_status
        else "BANNER_ABSENT"
    )
    print(f"Offline notice visibility ({context}): {status_text}")
    return offline_status


def _safe_diagnostic_url(url: str) -> Dict[str, Any]:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    authority = hostname
    if port is not None:
        authority = f"{authority}:{port}"
    safe_path = re.sub(
        r"(?<=/)[A-Za-z0-9._~-]{24,}(?=/|$)",
        "[REDACTED]",
        parsed.path,
    )
    safe_url = (
        f"{parsed.scheme}://{authority}{safe_path}"
        if parsed.scheme and authority
        else safe_path
    )
    query_keys = [
        part.split("=", 1)[0]
        for part in parsed.query.split("&")
        if part
    ]
    return {"url": safe_url, "query_keys": query_keys}


def _visible_offline_notice_texts(page: Page) -> Optional[List[str]]:
    return _offline_notice_texts_with_evidence(page)[0]


def _offline_notice_texts_with_evidence(
    page: Page,
) -> Tuple[Optional[List[str]], List[Dict[str, Any]]]:
    try:
        messages = page.get_by_text(
            "You're offline. Check your internet connection",
            exact=False,
        )
        visible_texts: List[str] = []
        matching_elements: List[Dict[str, Any]] = []
        for index in range(messages.count()):
            message = messages.nth(index)
            text = " ".join(message.inner_text(timeout=2000).split())
            if not re.match(
                r"^You're offline\. Check your internet connection(?:$|\b)",
                text,
                re.IGNORECASE,
            ):
                continue
            if hasattr(message, "evaluate"):
                element_details = message.evaluate(
                    """element => {
                        const selectorFor = current => current.id
                            ? "#" + CSS.escape(current.id)
                            : current.tagName.toLowerCase();
                        const rect = element.getBoundingClientRect();
                        let clipLeft = Math.max(0, rect.left);
                        let clipTop = Math.max(0, rect.top);
                        let clipRight = Math.min(window.innerWidth, rect.right);
                        let clipBottom = Math.min(window.innerHeight, rect.bottom);
                        let visible = element.getClientRects().length > 0 &&
                            rect.width > 0 && rect.height > 0;
                        const clippingAncestors = [];
                        for (
                            let current = element;
                            current instanceof HTMLElement;
                            current = current.parentElement
                        ) {
                            const style = getComputedStyle(current);
                            if (
                                style.display === "none" ||
                                style.visibility === "hidden" ||
                                Number(style.opacity) === 0 ||
                                current.hidden ||
                                current.getAttribute("aria-hidden") === "true"
                            ) visible = false;
                            if (
                                ["hidden", "clip", "auto", "scroll"].includes(style.overflowX) ||
                                ["hidden", "clip", "auto", "scroll"].includes(style.overflowY)
                            ) {
                                const ancestorRect = current.getBoundingClientRect();
                                clippingAncestors.push({
                                    selector: selectorFor(current),
                                    class_name: typeof current.className === "string"
                                        ? current.className
                                        : "",
                                    overflow_x: style.overflowX,
                                    overflow_y: style.overflowY,
                                    grid_template_rows: style.gridTemplateRows,
                                    transition: style.transition,
                                    animation_name: style.animationName,
                                    rect: {
                                        x: Math.round(ancestorRect.x),
                                        y: Math.round(ancestorRect.y),
                                        width: Math.round(ancestorRect.width),
                                        height: Math.round(ancestorRect.height),
                                    },
                                });
                                if (["hidden", "clip", "auto", "scroll"].includes(style.overflowX)) {
                                    clipLeft = Math.max(clipLeft, ancestorRect.left);
                                    clipRight = Math.min(clipRight, ancestorRect.right);
                                }
                                if (["hidden", "clip", "auto", "scroll"].includes(style.overflowY)) {
                                    clipTop = Math.max(clipTop, ancestorRect.top);
                                    clipBottom = Math.min(clipBottom, ancestorRect.bottom);
                                }
                            }
                        }
                        const style = getComputedStyle(element);
                        const clippedRect = {
                            x: Math.round(clipLeft),
                            y: Math.round(clipTop),
                            width: Math.max(0, Math.round(clipRight - clipLeft)),
                            height: Math.max(0, Math.round(clipBottom - clipTop)),
                        };
                        const clipped = clippedRect.width === 0 ||
                            clippedRect.height === 0;
                        return {
                            selector: selectorFor(element),
                            tag: element.tagName.toLowerCase(),
                            id: element.id || "",
                            class_name: typeof element.className === "string"
                                ? element.className
                                : "",
                            role: element.getAttribute("role") || "",
                            text: (element.innerText || "")
                                .replace(/\\s+/g, " ").trim(),
                            visible: visible && !clipped,
                            visibility_reason: !visible
                                ? "hidden-by-style-or-ancestor"
                                : clipped ? "clipped-or-outside-viewport" : "visible",
                            display: style.display,
                            visibility: style.visibility,
                            opacity: style.opacity,
                            rect: {
                                x: Math.round(rect.x),
                                y: Math.round(rect.y),
                                width: Math.round(rect.width),
                                height: Math.round(rect.height),
                            },
                            clipped_rect: clippedRect,
                            clipping_ancestors: clippingAncestors,
                        };
                    }"""
                )
                matching_elements.append(element_details)
                is_visible = element_details.get("visible") is True
            else:
                is_visible = message.is_visible()
                matching_elements.append({
                    "text": text,
                    "visible": is_visible,
                    "visibility_reason": (
                        "visible" if is_visible else "hidden-or-clipped"
                    ),
                    "details": "Element geometry is unavailable.",
                })
            if not is_visible:
                continue
            text = _redact_diagnostic_text(text)
            if text and text not in visible_texts:
                visible_texts.append(text)
        return visible_texts, matching_elements
    except PlaywrightError as error:
        print(
            "Could not read the visible offline notice "
            f"({type(error).__name__}).",
            file=sys.stderr,
        )
        return None, []


def _capture_offline_diagnostic_snapshot(
    page: Page,
    navigator_on_line: Optional[bool],
) -> Dict[str, Any]:
    try:
        ready_state = page.evaluate("() => document.readyState")
    except PlaywrightError as error:
        ready_state = None
        ready_state_error = type(error).__name__
    else:
        ready_state_error = None
    offline_texts, notice_elements = _offline_notice_texts_with_evidence(page)
    if offline_texts is None:
        notice_status = "UNKNOWN"
    elif offline_texts:
        notice_status = "VISIBLE"
    else:
        notice_status = "ABSENT"
    connectivity_assessment = _offline_connectivity_assessment(
        navigator_on_line,
        [],
        [],
        None if offline_texts is None else bool(offline_texts),
    )
    snapshot = {
        "navigator_onLine": navigator_on_line,
        "document_readyState": (
            ready_state if isinstance(ready_state, str) else None
        ),
        "offline_status": connectivity_assessment["status"],
        "offline_notice_status": notice_status,
        "offline_notice_visible": (
            None if offline_texts is None else bool(offline_texts)
        ),
        "offline_notice_texts": offline_texts,
        "offline_notice_elements": notice_elements,
        "connectivity_assessment": connectivity_assessment,
        "browser_connection_events": [],
        "kriyah_network_events": [],
        "ready_state_error": ready_state_error,
    }
    if notice_status == "VISIBLE":
        print(
            "[Offline diagnostic] Offline banner visible; connectivity "
            "requires browser and Kriyah network evidence: "
            + json.dumps(offline_texts, ensure_ascii=False)
        )
        _save_offline_diagnostic_screenshot(page, "NOTICE_VISIBLE")
    elif notice_status == "UNKNOWN":
        print(
            "[Offline diagnostic] UNKNOWN: exact notice text and visibility "
            "could not be determined."
        )
        _save_offline_diagnostic_screenshot(page, "UNKNOWN")
    print(
        "[Offline diagnostic snapshot] "
        + json.dumps(snapshot, ensure_ascii=False)
    )
    return snapshot


def _redact_diagnostic_text(text: str) -> str:
    redacted = re.sub(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*",
        "Bearer [REDACTED]",
        text,
    )
    redacted = re.sub(
        r"""(?i)(["']?authorization["']?\s*[:=]\s*["']?)(?:Bearer|Basic)\s+[^"'&,\s}]+""",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"""(?i)(["']?(?:cookie|set-cookie)["']?\s*[:=]\s*["']?)[^"'{}\r\n]+""",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"""(?i)(["']?(?:authorization|proxy-authorization|cookie|set-cookie|access_token|refresh_token|id_token|token|password|passwd|secret|api[_-]?key)["']?\s*[:=]\s*["']?)[^"'&,\s}]+""",
        r"\1[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"\b[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b",
        "[REDACTED_TOKEN]",
        redacted,
    )
    redacted = re.sub(
        r"\b[A-Za-z0-9+/=_-]{32,}\b",
        "[REDACTED_VALUE]",
        redacted,
    )
    return re.sub(
        r"https?://[^\s\"'<>]+",
        lambda match: _safe_diagnostic_url(match.group(0))["url"],
        redacted,
    )[:1000]


def _offline_connectivity_assessment(
    navigator_on_line: Optional[bool],
    browser_connection_events: List[Dict[str, Any]],
    network_events: List[Dict[str, Any]],
    offline_notice_visible: Optional[bool],
) -> Dict[str, Any]:
    latest_browser_status = next(
        (
            event.get("status")
            for event in reversed(browser_connection_events)
            if event.get("status") in {"ONLINE", "OFFLINE"}
        ),
        None,
    )
    successful_responses = [
        event
        for event in network_events
        if event.get("event") == "response"
        and isinstance(event.get("status"), int)
        and 200 <= event["status"] < 400
    ]
    genuine_failures = [
        event
        for event in network_events
        if event.get("is_failure") is True
        or event.get("failure") is True
        or event.get("event") == "websocket_error"
        or (
            event.get("event") == "response"
            and isinstance(event.get("status"), int)
            and event["status"] >= 400
        )
    ]
    browser_connectivity_lost = (
        navigator_on_line is False or latest_browser_status == "OFFLINE"
    )
    if genuine_failures:
        status = "GENUINE_KRIYAH_API_OR_NETWORK_FAILURE"
    elif successful_responses and offline_notice_visible is True:
        status = "SUCCESSFUL_KRIYAH_RESPONSE_WITH_VISIBLE_OFFLINE_BANNER"
    elif successful_responses:
        status = "KRIYAH_CONNECTIVITY_CONFIRMED"
    elif browser_connectivity_lost:
        status = "CONFIRMED_BROWSER_CONNECTIVITY_LOSS"
    elif offline_notice_visible is True:
        status = "OFFLINE_WARNING_UNCONFIRMED"
    else:
        status = "CONNECTIVITY_UNCONFIRMED"
    return {
        "status": status,
        "navigator_onLine": navigator_on_line,
        "latest_browser_connection_event": latest_browser_status,
        "browser_connectivity_loss_signal": browser_connectivity_lost,
        "offline_notice_visible": offline_notice_visible,
        "successful_kriyah_response_count": len(successful_responses),
        "genuine_kriyah_failure_count": len(genuine_failures),
    }


class _NetworkDiagnostics:
    _BROWSER_EVENT_MARKER = "__KRIYAH_BROWSER_CONNECTION__:"

    def __init__(self, page: Page) -> None:
        self.page = page
        self.events: List[Dict[str, Any]] = []
        self.navigator_on_line: Optional[bool] = None
        self.navigator_on_line_at_start: Optional[bool] = None
        self.navigator_on_line_error: Optional[str] = None
        self._request_sequence = 0
        self._request_states: Dict[int, Dict[str, Any]] = {}
        self.phase_markers: List[Dict[str, Any]] = []
        self._listeners = {
            "request": self._on_request,
            "response": self._on_response,
            "requestfailed": self._on_request_failed,
            "console": self._on_console,
        }
        self._websocket_listener_attached = False
        self._started = False

    def mark_phase(
        self,
        phase_name: str,
        *,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        observed_at = time.monotonic()
        event_count = len(self.events)
        try:
            page_state = _capture_search_phase_state(self.page)
        except (
            PlaywrightError,
            AttributeError,
            TypeError,
            ValueError,
        ) as error:
            page_state = {
                "diagnostic_capture_error": type(error).__name__,
            }
        previous_at = (
            self.phase_markers[-1]["monotonic_at"]
            if self.phase_markers
            else observed_at
        )
        first_at = (
            self.phase_markers[0]["monotonic_at"]
            if self.phase_markers
            else observed_at
        )
        marker = {
            "name": phase_name,
            "observed_at": datetime.now(timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "monotonic_at": observed_at,
            "elapsed_since_previous_ms": round(
                (observed_at - previous_at) * 1000,
                1,
            ),
            "elapsed_since_first_phase_ms": round(
                (observed_at - first_at) * 1000,
                1,
            ),
            "event_count": event_count,
            "page_state": page_state,
        }
        if details:
            marker["details"] = details
        self.phase_markers.append(marker)
        print(
            "[Search phase] "
            + json.dumps(
                {
                    key: value
                    for key, value in marker.items()
                    if key != "monotonic_at"
                },
                ensure_ascii=False,
            )
        )

    def report_phase_correlations(self) -> None:
        if not self.phase_markers:
            return

        phase_times = [
            (marker["monotonic_at"], marker["name"])
            for marker in self.phase_markers
        ]

        def phase_at(observed_at: Optional[float]) -> str:
            if observed_at is None or observed_at < phase_times[0][0]:
                return "before_first_phase"
            current_phase = phase_times[0][1]
            for phase_at_time, phase_name in phase_times:
                if phase_at_time > observed_at:
                    break
                current_phase = phase_name
            return current_phase

        correlated_requests = []
        first_phase_at = phase_times[0][0]
        for state in self._request_states.values():
            request = state.get("request")
            try:
                safe_url = _safe_diagnostic_url(request.url)["url"]
                endpoint_path = urlsplit(safe_url).path
            except (PlaywrightError, AttributeError, ValueError):
                endpoint_path = "unavailable"
            started_at = state.get("started_at")
            response_at = state.get("response_at")
            failed_at = state.get("failed_at")
            terminal_at = response_at if response_at is not None else failed_at
            failure_event = state.get("failure_event") or {}
            request_id = state.get("request_id")
            correlated_requests.append({
                "request_id": request_id,
                "method": state.get("method"),
                "resource_type": state.get("resource_type"),
                "endpoint_path": endpoint_path,
                "events": [
                    event.get("event")
                    for event in self.events
                    if event.get("request_id") == request_id
                ],
                "http_status": state.get("response_status"),
                "successful_response_before_cancellation": (
                    state.get("response_status") is not None and
                    state.get("response_status") < 400 and
                    state.get("response_at") is not None and
                    state.get("failed_at") is not None and
                    state["response_at"] <= state["failed_at"]
                ),
                "response_received": state.get("response_at") is not None,
                "failure_classification": failure_event.get(
                    "classification"
                ),
                "failure_reason": _redact_diagnostic_text(
                    state.get("failure_reason") or ""
                ) or None,
                "request_phase": phase_at(started_at),
                "response_phase": phase_at(response_at),
                "failure_phase": phase_at(failed_at),
                "response_or_failure_phase": phase_at(terminal_at),
                "request_elapsed_ms_from_first_phase": (
                    round((started_at - first_phase_at) * 1000, 1)
                    if started_at is not None
                    else None
                ),
                "response_elapsed_ms_from_first_phase": (
                    round((response_at - first_phase_at) * 1000, 1)
                    if response_at is not None
                    else None
                ),
                "failure_elapsed_ms_from_first_phase": (
                    round((failed_at - first_phase_at) * 1000, 1)
                    if failed_at is not None
                    else None
                ),
                "request_duration_ms": (
                    round((terminal_at - started_at) * 1000, 1)
                    if terminal_at is not None and started_at is not None
                    else None
                ),
                "still_pending_at_report": (
                    response_at is None and failed_at is None
                ),
            })

        print(
            "[Search phase correlation] "
            + json.dumps(
                {
                    "phases": [
                        {
                            key: value
                            for key, value in marker.items()
                            if key != "monotonic_at"
                        }
                        for marker in self.phase_markers
                    ],
                    "requests": correlated_requests,
                },
                ensure_ascii=False,
            )
        )

    def connectivity_evidence(
        self,
        offline_notice_visible: Optional[bool],
    ) -> Dict[str, Any]:
        current_navigator_error = None
        try:
            current_navigator_on_line = self.page.evaluate(
                "() => navigator.onLine"
            )
        except (PlaywrightError, AttributeError, TypeError, ValueError) as error:
            current_navigator_error = type(error).__name__
        else:
            if isinstance(current_navigator_on_line, bool):
                self.navigator_on_line = current_navigator_on_line
        self._resolve_cancellations()
        browser_events = [
            event for event in self.events
            if event.get("event") == "browser_connection"
        ]
        network_events = [
            event for event in self.events
            if event.get("event") in {
                "request",
                "response",
                "requestfailed",
                "websocket_open",
                "websocket_error",
                "console",
            }
            and (
                event.get("event") != "console"
                or event.get("failure") is True
            )
        ]
        correlations = []
        for state in self._request_states.values():
            request = state.get("request")
            try:
                safe_url = _safe_diagnostic_url(request.url)
            except (PlaywrightError, AttributeError, ValueError):
                safe_url = {"url": "unavailable", "query_keys": []}
            failure_event = state.get("failure_event") or {}
            response_status = state.get("response_status")
            correlations.append({
                "request_id": state.get("request_id"),
                **safe_url,
                "method": state.get("method"),
                "resource_type": state.get("resource_type"),
                "response_status": response_status,
                "response_received": state.get("response_at") is not None,
                "request_failed": state.get("failed_at") is not None,
                "successful_response_before_cancellation": (
                    isinstance(response_status, int) and
                    200 <= response_status < 400 and
                    state.get("response_at") is not None and
                    state.get("failed_at") is not None and
                    state["response_at"] <= state["failed_at"]
                ),
                "failure_classification": failure_event.get(
                    "classification"
                ),
                "cancellation_reason": failure_event.get(
                    "cancellation_reason"
                ),
            })
        return {
            **_offline_connectivity_assessment(
                self.navigator_on_line,
                browser_events,
                network_events,
                offline_notice_visible,
            ),
            "navigator_onLine_at_start": self.navigator_on_line_at_start,
            "navigator_onLine_error": (
                current_navigator_error or self.navigator_on_line_error
            ),
            "browser_connection_events": browser_events,
            "kriyah_network_events": network_events,
            "request_correlations": correlations,
        }

    def start(self, *, report_online: bool = True) -> None:
        if self._started:
            raise RuntimeError("Network diagnostics are already attached.")
        self._started = True
        for event_name, listener in self._listeners.items():
            self.page.on(event_name, listener)
        if callable(getattr(type(self.page), "add_init_script", None)):
            self.page.on("websocket", self._on_websocket)
            self._websocket_listener_attached = True
            self._install_browser_connection_probe()
        else:
            print(
                "[Network diagnostic] Browser online/offline and WebSocket "
                "event hooks are unavailable in this page wrapper."
            )
        try:
            online = self.page.evaluate("() => navigator.onLine")
        except PlaywrightError as error:
            self.navigator_on_line_error = type(error).__name__
            print(
                "[Network diagnostic] navigator.onLine unavailable "
                f"({self.navigator_on_line_error})."
            )
        else:
            if online is True:
                online_text = "Yes"
                self.navigator_on_line = True
            elif online is False:
                online_text = "No"
                self.navigator_on_line = False
            else:
                online_text = "Unknown"
            self.navigator_on_line_at_start = self.navigator_on_line
            if report_online:
                print(
                    "[Network diagnostic] Browser navigator.onLine: "
                    f"{online_text} (browser connectivity hint only)."
                )
        print(
            "[Network diagnostic] Observing Kriyah fetch/XHR and WebSocket "
            "failures, browser online/offline events, and console errors; "
            "no requests are retried."
        )

    def _install_browser_connection_probe(self) -> None:
        script = f"""(() => {{
            const marker = {json.dumps(self._BROWSER_EVENT_MARKER)};
            if (window.__kriyahConnectionEventProbe) return;
            window.__kriyahConnectionEventProbe = true;
            window.addEventListener("online", () => {{
                console.info(marker + "ONLINE");
            }});
            window.addEventListener("offline", () => {{
                console.info(marker + "OFFLINE");
            }});
        }})()"""
        try:
            self.page.add_init_script(script)
        except (PlaywrightError, AttributeError) as error:
            print(
                "[Network diagnostic] Could not install refresh-persistent "
                f"browser connection hooks ({type(error).__name__}).",
                file=sys.stderr,
            )
        try:
            self.page.evaluate(script)
        except PlaywrightError as error:
            print(
                "[Network diagnostic] Could not attach browser connection "
                f"hooks to the current document ({type(error).__name__}).",
                file=sys.stderr,
            )

    def stop(self) -> None:
        if not self._started:
            return
        self._resolve_cancellations()
        for event_name, listener in self._listeners.items():
            try:
                self.page.remove_listener(event_name, listener)
            except PlaywrightError as error:
                print(
                    "[Network diagnostic] Could not detach "
                    f"{event_name} listener ({type(error).__name__}).",
                    file=sys.stderr,
                )
        if self._websocket_listener_attached:
            try:
                self.page.remove_listener("websocket", self._on_websocket)
            except PlaywrightError as error:
                print(
                    "[Network diagnostic] Could not detach websocket "
                    f"listener ({type(error).__name__}).",
                    file=sys.stderr,
                )
            self._websocket_listener_attached = False
        self._started = False
        print(
            f"[Network diagnostic] Captured {len(self.events)} relevant events."
        )
        self.report_phase_correlations()

    @staticmethod
    def _is_kriyah_host(url: str) -> bool:
        hostname = (urlsplit(url).hostname or "").lower()
        return hostname == "kriyah.ai" or hostname.endswith(".kriyah.ai")

    @staticmethod
    def _is_relevant(url: str, resource_type: str) -> bool:
        return (
            _NetworkDiagnostics._is_kriyah_host(url) and
            resource_type in {"xhr", "fetch", "websocket"}
        )

    def _request_event(
        self,
        event_name: str,
        request: Request,
        request_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            url = request.url
            resource_type = request.resource_type
            if not self._is_relevant(url, resource_type):
                return None
            return {
                "event": event_name,
                **_safe_diagnostic_url(url),
                "method": request.method,
                "resource_type": resource_type,
                **(
                    {"request_id": request_id}
                    if request_id is not None
                    else {}
                ),
            }
        except (PlaywrightError, ValueError) as error:
            return {
                "event": event_name,
                "details": "unavailable",
                "error_type": type(error).__name__,
            }

    def _request_state(self, request: Request) -> Dict[str, Any]:
        request_key = id(request)
        state = self._request_states.get(request_key)
        if state is not None and state["request"] is request:
            return state

        self._request_sequence += 1
        try:
            url = request.url
            parsed_url = urlsplit(url)
            endpoint = (
                parsed_url.hostname,
                parsed_url.path,
            )
        except (PlaywrightError, ValueError):
            endpoint = (None, None)
        try:
            method = request.method
            resource_type = request.resource_type
        except PlaywrightError:
            method = ""
            resource_type = ""
        try:
            frame = request.frame
        except PlaywrightError:
            frame = None
        try:
            is_navigation = request.is_navigation_request()
        except (PlaywrightError, AttributeError):
            is_navigation = False
        try:
            page_url = self.page.url
        except (PlaywrightError, AttributeError):
            page_url = None

        state = {
            "request": request,
            "request_id": self._request_sequence,
            "started_at": time.monotonic(),
            "method": method,
            "resource_type": resource_type,
            "endpoint": endpoint,
            "frame": frame,
            "is_navigation": is_navigation,
            "page_url": page_url,
            "response_status": None,
            "response_at": None,
            "response_content_type": None,
            "response_summary": None,
            "failed_at": None,
            "failure_reason": None,
            "failure_event": None,
        }
        self._request_states[request_key] = state
        return state

    def _on_request(self, request: Request) -> None:
        event = self._request_event("request", request)
        if event is None:
            return
        state = self._request_state(request)
        event["request_id"] = state["request_id"]
        self._record(event)

    def _on_response(self, response: Response) -> None:
        try:
            request = response.request
            url = response.url
            resource_type = request.resource_type
            if not self._is_relevant(url, resource_type):
                return
            state = self._request_state(request)
            status = response.status
            event = {
                "event": "response",
                **_safe_diagnostic_url(url),
                "method": request.method,
                "resource_type": resource_type,
                "request_id": state["request_id"],
                "status": status,
                "status_text": _redact_diagnostic_text(response.status_text),
                "content_type": _redact_diagnostic_text(
                    response.headers.get("content-type", "")
                ),
                "failure": status >= 400,
                "is_failure": status >= 400,
            }
            state["response_status"] = status
            state["response_at"] = time.monotonic()
            state["response_content_type"] = response.headers.get(
                "content-type",
                "",
            )
            if (
                _is_creator_search_post_request(request)
                or _is_creator_search_results_request(request)
            ):
                try:
                    payload = response.json()
                except (PlaywrightError, ValueError, json.JSONDecodeError):
                    payload = None
                state["response_summary"] = _summarize_creator_search_response(
                    status,
                    _redact_diagnostic_text(
                        state["response_content_type"]
                    ),
                    payload,
                )
                state["response_summary"].update({
                    "request_method": request.method.upper(),
                    "request_url": _safe_diagnostic_url(url)["url"],
                    "request_query_keys": _safe_diagnostic_url(url)[
                        "query_keys"
                    ],
                })
                if _is_creator_search_results_request(request):
                    try:
                        response_text = response.text()
                    except (PlaywrightError, AttributeError, ValueError):
                        response_text = None
                    parameters = _creator_search_filter_parameters(url)
                    state["response_summary"].update({
                        "http_response_completed": (
                            200 <= status < 300
                        ),
                        "request_parameters": parameters,
                        "response_body_evidence": (
                            _creator_search_response_text_evidence(response_text)
                            if payload is None
                            else {
                                "available": True,
                                "json_payload": True,
                                "structure": _creator_response_json_structure(
                                    payload
                                ),
                            }
                        ),
                    })
            failure_event = state.get("failure_event")
            if status < 400 and failure_event is not None:
                response_before_failure = (
                    state.get("failed_at") is not None and
                    state["response_at"] <= state["failed_at"]
                )
                failure_event.update({
                    "classification": "cancelled_after_successful_response",
                    "is_failure": False,
                    "requires_review": False,
                    "successful_response_before_cancellation": (
                        response_before_failure
                    ),
                    "cancellation_reason": (
                        f"The same Playwright request object received HTTP "
                        f"{status} "
                        + (
                            "before its ERR_ABORTED event."
                            if response_before_failure
                            else "after its ERR_ABORTED event."
                        )
                    ),
                })
                print(
                    "[Network diagnostic] Cancellation resolution: "
                    + json.dumps(failure_event, ensure_ascii=False)
                )
            elif status >= 400 and failure_event is not None:
                failure_event.update({
                    "classification": "http_error",
                    "is_failure": True,
                    "requires_review": False,
                    "cancellation_reason": None,
                })
            if status >= 400:
                event["failure_kind"] = "http_status"
        except (PlaywrightError, ValueError) as error:
            event = {
                "event": "response",
                "details": "unavailable",
                "error_type": type(error).__name__,
            }
        self._record(event)

    def _on_request_failed(self, request: Request) -> None:
        event = self._request_event("requestfailed", request)
        if event is None:
            return
        state = self._request_state(request)
        event["request_id"] = state["request_id"]
        try:
            failure = request.failure
        except PlaywrightError as error:
            failure = f"unavailable ({type(error).__name__})"
        event["failure"] = _redact_diagnostic_text(
            failure or "No failure reason supplied by Playwright."
        )
        event["failure_kind"] = "requestfailed"
        state["failed_at"] = time.monotonic()
        state["failure_reason"] = failure or ""
        state["failure_event"] = event
        if "ERR_ABORTED" in (failure or "").upper():
            event["successful_response_before_cancellation"] = (
                state.get("response_status") is not None and
                state["response_status"] < 400 and
                state.get("response_at") is not None and
                state["response_at"] <= state["failed_at"]
            )
        response_status = state.get("response_status")
        if response_status is not None and response_status < 400:
            response_before_failure = (
                state.get("response_at") is not None and
                state["response_at"] <= state["failed_at"]
            )
            event.update({
                "classification": "cancelled_after_successful_response",
                "is_failure": False,
                "requires_review": False,
                "successful_response_before_cancellation": (
                    response_before_failure
                ),
                "cancellation_reason": (
                    "The same Playwright request object already received "
                    f"HTTP {response_status} "
                    + (
                        "before this cancellation."
                        if response_before_failure
                        else "after the cancellation."
                    )
                ),
            })
        elif response_status is not None and response_status >= 400:
            event.update({
                "classification": "http_error",
                "is_failure": True,
                "requires_review": False,
                "cancellation_reason": None,
            })
        elif "ERR_ABORTED" in (failure or "").upper():
            event.update({
                "classification": "unknown_cancellation",
                "is_failure": False,
                "requires_review": True,
                "cancellation_reason": (
                    "No response or confirmed navigation/replacement is "
                    "available yet."
                ),
            })
        else:
            event.update({
                "classification": "genuine_network_failure",
                "is_failure": True,
                "requires_review": False,
                "cancellation_reason": None,
            })
        self._record(event)

    def _resolve_cancellations(self) -> None:
        states = list(self._request_states.values())
        for state in states:
            event = state.get("failure_event")
            if (
                event is None or
                event.get("classification") != "unknown_cancellation"
            ):
                continue
            if state.get("response_status") is not None:
                continue

            page_url_changed = False
            try:
                page_url_changed = (
                    isinstance(state.get("page_url"), str) and
                    self.page.url != state["page_url"]
                )
            except (PlaywrightError, AttributeError):
                pass
            if page_url_changed:
                event.update({
                    "classification": "cancelled_by_navigation",
                    "is_failure": False,
                    "requires_review": False,
                    "cancellation_reason": (
                        "The page URL changed after this request started."
                    ),
                })
                print(
                    "[Network diagnostic] Cancellation resolution: "
                    + json.dumps(event, ensure_ascii=False)
                )
                continue

            for replacement in states:
                if (
                    replacement["request_id"] <= state["request_id"] or
                    replacement["started_at"] > state["failed_at"] or
                    replacement.get("response_status") is None or
                    replacement["response_status"] >= 400 or
                    state.get("frame") is None or
                    replacement.get("frame") is not state["frame"]
                ):
                    continue
                is_navigation_replacement = (
                    replacement.get("is_navigation") and
                    state.get("is_navigation")
                )
                is_application_replacement = (
                    replacement.get("method") == state.get("method") and
                    replacement.get("resource_type") ==
                    state.get("resource_type") and
                    replacement.get("endpoint") == state.get("endpoint")
                )
                if not (
                    is_navigation_replacement or
                    is_application_replacement
                ):
                    continue
                replacement_kind = (
                    "navigation"
                    if is_navigation_replacement
                    else "newer matching application request"
                )
                event.update({
                    "classification": "cancelled_by_replacement",
                    "is_failure": False,
                    "requires_review": False,
                    "cancellation_reason": (
                        f"A {replacement_kind} with the same frame and a "
                        "successful response followed this request."
                    ),
                    "replacement_request_id": replacement["request_id"],
                })
                print(
                    "[Network diagnostic] Cancellation resolution: "
                    + json.dumps(event, ensure_ascii=False)
                )
                break

    def has_genuine_failures(self) -> bool:
        self._resolve_cancellations()
        return any(
            event.get("is_failure", bool(event.get("failure")))
            for event in self.events
        )

    def unresolved_cancellations(self) -> List[Dict[str, Any]]:
        self._resolve_cancellations()
        unresolved = [
            event
            for event in self.events
            if event.get("classification") == "unknown_cancellation" and
            event.get("requires_review")
        ]
        for event in unresolved:
            event["cancellation_reason"] = (
                "Unknown: no same-request response, page URL change, or "
                "successful matching replacement was observed."
            )
        return unresolved

    def _on_websocket(self, websocket: Any) -> None:
        try:
            url = websocket.url
            if not self._is_kriyah_host(url):
                return
            safe_url = _safe_diagnostic_url(url)
            self._record({
                "event": "websocket_open",
                **safe_url,
            })

            def on_socket_error(error: str) -> None:
                self._record({
                    "event": "websocket_error",
                    **safe_url,
                    "failure": _redact_diagnostic_text(error),
                    "failure_kind": "websocket_error",
                })

            websocket.on("socketerror", on_socket_error)
        except (PlaywrightError, ValueError, AttributeError) as error:
            self._record({
                "event": "websocket",
                "details": "unavailable",
                "error_type": type(error).__name__,
            })

    def _on_console(self, message: Any) -> None:
        try:
            message_type = message.type
            message_text = message.text
            if (
                isinstance(message_text, str) and
                message_text.startswith(self._BROWSER_EVENT_MARKER)
            ):
                status = message_text[len(self._BROWSER_EVENT_MARKER):]
                if status in {"ONLINE", "OFFLINE"}:
                    self._record({
                        "event": "browser_connection",
                        "status": status,
                        "observed_at": datetime.now(timezone.utc).isoformat(
                            timespec="milliseconds"
                        ),
                    })
                return
            if message_type not in {"warning", "error"}:
                return
            location = message.location or {}
            source_url = location.get("url", "")
            is_app_error = (
                message_type == "error" and
                bool(source_url) and
                self._is_kriyah_host(source_url)
            )
            event = {
                "event": "console",
                "type": message_type,
                "text": _redact_diagnostic_text(message_text),
                "source": _safe_diagnostic_url(source_url)["url"]
                if source_url
                else "",
                "line": location.get("lineNumber"),
                "column": location.get("columnNumber"),
                "failure": is_app_error,
            }
            if is_app_error:
                event["failure_kind"] = "console_error"
        except (PlaywrightError, ValueError, AttributeError) as error:
            event = {
                "event": "console",
                "details": "unavailable",
                "error_type": type(error).__name__,
            }
        self._record(event)

    def _record(self, event: Dict[str, Any]) -> None:
        self.events.append(event)
        if event.get("is_failure", bool(event.get("failure"))):
            prefix = "[Network diagnostic] Relevant Kriyah network failure: "
        elif event.get("classification") == "unknown_cancellation":
            prefix = "[Network diagnostic] Unresolved request cancellation: "
        else:
            prefix = "[Network diagnostic] "
        print(
            prefix + json.dumps(event, ensure_ascii=False)
        )


def _print_page_state(page: Page) -> Tuple[bool, bool]:
    try:
        if page.is_closed():
            print("Page title: unavailable (page is closed)")
            print("Current URL: unavailable (page is closed)")
            print("Browser page is still accessible: No")
            print("Offline notice visibility: UNKNOWN")
            print("Creator Search URL verified: No")
            return False, False

        title = page.title()
        current_url = page.url
    except PlaywrightError as error:
        print("Page title: unavailable")
        print("Current URL: unavailable")
        print("Browser page is still accessible: Unknown")
        print("Offline notice visibility: UNKNOWN")
        print("Creator Search URL verified: Unknown")
        print(f"Could not inspect the browser page: {error}", file=sys.stderr)
        return False, False

    print(f"Page title: {title}")
    print(f"Current URL: {current_url}")
    print("Browser page is still accessible: Yes")

    creator_search_verified = _is_creator_search_url(current_url)
    print(
        "Creator Search URL verified: "
        f"{'Yes' if creator_search_verified else 'No'}"
    )

    offline_visible = _offline_message_visible(page)
    if offline_visible is None:
        print("Offline notice visibility: UNKNOWN")
    else:
        print(
            "Offline notice visibility: "
            f"{'VISIBLE' if offline_visible else 'ABSENT'}"
        )
        if offline_visible:
            print(
                "The banner alone does not establish browser or Kriyah "
                "connectivity."
            )

    return True, creator_search_verified


def _print_filter_control(page: Page, filter_name: str) -> None:
    name_pattern = re.compile(re.escape(filter_name), re.IGNORECASE)
    found = False

    try:
        for role in FILTER_CONTROL_ROLES:
            controls = page.get_by_role(
                role,
                name=name_pattern,
                include_hidden=True,
            )
            for index in range(controls.count()):
                control = controls.nth(index)
                visible = control.is_visible()
                visible_text = control.inner_text().strip() if visible else ""
                if not visible_text and visible:
                    visible_text = (
                        control.get_attribute("placeholder")
                        or control.get_attribute("aria-label")
                        or "(empty)"
                    )

                print(
                    f"{filter_name}: visible text={visible_text or '(none)'}; "
                    f"accessible role={role}; visible={'Yes' if visible else 'No'}"
                )
                found = True
    except PlaywrightError as error:
        print(
            f"Could not inspect the {filter_name} control: {error}",
            file=sys.stderr,
        )
        return

    if not found:
        print(
            f"{filter_name}: visible text=(not found); "
            "accessible role=(not found); visible=No"
        )


def _print_filter_controls(page: Page) -> None:
    print("\nFilter controls:")
    for filter_name in FILTER_NAMES:
        _print_filter_control(page, filter_name)


def _print_search_button_state(page: Page) -> None:
    try:
        buttons = page.get_by_role(
            "button",
            name="Search",
            exact=True,
            include_hidden=True,
        )
        visible_buttons = [
            buttons.nth(index)
            for index in range(buttons.count())
            if buttons.nth(index).is_visible()
        ]
        if not visible_buttons:
            print("Search button visible: No")
            print("Search button enabled: No")
            return

        enabled = any(button.is_enabled() for button in visible_buttons)
        print("Search button visible: Yes")
        print(f"Search button enabled: {'Yes' if enabled else 'No'}")
    except PlaywrightError as error:
        print("Search button visible: Unknown")
        print("Search button enabled: Unknown")
        print(f"Could not inspect the Search button: {error}", file=sys.stderr)


def _begin_location_popup_snapshot(page: Page, location_button: Locator) -> None:
    location_button.evaluate(
        """element => {
            window.__locationPopupTrigger = element;
            window.__locationPopupControlledIds = [
                ...(element.getAttribute("aria-controls") || "").split(/\\s+/),
                ...(element.getAttribute("aria-owns") || "").split(/\\s+/),
            ].filter(Boolean);
        }"""
    )
    page.locator("body").evaluate(
        """body => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            window.__locationPopupBaseline = new WeakSet();
            for (const element of body.querySelectorAll("*")) {
                if (isVisible(element)) {
                    window.__locationPopupBaseline.add(element);
                }
            }
        }"""
    )


def _wait_for_location_popup(page: Page) -> None:
    page.wait_for_function(
        """() => {
            const trigger = window.__locationPopupTrigger;
            const baseline = window.__locationPopupBaseline;
            if (!trigger || !baseline) return false;
            if (trigger.getAttribute("aria-expanded") === "true") return true;

            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const controlledIds = window.__locationPopupControlledIds || [];
            if (controlledIds.some(id => {
                const element = document.getElementById(id);
                return element && isVisible(element);
            })) return true;

            return Array.from(document.body.querySelectorAll("*"))
                .some(element =>
                    element !== trigger &&
                    isVisible(element) &&
                    !baseline.has(element)
                );
        }""",
        timeout=10000,
    )


def _location_popup_trigger(page: Page) -> Tuple[Locator, str]:
    location_buttons = page.get_by_role(
        "button",
        name=re.compile(r"\bLocation\b", re.IGNORECASE),
    )
    visible_buttons = [
        location_buttons.nth(index)
        for index in range(location_buttons.count())
        if location_buttons.nth(index).is_visible()
    ]

    if len(visible_buttons) > 1:
        raise SearchAttemptError(
            "Multiple visible Location buttons were found; none were clicked."
        )
    if len(visible_buttons) == 1:
        return visible_buttons[0], "Location"

    india_buttons = page.get_by_role(
        "button",
        name=re.compile(
            r"^(?:.*,\s*)?India(?:\s+Not applied yet)?$",
            re.IGNORECASE,
        ),
    )
    verified_india_triggers = []
    india_button_evidence = []
    for index in range(india_buttons.count()):
        button = india_buttons.nth(index)
        details = {
            "visible": button.is_visible(),
            "text": " ".join(button.inner_text().split()),
            "data_slot": button.get_attribute("data-slot") or "",
            "aria_haspopup": button.get_attribute("aria-haspopup") or "",
            "outer_html": button.evaluate(
                "(element) => element.outerHTML"
            ),
        }
        india_button_evidence.append(details)
        if (
            details["visible"] and
            re.fullmatch(
                r"(?:.*,\s*)?India",
                details["text"],
                re.IGNORECASE,
            ) is not None and
            details["data_slot"] == "popover-trigger" and
            details["aria_haspopup"] == "dialog"
        ):
            verified_india_triggers.append(button)

    if len(verified_india_triggers) != 1:
        raise SearchAttemptError(
            "Could not uniquely identify the verified India Location "
            "popover trigger. India button DOM evidence: "
            f"{json.dumps(india_button_evidence, ensure_ascii=False)}"
        )
    print(
        "Location button is labeled with the selected country; using the "
        "verified India popover trigger."
    )
    return verified_india_triggers[0], "India Location"


def _inspect_location_popup(page: Page) -> None:
    try:
        location_button, trigger_description = _location_popup_trigger(page)
    except SearchAttemptError as error:
        print(f"\nLocation popup inspection stopped: {error}")
        return

    if not location_button.is_enabled():
        print(
            f"\nLocation popup inspection: {trigger_description} button is disabled."
        )
        return

    try:
        _begin_location_popup_snapshot(page, location_button)
        location_button.click()
        try:
            _wait_for_location_popup(page)
        except PlaywrightTimeoutError:
            print("Timed out waiting for visible Location popup content.")

        report = page.locator("body").evaluate(
            """body => {
                const baseline = window.__locationPopupBaseline || new WeakSet();
                const trigger = window.__locationPopupTrigger;
                const controlledIds = window.__locationPopupControlledIds || [];
                const isVisible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const visibleElements = Array.from(body.querySelectorAll("*"))
                    .filter(isVisible);
                const changedElements = visibleElements.filter(
                    element => element !== trigger && !baseline.has(element)
                );
                const roots = new Map();
                const addRoot = (element, basis, priority) => {
                    if (element && element !== body && isVisible(element)) {
                        roots.set(element, { basis, priority });
                    }
                };

                for (const id of controlledIds) {
                    addRoot(
                        document.getElementById(id),
                        "Location aria-controls/aria-owns",
                        0
                    );
                }

                for (const element of visibleElements) {
                    const role = element.getAttribute("role");
                    const semanticPopup =
                        element.tagName.toLowerCase() === "dialog" ||
                        ["dialog", "alertdialog", "listbox", "menu"].includes(role);
                    let openPopover = false;
                    if (element.hasAttribute("popover")) {
                        try {
                            openPopover = element.matches(":popover-open");
                        } catch (_) {
                            openPopover = false;
                        }
                    }
                    const hasChangedDescendant = Array.from(
                        element.querySelectorAll("*")
                    ).some(child =>
                        isVisible(child) && !baseline.has(child)
                    );
                    if (
                        (semanticPopup || openPopover) &&
                        (!baseline.has(element) || hasChangedDescendant)
                    ) {
                        addRoot(element, "visible semantic popup", 1);
                    }
                }

                for (const changed of changedElements) {
                    for (
                        let ancestor = changed.parentElement;
                        ancestor && ancestor !== body;
                        ancestor = ancestor.parentElement
                    ) {
                        const position = getComputedStyle(ancestor).position;
                        if (position === "fixed" || position === "absolute") {
                            addRoot(
                                ancestor,
                                "positioned container of newly visible content",
                                2
                            );
                        }
                    }
                }

                const candidates = Array.from(roots, ([element, details]) => {
                    const changedDescendants = Array.from(
                        element.querySelectorAll("*")
                    ).filter(child =>
                        isVisible(child) && !baseline.has(child)
                    ).length;
                    const rect = element.getBoundingClientRect();
                    return {
                        element,
                        basis: details.basis,
                        priority: details.priority,
                        changedDescendants,
                        area: rect.width * rect.height,
                    };
                }).sort((a, b) =>
                    a.priority - b.priority ||
                    b.changedDescendants - a.changedDescendants ||
                    a.area - b.area
                );
                const popupRoot = candidates[0]?.element || null;
                const scope = popupRoot
                    ? [popupRoot, ...Array.from(popupRoot.querySelectorAll("*"))
                        .filter(isVisible)]
                    : changedElements;
                const unique = values => Array.from(
                    new Set(values.map(value => value.trim()).filter(Boolean))
                );
                const directText = element =>
                    Array.from(element.childNodes)
                        .filter(node => node.nodeType === Node.TEXT_NODE)
                        .map(node => node.textContent.trim())
                        .filter(Boolean)
                        .join(" ");
                const nameOf = element => {
                    const labelledBy = element.getAttribute("aria-labelledby");
                    if (labelledBy) {
                        const names = labelledBy.split(/\\s+/)
                            .map(id => document.getElementById(id)?.innerText.trim() || "")
                            .filter(Boolean);
                        if (names.length) return names.join(" ");
                    }
                    const ariaLabel = element.getAttribute("aria-label");
                    if (ariaLabel) return ariaLabel.trim();
                    const labels = element.labels
                        ? Array.from(element.labels, label => label.innerText.trim())
                            .filter(Boolean).join(" ")
                        : "";
                    return labels ||
                        element.getAttribute("title") ||
                        element.getAttribute("placeholder") ||
                        element.innerText?.trim() ||
                        "";
                };
                const roleOf = element => {
                    const explicitRole = element.getAttribute("role");
                    if (explicitRole) return explicitRole;
                    const tag = element.tagName.toLowerCase();
                    if (tag === "button") return "button";
                    if (tag === "textarea") return "textbox";
                    if (tag === "select") return "combobox";
                    if (tag === "input") {
                        const type = (element.getAttribute("type") || "text").toLowerCase();
                        if (type === "search") return "searchbox";
                        if (type === "checkbox") return "checkbox";
                        if (type === "radio") return "radio";
                        if (type === "number") return "spinbutton";
                        return "textbox";
                    }
                    return "generic";
                };
                const buttons = scope
                    .filter(element =>
                        element.matches("button, [role='button']")
                    )
                    .map(element => ({
                        accessible_name: nameOf(element) || "(none)",
                        visible_text: element.innerText?.trim() || "",
                        accessible_role: roleOf(element),
                    }));
                const textFields = scope
                    .filter(element => {
                        if (element.matches("textarea, select, [role='textbox'], " +
                                "[role='combobox'], [role='searchbox']")) return true;
                        if (!element.matches("input")) return false;
                        return ![
                            "hidden", "button", "submit", "reset", "checkbox",
                            "radio", "file", "image", "range", "color"
                        ].includes((element.getAttribute("type") || "text").toLowerCase());
                    })
                    .map(element => ({
                        accessible_name: nameOf(element) || "(none)",
                        accessible_role: roleOf(element),
                        type: element.getAttribute("type") ||
                            element.tagName.toLowerCase(),
                        placeholder: element.getAttribute("placeholder") || "(none)",
                    }));
                const searchFields = textFields.filter(field =>
                    field.accessible_role === "searchbox" ||
                    field.type.toLowerCase() === "search" ||
                    /search/i.test(`${field.accessible_name} ${field.placeholder}`)
                );
                const scrollableContainers = scope
                    .filter(element => {
                        const style = getComputedStyle(element);
                        return element.scrollHeight > element.clientHeight + 1 &&
                            ["auto", "scroll"].includes(style.overflowY);
                    })
                    .map(element => ({
                        accessible_role: roleOf(element),
                        text: (element.innerText?.trim() || "").slice(0, 120),
                        scroll_height: element.scrollHeight,
                        client_height: element.clientHeight,
                    }));
                const visibleText = unique(scope.flatMap(element =>
                    Array.from(element.childNodes)
                        .filter(node => node.nodeType === Node.TEXT_NODE)
                        .map(node => node.textContent)
                ));
                const sectionMatches = {};
                for (const section of ["Country", "State", "City"]) {
                    const pattern = new RegExp(`\\\\b${section}\\\\b`, "i");
                    sectionMatches[section] = scope.filter(element => {
                        const relevantElement =
                            element.matches("button, input, select, textarea, label, " +
                                "h1, h2, h3, h4, [role]");
                        const text = [
                            nameOf(element),
                            element.getAttribute("placeholder") || "",
                            directText(element),
                        ].join(" ");
                        return relevantElement && pattern.test(text);
                    });
                }
                const presentSections = Object.keys(sectionMatches)
                    .filter(section => sectionMatches[section].length);
                let sectionRelationship;
                if (presentSections.length === 3) {
                    const representatives = presentSections.map(
                        section => sectionMatches[section][0]
                    );
                    if (new Set(representatives).size !== 3) {
                        sectionRelationship =
                            "Country, State, and City text is present, but not as " +
                            "three distinct visible controls; their relationship is unclear.";
                    } else {
                        const nested = representatives.some((element, index) =>
                            representatives.some((other, otherIndex) =>
                                index !== otherIndex && element.contains(other)
                            )
                        );
                        sectionRelationship = nested
                            ? "Country, State, and City controls are nested in the visible DOM."
                            : "Country, State, and City appear as separate visible controls or sections.";
                    }
                } else if (presentSections.length) {
                    const missing = ["Country", "State", "City"].filter(
                        section => !presentSections.includes(section)
                    );
                    sectionRelationship =
                        `Visible in this popup: ${presentSections.join(", ")}. ` +
                        `${missing.join(", ")} are not exposed in the current popup state; ` +
                        "their relationship cannot be determined without selecting an option.";
                } else {
                    sectionRelationship =
                        "Country, State, and City controls were not distinguishable in the visible popup.";
                }
                const triggerExpanded =
                    trigger?.getAttribute("aria-expanded") === "true";
                const popupVisible =
                    Boolean(popupRoot) || changedElements.length > 0 || triggerExpanded;

                return {
                    popup_visible: popupVisible,
                    popup_container_found: Boolean(popupRoot),
                    scope_basis: popupRoot
                        ? candidates[0].basis
                        : "newly visible elements after clicking Location",
                    visible_text: visibleText,
                    buttons,
                    text_fields: textFields,
                    search_fields: searchFields,
                    scrollable_containers: scrollableContainers,
                    section_relationship: sectionRelationship,
                };
            }"""
        )

        print("\nLOCATION POPUP INSPECTION")
        print(f"Popup visible: {'Yes' if report['popup_visible'] else 'No'}")
        print(f"Popup scope: {report['scope_basis']}")
        print("\nVisible text:")
        print(json.dumps(report["visible_text"], indent=2))
        print("\nVisible buttons and accessible names:")
        print(json.dumps(report["buttons"], indent=2))
        print("\nVisible text fields and placeholders:")
        print(json.dumps(report["text_fields"], indent=2))
        print("\nSearch fields:")
        print(json.dumps(report["search_fields"], indent=2))
        print("\nScrollable containers:")
        print(json.dumps(report["scrollable_containers"], indent=2))
        print(f"\nCountry/State/City structure: {report['section_relationship']}")
        india_visible = any(
            "India" in text for text in report["visible_text"]
        ) or any(
            "India" in button["accessible_name"] or "India" in button["visible_text"]
            for button in report["buttons"]
        )
        if india_visible:
            print("India is visible in the Location popup; it was not selected.")
        else:
            print("India is not visible in the Location popup.")
        if not report["popup_container_found"]:
            print(
                "Note: no popup container was identifiable; the report uses "
                "only globally detected visible changes."
            )
    except PlaywrightError as error:
        print(f"Could not inspect the Location popup: {error}", file=sys.stderr)
    finally:
        try:
            page.evaluate(
                """() => {
                    delete window.__locationPopupBaseline;
                    delete window.__locationPopupTrigger;
                    delete window.__locationPopupControlledIds;
                }"""
            )
        except PlaywrightError as error:
            print(f"Could not clear popup inspection state: {error}", file=sys.stderr)


def _inspect_india_selected_attributes(page: Page) -> None:
    report = page.locator("body").evaluate(
        """body => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const interactiveSelector =
                "button, [role='button'], [role='option'], " +
                "[role='checkbox'], [role='radio']";
            const exactIndia = Array.from(body.querySelectorAll("*"))
                .filter(element => isVisible(element) &&
                    (
                        normalize(element.innerText) === "India" ||
                        normalize(element.getAttribute("aria-label")) === "India"
                    )
                );
            const controls = new Set();
            for (const element of exactIndia) {
                for (
                    let node = element;
                    node && node !== body;
                    node = node.parentElement
                ) {
                    if (node.matches(interactiveSelector)) {
                        controls.add(node);
                        break;
                    }
                }
            }

            const trueValues = new Set([
                "true", "selected", "checked", "on", "active",
            ]);
            const falseValues = new Set(["false", "unselected", "unchecked", "off"]);
            const describe = element => {
                const attributes = {};
                const selectedAttributes = [];
                let explicitlyUnselected = false;
                const markerNames = [
                    "aria-pressed",
                    "aria-selected",
                    "aria-checked",
                    "aria-current",
                    "data-selected",
                    "data-state",
                ];
                const markerElements = [
                    element,
                    ...element.querySelectorAll(
                        markerNames.map(name => `[${name}]`).join(", ")
                    ),
                ];
                for (const markerElement of markerElements) {
                    for (const name of markerNames) {
                        const value = markerElement.getAttribute(name);
                        if (value === null) continue;
                        if (markerElement === element) attributes[name] = value;
                        const normalized = value.toLowerCase();
                        if (trueValues.has(normalized)) {
                            selectedAttributes.push(`${name}="${value}"`);
                        }
                        if (
                            ["aria-pressed", "aria-selected", "aria-checked", "data-selected"]
                                .includes(name) &&
                            falseValues.has(normalized)
                        ) explicitlyUnselected = true;
                    }
                }
                const parent = element.parentElement;
                const role = element.getAttribute("role") ||
                    (element.tagName === "BUTTON" ? "button" : "(none)");
                return {
                    tag_name: element.tagName.toLowerCase(),
                    text_content: normalize(
                        element.innerText || element.textContent
                    ).slice(0, 160),
                    role,
                    class_name: typeof element.className === "string"
                        ? element.className
                        : "",
                    aria_label: element.getAttribute("aria-label") || "",
                    attributes,
                    selected_marker: selectedAttributes.length > 0,
                    selected_attributes: selectedAttributes,
                    explicitly_unselected: explicitlyUnselected,
                    parent_tag: parent ? parent.tagName.toLowerCase() : "",
                    parent_class: parent && typeof parent.className === "string"
                        ? parent.className
                        : "",
                    outer_html_excerpt: element.outerHTML.slice(0, 360),
                };
            };
            const elements = Array.from(controls, describe);
            const status = elements.some(item => item.selected_marker)
                ? "Yes"
                : elements.length > 0 &&
                    elements.every(item => item.explicitly_unselected)
                    ? "No"
                    : "Unverified";
            return { status, elements };
        }"""
    )
    print("\nINDIA SELECTED-STATE DOM EVIDENCE")
    print(f"India selected from explicit DOM markers: {report['status']}")
    if report["elements"]:
        print(json.dumps(report["elements"], indent=2))
    else:
        print("No visible accessible India control with selected-state attributes was found.")


def _india_button_dom_evidence(button: Locator) -> Dict[str, Any]:
    return button.evaluate(
        """element => {
            const attributes = Object.fromEntries(
                Array.from(element.attributes).map(attribute =>
                    [attribute.name, attribute.value]
                )
            );
            const classes = Array.from(element.classList);
            const selectedAttributes = [];
            const unselectedAttributes = [];
            const trueValues = new Set([
                "true", "selected", "checked", "on", "active", "page", "step",
            ]);
            const falseValues = new Set([
                "false", "unselected", "unchecked", "off",
            ]);
            for (const name of [
                "aria-pressed",
                "aria-selected",
                "aria-checked",
                "aria-current",
                "data-selected",
                "data-state",
            ]) {
                const value = element.getAttribute(name);
                if (value === null) continue;
                const normalized = value.toLowerCase();
                if (trueValues.has(normalized)) {
                    selectedAttributes.push(`${name}="${value}"`);
                }
                if (falseValues.has(normalized)) {
                    unselectedAttributes.push(`${name}="${value}"`);
                }
            }
            const selectedClasses = classes.filter(value =>
                /(^|[-_])(?:is-)?(?:selected|checked|active)(?:$|[-_])/i.test(value)
            );
            const selectedClassCombination = [
                "border-primary",
                "bg-brand-soft",
                "text-primary",
            ].every(value => classes.includes(value));
            const inactiveClassEvidence =
                classes.includes("bg-card") &&
                classes.includes("text-muted-foreground");
            let status = "Unverified";
            if (
                selectedAttributes.length ||
                selectedClasses.length ||
                selectedClassCombination
            ) {
                status = "Yes";
            } else if (unselectedAttributes.length || inactiveClassEvidence) {
                status = "No";
            }
            return {
                tag_name: element.tagName.toLowerCase(),
                text: (element.innerText || element.textContent || "").trim(),
                class: element.getAttribute("class") || "",
                attributes,
                selected_attributes: selectedAttributes,
                unselected_attributes: unselectedAttributes,
                selected_class_tokens: selectedClasses,
                selected_class_combination:
                    selectedClassCombination
                        ? "border-primary bg-brand-soft text-primary"
                        : "",
                known_unselected_class_pair: inactiveClassEvidence,
                selected_status: status,
                outer_html: element.outerHTML,
            };
        }"""
    )


def _selection_class_evidence(button: Locator) -> Dict[str, Any]:
    return button.evaluate(
        """element => {
            const classes = Array.from(element.classList);
            const selectedClasses = [
                "border-primary",
                "bg-brand-soft",
                "text-primary",
            ];
            const unselectedClasses = [
                "border-border",
                "bg-card",
                "text-muted-foreground",
            ];
            const selectedClassCombination = selectedClasses.every(value =>
                classes.includes(value)
            );
            const unselectedClassCombination = unselectedClasses.every(value =>
                classes.includes(value)
            );
            const attributes = Object.fromEntries(
                Array.from(element.attributes).map(attribute =>
                    [attribute.name, attribute.value]
                )
            );
            const selectedAttributes = [];
            const unselectedAttributes = [];
            for (const name of [
                "aria-pressed",
                "aria-selected",
                "aria-checked",
                "data-selected",
                "data-state",
            ]) {
                const value = element.getAttribute(name);
                if (value === null) continue;
                if (/^(true|selected|checked|on|active)$/i.test(value)) {
                    selectedAttributes.push(`${name}="${value}"`);
                }
                if (/^(false|unselected|unchecked|off)$/i.test(value)) {
                    unselectedAttributes.push(`${name}="${value}"`);
                }
            }
            let status = "Unverified";
            if (selectedClassCombination || selectedAttributes.length) {
                status = "Yes";
            } else if (unselectedClassCombination || unselectedAttributes.length) {
                status = "No";
            }
            return {
                tag_name: element.tagName.toLowerCase(),
                text: (element.innerText || element.textContent || "")
                    .replace(/\\s+/g, " ").trim(),
                class: element.getAttribute("class") || "",
                attributes,
                selected_class_combination: selectedClassCombination,
                unselected_class_combination: unselectedClassCombination,
                selected_attributes: selectedAttributes,
                unselected_attributes: unselectedAttributes,
                status,
                outer_html: element.outerHTML,
            };
        }"""
    )


def _visible_exact_paragraphs(dialog: Locator, text: str) -> List[Locator]:
    paragraphs = dialog.locator("p")
    matches = []
    for index in range(paragraphs.count()):
        paragraph = paragraphs.nth(index)
        if (
            paragraph.is_visible() and
            " ".join(paragraph.inner_text().split()) == text
        ):
            matches.append(paragraph)
    return matches


def _country_section_evidence(dialog: Locator) -> Dict[str, Any]:
    return dialog.evaluate(
        """root => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const elements = Array.from(root.querySelectorAll("*"))
                .filter(visible);
            const indiaButtons = elements.filter(element =>
                element.tagName.toLowerCase() === "button" &&
                normalize(
                    element.getAttribute("aria-label") ||
                    element.innerText ||
                    element.textContent
                ) === "India"
            );
            const countryLabels = elements.filter(element =>
                normalize(element.innerText || element.textContent) === "Country"
            );
            const candidates = new Map();
            const pathFromRoot = element => {
                if (element === root) return ".";
                const parts = [];
                for (let node = element; node && node !== root;) {
                    const parent = node.parentElement;
                    if (!parent) return null;
                    parts.unshift(
                        `*[${Array.from(parent.children).indexOf(node) + 1}]`
                    );
                    node = parent;
                }
                return `./${parts.join("/")}`;
            };
            if (indiaButtons.length === 1) {
                for (const label of countryLabels) {
                    for (
                        let ancestor = label.parentElement;
                        ancestor && ancestor !== root;
                        ancestor = ancestor.parentElement
                    ) {
                        if (!ancestor.contains(indiaButtons[0])) continue;
                        const otherSectionLabels = Array.from(
                            ancestor.querySelectorAll("*")
                        ).filter(visible).map(element =>
                            normalize(element.innerText || element.textContent)
                        ).filter(text =>
                            /^(state\\/province|city|cities)$/i.test(text)
                        );
                        if (otherSectionLabels.length) continue;
                        if (!candidates.has(ancestor)) {
                            candidates.set(ancestor, {
                                path: pathFromRoot(ancestor),
                                tag_name: ancestor.tagName.toLowerCase(),
                                class_name: typeof ancestor.className === "string"
                                    ? ancestor.className
                                    : "",
                                label_tag: label.tagName.toLowerCase(),
                                label_class: typeof label.className === "string"
                                    ? label.className
                                    : "",
                                outer_html: ancestor.outerHTML,
                            });
                        }
                        break;
                    }
                }
            }
            return {
                visible_india_button_count: indiaButtons.length,
                visible_country_text_count: countryLabels.length,
                candidate_count: candidates.size,
                candidates: Array.from(candidates.values()),
            };
        }"""
    )


def _visible_divs_with_classes(
    parent: Locator,
    required_classes: Tuple[str, ...],
) -> List[Locator]:
    divs = parent.locator("div")
    matches = []
    for index in range(divs.count()):
        div = divs.nth(index)
        if not div.is_visible():
            continue
        classes = set(div.evaluate(
            "element => Array.from(element.classList)"
        ))
        if set(required_classes).issubset(classes):
            matches.append(div)
    return matches


def _visible_location_dialog(page: Page) -> List[Locator]:
    dialogs = page.get_by_role("dialog")
    return [
        dialogs.nth(index)
        for index in range(dialogs.count())
        if dialogs.nth(index).is_visible()
    ]


def _ensure_location_dialog(page: Page) -> Optional[Locator]:
    dialogs = _visible_location_dialog(page)
    if len(dialogs) == 1:
        print("\nLocation dialog is already open.")
        return dialogs[0]
    if len(dialogs) > 1:
        print(
            "\nLocation inspection stopped: multiple visible dialogs were found."
        )
        return None

    _inspect_location_popup(page)
    dialogs = _visible_location_dialog(page)
    if len(dialogs) == 1:
        return dialogs[0]
    if len(dialogs) > 1:
        print(
            "\nLocation inspection stopped: multiple visible dialogs were found "
            "after opening Location."
        )
    else:
        print(
            "\nLocation inspection stopped: no visible role=dialog was found."
        )
    return None


def _wait_for_location_country_update(page: Page) -> None:
    page.wait_for_function(
        """() => {
            const dialog = document.querySelector('[role="dialog"]');
            if (!dialog) return false;
            const normalize = value => (value || "").replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" && style.display !== "none";
            };
            const label = Array.from(dialog.querySelectorAll("p")).find(element =>
                visible(element) &&
                normalize(element.innerText || element.textContent) === "State/Province"
            );
            if (!label || !label.parentElement) return false;
            const section = label.parentElement;
            const text = normalize(section.innerText);
            const promptRemains = text.includes("Pick a country first");
            const loading = /\\bloading\\b/i.test(text);
            const stateOptions = Array.from(
                section.querySelectorAll("button, [role='option']")
            ).filter(visible);
            return stateOptions.length > 0 || (!promptRemains && !loading);
        }""",
        timeout=12000,
    )


def _inspect_location_sections(
    dialog: Locator,
    include_state: bool = True,
) -> None:
    report = dialog.evaluate(
        """root => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const roleOf = element => element.getAttribute("role") ||
                (element.tagName.toLowerCase() === "button" ? "button" : "");
            const describe = element => ({
                tag_name: element.tagName.toLowerCase(),
                role: roleOf(element),
                class: typeof element.className === "string"
                    ? element.className
                    : "",
                text: normalize(element.innerText || element.textContent),
                attributes: Object.fromEntries(
                    Array.from(element.attributes).map(attribute =>
                        [attribute.name, attribute.value]
                    )
                ),
                outer_html: element.outerHTML,
            });
            const inspectSection = (labelNames, kind) => {
                const labels = Array.from(root.querySelectorAll("p"))
                    .filter(element =>
                        visible(element) &&
                        labelNames.includes(
                            normalize(element.innerText || element.textContent)
                        )
                    );
                return {
                    kind,
                    label_count: labels.length,
                    sections: labels.map(label => {
                        const container = label.parentElement;
                        if (!container) {
                            return { label: describe(label), container: null };
                        }
                        const descendants = Array.from(
                            container.querySelectorAll("*")
                        ).filter(visible);
                        const fields = descendants.filter(element =>
                            element.matches(
                                "input, textarea, select, [role='textbox'], " +
                                "[role='searchbox'], [role='combobox']"
                            )
                        ).map(element => ({
                            ...describe(element),
                            type: element.getAttribute("type") ||
                                element.tagName.toLowerCase(),
                            placeholder: element.getAttribute("placeholder") || "",
                            value: "value" in element ? element.value || "" : "",
                        }));
                        const buttons = descendants.filter(element =>
                            element.matches("button, [role='button']")
                        ).map(describe);
                        const action = /^(apply(?: filters?)?|clear|reset|search|close|cancel|back)$/i;
                        const optionButtons = buttons.filter(button =>
                            button.text &&
                            !action.test(button.text) &&
                            !labelNames.includes(button.text)
                        );
                        return {
                            label: describe(label),
                            parent: describe(container),
                            parent_is_expected_div:
                                container.tagName.toLowerCase() === "div" &&
                                container.classList.contains("space-y-1.5"),
                            parent_outer_html: container.outerHTML,
                            direct_children: Array.from(container.children)
                                .filter(visible)
                                .map(describe),
                            fields,
                            buttons,
                            option_button_count: optionButtons.length,
                            sample_option_buttons: optionButtons.slice(0, 8),
                            placeholder_visible: normalize(container.innerText)
                                .includes("Pick a country first"),
                        };
                    }),
                };
            };
            return {
                state: inspectSection(["State/Province"], "State/Province"),
                city: inspectSection(["City", "Cities"], "City"),
            };
        }"""
    )

    for key, title in (("state", "STATE/PROVINCE"), ("city", "CITY")):
        if key == "state" and not include_state:
            continue
        section_report = report[key]
        print(f"\n{title} SECTION DOM")
        print(f"Exact visible <p> labels found: {section_report['label_count']}")
        if not section_report["sections"]:
            print("No matching visible section <p> was found inside the Location dialog.")
            continue
        for index, section in enumerate(section_report["sections"], 1):
            print(f"Section match {index}:")
            print(
                "Parent is div.space-y-1.5: "
                f"{'Yes' if section['parent_is_expected_div'] else 'No'}"
            )
            print("Parent HTML:")
            print(section["parent_outer_html"])
            print("Direct child elements:")
            print(json.dumps(section["direct_children"], indent=2))
            print("Input fields:")
            print(json.dumps(section["fields"], indent=2))
            print("Buttons:")
            print(json.dumps(section["buttons"], indent=2))
            print(
                f"Option-like buttons found: {section['option_button_count']}"
            )
            print("Sample option buttons:")
            print(json.dumps(section["sample_option_buttons"], indent=2))
            if key == "state":
                state_search_fields = [
                    field
                    for field in section["fields"]
                    if re.search(
                        r"search.*state|state.*search",
                        " ".join(
                            (
                                field["placeholder"],
                                field["attributes"].get("aria-label", ""),
                                field["attributes"].get("name", ""),
                            )
                        ),
                        re.IGNORECASE,
                    )
                ]
                print(
                    "State search field exists: "
                    f"{'Yes' if state_search_fields else 'No'}"
                )
                print(
                    "State option buttons exist: "
                    f"{'Yes' if section['option_button_count'] else 'No'}"
                )
            print(
                "“Pick a country first” remains in section: "
                f"{'Yes' if section['placeholder_visible'] else 'No'}"
            )


def _discover_state_options(page: Page, dialog: Locator) -> None:
    labels = dialog.locator("p")
    visible_labels = []
    for index in range(labels.count()):
        label = labels.nth(index)
        if label.is_visible() and " ".join(label.inner_text().split()) == "State/Province":
            visible_labels.append(label)

    print("\nSTATE/PROVINCE STATE DISCOVERY")
    if len(visible_labels) != 1:
        evidence = dialog.locator("p").evaluate_all(
            """elements => elements.map(element => ({
                text: (element.innerText || element.textContent || "")
                    .replace(/\\s+/g, " ").trim(),
                visible: element.getClientRects().length > 0,
                class: element.className || "",
                parent_tag: element.parentElement
                    ? element.parentElement.tagName.toLowerCase()
                    : "",
                parent_class: element.parentElement
                    ? element.parentElement.className || ""
                    : "",
                parent_html: element.parentElement
                    ? element.parentElement.outerHTML
                    : "",
            }))"""
        )
        print(
            "Expected one exact visible <p> State/Province label; "
            f"found {len(visible_labels)}."
        )
        print("Paragraph DOM evidence:")
        print(json.dumps(evidence, indent=2))
        print("State list could not be reliably isolated; no options collected.")
        return

    state_section = visible_labels[0].locator("xpath=..")
    report = state_section.evaluate(
        """root => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const labelName = "State/Province";
            const label = Array.from(root.querySelectorAll("p")).find(element =>
                visible(element) &&
                normalize(element.innerText || element.textContent) === labelName
            );
            const describe = element => {
                const style = getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return {
                    tag_name: element.tagName.toLowerCase(),
                    role: element.getAttribute("role") ||
                        (element.tagName.toLowerCase() === "button" ? "button" : ""),
                    class: typeof element.className === "string"
                        ? element.className
                        : "",
                    text: normalize(element.innerText || element.textContent),
                    attributes: Object.fromEntries(
                        Array.from(element.attributes).map(attribute =>
                            [attribute.name, attribute.value]
                        )
                    ),
                    scroll_height: element.scrollHeight,
                    client_height: element.clientHeight,
                    overflow_y: style.overflowY,
                    rect: {
                        width: rect.width,
                        height: rect.height,
                    },
                    outer_html: element.outerHTML,
                };
            };
            const fieldSelector =
                "input, textarea, select, [role='textbox'], [role='searchbox'], [role='combobox']";
            const fields = Array.from(root.querySelectorAll(fieldSelector))
                .filter(visible)
                .map(element => ({
                    ...describe(element),
                    type: element.getAttribute("type") ||
                        element.tagName.toLowerCase(),
                    placeholder: element.getAttribute("placeholder") || "",
                    value: "value" in element ? element.value || "" : "",
                    description: [
                        element.getAttribute("placeholder") || "",
                        element.getAttribute("aria-label") || "",
                        element.getAttribute("name") || "",
                    ].join(" "),
                }));
            const stateSearchFields = fields.filter(field =>
                field.type.toLowerCase() === "search" ||
                /search/i.test(field.description)
            );
            const controlSelector =
                "button, [role='button'], [role='option']";
            const actionName =
                /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|load more|show more|select all|deselect all|country|state(?:\\/province)?|city|cities|location|niche|followers|platform)$/i;
            const nameOf = element => normalize(
                element.getAttribute("aria-label") ||
                element.getAttribute("title") ||
                element.innerText ||
                element.textContent
            );
            const controls = Array.from(root.querySelectorAll(controlSelector))
                .filter(visible)
                .map(element => ({
                    element,
                    name: nameOf(element),
                    role: element.getAttribute("role") ||
                        (element.tagName.toLowerCase() === "button" ? "button" : ""),
                }));
            const optionControls = controls.filter(control =>
                control.name && !actionName.test(control.name)
            );
            const isSectionLabel = name =>
                /^(country|state(?:\\/province)?|city|cities|location|niche|followers|platform)$/i.test(name);
            const otherSectionLabels = Array.from(root.querySelectorAll("*"))
                .filter(visible)
                .map(element => normalize(element.innerText || element.textContent))
                .filter(name => isSectionLabel(name) && name !== labelName);
            const nodes = [root, ...Array.from(root.querySelectorAll("*"))];
            const candidates = nodes.map((element, index) => {
                const descendantOptions = optionControls.filter(control =>
                    element.contains(control.element)
                );
                if (
                    !descendantOptions.length ||
                    descendantOptions.length !== optionControls.length
                ) return null;
                const isRoot = element === root;
                const descendants = Array.from(element.querySelectorAll("*"));
                const descendantFields = descendants.filter(child =>
                    child.matches(fieldSelector) && visible(child)
                );
                const nestedSectionLabels = descendants.filter(child =>
                    visible(child) &&
                    isSectionLabel(
                        normalize(child.innerText || child.textContent)
                    ) &&
                    normalize(child.innerText || child.textContent) !== labelName
                );
                const containedControls = controls.filter(control =>
                    element.contains(control.element)
                );
                const unrelatedControls = containedControls.filter(control =>
                    !optionControls.includes(control)
                );
                const style = getComputedStyle(element);
                const scrollable =
                    element.scrollHeight > element.clientHeight + 1 &&
                    ["auto", "scroll"].includes(style.overflowY);
                const role = element.getAttribute("role") || "";
                const semanticList =
                    ["list", "listbox", "group"].includes(role) ||
                    ["ul", "ol"].includes(element.tagName.toLowerCase());
                const className = typeof element.className === "string"
                    ? element.className
                    : "";
                const listLikeClass =
                    /(?:list|option|overflow|scroll|max-h|grid)/i.test(className);
                const noExtraControls = unrelatedControls.length === 0;
                const noFields = descendantFields.length === 0;
                const noNestedSections = nestedSectionLabels.length === 0;
                const qualifies = noExtraControls && noNestedSections &&
                    (isRoot || noFields) &&
                    (semanticList || scrollable || listLikeClass ||
                        descendantOptions.length > 1 || isRoot);
                let path = ".";
                if (!isRoot) {
                    const parts = [];
                    let node = element;
                    while (node && node !== root) {
                        const parent = node.parentElement;
                        if (!parent) break;
                        parts.unshift(
                            `*[${Array.from(parent.children).indexOf(node) + 1}]`
                        );
                        node = parent;
                    }
                    path = `./${parts.join("/")}`;
                }
                return {
                    element,
                    index,
                    path,
                    depth: path === "." ? 0 : path.split("/*").length - 1,
                    is_root: isRoot,
                    role,
                    tag_name: element.tagName.toLowerCase(),
                    class_name: className,
                    option_count: descendantOptions.length,
                    scrollable,
                    semantic_list: semanticList,
                    list_like_class: listLikeClass,
                    no_extra_controls: noExtraControls,
                    no_fields: noFields,
                    no_nested_sections: noNestedSections,
                    qualifies,
                };
            }).filter(Boolean);
            const rankedCandidates = candidates
                .filter(candidate => candidate.qualifies)
                .sort((left, right) =>
                    Number(right.scrollable) - Number(left.scrollable) ||
                    Number(right.semantic_list) - Number(left.semantic_list) ||
                    right.depth - left.depth
                );
            const best = rankedCandidates[0] || null;
            const ambiguousBest = Boolean(
                best &&
                rankedCandidates.length > 1 &&
                rankedCandidates[1].scrollable === best.scrollable &&
                rankedCandidates[1].semantic_list === best.semantic_list &&
                rankedCandidates[1].depth === best.depth
            );
            const selectedContainer = best && !ambiguousBest
                ? best.element
                : null;
            const selectedContainerControls = selectedContainer
                ? optionControls.filter(control =>
                    selectedContainer.contains(control.element)
                )
                : [];
            const scrollerCandidates = selectedContainer
                ? [
                    selectedContainer,
                    ...Array.from(selectedContainer.querySelectorAll("*")),
                ].map((element, index) => {
                    const style = getComputedStyle(element);
                    const scrollable =
                        element.scrollHeight > element.clientHeight + 1 &&
                        ["auto", "scroll"].includes(style.overflowY) &&
                        selectedContainerControls.every(control =>
                            element.contains(control.element)
                        );
                    if (!scrollable) return null;
                    return {
                        element,
                        index,
                        depth: element === selectedContainer
                            ? 0
                            : (() => {
                                let depth = 0;
                                for (
                                    let node = element;
                                    node && node !== selectedContainer;
                                    node = node.parentElement
                                ) depth++;
                                return depth;
                            })(),
                    };
                }).filter(Boolean).sort((left, right) => right.depth - left.depth)
                : [];
            const scroller = scrollerCandidates[0] || null;
            const optionSamples = optionControls.slice(0, 8).map(control => ({
                name: control.name,
                role: control.role,
                tag_name: control.element.tagName.toLowerCase(),
                class: typeof control.element.className === "string"
                    ? control.element.className
                    : "",
                attributes: Object.fromEntries(
                    Array.from(control.element.attributes).map(attribute =>
                        [attribute.name, attribute.value]
                    )
                ),
                parent_tag: control.element.parentElement
                    ? control.element.parentElement.tagName.toLowerCase()
                    : "",
                parent_class: control.element.parentElement &&
                    typeof control.element.parentElement.className === "string"
                    ? control.element.parentElement.className
                    : "",
            }));
            const reliable = Boolean(
                label &&
                !otherSectionLabels.length &&
                optionControls.length > 0 &&
                selectedContainer &&
                !ambiguousBest &&
                selectedContainerControls.length === optionControls.length
            );
            return {
                label_found: Boolean(label),
                label_count: Array.from(root.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) === labelName
                    ).length,
                section_tag: root.tagName.toLowerCase(),
                section_class: typeof root.className === "string"
                    ? root.className
                    : "",
                section_outer_html: root.outerHTML,
                other_section_labels: otherSectionLabels,
                fields,
                state_search_fields: stateSearchFields,
                control_count: controls.length,
                option_control_count: optionControls.length,
                option_samples: optionSamples,
                candidates: candidates.map(candidate => ({
                    path: candidate.path,
                    tag_name: candidate.tag_name,
                    role: candidate.role,
                    class_name: candidate.class_name,
                    option_count: candidate.option_count,
                    scrollable: candidate.scrollable,
                    semantic_list: candidate.semantic_list,
                    qualifies: candidate.qualifies,
                })),
                reliable,
                ambiguous_best: ambiguousBest,
                container_path: best && !ambiguousBest ? best.path : null,
                container_index: best && !ambiguousBest ? best.index : null,
                container_is_section: Boolean(best && best.is_root),
                scroller_index: scroller ? scroller.index : null,
                scroller_is_container:
                    Boolean(scroller && scroller.element === selectedContainer),
                scroller_details: scroller
                    ? describe(scroller.element)
                    : null,
            };
        }"""
    )

    print(f"\nState section parent: <{report['section_tag']}> {report['section_class']}")
    print(f"State section is div.space-y-1.5: {'Yes' if report['section_tag'] == 'div' and 'space-y-1.5' in report['section_class'].split() else 'No'}")
    print("Complete State/Province section HTML:")
    print(report["section_outer_html"])
    print("All input fields inside State/Province section:")
    print(json.dumps(report["fields"], indent=2))
    print("State search input details:")
    print(json.dumps(report["state_search_fields"], indent=2))
    print(
        "State search input exists: "
        f"{'Yes' if report['state_search_fields'] else 'No'}"
    )
    print("State-section option control evidence:")
    print(json.dumps(report["option_samples"], indent=2))

    if not report["reliable"]:
        print("State option container candidates:")
        print(json.dumps(report["candidates"], indent=2))
        print(
            "State list could not be reliably isolated; no state options "
            "were collected."
        )
        return

    if report["container_is_section"]:
        option_container = state_section
    else:
        option_container = state_section.locator(
            f"xpath={report['container_path']}"
        )
    scrollable: Optional[Locator] = None
    if report["scroller_index"] is not None:
        scrollable = (
            option_container
            if report["scroller_is_container"]
            else option_container.locator("*").nth(report["scroller_index"] - 1)
        )

    container_details = option_container.evaluate(
        """element => {
            const style = getComputedStyle(element);
            return {
                tag_name: element.tagName.toLowerCase(),
                role: element.getAttribute("role") || "",
                class: typeof element.className === "string"
                    ? element.className
                    : "",
                option_container_outer_html: element.outerHTML,
                scroll_height: element.scrollHeight,
                client_height: element.clientHeight,
                overflow_y: style.overflowY,
                visible_option_buttons: Array.from(
                    element.querySelectorAll("button, [role='button'], [role='option']")
                ).filter(button => {
                    const buttonStyle = getComputedStyle(button);
                    return button.getClientRects().length > 0 &&
                        buttonStyle.visibility !== "hidden" &&
                        buttonStyle.display !== "none";
                }).map(button => ({
                    name: (
                        button.getAttribute("aria-label") ||
                        button.innerText ||
                        button.textContent ||
                        ""
                    ).replace(/\\s+/g, " ").trim(),
                    role: button.getAttribute("role") ||
                        (button.tagName.toLowerCase() === "button" ? "button" : ""),
                    class: typeof button.className === "string"
                        ? button.className
                        : "",
                    parent_tag: button.parentElement
                        ? button.parentElement.tagName.toLowerCase()
                        : "",
                    parent_class: button.parentElement &&
                        typeof button.parentElement.className === "string"
                        ? button.parentElement.className
                        : "",
                })),
            };
        }"""
    )
    print("State option container details:")
    print(json.dumps(container_details, indent=2))
    print(
        "State options are scoped under the exact State/Province paragraph's "
        "parent section: Yes"
    )

    names, fully_traversed, is_scrollable = _collect_option_names(
        page,
        option_container,
        scrollable,
        (
            "India",
            "Country",
            "State/Province",
            "City",
            "Cities",
            "Apply",
            "Apply filters",
            "Clear",
            "Reset",
            "Search",
            "Close",
            "Cancel",
            "Back",
            "Select all",
            "Deselect all",
            "Load more",
            "Show more",
        ),
    )
    print(f"State option container is scrollable: {'Yes' if is_scrollable else 'No'}")
    print(f"State option list fully traversed: {'Yes' if fully_traversed else 'No'}")
    if is_scrollable and not fully_traversed:
        print("The discovered state names may be incomplete.")
    print("Unique state names discovered:")
    print(json.dumps(names, indent=2))
    print(f"Number of unique states discovered: {len(names)}")


def _select_india_and_inspect_sections(page: Page) -> None:
    dialog = _ensure_location_dialog(page)
    if dialog is None:
        return

    india_buttons = dialog.get_by_role("button", name="India", exact=True)
    visible_india_buttons = [
        india_buttons.nth(index)
        for index in range(india_buttons.count())
        if india_buttons.nth(index).is_visible()
    ]
    print("\nINDIA SELECTION")
    if len(visible_india_buttons) != 1:
        print(
            "Could not safely identify one visible India button inside the "
            f"Location dialog; found {len(visible_india_buttons)}."
        )
        _inspect_location_sections(dialog, include_state=False)
        return

    india_button = visible_india_buttons[0]
    before = _india_button_dom_evidence(india_button)
    print("India selection before interaction:")
    print(json.dumps(before, indent=2))
    print(f"India selected before interaction: {before['selected_status']}")
    print(
        "Expected selected class combination present before interaction: "
        f"{'Yes' if before['selected_class_combination'] else 'No'}"
    )

    if before["selected_status"] == "Unverified":
        print(
            "Selection stopped: the current India button DOM does not provide "
            "enough evidence to decide whether clicking would toggle it."
        )
        _inspect_location_sections(dialog, include_state=False)
        return

    clicked = False
    if before["selected_status"] == "No":
        try:
            india_button.click()
            clicked = True
        except PlaywrightError as error:
            print(f"Could not click India: {error}", file=sys.stderr)
            _inspect_location_sections(dialog, include_state=False)
            return
        try:
            _wait_for_location_country_update(page)
            print("State/Province UI update detected after clicking India.")
        except PlaywrightTimeoutError:
            print(
                "Timed out waiting for the State/Province section to update.",
                file=sys.stderr,
            )
    else:
        print("India is already selected; it was not clicked.")

    try:
        after = _india_button_dom_evidence(india_button)
    except PlaywrightError as error:
        print(
            f"Could not re-read India button after interaction: {error}",
            file=sys.stderr,
        )
        _inspect_location_sections(dialog, include_state=False)
        return
    print("India selection after interaction:")
    print(json.dumps(after, indent=2))
    print(f"India selected after interaction: {after['selected_status']}")
    print(
        "Expected selected class combination present after interaction: "
        f"{'Yes' if after['selected_class_combination'] else 'No'}"
    )
    if clicked:
        print("India click count for this inspection: 1")
    else:
        print("India click count for this inspection: 0")

    if after["selected_status"] != "Yes":
        print(
            "Selection could not be verified from the updated DOM; stopping "
            "before inspecting or interacting with states and cities."
        )
        _inspect_location_sections(dialog, include_state=False)
        return

    if not after["selected_class_combination"]:
        print(
            "The confirmed India selected class combination is absent; state "
            "discovery stopped."
        )
        _inspect_location_sections(dialog, include_state=False)
        return

    _discover_state_options(page, dialog)
    _inspect_location_sections(dialog, include_state=False)


def _wait_for_state_search_after_india(
    page: Page,
    previous_section_html: Optional[str],
    require_change: bool,
) -> None:
    page.wait_for_function(
        """({ previousHtml, requireChange }) => {
            const dialog = document.querySelector('[role="dialog"]');
            if (!dialog) return false;
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const label = Array.from(dialog.querySelectorAll("p")).find(
                element => visible(element) &&
                    normalize(element.innerText || element.textContent) === "State/Province"
            );
            if (!label || !label.parentElement) return false;
            const section = label.parentElement;
            const searchVisible = Array.from(section.querySelectorAll("input"))
                .some(input => visible(input) &&
                    ["Search state…", "Search state..."].includes(
                        normalize(input.getAttribute("placeholder"))
                    )
                );
            const sectionChanged =
                !requireChange || section.outerHTML !== previousHtml;
            const countryPromptGone =
                !normalize(section.innerText).includes("Pick a country first");
            const loading = /\\bloading\\b/i.test(normalize(section.innerText));
            return searchVisible && sectionChanged && countryPromptGone && !loading;
        }""",
        arg={
            "previousHtml": previous_section_html,
            "requireChange": require_change,
        },
        timeout=15000,
    )


def _select_india_and_check_state_search(
    page: Page,
) -> Tuple[str, Optional[bool], Optional[bool]]:
    dialog = _ensure_location_dialog(page)
    if dialog is None:
        return "Unverified", None, None

    country_evidence = _country_section_evidence(dialog)
    if (
        country_evidence["visible_india_button_count"] != 1 or
        country_evidence["candidate_count"] != 1
    ):
        print(
            "Could not uniquely identify India's visible Country section "
            "from the DOM."
        )
        print(json.dumps(country_evidence, indent=2))
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return "Unverified", None, None
    country_section_details = country_evidence["candidates"][0]
    country_section = (
        dialog
        if country_section_details["path"] == "."
        else dialog.locator(f"xpath={country_section_details['path']}")
    )
    print("\nVisible Country section:")
    print(json.dumps(country_section_details, indent=2))

    india_buttons = country_section.get_by_role(
        "button",
        name="India",
        exact=True,
    )
    visible_india_buttons = [
        india_buttons.nth(index)
        for index in range(india_buttons.count())
        if india_buttons.nth(index).is_visible()
    ]
    if len(visible_india_buttons) != 1:
        print(
            "Expected one visible India button inside the Country section; "
            f"found {len(visible_india_buttons)}."
        )
        print("Country section DOM evidence:")
        print(country_section.evaluate("(element) => element.outerHTML"))
        return "Unverified", None, None

    india_button = visible_india_buttons[0]
    before = _india_button_dom_evidence(india_button)
    before_classes = set(before["class"].split())
    selected_classes = {
        "border-primary",
        "bg-brand-soft",
        "text-primary",
    }
    unselected_classes = {
        "border-border",
        "bg-card",
        "text-muted-foreground",
    }
    already_selected = selected_classes.issubset(before_classes)
    confirmed_unselected = unselected_classes.issubset(before_classes)

    print("\nINDIA SELECTION")
    print(f"CSS classes before clicking: {before['class']}")
    print(
        "Confirmed selected classes present before clicking: "
        f"{'Yes' if already_selected else 'No'}"
    )
    print(
        "Confirmed unselected classes present before clicking: "
        f"{'Yes' if confirmed_unselected else 'No'}"
    )

    state_labels_before = _visible_exact_paragraphs(dialog, "State/Province")
    previous_section_html = (
        state_labels_before[0].locator("xpath=..").evaluate(
            "(element) => element.outerHTML"
        )
        if len(state_labels_before) == 1
        else None
    )

    click_happened: Optional[bool] = False
    if already_selected:
        print("India was already selected; it was not clicked.")
    elif confirmed_unselected:
        try:
            india_button.click()
            click_happened = True
            print("India was clicked exactly once.")
        except PlaywrightError as error:
            click_happened = None
            print(
                f"India click outcome is uncertain because Playwright reported: {error}",
                file=sys.stderr,
            )
            print("Country section DOM evidence:")
            print(country_section.evaluate("(element) => element.outerHTML"))
    else:
        print(
            "India CSS state is ambiguous; no click was attempted. "
            f"Actual classes: {before['class']}"
        )
        print("India button DOM evidence:")
        print(json.dumps(before, indent=2))
        print("Country section DOM evidence:")
        print(country_section.evaluate("(element) => element.outerHTML"))
        after = _india_button_dom_evidence(india_button)
        print(f"CSS classes after interaction: {after['class']}")
        print("Whether a click happened: No")
        print("India is now selected: Unverified")
        print("State/Province section updated: Unknown")
        print("Search state… input visible: Unknown")
        return "Unverified", None, None

    wait_succeeded = False
    try:
        _wait_for_state_search_after_india(
            page,
            previous_section_html,
            require_change=click_happened is not False,
        )
        wait_succeeded = True
    except PlaywrightTimeoutError:
        print(
            "Timed out waiting for the State/Province section and Search state… "
            "input to update.",
            file=sys.stderr,
        )

    try:
        after = _india_button_dom_evidence(india_button)
    except PlaywrightError as error:
        print(
            f"Could not inspect India after the interaction: {error}",
            file=sys.stderr,
        )
        return "Unverified", None, False if wait_succeeded else None

    after_classes = set(after["class"].split())
    india_selected = selected_classes.issubset(after_classes)
    print(f"CSS classes after interaction: {after['class']}")
    if click_happened is None:
        print("Whether a click happened: Unknown (Playwright reported an error)")
    else:
        print(f"Whether a click happened: {'Yes' if click_happened else 'No'}")
    print(f"India is now selected: {'Yes' if india_selected else 'No'}")
    if not india_selected:
        print("India selection failed; actual India button DOM evidence:")
        print(json.dumps(after, indent=2))
        print("Country section DOM evidence:")
        print(country_section.evaluate("(element) => element.outerHTML"))

    state_labels_after = _visible_exact_paragraphs(dialog, "State/Province")
    state_search_visible = False
    section_changed = False
    if len(state_labels_after) == 1:
        state_section = state_labels_after[0].locator("xpath=..")
        current_section_html = state_section.evaluate(
            "(element) => element.outerHTML"
        )
        section_changed = (
            previous_section_html is not None and
            current_section_html != previous_section_html
        )
        search_fields = state_section.locator("input")
        state_search_details = []
        for index in range(search_fields.count()):
            field = search_fields.nth(index)
            details = field.evaluate(
                """element => ({
                    type: element.getAttribute("type") || "text",
                    placeholder: element.getAttribute("placeholder") || "",
                    aria_label: element.getAttribute("aria-label") || "",
                    value: element.value || "",
                    visible: element.getClientRects().length > 0 &&
                        getComputedStyle(element).visibility !== "hidden" &&
                        getComputedStyle(element).display !== "none",
                    outer_html: element.outerHTML,
                })"""
            )
            state_search_details.append(details)
            if (
                details["visible"] and
                details["placeholder"] in {"Search state…", "Search state..."}
            ):
                state_search_visible = True
        print("State/Province section HTML after interaction:")
        print(current_section_html)
        print("State section input details:")
        print(json.dumps(state_search_details, indent=2))
    else:
        print(
            "Expected one visible exact <p> State/Province label after "
            f"interaction; found {len(state_labels_after)}."
        )

    state_section_updated = (
        state_search_visible and
        (section_changed if click_happened is not False else True)
    )
    print(
        "State/Province section updated: "
        f"{'Yes' if state_section_updated else 'No'}"
    )
    print(
        "Search state… input visible: "
        f"{'Yes' if state_search_visible else 'No'}"
    )
    if not wait_succeeded:
        print("State search visibility was checked again after the wait timed out.")

    selection_status = "Yes" if india_selected else (
        "Unverified" if after["selected_status"] == "Unverified" else "No"
    )
    return selection_status, state_search_visible, state_section_updated


def _inspect_state_province_dom(page: Page) -> None:
    report = page.locator("body").evaluate(
        """body => {
            const target = "State/Province";
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const roleOf = element => {
                const explicitRole = element.getAttribute("role");
                if (explicitRole) return explicitRole;
                const tag = element.tagName.toLowerCase();
                if (tag === "button") return "button";
                if (tag === "input") {
                    const type = (element.getAttribute("type") || "text").toLowerCase();
                    if (type === "search") return "searchbox";
                    return "textbox";
                }
                if (tag === "textarea") return "textbox";
                if (tag === "select") return "combobox";
                return "(none)";
            };
            const describe = element => {
                const parent = element.parentElement;
                return {
                    tag_name: element.tagName.toLowerCase(),
                    text_content: normalize(element.innerText || element.textContent),
                    role: roleOf(element),
                    class_name: typeof element.className === "string"
                        ? element.className
                        : "",
                    aria_label: element.getAttribute("aria-label") || "",
                    data_state: element.getAttribute("data-state") || "",
                    parent_tag: parent ? parent.tagName.toLowerCase() : "",
                    parent_class: parent && typeof parent.className === "string"
                        ? parent.className
                        : "",
                    outer_html_excerpt: element.outerHTML
                        .replace(/\\s+/g, " ")
                        .slice(0, 360),
                };
            };
            const elements = Array.from(body.querySelectorAll("*"))
                .filter(isVisible);
            const exactMatches = elements.filter(element =>
                normalize(element.innerText || element.textContent) === target
            );
            const substringMatches = elements.filter(element => {
                const text = normalize(element.innerText || element.textContent);
                return text !== target &&
                    text.includes(target);
            });
            const headingSelector =
                "h1, h2, h3, h4, h5, h6, [role='heading']";
            const semanticHeadings = exactMatches
                .filter(element => element.matches(headingSelector))
                .map(element => ({
                    ...describe(element),
                    accessible_label: element.getAttribute("aria-label") || "",
                }));
            const anchors = new Set();
            const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
            while (walker.nextNode()) {
                const node = walker.currentNode;
                if (
                    normalize(node.nodeValue) === target &&
                    node.parentElement &&
                    isVisible(node.parentElement)
                ) anchors.add(node.parentElement);
            }
            if (!anchors.size) {
                for (const element of exactMatches) anchors.add(element);
            }

            const fieldSelector =
                "input, textarea, select, [role='textbox'], [role='searchbox'], [role='combobox']";
            const fields = elements.filter(element => element.matches(fieldSelector));
            const fieldInfo = element => {
                const description = [
                    element.getAttribute("placeholder") || "",
                    element.getAttribute("aria-label") || "",
                    element.getAttribute("name") || "",
                ].join(" ");
                const type = (
                    element.getAttribute("type") ||
                    element.tagName.toLowerCase()
                ).toLowerCase();
                return {
                    ...describe(element),
                    type,
                    placeholder: element.getAttribute("placeholder") || "",
                    value: "value" in element ? element.value || "" : "",
                    disabled: Boolean(
                        element.disabled ||
                        element.getAttribute("aria-disabled") === "true"
                    ),
                    is_search: type === "search" || /search/i.test(description),
                    is_state_search: /search.*state|state.*search/i.test(description),
                    description,
                };
            };
            const allFields = fields.map(fieldInfo);
            const interactiveSelector =
                "button, [role='button'], [role='option'], [role='checkbox'], " +
                "[role='radio'], li, [role='listitem']";
            const actionName =
                /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|load more|show more|country|state(?:\\/province)?|city|cities|location|niche|followers|platform)$/i;
            const controlName = element => normalize(
                element.getAttribute("aria-label") ||
                element.innerText ||
                element.textContent ||
                element.getAttribute("title") ||
                ""
            );
            const candidateMap = new Map();
            for (const anchor of anchors) {
                let ancestor = anchor;
                for (let depth = 0; ancestor && ancestor !== body && depth <= 12; depth++) {
                    const containedFields = fields.filter(field =>
                        ancestor.contains(field)
                    );
                    const searchFields = containedFields.filter(field =>
                        fieldInfo(field).is_search
                    );
                    const stateSearchFields = containedFields.filter(field =>
                        fieldInfo(field).is_state_search
                    );
                    const optionControls = Array.from(
                        ancestor.querySelectorAll(interactiveSelector)
                    ).filter(element => {
                        if (!isVisible(element)) return false;
                        const name = controlName(element);
                        return name && !actionName.test(name);
                    });
                    if (searchFields.length && optionControls.length) {
                        const otherSectionLabels = Array.from(
                            ancestor.querySelectorAll("*")
                        ).filter(isVisible).map(element =>
                            normalize(element.innerText || element.textContent)
                        ).filter(name =>
                            /^(country|state(?:\\/province)?|city|cities|location|niche|followers|platform)$/i.test(name) &&
                            name !== target
                        );
                        const listContainers = Array.from(
                            ancestor.querySelectorAll("*")
                        ).filter(element => {
                            if (!isVisible(element)) return false;
                            const style = getComputedStyle(element);
                            const structural =
                                element.matches("ul, ol, [role='list'], [role='listbox']");
                            const scrollable =
                                ["auto", "scroll"].includes(style.overflowY);
                            return (structural || scrollable) &&
                                optionControls.some(control => element.contains(control));
                        }).slice(0, 12).map(element => ({
                            tag_name: element.tagName.toLowerCase(),
                            role: element.getAttribute("role") || "",
                            class_name: typeof element.className === "string"
                                ? element.className
                                : "",
                            option_control_count: optionControls.filter(control =>
                                element.contains(control)
                            ).length,
                            scrollable: ["auto", "scroll"].includes(
                                getComputedStyle(element).overflowY
                            ),
                            text_excerpt: normalize(element.innerText).slice(0, 100),
                        }));
                        const children = Array.from(ancestor.children).slice(0, 16)
                            .map(element => ({
                                tag_name: element.tagName.toLowerCase(),
                                role: element.getAttribute("role") || "",
                                class_name: typeof element.className === "string"
                                    ? element.className
                                    : "",
                                text_excerpt: normalize(element.innerText).slice(0, 100),
                            }));
                        if (!candidateMap.has(ancestor)) {
                            candidateMap.set(ancestor, {
                                depth_from_text: depth,
                                ...describe(ancestor),
                                state_search_field_count: stateSearchFields.length,
                                search_field_count: searchFields.length,
                                search_fields: searchFields.map(fieldInfo),
                                option_control_count: optionControls.length,
                                option_controls: optionControls.slice(0, 16).map(element => ({
                                    ...describe(element),
                                    accessible_role: roleOf(element),
                                })),
                                other_section_labels: Array.from(
                                    new Set(otherSectionLabels)
                                ),
                                list_containers: listContainers,
                                direct_children: children,
                                reliable_candidate:
                                    stateSearchFields.length > 0 &&
                                    optionControls.length > 0 &&
                                    otherSectionLabels.length === 0,
                            });
                        }
                    }
                    ancestor = ancestor.parentElement;
                }
            }

            const candidates = Array.from(candidateMap.values())
                .sort((left, right) =>
                    left.depth_from_text - right.depth_from_text
                );
            const reliable = candidates.filter(item => item.reliable_candidate);
            const minReliableDepth = reliable.length
                ? Math.min(...reliable.map(item => item.depth_from_text))
                : null;
            const nearestReliable = minReliableDepth === null
                ? []
                : reliable.filter(item => item.depth_from_text === minReliableDepth);
            const locatorProposal = nearestReliable.length === 1
                ? {
                    text_anchor: "page.get_by_text('State/Province', exact=True)",
                    ancestor_depth: nearestReliable[0].depth_from_text,
                    container_tag: nearestReliable[0].tag_name,
                    container_class: nearestReliable[0].class_name,
                    proposal:
                        "Anchor on exact text, then ascend the reported number of DOM parents; " +
                        "scope the state search and option locators to that measured container.",
                }
                : null;
            const substringSummaries = substringMatches.map(describe);
            return {
                exact_match_count: exactMatches.length,
                exact_matches: exactMatches.map(element => ({
                    ...describe(element),
                    parent_children: element.parentElement
                        ? Array.from(element.parentElement.children).map(describe)
                        : [],
                    ancestor_chain: (() => {
                        const chain = [];
                        for (
                            let node = element;
                            node && node !== body && chain.length < 8;
                            node = node.parentElement
                        ) chain.push(describe(node));
                        return chain;
                    })(),
                })),
                substring_match_count: substringMatches.length,
                substring_matches: substringSummaries,
                semantic_heading_count: semanticHeadings.length,
                semantic_headings: semanticHeadings,
                visible_fields: allFields,
                container_candidates: candidates.slice(0, 20),
                nearest_reliable_candidate_count: nearestReliable.length,
                locator_proposal: locatorProposal,
            };
        }"""
    )
    accessible_heading_matches = []
    try:
        for heading in page.get_by_role(
            "heading",
            name="State/Province",
            exact=True,
        ).all():
            accessible_heading_matches.append({
                "visible": heading.is_visible(),
                "text": heading.inner_text(),
                "aria_label": heading.get_attribute("aria-label") or "",
            })
    except PlaywrightError as error:
        print(
            f"Could not query the exact accessible heading locator: {error}",
            file=sys.stderr,
        )

    print("\nSTATE/PROVINCE DOM INSPECTION")
    print(f"Visible exact-text elements found: {report['exact_match_count']}")
    print("Exact-text element details:")
    print(json.dumps(report["exact_matches"], indent=2))
    print(
        f"Visible elements with State/Province as a substring: "
        f"{report['substring_match_count']}"
    )
    if report["substring_matches"]:
        print(json.dumps(report["substring_matches"], indent=2))
    print(
        "Native/ARIA heading elements with exact visible text: "
        f"{report['semantic_heading_count']}"
    )
    print(
        "Playwright exact accessible heading locator matches: "
        f"{len(accessible_heading_matches)} "
        f"(visible: {sum(item['visible'] for item in accessible_heading_matches)})"
    )
    if accessible_heading_matches:
        print(json.dumps(accessible_heading_matches, indent=2))
    if report["semantic_headings"]:
        print(json.dumps(report["semantic_headings"], indent=2))

    print("\nVisible input/control fields:")
    print(json.dumps(report["visible_fields"], indent=2))
    if report["container_candidates"]:
        print("\nAncestors containing State/Province text, search fields, and option-like controls:")
        print(json.dumps(report["container_candidates"], indent=2))
    else:
        print(
            "\nNo ancestor containing the exact text, a visible search field, "
            "and option-like controls was identified."
        )

    if report["nearest_reliable_candidate_count"] == 1:
        print(
            "\nState search and option controls share the measured container: Yes"
        )
        print(
            "Evidence-based locator proposal (printed only; not applied):"
        )
        print(json.dumps(report["locator_proposal"], indent=2))
    elif report["nearest_reliable_candidate_count"] > 1:
        print(
            "\nState search/options container is ambiguous; no locator proposal "
            "is made."
        )
    else:
        print(
            "\nNo reliable shared State/Province container was established; "
            "whether its search input and options share a container is unverified."
        )

    if not accessible_heading_matches and report["semantic_heading_count"] == 0:
        if report["exact_match_count"]:
            print(
                "\nWhy the previous heading locator found zero: exact visible "
                "text exists, but no matching element is a native heading or "
                "has role=heading."
            )
        else:
            print(
                "\nWhy the previous heading locator found zero: no visible "
                "element has exact normalized text State/Province."
            )
    elif (
        not accessible_heading_matches and
        report["semantic_heading_count"] > 0
    ):
        print(
            "\nA semantic heading exists, but Playwright's exact accessible-name "
            "locator did not match; compare its DOM text and aria-label above."
        )
    else:
        print(
            "\nThe exact accessible heading locator matches in the current DOM; "
            "the earlier zero-match result was not reproduced at inspection time."
        )


def _begin_location_option_snapshot(page: Page) -> None:
    page.locator("body").evaluate(
        """body => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            window.__locationOptionBaseline = new WeakSet();
            for (const element of body.querySelectorAll("*")) {
                if (isVisible(element)) {
                    window.__locationOptionBaseline.add(element);
                }
            }
        }"""
    )


def _wait_for_state_section_update(page: Page) -> None:
    page.wait_for_function(
        """() => {
            const baseline = window.__locationOptionBaseline;
            if (!baseline) return false;
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const inputs = Array.from(document.querySelectorAll(
                "input, textarea, [role='textbox'], [role='searchbox']"
            ));
            const hasStateSearch = inputs.some(element =>
                isVisible(element) &&
                /search\\s+state/i.test(
                    `${element.getAttribute("placeholder") || ""} ` +
                    `${element.getAttribute("aria-label") || ""}`
                )
            );
            const buttons = Array.from(document.querySelectorAll(
                "button, [role='button']"
            ));
            const hasNewStateOption = buttons.some(element => {
                if (!isVisible(element) || baseline.has(element)) return false;
                const name = (
                    element.getAttribute("aria-label") ||
                    element.innerText ||
                    element.textContent ||
                    ""
                ).trim();
                return Boolean(name) &&
                    !/^(india|country|state(?:\\/province)?|city|apply filters?|clear|reset|search|close|cancel)$/i.test(name);
            });
            const loading = Array.from(document.body.querySelectorAll("*")).some(element =>
                isVisible(element) && /loading\\s+(states?|province)/i.test(
                    element.innerText || element.textContent || ""
                )
            );
            return hasStateSearch && hasNewStateOption && !loading;
        }""",
        timeout=15000,
    )


def _option_container_metrics(
    container: Locator,
    excluded_names: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    return container.evaluate(
        """(root, excludedNames) => {
            const baseline = window.__locationOptionBaseline || new WeakSet();
            const excluded = new Set(excludedNames.map(name => name.toLowerCase()));
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const buttonSelector = "button, [role='button'], [role='option']";
            const isStateOption = button => {
                const name = (
                    button.getAttribute("aria-label") ||
                    button.innerText ||
                    button.textContent ||
                    ""
                ).trim();
                return Boolean(name) &&
                    !excluded.has(name.toLowerCase()) &&
                    !/^(india|country|state(?:\\/province)?|city|apply filters?|clear|reset|search|close|cancel|back|load more|show more)$/i.test(name);
            };
            const newButtons = Array.from(root.querySelectorAll(buttonSelector))
                .filter(element => isVisible(element) && !baseline.has(element));
            const newStateButtons = newButtons.filter(isStateOption);
            const optionButtons = Array.from(root.querySelectorAll(buttonSelector))
                .filter(element => isVisible(element) && isStateOption(element));
            const nodes = [root, ...Array.from(root.querySelectorAll("*"))];
            const scrollables = nodes.map((element, index) => {
                const style = getComputedStyle(element);
                const scrollable =
                    element.scrollHeight > element.clientHeight + 1 &&
                    ["auto", "scroll"].includes(style.overflowY);
                if (!scrollable || !isVisible(element)) return null;
                const buttons = Array.from(
                    element.querySelectorAll(buttonSelector)
                ).filter(button => isVisible(button) && isStateOption(button));
                const newlyVisibleButtons = buttons.filter(
                    button => !baseline.has(button)
                );
                const newlyVisibleStateButtons = newlyVisibleButtons.length;
                const rect = element.getBoundingClientRect();
                return {
                    index,
                    button_count: buttons.length,
                    new_state_button_count: newlyVisibleStateButtons,
                    area: rect.width * rect.height,
                };
            }).filter(Boolean);
            return {
                new_state_button_count: newStateButtons.length,
                option_button_count: optionButtons.length,
                scrollables,
                is_body: root === document.body,
            };
        }""",
        list(excluded_names),
    )


def _find_option_list_container(
    page: Page,
    search_field: Optional[Locator],
    excluded_names: Tuple[str, ...] = (),
) -> Tuple[Optional[Locator], Optional[Locator]]:
    fallback_container: Optional[Locator] = None
    anchor = (
        search_field
        if search_field is not None
        else page.locator("body")
    )
    candidate = (
        anchor.locator("xpath=..")
        if search_field is not None
        else anchor
    )

    for _ in range(12):
        metrics = _option_container_metrics(candidate, excluded_names)
        if metrics["option_button_count"]:
            fallback_container = candidate
            scrollables = metrics["scrollables"]
            if scrollables:
                best = max(
                    scrollables,
                    key=lambda item: (
                        item["new_state_button_count"],
                        item["button_count"],
                        -item["area"],
                    ),
                )
                index = best["index"]
                scrollable = (
                    candidate
                    if index == 0
                    else candidate.locator("*").nth(index - 1)
                )
                return candidate, scrollable

        if metrics["is_body"]:
            break
        candidate = candidate.locator("xpath=..")

    if fallback_container is not None:
        return fallback_container, None
    return None, None


def _accessible_button_name(button: Locator) -> str:
    aria_label = button.get_attribute("aria-label")
    if aria_label and aria_label.strip():
        return " ".join(aria_label.split())
    title = button.get_attribute("title")
    if title and title.strip():
        return " ".join(title.split())
    return " ".join(button.inner_text().split())


def _collect_option_names(
    page: Page,
    option_container: Locator,
    scrollable: Optional[Locator],
    excluded_names: Tuple[str, ...] = (),
) -> Tuple[List[str], bool, bool]:
    names: Dict[str, str] = {}
    excluded = {name.casefold() for name in excluded_names}
    fully_traversed = False
    is_scrollable = False
    scroll_start = 0
    max_steps = 300

    def collect_visible_button_names() -> None:
        buttons = option_container.locator(
            "button, [role='button'], [role='option']"
        )
        for index in range(buttons.count()):
            button = buttons.nth(index)
            if not button.is_visible():
                continue
            try:
                name = _accessible_button_name(button)
            except PlaywrightError as error:
                print(f"Could not read a location option button: {error}", file=sys.stderr)
                continue
            normalized = " ".join(name.split())
            if not normalized or normalized.casefold() in excluded:
                continue
            if re.search(
                r"\b(apply|clear|reset|search|close|cancel|back|load more|show more)\b",
                normalized,
                re.IGNORECASE,
            ):
                continue
            names.setdefault(normalized.casefold(), normalized)

    if scrollable is None:
        collect_visible_button_names()
        return list(names.values()), bool(names), False

    try:
        scroll_start = scrollable.evaluate("(element) => element.scrollTop")
        is_scrollable = scrollable.evaluate(
            "(element) => element.scrollHeight > element.clientHeight + 1"
        )
        if not is_scrollable:
            collect_visible_button_names()
            return list(names.values()), bool(names), False

        scrollable.evaluate("(element) => { element.scrollTop = 0; }")
        page.evaluate(
            "() => new Promise(resolve => " +
            "requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )

        for _ in range(max_steps):
            collect_visible_button_names()
            metrics = scrollable.evaluate(
                """element => ({
                    top: element.scrollTop,
                    max: Math.max(0, element.scrollHeight - element.clientHeight),
                    step: Math.max(1, element.clientHeight * 0.75),
                })"""
            )
            if metrics["top"] >= metrics["max"] - 1:
                fully_traversed = True
                break

            next_top = min(metrics["top"] + metrics["step"], metrics["max"])
            scrollable.evaluate(
                "(element, top) => { element.scrollTop = top; }",
                next_top,
            )
            page.evaluate(
                "() => new Promise(resolve => " +
                "requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            updated_top = scrollable.evaluate("(element) => element.scrollTop")
            if updated_top <= metrics["top"] + 0.5:
                updated_max = scrollable.evaluate(
                    "(element) => Math.max(0, element.scrollHeight - element.clientHeight)"
                )
                if updated_top >= updated_max - 1:
                    fully_traversed = True
                else:
                    print(
                        "Could not advance the state list scroll position; "
                        "the state scan may be incomplete.",
                        file=sys.stderr,
                    )
                break
        else:
            print("State list reached the safety scroll limit before completion.")

        collect_visible_button_names()
    except PlaywrightError as error:
        print(f"Could not traverse the location option list: {error}", file=sys.stderr)
    finally:
        if is_scrollable:
            try:
                scrollable.evaluate(
                    "(element, top) => { element.scrollTop = top; }",
                    scroll_start,
                )
            except PlaywrightError as error:
                print(
                    f"Could not restore the location option list scroll position: {error}",
                    file=sys.stderr,
                )

    return list(names.values()), fully_traversed, is_scrollable


def _scan_state_options(page: Page, dialog: Locator) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "states": [],
        "fully_traversed": False,
        "scrollable": False,
        "scope_verified": False,
        "offline": None,
        "reason": None,
    }
    result["offline"] = _offline_message_visible(page)
    if result["offline"]:
        print("Offline banner is visible; continuing State/Province DOM checks.")

    labels = _visible_exact_paragraphs(dialog, "State/Province")
    if len(labels) != 1:
        result["reason"] = (
            "Expected one exact visible State/Province paragraph; "
            f"found {len(labels)}."
        )
        print(result["reason"])
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return result

    section = labels[0].locator("xpath=..")
    if "space-y-1.5" not in set(
        (section.get_attribute("class") or "").split()
    ):
        result["reason"] = (
            "State/Province paragraph parent lacks the verified space-y-1.5 class."
        )
        print(result["reason"])
        print(section.evaluate("(element) => element.outerHTML"))
        return result

    search_inputs = section.locator("input")
    visible_search_inputs = [
        search_inputs.nth(index)
        for index in range(search_inputs.count())
        if (
            search_inputs.nth(index).is_visible() and
            search_inputs.nth(index).get_attribute("placeholder") == "Search state…"
        )
    ]
    if len(visible_search_inputs) != 1:
        result["reason"] = (
            "Expected one visible Search state… input inside State/Province; "
            f"found {len(visible_search_inputs)}."
        )
        print(result["reason"])
        print(section.evaluate("(element) => element.outerHTML"))
        return result

    container_classes = (
        "flex",
        "flex-wrap",
        "gap-1.5",
        "max-h-44",
        "overflow-y-auto",
        "pr-0.5",
    )
    containers = _visible_divs_with_classes(section, container_classes)
    if len(containers) != 1:
        result["reason"] = (
            "Could not uniquely identify the State/Province options container; "
            f"found {len(containers)}."
        )
        print(result["reason"])
        print(section.evaluate("(element) => element.outerHTML"))
        return result
    container = containers[0]

    relationship = container.evaluate(
        """container => {
            const dialog = container.closest('[role="dialog"]');
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const parents = name => Array.from(dialog.querySelectorAll("p"))
                .filter(element =>
                    normalize(element.innerText || element.textContent) === name
                ).map(element => element.parentElement);
            const stateParents = parents("State/Province");
            const countryParents = parents("Country");
            const cityParents = parents("City");
            return {
                state_label_count: stateParents.length,
                country_label_count: countryParents.length,
                city_label_count: cityParents.length,
                inside_state_section: stateParents.length === 1 &&
                    stateParents[0].contains(container),
                inside_country_section: countryParents.some(parent =>
                    parent && parent.contains(container)
                ),
                inside_city_section: cityParents.some(parent =>
                    parent && parent.contains(container)
                ),
                outer_html: container.outerHTML,
            };
        }"""
    )
    if (
        relationship["state_label_count"] != 1 or
        relationship["country_label_count"] != 1 or
        relationship["city_label_count"] != 1 or
        not relationship["inside_state_section"] or
        relationship["inside_country_section"] or
        relationship["inside_city_section"]
    ):
        result["reason"] = (
            "State options container could not be isolated to the "
            "State/Province section."
        )
        print(result["reason"])
        print(json.dumps(relationship, indent=2))
        return result
    result["scope_verified"] = True

    try:
        visible_search_inputs[0].fill("")
        page.wait_for_function(
            """() => {
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const dialog = Array.from(
                    document.querySelectorAll('[role="dialog"]')
                ).find(visible);
                if (!dialog) return false;
                const labels = Array.from(dialog.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) ===
                            "State/Province");
                if (labels.length !== 1 || !labels[0].parentElement) {
                    return false;
                }
                return Array.from(
                    labels[0].parentElement.querySelectorAll("div")
                ).some(element =>
                    ["flex", "flex-wrap", "gap-1.5", "max-h-44",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name)) &&
                    Array.from(element.querySelectorAll("button"))
                        .some(button => visible(button))
                );
            }""",
            timeout=8000,
        )
    except PlaywrightTimeoutError:
        result["offline"] = _offline_message_visible(page)
        result["reason"] = "State options did not appear after clearing the search input."
        if result["offline"]:
            print("Offline banner remains visible; treating it as diagnostic only.")
        return result

    try:
        scan = container.evaluate(
            """async container => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const offlineVisible = () => Array.from(
                    document.body.querySelectorAll("*")
                ).some(element => visible(element) &&
                    normalize(element.innerText || element.textContent)
                        .includes("You're offline. Check your internet connection")
                );
                const records = new Map();
                const recordButtons = () => {
                    for (const button of container.querySelectorAll("button")) {
                        if (!visible(button)) continue;
                        const name = normalize(button.innerText || button.textContent);
                        if (!name) continue;
                        const classes = new Set(button.classList);
                        const selected = [
                            "border-primary",
                            "bg-brand-soft",
                            "text-primary",
                        ].every(value => classes.has(value));
                        const unselected = [
                            "border-border",
                            "bg-card",
                            "text-muted-foreground",
                        ].every(value => classes.has(value));
                        records.set(name.toLocaleLowerCase(), {
                            name,
                            class: button.getAttribute("class") || "",
                            selected,
                            unselected,
                        });
                    }
                };
                const nextFrame = () => new Promise(resolve =>
                    requestAnimationFrame(() =>
                        requestAnimationFrame(resolve)
                    )
                );
                const initialTop = container.scrollTop;
                let scrollable =
                    container.scrollHeight > container.clientHeight + 1;
                let fullyTraversed = false;
                let offline = offlineVisible();
                let stableBottomChecks = 0;
                try {
                    if (!scrollable) {
                        recordButtons();
                        fullyTraversed = records.size > 0;
                    } else {
                        container.scrollTop = 0;
                        await nextFrame();
                        for (let step = 0; step < 300; step++) {
                            offline = offline || offlineVisible();
                            recordButtons();
                            const top = container.scrollTop;
                            const max = Math.max(
                                0,
                                container.scrollHeight - container.clientHeight
                            );
                            if (top >= max - 1) {
                                const oldHeight = container.scrollHeight;
                                const oldCount = records.size;
                                await nextFrame();
                                offline = offline || offlineVisible();
                                recordButtons();
                                if (
                                    container.scrollTop >=
                                        Math.max(0, container.scrollHeight -
                                            container.clientHeight) - 1 &&
                                    container.scrollHeight === oldHeight &&
                                    records.size === oldCount
                                ) {
                                    stableBottomChecks += 1;
                                } else {
                                    stableBottomChecks = 0;
                                }
                                if (stableBottomChecks >= 2) {
                                    fullyTraversed = true;
                                    break;
                                }
                                continue;
                            }
                            const nextTop = Math.min(
                                top + Math.max(1, container.clientHeight * 0.75),
                                max
                            );
                            container.scrollTop = nextTop;
                            await nextFrame();
                            offline = offline || offlineVisible();
                            if (
                                container.scrollTop <= top + 0.5 &&
                                container.scrollTop < max - 1
                            ) break;
                            scrollable =
                                container.scrollHeight >
                                container.clientHeight + 1;
                        }
                    }
                } finally {
                    if (scrollable) {
                        container.scrollTop = initialTop;
                        await nextFrame();
                    }
                }
                offline = offline || offlineVisible();
                return {
                    states: Array.from(records.values()),
                    fully_traversed: fullyTraversed,
                    scrollable,
                    offline,
                    scroll_height: container.scrollHeight,
                    client_height: container.clientHeight,
                };
            }"""
        )
    except PlaywrightError as error:
        result["reason"] = f"Could not scan State/Province options: {error}"
        print(result["reason"], file=sys.stderr)
        return result

    result["states"] = scan["states"]
    result["fully_traversed"] = scan["fully_traversed"]
    result["scrollable"] = scan["scrollable"]
    result["offline"] = scan["offline"]
    result["scroll_height"] = scan["scroll_height"]
    result["client_height"] = scan["client_height"]
    if result["offline"]:
        print(
            "Offline banner was visible during state-option traversal; "
            "connectivity is not inferred from the banner."
        )
    if not result["fully_traversed"]:
        result["reason"] = "State option traversal did not reach a verified end."
    elif not result["states"]:
        result["reason"] = "No state option buttons were found in the verified container."
    return result


def _india_is_selected(page: Page) -> Optional[bool]:
    state_search_fields = page.get_by_placeholder(
        re.compile(r"search\s+state", re.IGNORECASE)
    )
    state_search_visible = any(
        state_search_fields.nth(index).is_visible()
        for index in range(state_search_fields.count())
    )
    india_controls = page.get_by_role(
        "button",
        name=re.compile(r"\bIndia\b", re.IGNORECASE),
        include_hidden=True,
    )
    visible_india_controls: List[Locator] = []
    india_explicitly_unselected = False
    for index in range(india_controls.count()):
        control = india_controls.nth(index)
        if not control.is_visible():
            continue
        visible_india_controls.append(control)
        selected_attributes = (
            control.get_attribute("aria-pressed"),
            control.get_attribute("aria-selected"),
            control.get_attribute("aria-checked"),
            control.get_attribute("data-selected"),
            control.get_attribute("data-state"),
        )
        if any(
            value and value.casefold() in {"true", "selected", "checked"}
            for value in selected_attributes
        ):
            return True
        if any(
            value and value.casefold() in {"false", "unselected", "unchecked", "off"}
            for value in selected_attributes
        ):
            india_explicitly_unselected = True

    india_text = page.get_by_text("India", exact=True)
    india_is_visible = any(
        india_text.nth(index).is_visible()
        for index in range(india_text.count())
    )
    if india_explicitly_unselected:
        return False
    if state_search_visible and (india_is_visible or visible_india_controls):
        return True
    if not state_search_visible and visible_india_controls:
        return False
    return None


def _india_selection_status(
    page: Page,
    state_search_visible: bool,
    state_update_seen: bool,
) -> str:
    if state_update_seen and state_search_visible and _india_is_selected(page):
        return "Yes (India is visible and the State section is active)"
    if _india_is_selected(page) is False:
        return "No"
    return "Unverified (no visible selected-country indicator was found)"


def _inspect_states_after_india(page: Page) -> bool:
    india_was_selected = _india_is_selected(page)
    state_update_seen = india_was_selected is True

    if india_was_selected is False:
        india_buttons = page.get_by_role(
            "button",
            name="India",
            exact=True,
            include_hidden=True,
        )
        visible_india_buttons = [
            india_buttons.nth(index)
            for index in range(india_buttons.count())
            if india_buttons.nth(index).is_visible()
        ]
        if len(visible_india_buttons) != 1:
            print(
                "\nIndia selection skipped: expected one visible India button, "
                f"found {len(visible_india_buttons)}."
            )
            print("Discovered state names: []")
            print("Total unique states discovered: 0")
            print("India remains selected: No")
            return False

        try:
            _begin_location_option_snapshot(page)
            visible_india_buttons[0].click()
        except PlaywrightError as error:
            print(f"Could not select India: {error}", file=sys.stderr)
            print("Discovered state names: []")
            print("Total unique states discovered: 0")
            print("India remains selected: Unverified")
            return False

        try:
            _wait_for_state_section_update(page)
            state_update_seen = True
        except PlaywrightTimeoutError:
            print("Timed out waiting for the State/Province section to update.")
    elif india_was_selected is True:
        print("\nIndia is already selected; not clicking it again.")
    else:
        print(
            "\nIndia selection could not be verified; avoiding a potentially "
            "destructive second click."
        )
        print("Discovered state names: []")
        print("Total unique states discovered: 0")
        print("India remains selected: Unverified")
        return False

    if india_was_selected is True:
        _begin_location_option_snapshot(page)

    print(
        "State/Province section updated: "
        f"{'Yes' if state_update_seen else 'No'}"
    )

    search_fields = page.get_by_placeholder(
        re.compile(r"search\s+state", re.IGNORECASE)
    )
    visible_search_fields = [
        search_fields.nth(index)
        for index in range(search_fields.count())
        if search_fields.nth(index).is_visible()
    ]
    print(
        "\nSearch state field visible: "
        f"{'Yes' if visible_search_fields else 'No'}"
    )
    for field in visible_search_fields:
        print(
            "Search state placeholder: "
            f"{field.get_attribute('placeholder') or '(none)'}"
        )

    state_search_field = visible_search_fields[0] if visible_search_fields else None
    try:
        container, scrollable = _find_option_list_container(
            page,
            state_search_field,
            ("India",),
        )
    except PlaywrightError as error:
        print(f"Could not locate the state list: {error}", file=sys.stderr)
        container, scrollable = None, None
    if container is None:
        names: List[str] = []
        fully_traversed = False
        is_scrollable = False
        print("State list container found: No")
    else:
        names, fully_traversed, is_scrollable = _collect_option_names(
            page,
            container,
            scrollable,
            ("India",),
        )
        print("State list container found: Yes")

    print(f"State list is scrollable: {'Yes' if is_scrollable else 'No'}")
    print(f"State list fully traversed: {'Yes' if fully_traversed else 'No'}")
    print("\nDiscovered state/UT names:")
    print(json.dumps(names, indent=2))
    print(f"Total unique states discovered: {len(names)}")
    india_status = _india_selection_status(
        page,
        bool(visible_search_fields),
        state_update_seen,
    )
    print(f"India remains selected: {india_status}")
    return india_status.startswith("Yes")


def _locate_location_section(
    page: Page,
    label: str,
    heading_name: Pattern[str],
    heading_pattern: str,
    search_pattern: str,
    forbidden_heading_pattern: str,
    print_details: bool = True,
) -> Tuple[Optional[Locator], Optional[Locator], Optional[Dict[str, Any]], str]:
    headings = page.get_by_role("heading", name=heading_name, include_hidden=True)
    visible_headings = [
        headings.nth(index)
        for index in range(headings.count())
        if headings.nth(index).is_visible()
    ]
    if len(visible_headings) != 1:
        return (
            None,
            None,
            None,
            f"expected one visible {label} heading, found {len(visible_headings)}",
        )

    heading = visible_headings[0]
    details = heading.evaluate(
        """(heading, patterns) => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const headingSelector = "h1, h2, h3, h4, h5, h6, [role='heading']";
            const targetPattern = new RegExp(patterns.heading, "i");
            const searchPattern = new RegExp(patterns.search, "i");
            const forbiddenPattern = new RegExp(patterns.forbidden, "i");
            const getHeadings = root => {
                const all = [];
                if (root.matches(headingSelector)) all.push(root);
                all.push(...root.querySelectorAll(headingSelector));
                return all.filter(isVisible);
            };
            const getSearchFields = root => Array.from(root.querySelectorAll(
                "input, textarea, [role='textbox'], [role='searchbox']"
            )).filter(element => {
                if (!isVisible(element)) return false;
                const description = [
                    element.getAttribute("placeholder") || "",
                    element.getAttribute("aria-label") || "",
                    element.getAttribute("name") || "",
                ].join(" ");
                return searchPattern.test(description);
            });
            const textOf = element =>
                (element.innerText || element.textContent || "")
                    .replace(/\\s+/g, " ")
                    .trim();

            let ancestor = heading.parentElement;
            for (let depth = 1; ancestor && ancestor !== document.body && depth <= 12; depth++) {
                const headings = getHeadings(ancestor);
                const matching = headings.filter(element =>
                    targetPattern.test(textOf(element))
                );
                const unrelated = headings.filter(element =>
                    forbiddenPattern.test(textOf(element)) &&
                    !targetPattern.test(textOf(element))
                );
                const fields = getSearchFields(ancestor);
                if (matching.length !== 1 || unrelated.length || fields.length !== 1) {
                    ancestor = ancestor.parentElement;
                    continue;
                }

                const hierarchy = [];
                for (let element = heading; element; element = element.parentElement) {
                    const role = element.getAttribute("role");
                    hierarchy.push(
                        `<${element.tagName.toLowerCase()}` +
                        `${role ? ` role=${role}` : ""}>`
                    );
                    if (element === ancestor) break;
                }
                return {
                    depth,
                    tag: ancestor.tagName.toLowerCase(),
                    role: ancestor.getAttribute("role") || "",
                    aria_label: ancestor.getAttribute("aria-label") || "",
                    heading_text: textOf(matching[0]),
                    heading_tag: matching[0].tagName.toLowerCase(),
                    search_placeholder: fields[0].getAttribute("placeholder") || "",
                    search_aria_label: fields[0].getAttribute("aria-label") || "",
                    hierarchy: hierarchy.join(" > "),
                };
            }
            return null;
        }""",
        {
            "heading": heading_pattern,
            "search": search_pattern,
            "forbidden": forbidden_heading_pattern,
        },
    )
    if details is None:
        return (
            None,
            None,
            None,
            f"could not isolate a {label} ancestor with its own heading and search field",
        )

    section = heading
    for _ in range(details["depth"]):
        section = section.locator("xpath=..")

    fields = section.locator(
        "input, textarea, [role='textbox'], [role='searchbox']"
    )
    search_regex = re.compile(search_pattern, re.IGNORECASE)
    matching_fields: List[Locator] = []
    for index in range(fields.count()):
        field = fields.nth(index)
        if not field.is_visible():
            continue
        description = " ".join(
            (
                field.get_attribute("placeholder") or "",
                field.get_attribute("aria-label") or "",
                field.get_attribute("name") or "",
            )
        )
        if search_regex.search(description):
            matching_fields.append(field)
    if len(matching_fields) != 1:
        return (
            None,
            None,
            details,
            f"{label} section search field was ambiguous: "
            f"{len(matching_fields)} visible matches",
        )

    if print_details:
        print(f"{label} section heading: {details['heading_text']}")
        print(
            f"{label} section container: <{details['tag']}> "
            f"role={details['role'] or '(none)'}"
        )
        print(f"{label} section DOM hierarchy: {details['hierarchy']}")
        print(
            f"{label} search field: placeholder="
            f"{details['search_placeholder'] or '(none)'}; aria-label="
            f"{details['search_aria_label'] or '(none)'}"
        )
    return section, matching_fields[0], details, ""


def _begin_city_loading_observer(page: Page) -> None:
    page.evaluate(
        """() => {
            const messages = new Set();
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const recordLoadingMessages = () => {
                for (const element of document.body.querySelectorAll("*")) {
                    if (!isVisible(element)) continue;
                    const text = (element.innerText || element.textContent || "")
                        .replace(/\\s+/g, " ")
                        .trim();
                    if (text.length <= 160 && /loading.{0,80}cit(?:y|ies)/i.test(text)) {
                        messages.add(text);
                    }
                }
            };
            window.__cityLoadingMessages = messages;
            recordLoadingMessages();
            window.__cityLoadingObserver = new MutationObserver(
                recordLoadingMessages
            );
            window.__cityLoadingObserver.observe(document.body, {
                attributes: true,
                attributeFilter: ["aria-hidden", "class", "style"],
                characterData: true,
                childList: true,
                subtree: true,
            });
        }"""
    )


def _visible_city_error_messages(page: Page) -> List[str]:
    return page.locator("body").evaluate(
        """body => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const messages = new Set();
            const errorPattern =
                /cit(?:y|ies).{0,100}(failed|error|unable|could not|try again)|(?:failed|error|unable|could not|try again).{0,100}cit(?:y|ies)/i;
            for (const element of body.querySelectorAll("*")) {
                if (!isVisible(element)) continue;
                const text = (element.innerText || element.textContent || "")
                    .replace(/\\s+/g, " ")
                    .trim();
                if (text.length <= 200 && errorPattern.test(text)) {
                    messages.add(text);
                }
            }
            return Array.from(messages);
        }"""
    )


def _wait_for_city_section_update(
    page: Page,
    previous_signature: Optional[Dict[str, Any]] = None,
) -> None:
    page.wait_for_function(
        """previousSignature => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const headingSelector = "h1, h2, h3, h4, h5, h6, [role='heading']";
            const headings = Array.from(
                document.querySelectorAll(headingSelector)
            ).filter(element => isVisible(element) &&
                /^cit(?:y|ies)(?:\\s+in\\s+karnataka|\\s+karnataka|\\s*\\(karnataka\\))?$/i.test(
                    (element.innerText || element.textContent || "")
                        .replace(/\\s+/g, " ")
                        .trim()
                )
            );
            if (headings.length !== 1) return false;

            const cityHeading = headings[0];
            let section = cityHeading.parentElement;
            for (let depth = 0; section && section !== document.body && depth < 12; depth++) {
                const sectionHeadings = [];
                if (section.matches(headingSelector)) sectionHeadings.push(section);
                sectionHeadings.push(...section.querySelectorAll(headingSelector));
                const visibleHeadings = sectionHeadings.filter(isVisible);
                const hasOtherLocationHeading = visibleHeadings.some(element =>
                    /^(country|state(?:\\s*\\/\\s*province)?|location|niche|followers|platform)$/i.test(
                        (element.innerText || element.textContent || "")
                            .replace(/\\s+/g, " ")
                            .trim()
                    )
                );
                const fields = Array.from(section.querySelectorAll(
                    "input, textarea, [role='textbox'], [role='searchbox']"
                )).filter(element => isVisible(element) &&
                    /search.*cit(?:y|ies)|cit(?:y|ies).*search/i.test(
                        `${element.getAttribute("placeholder") || ""} ` +
                        `${element.getAttribute("aria-label") || ""} ` +
                        `${element.getAttribute("name") || ""}`
                    )
                );
                if (visibleHeadings.filter(element =>
                    /^cit(?:y|ies)(?:\\s+in\\s+karnataka|\\s+karnataka|\\s*\\(karnataka\\))?$/i.test(
                        (element.innerText || element.textContent || "")
                            .replace(/\\s+/g, " ")
                            .trim()
                    )
                ).length === 1 && !hasOtherLocationHeading && fields.length === 1) {
                    const field = fields[0];
                    const loading = Array.from(section.querySelectorAll("*")).some(
                        element => isVisible(element) &&
                            /loading.{0,80}cit(?:y|ies)/i.test(
                                (element.innerText || element.textContent || "")
                                    .replace(/\\s+/g, " ")
                            )
                    );
                    const disabled = field.disabled ||
                        field.getAttribute("aria-disabled") === "true";
                    const signature = {
                        text: (section.innerText || section.textContent || "")
                            .replace(/\\s+/g, " ")
                            .trim(),
                        placeholder: field.getAttribute("placeholder") || "",
                        aria_label: field.getAttribute("aria-label") || "",
                        value: field.value || "",
                        disabled,
                    };
                    const changed = !previousSignature ||
                        JSON.stringify(signature) !== JSON.stringify(previousSignature);
                    return !loading && !disabled && changed;
                }
                section = section.parentElement;
            }
            return false;
        }""",
        arg=previous_signature,
        timeout=20000,
    )


def _control_selection_markers(control: Locator) -> Dict[str, Any]:
    return control.evaluate(
        """element => {
            const trueValues = new Set(["true", "selected", "checked", "on"]);
            const falseValues = new Set(["false", "unselected", "unchecked", "off"]);
            const attributes = {};
            let selected = false;
            let explicitlyUnselected = false;
            const nodes = [element];
            const parent = element.parentElement;
            if (
                parent &&
                (
                    parent.tagName === "LI" ||
                    ["option", "listitem", "checkbox", "radio"].includes(
                        parent.getAttribute("role")
                    ) ||
                    /(^|\\s)(selected|checked|is-selected|is-checked)(\\s|$)/i.test(
                        parent.className || ""
                    )
                )
            ) nodes.push(parent);
            for (const node of nodes) {
                for (const name of [
                    "aria-pressed",
                    "aria-selected",
                    "aria-checked",
                    "aria-current",
                    "data-selected",
                    "data-state",
                ]) {
                    const value = node.getAttribute(name);
                    if (value === null) continue;
                    if (node === element) attributes[name] = value;
                    const normalized = value.toLowerCase();
                    if (trueValues.has(normalized)) selected = true;
                    if (
                        ["aria-pressed", "aria-selected", "aria-checked", "data-selected"]
                            .includes(name) &&
                        falseValues.has(normalized)
                    ) explicitlyUnselected = true;
                }
                const classes = Array.from(node.classList || []);
                if (classes.some(name =>
                    /^(selected|checked|is-selected|is-checked)$/i.test(name)
                )) selected = true;
            }
            if (element.matches(
                "[aria-selected='true'], [aria-checked='true'], [data-state='checked'], [data-selected='true']"
            )) selected = true;
            if (element.querySelector(
                "[aria-selected='true'], [aria-checked='true'], " +
                "[data-state='checked'], input:checked, " +
                "[aria-label*='selected' i], svg[class*='check' i], " +
                "[data-icon*='check' i]"
            )) selected = true;
            const label = element.getAttribute("aria-label") || "";
            if (/\\bselected\\b/i.test(label)) selected = true;
            return {
                selected,
                explicitly_unselected: explicitlyUnselected,
                attributes,
                class_name: element.className && typeof element.className === "string"
                    ? element.className
                    : "",
            };
        }"""
    )


def _karnataka_selection_state(
    page: Page,
    state_section: Locator,
) -> Tuple[Optional[bool], List[Locator], List[Dict[str, Any]]]:
    name_pattern = re.compile(r"\bKarnataka\b", re.IGNORECASE)
    controls: List[Locator] = []
    for role in ("button", "option", "checkbox", "radio"):
        matches = state_section.get_by_role(
            role,
            name=name_pattern,
            include_hidden=True,
        )
        controls.extend(
            matches.nth(index)
            for index in range(matches.count())
            if matches.nth(index).is_visible()
        )

    details = [_control_selection_markers(control) for control in controls]
    if any(item["selected"] for item in details):
        return True, controls, details
    if any(item["explicitly_unselected"] for item in details):
        return False, controls, details

    all_state_controls: List[Locator] = []
    for role in ("button", "option", "checkbox", "radio"):
        matches = state_section.get_by_role(role, include_hidden=True)
        all_state_controls.extend(
            matches.nth(index)
            for index in range(matches.count())
            if matches.nth(index).is_visible()
        )
    another_state_selected = False
    for control in all_state_controls:
        name = _accessible_button_name(control)
        if not name or name.casefold() in {
            "country",
            "state",
            "state/province",
            "city",
            "clear",
            "reset",
            "apply",
            "apply filters",
            "search",
            "close",
            "cancel",
        }:
            continue
        if _control_selection_markers(control)["selected"]:
            another_state_selected = True
            break
    if another_state_selected:
        return False, controls, details

    city_headings = page.get_by_role(
        "heading",
        name=re.compile(
            r"^Cit(?:y|ies)(?:\s+in\s+Karnataka|\s+Karnataka|\s*\(Karnataka\))?$",
            re.IGNORECASE,
        ),
        include_hidden=True,
    )
    city_heading_visible = any(
        city_headings.nth(index).is_visible()
        for index in range(city_headings.count())
    )
    city_search_fields = page.get_by_placeholder(
        re.compile(r"search.*cit(?:y|ies)|cit(?:y|ies).*search", re.IGNORECASE)
    )
    city_search_visible = any(
        city_search_fields.nth(index).is_visible()
        for index in range(city_search_fields.count())
    )
    if controls and not city_heading_visible and not city_search_visible:
        return False, controls, details
    return None, controls, details


def _location_section_signature(
    section: Locator,
    search_field: Locator,
) -> Dict[str, Any]:
    return {
        "text": " ".join(section.inner_text().split()),
        "placeholder": search_field.get_attribute("placeholder") or "",
        "aria_label": search_field.get_attribute("aria-label") or "",
        "value": search_field.evaluate(
            "(field) => 'value' in field ? field.value : field.innerText || ''"
        ),
        "disabled": (
            not search_field.is_enabled()
            or search_field.get_attribute("aria-disabled") == "true"
        ),
    }


def _inspect_city_option_list(section: Locator) -> Dict[str, Any]:
    return section.evaluate(
        """async section => {
            const isVisible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const nameOf = element => {
                const labelledBy = (element.getAttribute("aria-labelledby") || "")
                    .split(/\\s+/)
                    .map(id => document.getElementById(id))
                    .filter(Boolean)
                    .map(label => label.innerText || label.textContent || "")
                    .join(" ");
                const labels = Array.from(element.labels || [])
                    .map(label => label.innerText || label.textContent || "")
                    .join(" ");
                return (
                    element.getAttribute("aria-label") ||
                    labelledBy ||
                    labels ||
                    element.innerText ||
                    element.textContent ||
                    ""
                ).replace(/\\s+/g, " ").trim();
            };
            const isActionName = name =>
                !name ||
                /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|load more|show more|select all|country|state(?:\\/province)?|city|cities|india|karnataka|no cities (?:found|available|to display)|no city results)$/i.test(name);
            const isUsableOption = element =>
                isVisible(element) &&
                element.getAttribute("aria-disabled") !== "true" &&
                !element.disabled &&
                !isActionName(nameOf(element));
            const pathFromSection = element => {
                const path = [];
                for (let node = element; node && node !== section; node = node.parentElement) {
                    if (!node.parentElement) return null;
                    path.unshift(Array.from(node.parentElement.children).indexOf(node));
                }
                return section.contains(element) ? path : null;
            };
            const roleOptions = Array.from(
                section.querySelectorAll("[role='option']")
            ).filter(isUsableOption);
            const listboxes = Array.from(
                section.querySelectorAll("[role='listbox']")
            ).filter(element => isVisible(element) &&
                Array.from(element.querySelectorAll("[role='option']"))
                    .some(isUsableOption)
            );
            const leafCandidates = candidates => candidates.filter(candidate =>
                !candidates.some(other =>
                    other !== candidate && candidate.contains(other)
                )
            );

            let mode = "";
            let listRoot = null;
            let scrollNode = null;
            let proof = "";
            if (listboxes.length) {
                const leaves = leafCandidates(listboxes);
                if (leaves.length !== 1) {
                    return {
                        isolated: false,
                        reason: `found ${leaves.length} separate City listboxes`,
                    };
                }
                mode = "accessible-option";
                listRoot = leaves[0];
                proof = "role=listbox containing role=option descendants";
            } else if (roleOptions.length) {
                mode = "accessible-option";
                listRoot = section;
                proof = "role=option descendants inside the isolated City section";
            } else {
                const htmlLists = Array.from(section.querySelectorAll("ul, ol"))
                    .filter(element => isVisible(element) &&
                        Array.from(element.children).some(child =>
                            (child.tagName === "LI" ||
                                child.getAttribute("role") === "listitem") &&
                            isUsableOption(child)
                        )
                    );
                const roleLists = Array.from(
                    section.querySelectorAll("[role='list']")
                ).filter(element => isVisible(element) &&
                    Array.from(element.children).some(child =>
                        child.getAttribute("role") === "listitem" &&
                        isUsableOption(child)
                    )
                );
                const lists = leafCandidates([...htmlLists, ...roleLists]);
                if (lists.length === 1) {
                    listRoot = lists[0];
                    mode = listRoot.matches("[role='list']")
                        ? "role-listitem"
                        : "html-listitem";
                    proof = listRoot.matches("[role='list']")
                        ? "role=list containing direct role=listitem children"
                        : `${listRoot.tagName.toLowerCase()} containing direct list items`;
                } else if (lists.length > 1) {
                    return {
                        isolated: false,
                        reason: `found ${lists.length} separate City lists`,
                    };
                } else {
                    const buttonSelector =
                        "button, [role='button'], [role='checkbox'], input[type='checkbox']";
                    const nodes = [section, ...section.querySelectorAll("*")];
                    const scrollCandidates = nodes.map(node => {
                        const style = getComputedStyle(node);
                        if (!isVisible(node) ||
                            !["auto", "scroll"].includes(style.overflowY)
                        ) return null;
                        const options = Array.from(
                            node.querySelectorAll(buttonSelector)
                        ).filter(isUsableOption);
                        return options.length
                            ? { node, options, area: node.clientWidth * node.clientHeight }
                            : null;
                    }).filter(Boolean);
                    if (!scrollCandidates.length) {
                        return {
                            isolated: false,
                            reason: "no role=option, semantic list, or City-scoped scroll list was found",
                        };
                    }
                    const largestGroup = Math.max(
                        ...scrollCandidates.map(candidate => candidate.options.length)
                    );
                    const largestCandidates = scrollCandidates.filter(
                        candidate => candidate.options.length === largestGroup
                    );
                    const deepestCandidates = largestCandidates.filter(candidate =>
                        !largestCandidates.some(other =>
                            other !== candidate && candidate.node.contains(other.node)
                        )
                    );
                    if (deepestCandidates.length !== 1) {
                        return {
                            isolated: false,
                            reason: `found ${deepestCandidates.length} ambiguous City-scoped scroll lists`,
                        };
                    }
                    listRoot = deepestCandidates[0].node;
                    mode = "button-scroll-list";
                    proof = "repeated option controls inside a City-scoped overflow container";
                }
            }

            const selectors = {
                "accessible-option": "[role='option']",
                "role-listitem": ":scope > [role='listitem']",
                "html-listitem": ":scope > li",
                "button-scroll-list":
                    "button, [role='button'], [role='checkbox'], input[type='checkbox']",
            };
            const getOptions = () => Array.from(
                listRoot.querySelectorAll(selectors[mode])
            ).filter(isUsableOption);
            const optionsAtStart = getOptions();
            const scrollNodes = new Set([
                listRoot,
                ...listRoot.querySelectorAll("*"),
            ]);
            for (
                let ancestor = listRoot.parentElement;
                ancestor && section.contains(ancestor);
                ancestor = ancestor.parentElement
            ) scrollNodes.add(ancestor);
            const scrollCandidates = Array.from(scrollNodes)
                .filter(node => {
                    const style = getComputedStyle(node);
                    return isVisible(node) &&
                        ["auto", "scroll"].includes(style.overflowY) &&
                        getOptions().some(option => node.contains(option));
                });
            if (scrollCandidates.length) {
                const deepest = scrollCandidates.filter(candidate =>
                    !scrollCandidates.some(other =>
                        other !== candidate && candidate.contains(other)
                    )
                );
                if (deepest.length === 1) scrollNode = deepest[0];
            }

            const records = new Map();
            const accessibleRole = element => {
                const explicit = element.getAttribute("role");
                if (explicit) return explicit;
                if (element.tagName === "BUTTON") return "button";
                if (element.tagName === "LI") return "listitem";
                if (
                    element.tagName === "INPUT" &&
                    element.getAttribute("type") === "checkbox"
                ) return "checkbox";
                return "(not exposed)";
            };
            const recordVisibleOptions = () => {
                for (const element of getOptions()) {
                    const name = nameOf(element);
                    if (!name) continue;
                    const key = name.toLocaleLowerCase();
                    const parent = element.parentElement;
                    const hierarchy = [];
                    for (
                        let node = element;
                        node && section.contains(node);
                        node = node.parentElement
                    ) {
                        const role = node.getAttribute("role");
                        hierarchy.unshift(
                            `<${node.tagName.toLowerCase()}` +
                            `${role ? ` role=${role}` : ""}>`
                        );
                        if (node === section) break;
                    }
                    records.set(key, {
                        name,
                        tag: element.tagName.toLowerCase(),
                        accessible_role: accessibleRole(element),
                        aria_label: element.getAttribute("aria-label") || "",
                        aria_selected: element.getAttribute("aria-selected") || "",
                        aria_checked: element.getAttribute("aria-checked") || "",
                        aria_disabled: element.getAttribute("aria-disabled") || "",
                        data_state: element.getAttribute("data-state") || "",
                        data_value: element.getAttribute("data-value") || "",
                        value: element.value || "",
                        checked: Boolean(element.checked),
                        parent_tag: parent ? parent.tagName.toLowerCase() : "",
                        parent_role: parent ? parent.getAttribute("role") || "" : "",
                        hierarchy: hierarchy.join(" > "),
                        within_city_section: section.contains(element),
                    });
                }
            };
            const waitForRender = () => new Promise(resolve =>
                requestAnimationFrame(() =>
                    requestAnimationFrame(resolve)
                )
            );
            let scrollable = false;
            let fullyTraversed = false;
            let originalTop = 0;
            if (!scrollNode) {
                recordVisibleOptions();
                fullyTraversed = optionsAtStart.length > 0;
            } else {
                originalTop = scrollNode.scrollTop;
                scrollable =
                    scrollNode.scrollHeight > scrollNode.clientHeight + 1;
                try {
                    if (scrollable) {
                        scrollNode.scrollTop = 0;
                        await waitForRender();
                    }
                    for (let step = 0; step < 400; step++) {
                        recordVisibleOptions();
                        if (!scrollable) {
                            fullyTraversed = true;
                            break;
                        }
                        const top = scrollNode.scrollTop;
                        const max = Math.max(
                            0,
                            scrollNode.scrollHeight - scrollNode.clientHeight
                        );
                        if (top >= max - 1) {
                            fullyTraversed = true;
                            break;
                        }
                        const nextTop = Math.min(
                            top + Math.max(1, scrollNode.clientHeight * 0.75),
                            max
                        );
                        scrollNode.scrollTop = nextTop;
                        await waitForRender();
                        const updatedTop = scrollNode.scrollTop;
                        const updatedMax = Math.max(
                            0,
                            scrollNode.scrollHeight - scrollNode.clientHeight
                        );
                        if (
                            updatedTop <= top + 0.5 &&
                            updatedTop < updatedMax - 1
                        ) break;
                        scrollable =
                            scrollNode.scrollHeight > scrollNode.clientHeight + 1;
                    }
                    recordVisibleOptions();
                } finally {
                    scrollNode.scrollTop = originalTop;
                    await waitForRender();
                }
            }

            return {
                isolated: true,
                proof,
                mode,
                list_root_tag: listRoot.tagName.toLowerCase(),
                list_root_role: listRoot.getAttribute("role") || "",
                list_root_path: pathFromSection(listRoot),
                scrollable,
                fully_traversed: fullyTraversed,
                names: Array.from(records.values()).map(record => record.name),
                evidence: Array.from(records.values()).slice(0, 5),
            };
        }"""
    )


def _inspect_cities_after_karnataka(page: Page) -> None:
    print("\n--- Karnataka and City inspection ---")
    city_loading_observer_started = False
    request_failures: List[str] = []

    def record_request_failure(request: Request) -> None:
        failure = request.failure or "unknown network failure"
        request_failures.append(
            f"{request.method} {request.url} ({failure})"
        )

    page.on("requestfailed", record_request_failure)
    try:
        if _india_is_selected(page) is not True:
            print(
                "India is not verified as selected; State and City inspection "
                "is stopped."
            )
            return

        print("India selected: Yes (verified from the visible Location state)")
        state_section, state_search, _, state_reason = _locate_location_section(
            page,
            "State/Province",
            re.compile(r"^State(?:\s*\/\s*Province)?$", re.IGNORECASE),
            r"^State(?:\s*\/\s*Province)?$",
            r"search.*states?|states?.*search",
            r"^(Country|City|Cities|Location|Niche|Followers)$",
        )
        if state_section is None or state_search is None:
            print(f"State/Province section not isolated: {state_reason}")
            print("Karnataka selection and City inspection stopped.")
            return

        karnataka_status, karnataka_controls, selection_details = (
            _karnataka_selection_state(page, state_section)
        )
        state_was_clicked = False
        previous_city_signature: Optional[Dict[str, Any]] = None

        if karnataka_status is True:
            print(
                "Karnataka already selected: Yes "
                "(selected-state DOM indicator found)"
            )
            print(
                "Karnataka selected-state DOM attributes: "
                + json.dumps(selection_details, indent=2)
            )
        elif karnataka_status is False:
            print("Karnataka selected before click: No")
            if selection_details:
                print(
                    "Karnataka control DOM attributes: "
                    + json.dumps(selection_details, indent=2)
                )
            city_heading_pattern = (
                r"^Cit(?:y|ies)(?:\s+in\s+Karnataka|\s+Karnataka|"
                r"\s*\(Karnataka\))?$"
            )
            existing_city_section, existing_city_search, _, _ = (
                _locate_location_section(
                    page,
                    "City",
                    re.compile(city_heading_pattern, re.IGNORECASE),
                    city_heading_pattern,
                    r"search.*cit(?:y|ies)|cit(?:y|ies).*search",
                    r"^(Country|State(?:\s*/\s*Province)?|Location|Niche|Followers)$",
                    print_details=False,
                )
            )
            if existing_city_section is not None and existing_city_search is not None:
                try:
                    previous_city_signature = _location_section_signature(
                        existing_city_section,
                        existing_city_search,
                    )
                except PlaywrightError as error:
                    print(
                        f"Could not snapshot the existing City section: {error}",
                        file=sys.stderr,
                    )

            state_search.fill("Karnataka")
            visible_karnataka_buttons: List[Locator] = []
            for role in ("button", "option", "checkbox", "radio"):
                matching_controls = state_section.get_by_role(
                    role,
                    name=re.compile(r"\bKarnataka\b", re.IGNORECASE),
                    include_hidden=True,
                )
                role_controls = [
                    matching_controls.nth(index)
                    for index in range(matching_controls.count())
                    if matching_controls.nth(index).is_visible()
                ]
                if not role_controls:
                    try:
                        matching_controls.first.wait_for(
                            state="visible",
                            timeout=5000,
                        )
                    except PlaywrightTimeoutError:
                        continue
                    role_controls = [
                        matching_controls.nth(index)
                        for index in range(matching_controls.count())
                        if matching_controls.nth(index).is_visible()
                    ]
                if role_controls:
                    visible_karnataka_buttons.extend(role_controls)
                    break

            if len(visible_karnataka_buttons) != 1:
                print(
                    "Karnataka selection skipped: expected one visible "
                    "State/Province option after searching, found "
                    f"{len(visible_karnataka_buttons)}."
                )
                return

            _begin_city_loading_observer(page)
            city_loading_observer_started = True
            visible_karnataka_buttons[0].click()
            state_was_clicked = True
            print("Karnataka option clicked once.")
        else:
            print(
                "Karnataka selected state is unverified from DOM attributes "
                "or selected-state indicators; no state click was made."
            )
            if selection_details:
                print(
                    "Karnataka control attributes: "
                    + json.dumps(selection_details, indent=2)
                )
            print("City names will not be reported.")
            return

        city_section_updated = False
        if state_was_clicked or karnataka_status is True:
            try:
                _wait_for_city_section_update(
                    page,
                    previous_city_signature if state_was_clicked else None,
                )
                city_section_updated = True
            except PlaywrightTimeoutError:
                try:
                    city_errors = _visible_city_error_messages(page)
                except PlaywrightError as error:
                    city_errors = []
                    print(
                        f"Could not inspect city-loading error messages: {error}",
                        file=sys.stderr,
                    )
                if city_errors:
                    print("City-loading error message(s):")
                    for message in city_errors:
                        print(f"- {message}")
                else:
                    print(
                        "City section did not finish loading before the timeout; "
                        "this is not treated as an empty city list."
                    )

        print(
            "City section finished loading: "
            f"{'Yes' if city_section_updated else 'No'}"
        )
        if not city_section_updated:
            print("City section is not ready; no city names reported.")
            return

        city_heading_pattern = (
            r"^Cit(?:y|ies)(?:\s+in\s+Karnataka|\s+Karnataka|\s*\(Karnataka\))?$"
        )
        city_section, city_search, city_details, city_reason = (
            _locate_location_section(
                page,
                "City",
                re.compile(city_heading_pattern, re.IGNORECASE),
                city_heading_pattern,
                r"search.*cit(?:y|ies)|cit(?:y|ies).*search",
                r"^(Country|State(?:\s*/\s*Province)?|Location|Niche|Followers)$",
            )
        )
        if city_section is None or city_search is None or city_details is None:
            print(f"City section not reliably isolated: {city_reason}")
            print("No city names reported.")
            return

        karnataka_status, _, selection_details = _karnataka_selection_state(
            page,
            state_section,
        )
        if karnataka_status is not True:
            print(
                "Karnataka selected state could not be verified after the "
                "City section update."
            )
            if selection_details:
                print(
                    "Karnataka control attributes: "
                    + json.dumps(selection_details, indent=2)
                )
            print("No city names reported.")
            return
        print(
            "Karnataka selected: Yes "
            "(selected-state DOM indicator remains present)"
        )
        print(
            "Karnataka selected-state DOM attributes: "
            + json.dumps(selection_details, indent=2)
        )

        if city_loading_observer_started:
            try:
                loading_messages = page.evaluate(
                    "() => Array.from(window.__cityLoadingMessages || [])"
                )
                if loading_messages:
                    print(
                        "City loading message(s) detected: "
                        + " | ".join(loading_messages)
                    )
                else:
                    print("City loading message(s) detected: No")
            except PlaywrightError as error:
                print(
                    f"Could not read the city loading messages: {error}",
                    file=sys.stderr,
                )

        reflection = city_section.evaluate(
            """section => {
                const isVisible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const fields = Array.from(section.querySelectorAll(
                    "input, textarea, [role='textbox'], [role='searchbox']"
                )).filter(element => isVisible(element) &&
                    /search.*cit(?:y|ies)|cit(?:y|ies).*search/i.test(
                        `${element.getAttribute("placeholder") || ""} ` +
                        `${element.getAttribute("aria-label") || ""} ` +
                        `${element.getAttribute("name") || ""}`
                    )
                );
                const field = fields[0];
                const heading = Array.from(section.querySelectorAll(
                    "h1, h2, h3, h4, h5, h6, [role='heading']"
                )).find(element => isVisible(element) &&
                    /^cit(?:y|ies)(?:\\s+in\\s+karnataka|\\s+karnataka|\\s*\\(karnataka\\))?$/i.test(
                        (element.innerText || element.textContent || "")
                            .replace(/\\s+/g, " ")
                            .trim()
                    )
                );
                const attributes = {};
                for (const [name, value] of Array.from(section.attributes)) {
                    if (/^(aria-|data-)/i.test(name)) attributes[name] = value;
                }
                const source = [
                    heading ? heading.innerText || heading.textContent || "" : "",
                    field ? field.getAttribute("placeholder") || "" : "",
                    field ? field.getAttribute("aria-label") || "" : "",
                    field ? field.value || "" : "",
                    ...Object.entries(attributes).flat(),
                ].join(" ");
                return {
                    placeholder: field ? field.getAttribute("placeholder") || "" : "",
                    aria_label: field ? field.getAttribute("aria-label") || "" : "",
                    value: field ? field.value || "" : "",
                    heading: heading
                        ? (heading.innerText || heading.textContent || "")
                            .replace(/\\s+/g, " ").trim()
                        : "",
                    section_text_mentions_karnataka:
                        /\\bkarnataka\\b/i.test(
                            (section.innerText || section.textContent || "")
                                .replace(/\\s+/g, " ")
                        ),
                    search_or_section_mentions_karnataka:
                        /\\bkarnataka\\b/i.test(source),
                    section_attributes: attributes,
                };
            }"""
        )
        print(
            "City search placeholder: "
            f"{reflection['placeholder'] or '(none)'}; aria-label: "
            f"{reflection['aria_label'] or '(none)'}; value: "
            f"{reflection['value'] or '(empty)'}"
        )
        print(
            "City section text mentions Karnataka: "
            f"{'Yes' if reflection['section_text_mentions_karnataka'] else 'No'}"
        )
        print(
            "City heading/search/attributes mention Karnataka: "
            f"{'Yes' if reflection['search_or_section_mentions_karnataka'] else 'No'}"
        )
        if (
            reflection["section_text_mentions_karnataka"]
            or reflection["search_or_section_mentions_karnataka"]
        ):
            print("City section/search reflects Karnataka: Yes")
        else:
            print(
                "City section/search reflects Karnataka: No visible "
                "Karnataka-specific placeholder or section attribute was exposed."
            )

        city_options = _inspect_city_option_list(city_section)
        if not city_options.get("isolated"):
            print(
                "City options not reliably isolated: "
                f"{city_options.get('reason', 'unknown DOM structure')}."
            )
            print("No city names reported.")
            return

        print(
            "City option list isolated: Yes "
            f"({city_options['proof']})"
        )
        print(
            "City option list container: "
            f"<{city_options['list_root_tag']}> "
            f"role={city_options['list_root_role'] or '(none)'}; "
            f"path={city_options['list_root_path']}"
        )
        print(f"City list is scrollable: {'Yes' if city_options['scrollable'] else 'No'}")
        print(
            "City list fully traversed: "
            f"{'Yes' if city_options['fully_traversed'] else 'No'}"
        )
        city_names = city_options["names"]
        print("\nUnique city names in the isolated City section:")
        print(json.dumps(city_names, indent=2))
        print(f"Total unique cities discovered: {len(city_names)}")
        print("City option DOM evidence (first five options):")
        print(json.dumps(city_options["evidence"], indent=2))
        if request_failures:
            print(
                "City options may be incomplete because network request "
                "failures occurred during City inspection."
            )
    except PlaywrightError as error:
        print(f"Could not inspect Karnataka and cities: {error}", file=sys.stderr)
    finally:
        try:
            page.remove_listener("requestfailed", record_request_failure)
        except PlaywrightError as error:
            print(
                f"Could not remove the city request listener: {error}",
                file=sys.stderr,
            )
        if request_failures:
            print(
                "Network request failures during City inspection:",
                file=sys.stderr,
            )
            for failure in dict.fromkeys(request_failures):
                print(f"- {failure}", file=sys.stderr)
        if city_loading_observer_started:
            try:
                page.evaluate(
                    """() => {
                        window.__cityLoadingObserver?.disconnect();
                        delete window.__cityLoadingObserver;
                        delete window.__cityLoadingMessages;
                    }"""
                )
            except PlaywrightError as error:
                print(
                    f"Could not stop the city loading observer: {error}",
                    file=sys.stderr,
                )
        offline_visible = _offline_message_visible(page)
        if offline_visible is None:
            print("Offline notice after City inspection: UNKNOWN")
        else:
            print(
                "Offline notice after City inspection: "
                f"{'VISIBLE' if offline_visible else 'ABSENT'}"
            )


def _wait_for_karnataka_city_update(
    page: Page,
    previous_city_html: str,
) -> None:
    page.wait_for_function(
        """previousHtml => {
            const dialog = document.querySelector('[role="dialog"]');
            if (!dialog) return false;
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const hasClassSet = (element, names) =>
                names.every(name => element.classList.contains(name));
            const stateLabel = Array.from(dialog.querySelectorAll("p")).find(
                element => visible(element) &&
                    normalize(element.innerText || element.textContent) === "State/Province"
            );
            if (!stateLabel || !stateLabel.parentElement) return false;
            const stateSection = stateLabel.parentElement;
            const stateOptions = Array.from(stateSection.querySelectorAll("div"))
                .find(element => hasClassSet(element, [
                    "flex", "flex-wrap", "gap-1.5", "max-h-44",
                    "overflow-y-auto", "pr-0.5",
                ]));
            const karnatakaSelected = stateOptions &&
                Array.from(stateOptions.querySelectorAll("button")).some(button =>
                    normalize(button.innerText || button.textContent) === "Karnataka" &&
                    hasClassSet(button, [
                        "border-primary", "bg-brand-soft", "text-primary",
                    ])
                );
            const cityLabel = Array.from(dialog.querySelectorAll("p")).find(
                element => visible(element) &&
                    normalize(element.innerText || element.textContent) === "City"
            );
            if (!cityLabel || !cityLabel.parentElement) return false;
            const citySection = cityLabel.parentElement;
            const cityText = normalize(citySection.innerText || citySection.textContent);
            const loading = /loading.{0,80}cit(?:y|ies)/i.test(cityText);
            const promptRemains = cityText.includes(
                "Type to search, or pick a state to list its cities"
            );
            return Boolean(
                karnatakaSelected &&
                citySection.outerHTML !== previousHtml &&
                !promptRemains &&
                !loading
            );
        }""",
        arg=previous_city_html,
        timeout=20000,
    )


def _select_karnataka_and_discover_cities(page: Page) -> None:
    dialog = _ensure_location_dialog(page)
    if dialog is None:
        return

    india_buttons = dialog.get_by_role("button", name="India", exact=True)
    visible_india_buttons = [
        india_buttons.nth(index)
        for index in range(india_buttons.count())
        if india_buttons.nth(index).is_visible()
    ]
    print("\nINDIA SELECTION STATUS")
    if len(visible_india_buttons) != 1:
        print(
            "Expected one visible India button inside the Location dialog; "
            f"found {len(visible_india_buttons)}. No country was changed."
        )
        return
    india_evidence = _india_button_dom_evidence(visible_india_buttons[0])
    print(json.dumps(india_evidence, indent=2))
    print(
        "India selected: "
        f"{'Yes' if india_evidence['selected_class_combination'] else 'No'}"
    )
    if not india_evidence["selected_class_combination"]:
        print(
            "India's confirmed selected CSS classes are absent. Stopping "
            "without changing the country."
        )
        return

    state_labels = _visible_exact_paragraphs(dialog, "State/Province")
    if len(state_labels) != 1:
        print(
            "Expected one exact visible <p> State/Province label; "
            f"found {len(state_labels)}."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return
    state_section = state_labels[0].locator("xpath=..")
    print("\nState/Province section parent:")
    print(state_section.evaluate("(element) => element.outerHTML"))

    state_search_inputs = state_section.locator("input")
    state_search_details = [
        state_search_inputs.nth(index).evaluate(
            """element => ({
                type: element.getAttribute("type") || "text",
                placeholder: element.getAttribute("placeholder") || "",
                aria_label: element.getAttribute("aria-label") || "",
                value: element.value || "",
                class: element.className || "",
                outer_html: element.outerHTML,
            })"""
        )
        for index in range(state_search_inputs.count())
    ]
    print("State search input details:")
    print(json.dumps(state_search_details, indent=2))

    state_container_classes = (
        "flex",
        "flex-wrap",
        "gap-1.5",
        "max-h-44",
        "overflow-y-auto",
        "pr-0.5",
    )
    state_containers = _visible_divs_with_classes(
        state_section,
        state_container_classes,
    )
    print(
        "Verified State option containers found inside the State/Province "
        f"section: {len(state_containers)}"
    )
    if len(state_containers) != 1:
        print("State/Province section DOM evidence:")
        print(state_section.evaluate("(element) => element.outerHTML"))
        print("Karnataka was not clicked because its option list was ambiguous.")
        return
    state_container = state_containers[0]
    state_container_details = state_container.evaluate(
        """element => ({
            tag_name: element.tagName.toLowerCase(),
            class: element.className || "",
            role: element.getAttribute("role") || "",
            scroll_height: element.scrollHeight,
            client_height: element.clientHeight,
            overflow_y: getComputedStyle(element).overflowY,
            outer_html: element.outerHTML,
        })"""
    )
    print("State option container details:")
    print(json.dumps(state_container_details, indent=2))

    state_reference_names, state_reference_complete, state_list_scrollable = (
        _collect_option_names(
            page,
            state_container,
            state_container,
            (
                "Country",
                "State",
                "State/Province",
                "City",
                "Apply",
                "Apply filters",
                "Clear",
                "Reset",
                "Search",
                "Close",
                "Cancel",
                "Back",
            ),
        )
    )
    print(
        "State reference options discovered: "
        f"{len(state_reference_names)}; scrollable: "
        f"{'Yes' if state_list_scrollable else 'No'}; fully traversed: "
        f"{'Yes' if state_reference_complete else 'No'}"
    )
    if not state_reference_complete:
        print(
            "State reference list could not be fully verified; stopping "
            "before selecting Karnataka."
        )
        return

    city_labels_before = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels_before) != 1:
        print(
            "Expected one exact visible <p> City label before state selection; "
            f"found {len(city_labels_before)}."
        )
        print("Karnataka was not clicked.")
        return
    city_section_before = city_labels_before[0].locator("xpath=..")
    previous_city_html = city_section_before.evaluate(
        "(element) => element.outerHTML"
    )

    karnataka_buttons = state_container.get_by_role(
        "button",
        name="Karnataka",
        exact=True,
    )
    visible_karnataka_buttons = [
        karnataka_buttons.nth(index)
        for index in range(karnataka_buttons.count())
        if karnataka_buttons.nth(index).is_visible()
    ]
    if len(visible_karnataka_buttons) != 1:
        print(
            "Expected one Karnataka button inside the State option container; "
            f"found {len(visible_karnataka_buttons)}."
        )
        print("State option container DOM evidence:")
        print(state_container.evaluate("(element) => element.outerHTML"))
        return

    karnataka_button = visible_karnataka_buttons[0]
    before = _selection_class_evidence(karnataka_button)
    print("\nKARNATAKA SELECTION BEFORE INTERACTION")
    print(json.dumps(before, indent=2))
    print(f"Karnataka selected before interaction: {before['status']}")

    clicked_karnataka = False
    if before["selected_class_combination"]:
        print("Karnataka is already selected; it was not clicked.")
    elif before["status"] == "No":
        try:
            karnataka_button.click()
            clicked_karnataka = True
            print("Karnataka option clicked once.")
        except PlaywrightError as error:
            print(f"Could not click Karnataka: {error}", file=sys.stderr)
            print("Karnataka button DOM evidence:")
            print(json.dumps(_selection_class_evidence(karnataka_button), indent=2))
            _inspect_location_sections(dialog, include_state=False)
            return
        try:
            _wait_for_karnataka_city_update(page, previous_city_html)
            print("City section update detected after selecting Karnataka.")
        except PlaywrightTimeoutError:
            print(
                "City section did not update after selecting Karnataka; "
                "no city names will be reported.",
                file=sys.stderr,
            )
            try:
                print("Current Karnataka button evidence:")
                print(json.dumps(_selection_class_evidence(karnataka_button), indent=2))
            except PlaywrightError as error:
                print(f"Could not re-read Karnataka button: {error}", file=sys.stderr)
            _inspect_location_sections(dialog, include_state=False)
            return
    elif before["status"] == "Yes":
        print(
            "Karnataka has a selected-state DOM marker but not the confirmed "
            "selected CSS class combination; it was not clicked."
        )
        _inspect_location_sections(dialog, include_state=False)
        return
    else:
        print(
            "Karnataka selection is unverified from classes and attributes; "
            "no click was made."
        )
        print("Karnataka selected-state evidence:")
        print(json.dumps(before, indent=2))
        _inspect_location_sections(dialog, include_state=False)
        return

    state_labels_after = _visible_exact_paragraphs(dialog, "State/Province")
    state_containers_after = (
        _visible_divs_with_classes(
            state_labels_after[0].locator("xpath=.."),
            state_container_classes,
        )
        if len(state_labels_after) == 1
        else []
    )
    if len(state_containers_after) != 1:
        print(
            "Could not re-isolate the State option container after selecting "
            "Karnataka."
        )
        _inspect_location_sections(dialog, include_state=False)
        return
    karnataka_buttons_after = state_containers_after[0].get_by_role(
        "button",
        name="Karnataka",
        exact=True,
    )
    visible_karnataka_after = [
        karnataka_buttons_after.nth(index)
        for index in range(karnataka_buttons_after.count())
        if karnataka_buttons_after.nth(index).is_visible()
    ]
    print("\nKARNATAKA SELECTION AFTER INTERACTION")
    if len(visible_karnataka_after) != 1:
        print(
            "Could not identify exactly one Karnataka button after "
            f"interaction; found {len(visible_karnataka_after)}."
        )
        _inspect_location_sections(dialog, include_state=False)
        return
    after = _selection_class_evidence(visible_karnataka_after[0])
    print(json.dumps(after, indent=2))
    print(f"Karnataka selected after interaction: {after['status']}")
    print(
        "Karnataka selected CSS classes verified: "
        f"{'Yes' if after['selected_class_combination'] else 'No'}"
    )
    print(
        "Karnataka click count for this inspection: "
        f"{1 if clicked_karnataka else 0}"
    )
    if not after["selected_class_combination"]:
        print(
            "Karnataka's selected CSS classes were not verified; stopping "
            "without inspecting city options."
        )
        _inspect_location_sections(dialog, include_state=False)
        return

    city_labels = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels) != 1:
        print(
            "Expected one exact visible <p> City label after selection; "
            f"found {len(city_labels)}."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return
    city_section = city_labels[0].locator("xpath=..")
    city_html = city_section.evaluate("(element) => element.outerHTML")
    print("\nCITY SECTION HTML AFTER KARNATAKA SELECTION")
    print(city_html)

    city_search_inputs = city_section.locator('input[aria-label="Search cities"]')
    visible_city_searches = [
        city_search_inputs.nth(index)
        for index in range(city_search_inputs.count())
        if city_search_inputs.nth(index).is_visible()
    ]
    print("City search input details:")
    if len(visible_city_searches) == 1:
        print(json.dumps(
            visible_city_searches[0].evaluate(
                """element => ({
                    type: element.getAttribute("type") || "text",
                    aria_label: element.getAttribute("aria-label") || "",
                    placeholder: element.getAttribute("placeholder") || "",
                    value: element.value || "",
                    class: element.className || "",
                    outer_html: element.outerHTML,
                })"""
            ),
            indent=2,
        ))
    else:
        print(
            "Expected one visible input[aria-label='Search cities']; "
            f"found {len(visible_city_searches)}."
        )

    city_container_classes = (
        "flex",
        "max-h-44",
        "flex-wrap",
        "gap-1.5",
        "overflow-y-auto",
        "pr-0.5",
    )
    city_containers = _visible_divs_with_classes(
        city_section,
        city_container_classes,
    )
    print(
        "Verified City option containers inside the exact City section: "
        f"{len(city_containers)}"
    )
    if len(city_containers) != 1:
        print("City options could not be reliably isolated; no names reported.")
        return

    city_container = city_containers[0]
    city_container_details = city_container.evaluate(
        """element => {
            const style = getComputedStyle(element);
            const controls = Array.from(
                element.querySelectorAll("button, [role='button'], [role='option']")
            );
            return {
                tag_name: element.tagName.toLowerCase(),
                class: element.className || "",
                role: element.getAttribute("role") || "",
                scroll_height: element.scrollHeight,
                client_height: element.clientHeight,
                overflow_y: style.overflowY,
                only_button_options: controls.every(control =>
                    control.tagName.toLowerCase() === "button"
                ),
                option_buttons: Array.from(element.querySelectorAll("button"))
                    .filter(button => {
                        const buttonStyle = getComputedStyle(button);
                        return button.getClientRects().length > 0 &&
                            buttonStyle.visibility !== "hidden" &&
                            buttonStyle.display !== "none";
                    })
                    .map(button => ({
                        name: (
                            button.getAttribute("aria-label") ||
                            button.innerText ||
                            button.textContent ||
                            ""
                        ).replace(/\\s+/g, " ").trim(),
                        class: button.className || "",
                        role: button.getAttribute("role") || "button",
                        attributes: Object.fromEntries(
                            Array.from(button.attributes).map(attribute =>
                                [attribute.name, attribute.value]
                            )
                        ),
                        parent_tag: button.parentElement
                            ? button.parentElement.tagName.toLowerCase()
                            : "",
                        parent_class: button.parentElement &&
                            typeof button.parentElement.className === "string"
                            ? button.parentElement.className
                            : "",
                    })),
                outer_html: element.outerHTML,
            };
        }"""
    )
    print("City option container details:")
    print(json.dumps(city_container_details, indent=2))
    section_relationship = city_container.evaluate(
        """container => {
            const dialog = container.closest('[role="dialog"]');
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const parentForLabel = name => {
                const matches = Array.from(dialog.querySelectorAll("p"))
                    .filter(element =>
                        normalize(element.innerText || element.textContent) === name
                    );
                return {
                    count: matches.length,
                    parent: matches.length === 1
                        ? matches[0].parentElement
                        : null,
                };
            };
            const city = parentForLabel("City");
            const state = parentForLabel("State/Province");
            const country = parentForLabel("Country");
            return {
                city_label_count: city.count,
                state_label_count: state.count,
                country_label_count: country.count,
                inside_city_section: Boolean(
                    city.parent && city.parent.contains(container)
                ),
                inside_state_section: Boolean(
                    state.parent && state.parent.contains(container)
                ),
                inside_country_section: Boolean(
                    country.parent && country.parent.contains(container)
                ),
            };
        }"""
    )
    print("City/State/Country DOM relationship evidence:")
    print(json.dumps(section_relationship, indent=2))
    country_section_separate = (
        section_relationship["country_label_count"] == 0 or
        (
            section_relationship["country_label_count"] == 1 and
            not section_relationship["inside_country_section"]
        )
    )
    if (
        section_relationship["city_label_count"] != 1 or
        section_relationship["state_label_count"] != 1 or
        not section_relationship["inside_city_section"] or
        section_relationship["inside_state_section"] or
        not country_section_separate
    ):
        print(
            "City options are not proven to be isolated from the State and "
            "Country sections; city collection stopped."
        )
        return
    if not city_container_details["only_button_options"]:
        print(
            "The verified City container contains non-button option controls; "
            "city collection stopped."
        )
        return
    if not city_container_details["option_buttons"]:
        print(
            "The City option container has no visible buttons; no city names "
            "will be reported."
        )
        return

    city_names, city_list_complete, city_list_scrollable = _collect_option_names(
        page,
        city_container,
        city_container,
        (
            "Country",
            "State",
            "State/Province",
            "City",
            "Cities",
            "Apply",
            "Apply filters",
            "Clear",
            "Reset",
            "Search",
            "Close",
            "Cancel",
            "Back",
            "No cities found",
            "No cities available",
        ),
    )
    print(
        "City option container is inside the exact City section: Yes"
    )
    print(
        "City option container is scrollable: "
        f"{'Yes' if city_list_scrollable else 'No'}"
    )
    print(
        "City option container fully traversed: "
        f"{'Yes' if city_list_complete else 'No'}"
    )
    if not city_list_complete:
        print("City list may be incomplete; no complete city list is claimed.")
        print("Observed unique city names:")
        print(json.dumps(city_names, indent=2))
        print(f"Observed city count: {len(city_names)}")
        return

    country_names = set()
    country_labels = _visible_exact_paragraphs(dialog, "Country")
    if len(country_labels) == 1:
        country_section = country_labels[0].locator("xpath=..")
        country_buttons = country_section.locator("button")
        for index in range(country_buttons.count()):
            country_button = country_buttons.nth(index)
            if not country_button.is_visible():
                continue
            name = _accessible_button_name(country_button)
            if name:
                country_names.add(name.casefold())

    city_name_keys = {name.casefold() for name in city_names}
    state_name_keys = {name.casefold() for name in state_reference_names}
    state_name_overlaps = sorted(city_name_keys & state_name_keys)
    country_name_overlaps = sorted(city_name_keys & country_names)
    print(
        "Karnataka city context verified: "
        f"{'Yes' if after['selected_class_combination'] else 'No'} "
        "(selected Karnataka button and City-scoped option container verified)"
    )
    print(
        "City list contains any discovered state option names: "
        f"{json.dumps(state_name_overlaps)}"
    )
    if country_names:
        print(
            "City list contains any visible Country-section option names: "
            f"{json.dumps(country_name_overlaps)}"
        )
    else:
        print(
            "Country-section button names were not available for a direct "
            "name-overlap check; City-container scoping evidence is shown above."
        )
    if state_name_overlaps or country_name_overlaps:
        print(
            "The City list overlaps a State/Country option name; refusing to "
            "claim these are an uncontaminated Karnataka city list."
        )
        print("Overlapping names:")
        print(json.dumps(sorted(set(state_name_overlaps + country_name_overlaps)), indent=2))
        return

    india_after = _india_button_dom_evidence(visible_india_buttons[0])
    print(
        "India remains selected: "
        f"{'Yes' if india_after['selected_class_combination'] else 'No'}"
    )
    print("All unique Karnataka city names:")
    print(json.dumps(city_names, indent=2))
    print(f"Total unique Karnataka cities discovered: {len(city_names)}")


def _inspect_state_city_options(page: Page, state_name: str) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "india_selected": None,
        "state_section_updated": None,
        "state_selected": None,
        "state_selection_verified": False,
        "selected_states": [],
        "city_section_updated": None,
        "city_search_input": None,
        "scroll_height": None,
        "client_height": None,
        "city_names": [],
        "fully_traversed": None,
        "city_container_scope_verified": False,
        "offline_detected": False,
    }

    def exact_visible_buttons(section: Locator, name: str) -> List[Locator]:
        buttons = section.locator("button")
        matches = []
        for index in range(buttons.count()):
            button = buttons.nth(index)
            if (
                button.is_visible() and
                " ".join(button.inner_text().split()) == name
            ):
                matches.append(button)
        return matches

    def record_offline_diagnostic(context: str) -> None:
        offline_status = _offline_message_visible(page)
        if offline_status is True and not result["offline_detected"]:
            print(
                f"Offline notice diagnostic ({state_name}: {context}): "
                "banner visible; connectivity unconfirmed"
            )
            result["offline_detected"] = True

    record_offline_diagnostic("before state processing")

    dialog = _ensure_location_dialog(page)
    if dialog is None:
        return result

    india_status, _, state_section_updated = (
        _select_india_and_check_state_search(page)
    )
    result["india_selected"] = (
        True if india_status == "Yes" else
        False if india_status == "No" else
        None
    )
    result["state_section_updated"] = state_section_updated
    if result["india_selected"] is not True:
        print("India is not verified as selected; stopping location discovery.")
        return result
    record_offline_diagnostic("after India verification")
    if not state_section_updated:
        print(
            "India is selected, but the State/Province section did not "
            "successfully update; stopping location discovery."
        )
        state_labels = _visible_exact_paragraphs(dialog, "State/Province")
        if len(state_labels) == 1:
            print("State/Province section DOM evidence:")
            print(
                state_labels[0].locator("xpath=..").evaluate(
                    "(element) => element.outerHTML"
                )
            )
        else:
            print("Location dialog DOM evidence:")
            print(dialog.evaluate("(element) => element.outerHTML"))
        return result

    state_labels = _visible_exact_paragraphs(dialog, "State/Province")
    if len(state_labels) != 1:
        print(
            "Could not uniquely locate the exact visible State/Province "
            f"paragraph; found {len(state_labels)}."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return result

    state_section = state_labels[0].locator("xpath=..")
    if "space-y-1.5" not in set(
        (state_section.get_attribute("class") or "").split()
    ):
        print(
            "State/Province paragraph parent lacks the verified space-y-1.5 class."
        )
        print(state_section.evaluate("(element) => element.outerHTML"))
        return result
    state_section_classes = (
        "flex",
        "flex-wrap",
        "gap-1.5",
        "max-h-44",
        "overflow-y-auto",
        "pr-0.5",
    )
    state_containers = _visible_divs_with_classes(
        state_section,
        state_section_classes,
    )
    if len(state_containers) != 1:
        print(
            "Could not uniquely isolate the State option container inside "
            f"the State/Province section; found {len(state_containers)}."
        )
        print("State/Province section DOM evidence:")
        print(state_section.evaluate("(element) => element.outerHTML"))
        return result

    state_search_inputs = state_section.locator("input")
    visible_state_search_inputs = [
        state_search_inputs.nth(index)
        for index in range(state_search_inputs.count())
        if (
            state_search_inputs.nth(index).is_visible() and
            state_search_inputs.nth(index).get_attribute("placeholder") ==
            "Search state…"
        )
    ]
    if len(visible_state_search_inputs) != 1:
        print(
            "Could not uniquely locate Search state… inside State/Province; "
            f"found {len(visible_state_search_inputs)}."
        )
        print(state_section.evaluate("(element) => element.outerHTML"))
        return result

    state_container = state_containers[0]
    record_offline_diagnostic("before state selection")
    try:
        visible_state_search_inputs[0].fill(state_name)
        state_container.get_by_role(
            "button",
            name=state_name,
            exact=True,
        ).first.wait_for(state="visible", timeout=7000)
    except PlaywrightError as error:
        print(f"Could not filter the State/Province list: {error}", file=sys.stderr)
        return result

    state_buttons = exact_visible_buttons(state_container, state_name)
    if len(state_buttons) != 1:
        print(
            f"Could not uniquely locate a visible button with exact text "
            f"{state_name} inside State/Province; found {len(state_buttons)}."
        )
        print("State option container DOM evidence:")
        print(state_container.evaluate("(element) => element.outerHTML"))
        return result

    state_button = state_buttons[0]
    state_before = _selection_class_evidence(state_button)
    print(f"\n{state_name.upper()} SELECTION")
    print(f"CSS classes before interaction: {state_before['class']}")
    print(
        f"{state_name} selected before interaction: "
        f"{'Yes' if state_before['selected_class_combination'] else 'No'}"
    )
    print(
        f"{state_name} confirmed unselected classes present: "
        f"{'Yes' if state_before['unselected_class_combination'] else 'No'}"
    )

    city_labels_before = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels_before) > 1:
        print(
            f"City section is ambiguous before selecting {state_name}; found "
            f"{len(city_labels_before)} exact visible City paragraphs."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return result
    previous_city_html = (
        city_labels_before[0].locator("xpath=..").evaluate(
            "(element) => element.outerHTML"
        )
        if city_labels_before
        else None
    )

    clicked_state = False
    if state_before["selected_class_combination"]:
        print(f"{state_name} is already selected; it was not clicked.")
        result["state_selected"] = True
    elif state_before["unselected_class_combination"]:
        try:
            state_button.click()
            clicked_state = True
            print(f"{state_name} was clicked exactly once.")
        except PlaywrightError as error:
            print(f"Could not click {state_name}: {error}", file=sys.stderr)
            return result
    else:
        print(
            f"{state_name} CSS state is ambiguous; no click was attempted. "
            "Actual button evidence:"
        )
        print(json.dumps(state_before, indent=2))
        return result

    def wait_for_city_update(require_change: bool) -> None:
        page.wait_for_function(
            """({previousHtml, requireChange, stateName}) => {
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const dialog = Array.from(
                    document.querySelectorAll('[role="dialog"]')
                ).find(visible);
                if (!dialog) return false;
                const stateLabels = Array.from(dialog.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) ===
                            "State/Province");
                const cityLabels = Array.from(dialog.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) ===
                            "City");
                if (stateLabels.length !== 1 || cityLabels.length !== 1) {
                    return false;
                }
                const stateSection = stateLabels[0].parentElement;
                const stateContainer = Array.from(
                    stateSection.querySelectorAll("div")
                ).find(element =>
                    ["flex", "flex-wrap", "gap-1.5", "max-h-44",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name))
                );
                const targetStateSelected = stateContainer &&
                    Array.from(stateContainer.querySelectorAll("button"))
                        .some(button =>
                            normalize(button.innerText || button.textContent) ===
                                stateName &&
                            ["border-primary", "bg-brand-soft", "text-primary"]
                                .every(name => button.classList.contains(name))
                        );
                if (!targetStateSelected) return false;
                const citySection = cityLabels[0].parentElement;
                const cityText = normalize(
                    citySection.innerText || citySection.textContent
                );
                const searchInput = Array.from(
                    citySection.querySelectorAll("input")
                ).find(input => visible(input) &&
                    (
                        input.getAttribute("aria-label") === "Search cities" ||
                        /search cities/i.test(
                            input.getAttribute("placeholder") || ""
                        )
                    )
                );
                const loading = /\\bloading\\b/i.test(cityText);
                const previousPrompt = cityText.includes(
                    "Type to search, or pick a state to list its cities"
                );
                const changed = !requireChange ||
                    !previousHtml ||
                    citySection.outerHTML !== previousHtml;
                return Boolean(
                    searchInput && changed && !loading && !previousPrompt
                );
            }""",
            arg={
                "previousHtml": previous_city_html,
                "requireChange": require_change,
                "stateName": state_name,
            },
            timeout=20000,
        )

    city_update_ready = False
    try:
        wait_for_city_update(clicked_state)
        city_update_ready = True
    except PlaywrightTimeoutError:
        print(
            f"Timed out waiting for the City section to update after "
            f"{state_name} selection.",
            file=sys.stderr,
        )

    state_labels_after = _visible_exact_paragraphs(dialog, "State/Province")
    state_container_after = []
    if len(state_labels_after) == 1:
        state_container_after = _visible_divs_with_classes(
            state_labels_after[0].locator("xpath=.."),
            state_section_classes,
        )
    if len(state_container_after) == 1:
        state_after_buttons = exact_visible_buttons(
            state_container_after[0],
            state_name,
        )
    else:
        state_after_buttons = []
    if len(state_after_buttons) == 1:
        after = _selection_class_evidence(state_after_buttons[0])
        result["state_selected"] = after["selected_class_combination"]
        print(f"CSS classes after interaction: {after['class']}")
        print(
            f"{state_name} selected: "
            f"{'Yes' if result['state_selected'] else 'No'}"
        )
    else:
        print(
            f"Could not re-identify exactly one {state_name} button after "
            "interaction; selection is unverified."
        )
        return result

    result["city_section_updated"] = city_update_ready
    print(f"City section updated: {'Yes' if city_update_ready else 'No'}")
    record_offline_diagnostic("after state selection")

    state_scan = _scan_state_options(page, dialog)
    if state_scan["offline"]:
        result["offline_detected"] = True
        print(
            "Offline banner was visible during State/Province verification; "
            "connectivity is not inferred from the banner."
        )
    if not state_scan["fully_traversed"]:
        print(f"Could not verify the state option list: {state_scan['reason']}")
        return result

    selected_states = [
        item["name"]
        for item in state_scan["states"]
        if item["selected"]
    ]
    ambiguous_states = [
        item["name"]
        for item in state_scan["states"]
        if not item["selected"] and not item["unselected"]
    ]
    result["selected_states"] = selected_states
    if (
        len(selected_states) != 1 or
        selected_states[0].casefold() != state_name.casefold() or
        ambiguous_states
    ):
        print(
            f"Could not verify that only {state_name} is selected. "
            f"Selected={selected_states}; ambiguous={ambiguous_states}"
        )
        print("State option evidence:")
        print(json.dumps(state_scan["states"], indent=2))
        return result
    result["state_selection_verified"] = True

    if not result["state_selected"] or not city_update_ready:
        return result

    city_labels = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels) != 1:
        print(
            "Could not uniquely locate the exact visible City paragraph; "
            f"found {len(city_labels)}."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        return result
    city_section = city_labels[0].locator("xpath=..")
    if "space-y-1.5" not in set(
        (city_section.get_attribute("class") or "").split()
    ):
        print("City paragraph parent lacks the verified space-y-1.5 class.")
        print(city_section.evaluate("(element) => element.outerHTML"))
        return result
    print("\nCity section DOM:")
    print(city_section.evaluate("(element) => element.outerHTML"))

    all_city_inputs = city_section.locator("input")
    city_input_details = []
    city_search_inputs = []
    for index in range(all_city_inputs.count()):
        field = all_city_inputs.nth(index)
        details = field.evaluate(
            """element => {
                const style = getComputedStyle(element);
                return {
                    type: element.getAttribute("type") || "text",
                    aria_label: element.getAttribute("aria-label") || "",
                    placeholder: element.getAttribute("placeholder") || "",
                    value: element.value || "",
                    visible: element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none",
                    outer_html: element.outerHTML,
                };
            }"""
        )
        city_input_details.append(details)
        if details["visible"] and details["aria_label"] == "Search cities":
            city_search_inputs.append((field, details))
    print("City search input details:")
    print(json.dumps(city_input_details, indent=2))
    if len(city_search_inputs) != 1:
        print(
            "City section search input is ambiguous; expected one visible "
            f"matching input, found {len(city_search_inputs)}."
        )
        print("City section DOM evidence:")
        print(city_section.evaluate("(element) => element.outerHTML"))
        return result
    result["city_search_input"] = city_search_inputs[0][1]

    city_container_classes = (
        "flex",
        "max-h-44",
        "flex-wrap",
        "gap-1.5",
        "overflow-y-auto",
        "pr-0.5",
    )
    city_containers = _visible_divs_with_classes(
        city_section,
        city_container_classes,
    )
    print(
        "City option containers inside the City section: "
        f"{len(city_containers)}"
    )
    if len(city_containers) != 1:
        print("City section DOM evidence:")
        print(city_section.evaluate("(element) => element.outerHTML"))
        print("City option scope is ambiguous; no city names are reported.")
        return result

    city_container = city_containers[0]
    relationship = city_container.evaluate(
        """container => {
            const dialog = container.closest('[role="dialog"]');
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const exactLabelParents = name => Array.from(
                dialog.querySelectorAll("p")
            ).filter(element =>
                normalize(element.innerText || element.textContent) === name
            ).map(element => element.parentElement);
            const cityParents = exactLabelParents("City");
            const stateParents = exactLabelParents("State/Province");
            const countryParents = exactLabelParents("Country");
            const controls = Array.from(container.querySelectorAll(
                "button, [role='button'], [role='option']"
            ));
            return {
                city_label_count: cityParents.length,
                state_label_count: stateParents.length,
                country_label_count: countryParents.length,
                inside_city_section: cityParents.length === 1 &&
                    cityParents[0].contains(container),
                inside_state_section: stateParents.some(parent =>
                    parent && parent.contains(container)
                ),
                inside_country_section: countryParents.some(parent =>
                    parent && parent.contains(container)
                ),
                only_native_buttons: controls.every(control =>
                    control.tagName.toLowerCase() === "button"
                ),
                scroll_height: container.scrollHeight,
                client_height: container.clientHeight,
                overflow_y: getComputedStyle(container).overflowY,
                outer_html: container.outerHTML,
            };
        }"""
    )
    print("City container DOM evidence:")
    print(json.dumps(relationship, indent=2))
    if (
        relationship["city_label_count"] != 1 or
        relationship["state_label_count"] != 1 or
        relationship["country_label_count"] != 1 or
        not relationship["inside_city_section"] or
        relationship["inside_state_section"] or
        relationship["inside_country_section"] or
        not relationship["only_native_buttons"]
    ):
        print(
            "City option container cannot be reliably isolated to City "
            "buttons; no city names are reported."
        )
        return result

    result["city_container_scope_verified"] = True
    names: Dict[str, str] = {}
    fully_traversed = False
    scroll_height = 0
    client_height = 0
    try:
        record_offline_diagnostic("before city traversal")
        city_container.evaluate("(element) => { element.scrollTop = 0; }")
        page.wait_for_timeout(100)

        def collect_city_buttons() -> None:
            buttons = city_container.locator("button")
            for index in range(buttons.count()):
                button = buttons.nth(index)
                if not button.is_visible():
                    continue
                name = " ".join(button.inner_text().split())
                if name:
                    names.setdefault(name.casefold(), name)

        collect_city_buttons()
        stable_bottom_checks = 0
        for _ in range(400):
            metrics = city_container.evaluate(
                """element => ({
                    top: element.scrollTop,
                    scroll_height: element.scrollHeight,
                    client_height: element.clientHeight,
                    max_top: Math.max(
                        0,
                        element.scrollHeight - element.clientHeight
                    ),
                })"""
            )
            scroll_height = metrics["scroll_height"]
            client_height = metrics["client_height"]
            if metrics["top"] >= metrics["max_top"] - 1:
                previous_height = metrics["scroll_height"]
                previous_name_count = len(names)
                page.wait_for_timeout(300)
                collect_city_buttons()
                settled = city_container.evaluate(
                    """element => ({
                        top: element.scrollTop,
                        scroll_height: element.scrollHeight,
                        client_height: element.clientHeight,
                        max_top: Math.max(
                            0,
                            element.scrollHeight - element.clientHeight
                        ),
                    })"""
                )
                scroll_height = settled["scroll_height"]
                client_height = settled["client_height"]
                if (
                    settled["top"] >= settled["max_top"] - 1 and
                    settled["scroll_height"] == previous_height and
                    len(names) == previous_name_count
                ):
                    stable_bottom_checks += 1
                else:
                    stable_bottom_checks = 0
                if stable_bottom_checks >= 3:
                    fully_traversed = True
                    break
                continue

            next_top = min(
                metrics["top"] + max(1, metrics["client_height"] * 0.65),
                metrics["max_top"],
            )
            city_container.evaluate(
                "(element, top) => { element.scrollTop = top; }",
                next_top,
            )
            page.wait_for_timeout(200)
            collect_city_buttons()
            updated_top = city_container.evaluate("(element) => element.scrollTop")
            if updated_top <= metrics["top"] + 0.5:
                print(
                    "City container could not advance while scrolling; "
                    "the list is not considered fully traversed."
                )
                break
        else:
            print(
                "City list reached the safety scroll limit; traversal is "
                "incomplete."
            )
    except PlaywrightError as error:
        print(f"Could not traverse the City option container: {error}", file=sys.stderr)

    record_offline_diagnostic("after city traversal")
    final_metrics = city_container.evaluate(
        """element => ({
            scroll_height: element.scrollHeight,
            client_height: element.clientHeight,
            scroll_top: element.scrollTop,
            max_top: Math.max(0, element.scrollHeight - element.clientHeight),
        })"""
    )
    scroll_height = final_metrics["scroll_height"]
    client_height = final_metrics["client_height"]
    if (
        not scroll_height or not client_height
    ):
        fully_traversed = False
    result.update({
        "scroll_height": scroll_height,
        "client_height": client_height,
        "city_names": list(names.values()),
        "fully_traversed": fully_traversed,
    })
    if not names:
        print(
            "No city option buttons were found; stopping without treating "
            "missing data as a verified empty city list."
        )
        print("City option container DOM evidence:")
        print(city_container.evaluate("(element) => element.outerHTML"))
        return result
    elif not fully_traversed:
        print("The discovered city list is partial; traversal was not verified.")
    return result


def _verify_multi_state_selection(page: Page) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "india_selected": "Unverified",
        "telangana_before_karnataka": "Unverified",
        "karnataka_before": "Unverified",
        "karnataka_clicked": "Unverified",
        "telangana_classes_after": "Unverified",
        "karnataka_classes_after": "Unverified",
        "telangana_after": "Unverified",
        "karnataka_after": "Unverified",
        "selection_behavior": "Unverified",
        "city_section_updated": "No",
        "city_count": None,
        "city_names": [],
        "city_scope_indication": "Unverified",
        "city_search_input": None,
        "city_container_scroll_height": None,
        "city_container_client_height": None,
        "city_container_scope_verified": False,
        "offline_notice_visible": _offline_message_visible(page),
        "stop_reason": None,
    }

    def class_status(evidence: Dict[str, Any]) -> str:
        if evidence["selected_class_combination"]:
            return "Yes"
        if evidence["unselected_class_combination"]:
            return "No"
        return "Unverified"

    dialog = _ensure_location_dialog(page)
    if dialog is None:
        report["stop_reason"] = "Could not uniquely open the Location dialog."
        return report

    india_status, _, state_section_updated = (
        _select_india_and_check_state_search(page)
    )
    report["india_selected"] = india_status
    if india_status != "Yes" or state_section_updated is not True:
        report["stop_reason"] = (
            "India selection or the State/Province section could not be verified."
        )
        return report

    state_container_classes = (
        "flex",
        "flex-wrap",
        "gap-1.5",
        "max-h-44",
        "overflow-y-auto",
        "pr-0.5",
    )
    selected_state_classes = (
        "border-primary",
        "bg-brand-soft",
        "text-primary",
    )

    def find_state_button(state_name: str) -> Optional[Locator]:
        labels = _visible_exact_paragraphs(dialog, "State/Province")
        if len(labels) != 1:
            print(
                "Could not uniquely locate the exact visible State/Province "
                f"paragraph; found {len(labels)}."
            )
            print("Location dialog DOM evidence:")
            print(dialog.evaluate("(element) => element.outerHTML"))
            return None

        section = labels[0].locator("xpath=..")
        section_classes = set(
            (section.get_attribute("class") or "").split()
        )
        if "space-y-1.5" not in section_classes:
            print(
                "State/Province paragraph parent did not have the verified "
                "space-y-1.5 class."
            )
            print("State/Province section DOM evidence:")
            print(section.evaluate("(element) => element.outerHTML"))
            return None

        search_inputs = section.locator("input")
        visible_search_inputs = [
            search_inputs.nth(index)
            for index in range(search_inputs.count())
            if (
                search_inputs.nth(index).is_visible() and
                search_inputs.nth(index).get_attribute("placeholder") ==
                "Search state…"
            )
        ]
        if len(visible_search_inputs) != 1:
            print(
                "Could not uniquely locate the visible Search state… input "
                f"inside State/Province; found {len(visible_search_inputs)}."
            )
            print("State/Province section DOM evidence:")
            print(section.evaluate("(element) => element.outerHTML"))
            return None

        containers = _visible_divs_with_classes(
            section,
            state_container_classes,
        )
        if len(containers) != 1:
            print(
                "Could not uniquely isolate the state options container "
                f"inside State/Province; found {len(containers)}."
            )
            print("State/Province section DOM evidence:")
            print(section.evaluate("(element) => element.outerHTML"))
            return None

        state_container = containers[0]
        try:
            visible_search_inputs[0].fill(state_name)
            page.wait_for_function(
                """target => {
                    const visible = element => {
                        const style = getComputedStyle(element);
                        return element.getClientRects().length > 0 &&
                            style.visibility !== "hidden" &&
                            style.display !== "none";
                    };
                    const normalize = value => (value || "")
                        .replace(/\\s+/g, " ").trim();
                    const dialog = Array.from(
                        document.querySelectorAll('[role="dialog"]')
                    ).find(visible);
                    if (!dialog) return false;
                    const labels = Array.from(dialog.querySelectorAll("p"))
                        .filter(element => visible(element) &&
                            normalize(element.innerText || element.textContent) ===
                                "State/Province");
                    if (labels.length !== 1 || !labels[0].parentElement) {
                        return false;
                    }
                    const section = labels[0].parentElement;
                    const containers = Array.from(section.querySelectorAll("div"))
                        .filter(element =>
                            ["flex", "flex-wrap", "gap-1.5", "max-h-44",
                                "overflow-y-auto", "pr-0.5"]
                                .every(name => element.classList.contains(name))
                        );
                    if (containers.length !== 1) return false;
                    return Array.from(
                        containers[0].querySelectorAll("button")
                    ).filter(button => visible(button) &&
                        normalize(button.innerText || button.textContent) === target
                    ).length === 1;
                }""",
                arg=state_name,
                timeout=7000,
            )
        except PlaywrightTimeoutError:
            print(
                f"Timed out locating the exact {state_name} button after "
                "filtering State/Province."
            )
            print("State/Province section DOM evidence:")
            print(section.evaluate("(element) => element.outerHTML"))
            return None

        buttons = state_container.locator("button")
        matches = [
            buttons.nth(index)
            for index in range(buttons.count())
            if (
                buttons.nth(index).is_visible() and
                " ".join(buttons.nth(index).inner_text().split()) == state_name
            )
        ]
        if len(matches) != 1:
            print(
                f"Expected exactly one visible {state_name} button inside "
                f"State/Province; found {len(matches)}."
            )
            print("State option container DOM evidence:")
            print(state_container.evaluate("(element) => element.outerHTML"))
            return None
        return matches[0]

    def wait_for_selected_state(state_name: str) -> None:
        page.wait_for_function(
            """target => {
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const dialog = Array.from(
                    document.querySelectorAll('[role="dialog"]')
                ).find(visible);
                if (!dialog) return false;
                const labels = Array.from(dialog.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) ===
                            "State/Province");
                if (labels.length !== 1 || !labels[0].parentElement) {
                    return false;
                }
                const containers = Array.from(
                    labels[0].parentElement.querySelectorAll("div")
                ).filter(element =>
                    ["flex", "flex-wrap", "gap-1.5", "max-h-44",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name))
                );
                if (containers.length !== 1) return false;
                return Array.from(
                    containers[0].querySelectorAll("button")
                ).some(button =>
                    normalize(button.innerText || button.textContent) === target &&
                    ["border-primary", "bg-brand-soft", "text-primary"]
                        .every(name => button.classList.contains(name))
                );
            }""",
            arg=state_name,
            timeout=12000,
        )

    def verify_state(state_name: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        button = find_state_button(state_name)
        if button is None:
            return "Unverified", None
        evidence = _selection_class_evidence(button)
        status = class_status(evidence)
        print(f"{state_name} CSS classes: {evidence['class']}")
        return status, evidence

    telangana_button = find_state_button("Telangana")
    if telangana_button is None:
        report["stop_reason"] = "Telangana button could not be uniquely identified."
        return report
    telangana_before = _selection_class_evidence(telangana_button)
    telangana_before_status = class_status(telangana_before)
    print(f"Telangana CSS classes before interaction: {telangana_before['class']}")
    if telangana_before_status == "No":
        try:
            telangana_button.click()
            print("Telangana was clicked exactly once.")
            wait_for_selected_state("Telangana")
        except PlaywrightTimeoutError:
            print("Telangana selected CSS classes did not appear after its click.")
            print("Telangana button DOM evidence:")
            print(telangana_button.evaluate("(element) => element.outerHTML"))
    elif telangana_before_status == "Yes":
        print("Telangana is already selected; it was not clicked.")
    else:
        print("Telangana selection is ambiguous; no click was attempted.")
        print(json.dumps(telangana_before, indent=2))
        report["stop_reason"] = "Telangana selection state is ambiguous."
        return report

    telangana_selected, telangana_after_evidence = verify_state("Telangana")
    if telangana_selected != "Yes":
        report["telangana_before_karnataka"] = telangana_selected
        report["telangana_classes_after"] = (
            telangana_after_evidence["class"]
            if telangana_after_evidence else "Unverified"
        )
        report["stop_reason"] = "Telangana selection could not be verified."
        return report
    report["telangana_before_karnataka"] = "Yes"

    city_labels_before_karnataka = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels_before_karnataka) > 1:
        print(
            "City section is ambiguous before Karnataka interaction; found "
            f"{len(city_labels_before_karnataka)} exact visible City paragraphs."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City section was ambiguous before Karnataka selection."
        return report
    previous_city_html = (
        city_labels_before_karnataka[0].locator("xpath=..").evaluate(
            "(element) => element.outerHTML"
        )
        if city_labels_before_karnataka
        else None
    )

    karnataka_button = find_state_button("Karnataka")
    if karnataka_button is None:
        report["stop_reason"] = "Karnataka button could not be uniquely identified."
        return report
    karnataka_before = _selection_class_evidence(karnataka_button)
    karnataka_before_status = class_status(karnataka_before)
    report["karnataka_before"] = karnataka_before_status
    print(f"Karnataka CSS classes before interaction: {karnataka_before['class']}")

    if karnataka_before_status == "Yes":
        report["karnataka_clicked"] = "No"
        print("Karnataka is already selected; it was not clicked.")
    elif karnataka_before_status == "No":
        try:
            karnataka_button.click()
            report["karnataka_clicked"] = "Yes"
            print("Karnataka was clicked exactly once.")
            wait_for_selected_state("Karnataka")
        except PlaywrightError as error:
            report["karnataka_clicked"] = "Unverified"
            print(f"Karnataka click/selection could not be verified: {error}")
            print("Karnataka button DOM evidence:")
            print(karnataka_button.evaluate("(element) => element.outerHTML"))
    else:
        print("Karnataka selection is ambiguous; no click was attempted.")
        print(json.dumps(karnataka_before, indent=2))
        report["stop_reason"] = "Karnataka selection state is ambiguous."
        return report

    telangana_after, telangana_after_evidence = verify_state("Telangana")
    karnataka_after, karnataka_after_evidence = verify_state("Karnataka")
    report["telangana_after"] = telangana_after
    report["karnataka_after"] = karnataka_after
    report["telangana_classes_after"] = (
        telangana_after_evidence["class"]
        if telangana_after_evidence else "Unverified"
    )
    report["karnataka_classes_after"] = (
        karnataka_after_evidence["class"]
        if karnataka_after_evidence else "Unverified"
    )

    if telangana_after == "Yes" and karnataka_after == "Yes":
        report["selection_behavior"] = "Multi-select"
    elif (
        report["telangana_before_karnataka"] == "Yes" and
        karnataka_before_status == "No" and
        report["karnataka_clicked"] == "Yes" and
        telangana_after == "No" and
        karnataka_after == "Yes"
    ):
        report["selection_behavior"] = "Single-select"

    def wait_for_city_section_update(require_change: bool) -> None:
        page.wait_for_function(
            """({previousHtml, requireChange}) => {
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const dialog = Array.from(
                    document.querySelectorAll('[role="dialog"]')
                ).find(visible);
                if (!dialog) return false;
                const labels = Array.from(dialog.querySelectorAll("p"))
                    .filter(element => visible(element) &&
                        normalize(element.innerText || element.textContent) ===
                            "City");
                if (labels.length !== 1 || !labels[0].parentElement) {
                    return false;
                }
                const section = labels[0].parentElement;
                if (!section.classList.contains("space-y-1.5")) return false;
                const input = Array.from(section.querySelectorAll("input"))
                    .find(element => visible(element) &&
                        element.getAttribute("aria-label") === "Search cities");
                const sectionText = normalize(section.innerText || section.textContent);
                const loading = /\\bloading\\b/i.test(sectionText);
                const previousPrompt = sectionText.includes(
                    "Type to search, or pick a state to list its cities"
                );
                const changed = !requireChange ||
                    (previousHtml !== null && section.outerHTML !== previousHtml);
                return Boolean(input && !loading && !previousPrompt && changed);
            }""",
            arg={
                "previousHtml": previous_city_html,
                "requireChange": require_change,
            },
            timeout=15000,
        )

    try:
        wait_for_city_section_update(report["karnataka_clicked"] == "Yes")
        report["city_section_updated"] = "Yes"
    except PlaywrightTimeoutError:
        report["city_section_updated"] = "No"
        print("City section did not reach a verified updated state.")
        labels = _visible_exact_paragraphs(dialog, "City")
        if len(labels) == 1:
            print("Current City section DOM evidence:")
            print(labels[0].locator("xpath=..").evaluate(
                "(element) => element.outerHTML"
            ))
        else:
            print("Location dialog DOM evidence:")
            print(dialog.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City section update could not be verified."
        report["offline_notice_visible"] = _offline_message_visible(page)
        return report

    city_labels = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels) != 1:
        print(
            "Could not uniquely identify the exact visible City paragraph; "
            f"found {len(city_labels)}."
        )
        print("Location dialog DOM evidence:")
        print(dialog.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City section paragraph is ambiguous."
        return report
    city_section = city_labels[0].locator("xpath=..")
    city_section_classes = set((city_section.get_attribute("class") or "").split())
    if "space-y-1.5" not in city_section_classes:
        print("City paragraph parent lacks the verified space-y-1.5 class.")
        print("City section DOM evidence:")
        print(city_section.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City section parent did not match the verified DOM."
        return report

    city_inputs = city_section.locator("input")
    visible_city_inputs = [
        city_inputs.nth(index)
        for index in range(city_inputs.count())
        if (
            city_inputs.nth(index).is_visible() and
            city_inputs.nth(index).get_attribute("aria-label") == "Search cities"
        )
    ]
    if len(visible_city_inputs) != 1:
        print(
            "Expected one visible City-section input with "
            f'aria-label="Search cities"; found {len(visible_city_inputs)}.'
        )
        print("City section DOM evidence:")
        print(city_section.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City search input was ambiguous."
        return report
    report["city_search_input"] = visible_city_inputs[0].evaluate(
        """element => ({
            aria_label: element.getAttribute("aria-label") || "",
            placeholder: element.getAttribute("placeholder") || "",
            value: element.value || "",
            outer_html: element.outerHTML,
        })"""
    )

    city_container_classes = (
        "flex",
        "max-h-44",
        "flex-wrap",
        "gap-1.5",
        "overflow-y-auto",
        "pr-0.5",
    )
    city_containers = _visible_divs_with_classes(
        city_section,
        city_container_classes,
    )
    if len(city_containers) != 1:
        print(
            "Could not uniquely identify a City options container inside "
            f"the City section; found {len(city_containers)}."
        )
        print("City section DOM evidence:")
        print(city_section.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City options container was ambiguous."
        return report

    city_container = city_containers[0]
    relationship = city_container.evaluate(
        """container => {
            const dialog = container.closest('[role="dialog"]');
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const labels = name => Array.from(dialog.querySelectorAll("p"))
                .filter(element =>
                    normalize(element.innerText || element.textContent) === name
                ).map(element => element.parentElement);
            const cityParents = labels("City");
            const stateParents = labels("State/Province");
            const countryParents = labels("Country");
            const optionControls = Array.from(container.querySelectorAll(
                "button, [role='button'], [role='option']"
            ));
            return {
                city_label_count: cityParents.length,
                state_label_count: stateParents.length,
                country_label_count: countryParents.length,
                inside_city_section: cityParents.length === 1 &&
                    cityParents[0].contains(container),
                inside_state_section: stateParents.some(parent =>
                    parent && parent.contains(container)
                ),
                inside_country_section: countryParents.some(parent =>
                    parent && parent.contains(container)
                ),
                only_native_buttons: optionControls.every(control =>
                    control.tagName.toLowerCase() === "button"
                ),
                scroll_height: container.scrollHeight,
                client_height: container.clientHeight,
                outer_html: container.outerHTML,
            };
        }"""
    )
    print("City options-container scope evidence:")
    print(json.dumps(relationship, indent=2))
    if (
        relationship["city_label_count"] != 1 or
        relationship["state_label_count"] != 1 or
        relationship["country_label_count"] != 1 or
        not relationship["inside_city_section"] or
        relationship["inside_state_section"] or
        relationship["inside_country_section"] or
        not relationship["only_native_buttons"]
    ):
        print("City options could not be isolated to native buttons in City.")
        report["stop_reason"] = "City options container scope was unverified."
        return report

    report["city_container_scope_verified"] = True
    report["city_container_scroll_height"] = relationship["scroll_height"]
    report["city_container_client_height"] = relationship["client_height"]
    city_names: Dict[str, str] = {}
    container_box = city_container.bounding_box()
    if container_box is None:
        print("City options container has no visible bounding box.")
        print(city_container.evaluate("(element) => element.outerHTML"))
        report["stop_reason"] = "City options container was not visible."
        return report

    buttons = city_container.locator("button")
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if not button.is_visible():
            continue
        button_box = button.bounding_box()
        if button_box is None:
            continue
        intersects_container = (
            button_box["x"] < container_box["x"] + container_box["width"] and
            button_box["x"] + button_box["width"] > container_box["x"] and
            button_box["y"] < container_box["y"] + container_box["height"] and
            button_box["y"] + button_box["height"] > container_box["y"]
        )
        if not intersects_container:
            continue
        name = " ".join(button.inner_text().split())
        if name:
            city_names.setdefault(name.casefold(), name)

    report["city_names"] = list(city_names.values())
    report["city_count"] = len(city_names)
    if not city_names:
        print(
            "No visible city option buttons were found; City-container DOM "
            "evidence is printed above."
        )

    scope_evidence = city_section.evaluate(
        """section => {
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const container = Array.from(section.querySelectorAll("div"))
                .find(element =>
                    ["flex", "max-h-44", "flex-wrap", "gap-1.5",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name))
                );
            const contextualClone = section.cloneNode(true);
            if (container) {
                const clonedContainer = Array.from(
                    contextualClone.querySelectorAll("div")
                ).find(element =>
                    ["flex", "max-h-44", "flex-wrap", "gap-1.5",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name))
                );
                if (clonedContainer) clonedContainer.remove();
            }
            contextualClone.querySelectorAll("input").forEach(input =>
                input.remove()
            );
            const context = [
                contextualClone.innerText || contextualClone.textContent || "",
                ...Array.from(section.attributes).flatMap(attribute =>
                    [attribute.name, attribute.value]
                ),
                ...Array.from(section.querySelectorAll(
                    "h1, h2, h3, h4, h5, h6, [role='heading'], input"
                )).filter(visible).flatMap(element => [
                    element.innerText || element.textContent || "",
                    element.getAttribute("aria-label") || "",
                    element.getAttribute("placeholder") || "",
                    ...Array.from(element.attributes)
                        .filter(attribute => /^(aria-|data-)/i.test(attribute.name))
                        .flatMap(attribute => [attribute.name, attribute.value]),
                ]),
            ].join(" ").replace(/\\s+/g, " ").trim();
            return {
                context,
                mentions_telangana: /\\btelangana\\b/i.test(context),
                mentions_karnataka: /\\bkarnataka\\b/i.test(context),
            };
        }"""
    )
    if (
        scope_evidence["mentions_telangana"] and
        scope_evidence["mentions_karnataka"]
    ):
        report["city_scope_indication"] = (
            "Multiple states explicitly referenced by City-section DOM"
        )
    elif (
        scope_evidence["mentions_telangana"] or
        scope_evidence["mentions_karnataka"]
    ):
        explicit_state = (
            "Telangana"
            if scope_evidence["mentions_telangana"]
            else "Karnataka"
        )
        report["city_scope_indication"] = (
            f"One state explicitly referenced by City-section DOM: {explicit_state}"
        )
    else:
        report["city_scope_indication"] = (
            "Unverified; City-section DOM does not explicitly identify state scope"
        )
    print("City-section state-scope evidence:")
    print(json.dumps(scope_evidence, indent=2))
    report["offline_notice_visible"] = _offline_message_visible(page)
    return report


def _print_multi_state_report(report: Dict[str, Any]) -> None:
    print("\nSTATE MULTI-SELECTION VERIFICATION REPORT")
    print(f"India selected: {report['india_selected']}")
    print(
        "Telangana selected before Karnataka interaction: "
        f"{report['telangana_before_karnataka']}"
    )
    print(f"Karnataka selected before interaction: {report['karnataka_before']}")
    print(f"Whether Karnataka was clicked: {report['karnataka_clicked']}")
    print(
        "Telangana CSS classes after Karnataka interaction: "
        f"{report['telangana_classes_after']}"
    )
    print(
        "Karnataka CSS classes after interaction: "
        f"{report['karnataka_classes_after']}"
    )
    print(f"Telangana selected after interaction: {report['telangana_after']}")
    print(f"Karnataka selected after interaction: {report['karnataka_after']}")
    print(f"Selection behavior: {report['selection_behavior']}")
    print(f"City section updated: {report['city_section_updated']}")
    print(f"City search input details: {json.dumps(report['city_search_input'])}")
    print(f"City options-container scope verified: {report['city_container_scope_verified']}")
    print(f"City-section state-scope indication: {report['city_scope_indication']}")
    print(f"Unique visible city count: {report['city_count']}")
    print(f"Visible city names: {json.dumps(report['city_names'], ensure_ascii=False)}")
    print(
        "City container scroll height: "
        f"{report['city_container_scroll_height']}"
    )
    print(
        "City container client height: "
        f"{report['city_container_client_height']}"
    )
    offline = report["offline_notice_visible"]
    print(
        "Offline notice visible: "
        f"{'Unknown' if offline is None else 'Yes' if offline else 'No'}"
    )
    if report["stop_reason"]:
        print(f"Stopped safely: {report['stop_reason']}")


def _new_city_results() -> Dict[str, Any]:
    return {
        "country": "India",
        "total_states_discovered": 0,
        "state_options": [],
        "discovery_status": "not_started",
        "discovery_error": None,
        "completed_states": {},
        "failed_states": {},
    }


def _valid_completed_state(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    cities = record.get("cities")
    city_count = record.get("city_count")
    return (
        record.get("status") == "completed" and
        isinstance(cities, list) and
        all(isinstance(city, str) for city in cities) and
        isinstance(city_count, int) and
        not isinstance(city_count, bool) and
        city_count == len(cities)
    )


def _load_city_results(path: Path) -> Dict[str, Any]:
    results = _new_city_results()
    if not path.exists():
        return results

    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(
            f"Saved results could not be read as valid JSON; no states will "
            f"be skipped: {error}",
            file=sys.stderr,
        )
        return results

    if (
        not isinstance(saved, dict) or
        saved.get("country") != "India" or
        not isinstance(saved.get("completed_states"), dict) or
        not isinstance(saved.get("failed_states"), dict)
    ):
        print(
            "Saved results have an invalid structure; no states will be skipped.",
            file=sys.stderr,
        )
        return results

    results["completed_states"] = {
        name: record
        for name, record in saved["completed_states"].items()
        if isinstance(name, str) and _valid_completed_state(record)
    }
    results["failed_states"] = {
        name: record
        for name, record in saved["failed_states"].items()
        if (
            isinstance(name, str) and
            isinstance(record, dict) and
            record.get("status") == "failed" and
            isinstance(record.get("reason"), str)
        )
    }
    previous_states = saved.get("state_options")
    if isinstance(previous_states, list) and all(
        isinstance(name, str) for name in previous_states
    ):
        results["state_options"] = previous_states
    previous_total = saved.get("total_states_discovered")
    if isinstance(previous_total, int) and not isinstance(previous_total, bool):
        results["total_states_discovered"] = max(0, previous_total)
    previous_status = saved.get("discovery_status")
    if isinstance(previous_status, str):
        results["discovery_status"] = previous_status
    return results


def _save_city_results(path: Path, results: Dict[str, Any]) -> None:
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(results, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _state_result_failure(result: Dict[str, Any]) -> Optional[str]:
    if result.get("state_selected") is not True:
        return "State selection could not be verified using selected CSS classes."
    if result.get("state_selection_verified") is not True:
        return "Single-select state selection could not be verified."
    if result.get("city_section_updated") is not True:
        return "City section did not update successfully."
    if result.get("city_container_scope_verified") is not True:
        return "City options container could not be verified inside City."
    if result.get("fully_traversed") is not True:
        return "City options traversal did not reach a verified end."
    return None


def _page_is_stable(page: Page) -> bool:
    return _creator_search_page_responsive(page)


def _discover_all_state_cities(
    page: Page,
    results: Dict[str, Any],
    *,
    defer_completion: bool = False,
) -> Dict[str, Any]:
    def save() -> None:
        _save_city_results(RESULTS_JSON_PATH, results)

    def fail_discovery(reason: str, status: str = "failed") -> Dict[str, Any]:
        results["discovery_status"] = status
        results["discovery_error"] = reason
        save()
        print(f"State discovery stopped: {reason}")
        return results

    if not _is_creator_search_url(page.url):
        return fail_discovery("Creator Search URL is not at a valid /creators route.")

    if not _creator_search_page_responsive(page):
        return fail_discovery("Creator Search page is not responsive.")

    _report_offline_notice(page, "before discovery startup checks")

    existing_dialogs = _visible_location_dialog(page)
    if not existing_dialogs and not _location_button_responsive(page):
        return fail_discovery(
            "Creator Search page did not expose one enabled Location control."
        )
    if len(existing_dialogs) > 1:
        return fail_discovery(
            "Multiple visible dialogs prevent a reliable Location popup check."
        )

    dialog = _ensure_location_dialog(page)
    if dialog is None:
        return fail_discovery("Location popup could not be uniquely opened.")
    if not _location_popup_responsive(dialog):
        return fail_discovery(
            "Location popup did not expose a responsive Country section and India option."
        )

    _report_offline_notice(page, "after Location popup verification")
    if (
        not _creator_search_page_responsive(page) or
        not _location_popup_responsive(dialog)
    ):
        return fail_discovery(
            "Location popup stopped responding before India verification."
        )

    india_status, _, state_section_updated = (
        _select_india_and_check_state_search(page)
    )
    if india_status != "Yes" or state_section_updated is not True:
        _report_offline_notice(page, "after unsuccessful India verification")
        return fail_discovery(
            "India selection and State/Province readiness were not verified."
        )

    _report_offline_notice(page, "after India verification")
    if not _creator_search_page_responsive(page):
        return fail_discovery(
            "Creator Search page became unresponsive after India verification."
        )

    state_scan = _scan_state_options(page, dialog)
    if state_scan["offline"]:
        print(
            "Offline banner remained visible during state scan; "
            "continuing on verified UI."
        )
    if not state_scan["scope_verified"] or not state_scan["fully_traversed"]:
        return fail_discovery(
            state_scan["reason"] or
            "State options were not fully discovered from the State/Province container."
        )

    state_names: List[str] = []
    seen_states = set()
    for item in state_scan["states"]:
        name = " ".join(item["name"].split())
        normalized = name.casefold()
        if name and normalized not in seen_states:
            seen_states.add(normalized)
            state_names.append(name)
    if not state_names:
        return fail_discovery(
            "The verified State/Province options container contained no state buttons."
        )

    results["state_options"] = state_names
    results["total_states_discovered"] = len(state_names)
    results["discovery_status"] = "in_progress"
    results["discovery_error"] = None
    results["failed_states"] = {
        name: record
        for name, record in results["failed_states"].items()
        if name in state_names
    }
    save()
    print(f"Discovered {len(state_names)} unique State/UT options from Kriyah.")
    print(json.dumps(state_names, ensure_ascii=False, indent=2))

    for index, state_name in enumerate(state_names, start=1):
        saved_completion = results["completed_states"].get(state_name)
        if _valid_completed_state(saved_completion):
            results["failed_states"].pop(state_name, None)
            print(
                f"[{index}/{len(state_names)}] {state_name}: "
                f"{saved_completion['city_count']} cities; completed (verified saved result, skipped)"
            )
            continue

        _report_offline_notice(page, f"before processing {state_name}")

        print(f"\n[{index}/{len(state_names)}] Processing {state_name}")
        try:
            state_result = _inspect_state_city_options(page, state_name)
        except KeyboardInterrupt:
            reason = "Interrupted by user during state discovery."
            results["failed_states"][state_name] = {
                "status": "failed",
                "reason": reason,
            }
            results["discovery_status"] = "interrupted"
            results["discovery_error"] = reason
            save()
            print(f"[{index}/{len(state_names)}] {state_name}: failed; {reason}")
            break
        except PlaywrightError as error:
            reason = f"Playwright error during state discovery: {error}"
            results["failed_states"][state_name] = {
                "status": "failed",
                "reason": reason,
            }
            results["completed_states"].pop(state_name, None)
            save()
            print(f"[{index}/{len(state_names)}] {state_name}: failed; {reason}")
            if not _page_is_stable(page):
                results["discovery_status"] = "interrupted"
                results["discovery_error"] = (
                    "Browser or page became unstable after the state error."
                )
                save()
                break
            continue

        _report_offline_notice(page, f"after processing {state_name}")

        failure_reason = _state_result_failure(state_result)
        if failure_reason is None:
            cities = state_result["city_names"]
            results["completed_states"][state_name] = {
                "status": "completed",
                "city_count": len(cities),
                "cities": cities,
                "state_selection_verified": True,
                "city_section_updated": True,
                "city_options_scope_verified": True,
                "city_traversal_complete": True,
            }
            results["failed_states"].pop(state_name, None)
            print(
                f"[{index}/{len(state_names)}] {state_name}: "
                f"{len(cities)} cities; completed"
            )
        else:
            results["completed_states"].pop(state_name, None)
            results["failed_states"][state_name] = {
                "status": "failed",
                "reason": failure_reason,
            }
            print(f"[{index}/{len(state_names)}] {state_name}: failed; {failure_reason}")
        save()

        if not _page_is_stable(page):
            results["discovery_status"] = "interrupted"
            results["discovery_error"] = (
                "Browser or page became unstable; stopping further state interactions."
            )
            save()
            break

    discovered_set = set(state_names)
    completed_count = sum(
        1
        for name in discovered_set
        if _valid_completed_state(results["completed_states"].get(name))
    )
    failed_count = sum(
        1
        for name in discovered_set
        if (
            isinstance(results["failed_states"].get(name), dict) and
            results["failed_states"][name].get("status") == "failed"
        )
    )
    if results["discovery_status"] == "in_progress":
        if completed_count == len(state_names):
            if defer_completion:
                results["discovery_error"] = (
                    "State/city discovery completed; the unified discovery "
                    "workflow is still in progress."
                )
            else:
                results["discovery_status"] = "completed"
                results["discovery_error"] = None
        elif failed_count:
            results["discovery_status"] = "partial"
        else:
            results["discovery_status"] = "interrupted"
            results["discovery_error"] = (
                "Not all discovered states were processed."
            )
    all_city_names: Dict[str, str] = {}
    for state_name in state_names:
        record = results["completed_states"].get(state_name)
        if not _valid_completed_state(record):
            continue
        for city_name in record["cities"]:
            all_city_names.setdefault(city_name.casefold(), city_name)
    results["total_unique_cities_discovered"] = len(all_city_names)
    save()
    return results


def _print_city_results_summary(results: Dict[str, Any]) -> None:
    state_names = results.get("state_options", [])
    completed_states = results.get("completed_states", {})
    failed_states = results.get("failed_states", {})
    discovered_set = set(state_names) if isinstance(state_names, list) else set()
    completed_count = sum(
        1
        for name in discovered_set
        if _valid_completed_state(completed_states.get(name))
    )
    failed_count = sum(
        1
        for name in discovered_set
        if (
            isinstance(failed_states.get(name), dict) and
            failed_states[name].get("status") == "failed"
        )
    )
    unique_cities: Dict[str, str] = {}
    for name in discovered_set:
        record = completed_states.get(name)
        if not _valid_completed_state(record):
            continue
        for city in record["cities"]:
            unique_cities.setdefault(city.casefold(), city)

    print("\nINDIA STATE/CITY DISCOVERY SUMMARY")
    print(f"Total states/UTs discovered: {len(discovered_set)}")
    print(f"Successfully completed states: {completed_count}")
    print(f"Failed states: {failed_count}")
    print(f"Total unique cities discovered: {len(unique_cities)}")
    print(f"Discovery status: {results.get('discovery_status', 'unknown')}")
    if results.get("discovery_error"):
        print(f"Discovery note: {results['discovery_error']}")
    print(f"JSON results: {RESULTS_JSON_PATH}")


def _new_niche_results() -> Dict[str, Any]:
    return {
        "total_niches": 0,
        "niches": [],
        "status": "not_started",
        "scrolling_completed": False,
        "duplicates_found": False,
        "discovery_errors": [],
    }


def _new_platform_results() -> Dict[str, Any]:
    return {
        "total_platforms": 0,
        "platforms": [],
        "status": "not_started",
        "scrolling_completed": False,
        "duplicates_found": False,
        "discovery_errors": [],
    }


def _save_results_json(path: Path, results: Dict[str, Any]) -> None:
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(results, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _combination_id(
    country: str,
    state: str,
    city: str,
    niche: str,
    follower_preset: str,
    platform: Optional[str] = None,
) -> str:
    identity_values = [country, state, city, niche, follower_preset]
    if platform is not None:
        identity_values.append(platform)
    identity = json.dumps(
        identity_values,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _build_search_combinations(
    city_results: Dict[str, Any],
    niche_results: Dict[str, Any],
    follower_results: Dict[str, Any],
    platform_results: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    if (
        city_results.get("country") != "India" or
        city_results.get("discovery_status") != "completed" or
        not isinstance(city_results.get("state_options"), list) or
        not isinstance(city_results.get("completed_states"), dict)
    ):
        raise ValueError("State/city discovery results are not completed and valid.")
    if (
        niche_results.get("status") != "completed" or
        niche_results.get("scrolling_completed") is not True or
        not isinstance(niche_results.get("niches"), list)
    ):
        raise ValueError("Niche discovery results are not completed and valid.")
    if (
        follower_results.get("status") != "completed" or
        follower_results.get("scrolling_completed") is not True or
        not isinstance(follower_results.get("presets"), list)
    ):
        raise ValueError("Follower preset discovery results are not completed and valid.")
    if platform_results is None:
        platforms: List[Optional[str]] = [None]
    else:
        if (
            platform_results.get("status") != "completed" or
            platform_results.get("scrolling_completed") is not True or
            not isinstance(platform_results.get("platforms"), list) or
            not platform_results["platforms"]
        ):
            raise ValueError("Platform discovery results are not completed and valid.")
        platforms = platform_results["platforms"]
        if any(
            not isinstance(platform, str) or not platform.strip()
            for platform in platforms
        ):
            raise ValueError("Platform options contain an invalid name.")
        if len({
            platform.casefold()
            for platform in platforms
            if isinstance(platform, str)
        }) != len(platforms):
            raise ValueError("Platform options contain duplicate names.")

    states = city_results["state_options"]
    niches = niche_results["niches"]
    presets = follower_results["presets"]
    if not states or not niches or not presets:
        raise ValueError("All discovery result sets must contain at least one option.")
    if len({name.casefold() for name in states if isinstance(name, str)}) != len(states):
        raise ValueError("State options contain duplicate or invalid names.")
    if any(not isinstance(name, str) or not name.strip() for name in states):
        raise ValueError("State options contain an invalid name.")
    if any(not isinstance(name, str) or not name.strip() for name in niches):
        raise ValueError("Niche options contain an invalid name.")
    if len({name.casefold() for name in niches}) != len(niches):
        raise ValueError("Niche options contain duplicate names.")
    if len({
        str(preset.get("name", "")).casefold()
        for preset in presets
        if isinstance(preset, dict)
    }) != len(presets):
        raise ValueError("Follower presets contain duplicate or invalid names.")

    combinations: List[Dict[str, Any]] = []
    seen_ids = set()
    for state in states:
        state_result = city_results["completed_states"].get(state)
        if not _valid_completed_state(state_result):
            raise ValueError(
                f"State {state!r} does not have a verified completed city list."
            )
        cities = state_result["cities"]
        if any(not city.strip() for city in cities):
            raise ValueError(f"State {state!r} contains an invalid city name.")
        if len({city.casefold() for city in cities}) != len(cities):
            raise ValueError(f"State {state!r} contains duplicate city names.")
        for city in cities:
            for niche in niches:
                for preset in presets:
                    name = preset.get("name")
                    minimum = preset.get("min_followers")
                    maximum = preset.get("max_followers")
                    open_ended = preset.get("max_is_open_ended")
                    if (
                        not isinstance(name, str) or not name.strip() or
                        not isinstance(minimum, int) or isinstance(minimum, bool) or
                        (
                            maximum is not None and
                            (
                                not isinstance(maximum, int) or
                                isinstance(maximum, bool)
                            )
                        ) or
                        not isinstance(open_ended, bool) or
                        (open_ended and maximum is not None) or
                        (not open_ended and maximum is None)
                    ):
                        raise ValueError(
                            f"Follower preset {name!r} has unverified range data."
                        )
                    for platform in platforms:
                        combination = {
                            "country": city_results["country"],
                            "state": state,
                            "city": city,
                            "platform": platform,
                            "niche": niche,
                            "follower_preset": name,
                            "min_followers": minimum,
                            "max_followers": maximum,
                            "max_is_open_ended": open_ended,
                        }
                        combination["combination_id"] = _combination_id(
                            combination["country"],
                            state,
                            city,
                            niche,
                            name,
                            platform,
                        )
                        if combination["combination_id"] in seen_ids:
                            raise ValueError(
                                "Duplicate combination identity generated from the "
                                "discovery JSON files."
                            )
                        seen_ids.add(combination["combination_id"])
                        combinations.append(combination)
    return combinations


def _build_manual_location_combinations(
    country: str,
    state: str,
    city: str,
    niche_results: Dict[str, Any],
    follower_results: Dict[str, Any],
    platform: Optional[str],
    platform_names: Optional[List[str]] = None,
    platform_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    niches = niche_results.get("niches")
    if (
        niche_results.get("status") != "completed" or
        niche_results.get("scrolling_completed") is not True or
        niche_results.get("duplicates_found") is True or
        not isinstance(niches, list) or
        not niches or
        any(not isinstance(niche, str) or not niche.strip() for niche in niches) or
        len({niche.casefold() for niche in niches}) != len(niches)
    ):
        raise ValueError("Live niche discovery is incomplete or ambiguous.")
    if platform is not None and not platform.strip():
        raise ValueError("The platform selection is invalid.")
    if platform_names is not None and (
        not platform_names
        or any(not isinstance(name, str) or not name.strip() for name in platform_names)
        or len({name.casefold() for name in platform_names}) != len(platform_names)
    ):
        raise ValueError("Live platform selection is incomplete or ambiguous.")
    if platform_ids is not None and (
        platform_names is None
        or len(platform_ids) != len(platform_names)
        or any(not isinstance(value, str) or not value.strip() for value in platform_ids)
    ):
        raise ValueError("Live platform request IDs are incomplete or ambiguous.")

    discovered_presets = follower_results.get("presets")
    if (
        follower_results.get("status") != "completed" or
        follower_results.get("scrolling_completed") is not True or
        follower_results.get("duplicates_found") is True or
        not isinstance(discovered_presets, list)
    ):
        raise ValueError("Live follower-preset discovery is incomplete or ambiguous.")
    presets_by_name: Dict[str, Dict[str, Any]] = {}
    for preset in discovered_presets:
        if not isinstance(preset, dict):
            raise ValueError("Live follower-preset discovery returned invalid data.")
        name = preset.get("name")
        observed_range = (
            preset.get("min_followers"),
            preset.get("max_followers"),
            preset.get("max_is_open_ended"),
        )
        if (
            not isinstance(name, str) or
            name not in MANUAL_FOLLOWER_RANGES or
            name in presets_by_name or
            observed_range != MANUAL_FOLLOWER_RANGES[name]
        ):
            raise ValueError(
                f"Follower preset {name!r} does not match the required presets."
            )
        evidence = preset.get("evidence")
        option_text = (
            evidence.get("option_text")
            if isinstance(evidence, dict)
            else None
        )
        if not isinstance(option_text, str) or not option_text.strip():
            raise ValueError(
                f"Follower preset {name!r} lacks verified option text."
            )
        parsed_minimum, parsed_maximum, is_open, valid = (
            _follower_text_values(option_text)
        )
        if (
            not valid or
            (parsed_minimum, parsed_maximum, is_open) != observed_range
        ):
            raise ValueError(
                f"Follower preset {name!r} display text does not match its range."
            )
        presets_by_name[name] = preset
    if set(presets_by_name) != set(MANUAL_FOLLOWER_RANGES):
        raise ValueError(
            "Live follower discovery did not return exactly Nano, Micro, Mid, "
            "Macro, and Mega."
        )

    platform_options: List[Optional[str]] = (
        list(platform_names) if platform_names is not None else [platform]
    )
    combinations: List[Dict[str, Any]] = []
    for niche in niches:
        for follower_preset, (minimum, maximum, open_ended) in (
            MANUAL_FOLLOWER_RANGES.items()
        ):
            for platform_index, platform_name in enumerate(platform_options):
                combination = {
                    "country": country,
                    "state": state,
                    "city": city,
                    "platform": platform_name,
                    "niche": niche,
                    "follower_preset": follower_preset,
                    "min_followers": minimum,
                    "max_followers": maximum,
                    "max_is_open_ended": open_ended,
                }
                if platform_name is not None:
                    combination["platforms"] = [platform_name]
                if platform_ids is not None:
                    combination["platform_ids"] = [
                        platform_ids[platform_index]
                    ]
                combination["combination_id"] = _combination_id(
                    country,
                    state,
                    city,
                    niche,
                    follower_preset,
                    platform_name,
                )
                combinations.append(combination)
    return combinations


def _load_search_combinations() -> List[Dict[str, Any]]:
    result_files = (
        (RESULTS_JSON_PATH, "state/city"),
        (NICHES_JSON_PATH, "niche"),
        (FOLLOWER_PRESETS_JSON_PATH, "follower preset"),
        (PLATFORMS_JSON_PATH, "platform"),
    )
    loaded: List[Dict[str, Any]] = []
    for path, label in result_files:
        try:
            loaded.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(
                f"Could not read the existing {label} discovery file {path}: {error}"
            ) from error
    return _build_search_combinations(*loaded)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_verified_no_match_record(record: Dict[str, Any]) -> bool:
    evidence = record.get("search_evidence")
    terminal_text = evidence.get("terminal_text") if isinstance(evidence, dict) else None
    creator_response = (
        evidence.get("creator_search_response")
        if isinstance(evidence, dict)
        else None
    )
    response_completion_verified = (
        not isinstance(creator_response, dict) or
        "response_completed" not in creator_response or
        creator_response.get("response_completed") is True
    )
    return (
        record.get("status") == "no_match" and
        isinstance(evidence, dict) and
        evidence.get("search_completed") is True and
        evidence.get("filters_verified") is True and
        evidence.get("filter_summary_matches") is True and
        evidence.get("failed_search_requests", False) is False and
        evidence.get("offline_banner_visible") is False and
        evidence.get("terminal_kind") == "no_match" and
        response_completion_verified and
        terminal_text in {
            "No matches found",
            "Response explicitly reported zero creators",
        }
    )


def _is_verified_creators_found_record(record: Dict[str, Any]) -> bool:
    evidence = record.get("search_evidence")
    count = evidence.get("creator_count") if isinstance(evidence, dict) else None
    creator_response = (
        evidence.get("creator_search_response")
        if isinstance(evidence, dict)
        else None
    )
    response_completion_verified = (
        not isinstance(creator_response, dict) or
        "response_completed" not in creator_response or
        creator_response.get("response_completed") is True
    )
    return (
        record.get("status") == "creators_found" and
        isinstance(evidence, dict) and
        evidence.get("search_completed") is True and
        evidence.get("filters_verified") is True and
        evidence.get("filter_summary_matches") is True and
        evidence.get("failed_search_requests", False) is False and
        evidence.get("offline_banner_visible") is False and
        evidence.get("terminal_kind") == "creators_found" and
        response_completion_verified and
        isinstance(count, int) and
        not isinstance(count, bool) and
        count > 0
    )


def _open_search_checkpoint(
    path: Path,
    combinations: List[Dict[str, Any]],
) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA locking_mode = NORMAL")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS search_combinations (
                combination_id TEXT PRIMARY KEY,
                ordinal INTEGER NOT NULL,
                country TEXT NOT NULL,
                state TEXT NOT NULL,
                city TEXT NOT NULL,
                platform TEXT,
                niche TEXT NOT NULL,
                follower_preset TEXT NOT NULL,
                min_followers INTEGER NOT NULL,
                max_followers INTEGER,
                max_is_open_ended INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'pending', 'running', 'no_match',
                        'creators_found', 'error'
                    )
                ),
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_attempt TEXT,
                error_message TEXT,
                search_evidence_json TEXT,
                csv_exported INTEGER NOT NULL DEFAULT 0
                ,completion_time TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS checkpoint_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(search_combinations)"
            )
        }
        if "completion_time" not in columns:
            connection.execute(
                "ALTER TABLE search_combinations ADD COLUMN completion_time TEXT"
            )
            columns.add("completion_time")
        if "platform" not in columns:
            connection.execute(
                "ALTER TABLE search_combinations ADD COLUMN platform TEXT"
            )
            columns.add("platform")
        required_columns = {
            "combination_id",
            "ordinal",
            "country",
            "state",
            "city",
            "platform",
            "niche",
            "follower_preset",
            "min_followers",
            "max_followers",
            "max_is_open_ended",
            "status",
            "attempt_count",
            "last_attempt",
            "error_message",
            "search_evidence_json",
            "csv_exported",
            "completion_time",
        }
        if not required_columns.issubset(columns):
            raise ValueError("Search checkpoint schema is incomplete; refusing to reset it.")

        with connection:
            connection.execute(
                "INSERT OR IGNORE INTO checkpoint_meta (key, value) VALUES (?, ?)",
                ("schema_version", "1"),
            )
            meta = connection.execute(
                "SELECT value FROM checkpoint_meta WHERE key = ?",
                ("schema_version",),
            ).fetchone()
            if meta is None or meta["value"] != "1":
                raise ValueError(
                    "Search checkpoint version is unsupported; refusing to reset it."
                )
            for ordinal, combination in enumerate(combinations):
                values = (
                    combination["combination_id"],
                    ordinal,
                    combination["country"],
                    combination["state"],
                    combination["city"],
                    combination.get(
                        "platform_scope",
                        combination.get("platform"),
                    ),
                    combination["niche"],
                    combination["follower_preset"],
                    combination["min_followers"],
                    combination["max_followers"],
                    int(combination["max_is_open_ended"]),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO search_combinations (
                        combination_id, ordinal, country, state, city, platform, niche,
                        follower_preset, min_followers, max_followers,
                        max_is_open_ended, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                    values,
                )
                saved = connection.execute(
                    """SELECT country, state, city, platform, niche, follower_preset,
                              min_followers, max_followers, max_is_open_ended
                       FROM search_combinations WHERE combination_id = ?""",
                    (combination["combination_id"],),
                ).fetchone()
                expected = values[2:]
                if saved is None or tuple(saved) != expected:
                    raise ValueError(
                        "A saved combination ID has conflicting discovery data; "
                        "refusing to alter progress."
                    )

        stale_running = connection.execute(
            "SELECT combination_id FROM search_combinations WHERE status = 'running'"
        ).fetchall()
        if stale_running:
            with connection:
                connection.execute(
                    """UPDATE search_combinations
                       SET status = 'error',
                           error_message = ?,
                           search_evidence_json = NULL,
                           csv_exported = 0
                       WHERE status = 'running'""",
                    (
                        "Previous process stopped while this combination was running; "
                        "it is eligible for retry.",
                    ),
                )

        for combination in combinations:
            row = connection.execute(
                """SELECT status, search_evidence_json
                   FROM search_combinations WHERE combination_id = ?""",
                (combination["combination_id"],),
            ).fetchone()
            if row is None:
                raise ValueError("A generated combination is missing from the checkpoint.")
            if row["status"] in {"no_match", "creators_found"}:
                evidence = (
                    json.loads(row["search_evidence_json"])
                    if row["search_evidence_json"]
                    else None
                )
                record = {
                    "status": row["status"],
                    "search_evidence": evidence,
                }
                verified = (
                    _is_verified_no_match_record(record)
                    if row["status"] == "no_match"
                    else _is_verified_creators_found_record(record)
                )
                if not verified:
                    with connection:
                        connection.execute(
                            """UPDATE search_combinations
                               SET status = 'error',
                                   error_message = ?,
                                   search_evidence_json = NULL,
                                   csv_exported = 0
                               WHERE combination_id = ?""",
                            (
                                "Saved completion lacked verifiable terminal-result "
                                "evidence; combination will be retried.",
                                combination["combination_id"],
                            ),
                        )
        ensure_search_storage(connection, combinations)
        return connection
    except Exception:
        connection.close()
        raise


def _checkpoint_record(
    connection: sqlite3.Connection,
    combination_id: str,
) -> Optional[Dict[str, Any]]:
    row = connection.execute(
        "SELECT * FROM search_combinations WHERE combination_id = ?",
        (combination_id,),
    ).fetchone()
    if row is None:
        return None
    record = dict(row)
    evidence_json = record.pop("search_evidence_json")
    record["search_evidence"] = (
        json.loads(evidence_json) if evidence_json else None
    )
    record["max_is_open_ended"] = bool(record["max_is_open_ended"])
    return record


def _begin_search_attempt(
    connection: sqlite3.Connection,
    combination_id: str,
) -> Dict[str, Any]:
    started_at = _now_utc_iso()
    with connection:
        cursor = connection.execute(
            """UPDATE search_combinations
               SET status = 'running',
                   attempt_count = attempt_count + 1,
                   last_attempt = ?,
                   error_message = NULL,
                   search_evidence_json = NULL,
                   csv_exported = 0
               WHERE combination_id = ? AND status IN (
                   'pending', 'error', 'no_match', 'creators_found'
               )""",
            (started_at, combination_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                "Combination was not pending or retryable when starting its attempt."
            )
        record = _checkpoint_record(connection, combination_id)
        if record is None:
            raise RuntimeError("Attempted combination disappeared from the checkpoint.")
        begin_history_attempt(
            connection,
            record,
            int(record["attempt_count"]),
            started_at,
        )
    record = _checkpoint_record(connection, combination_id)
    if record is None:
        raise RuntimeError("Attempted combination disappeared from the checkpoint.")
    return record


def _finish_search_attempt(
    connection: sqlite3.Connection,
    combination_id: str,
    status: str,
    error_message: Optional[str],
    search_evidence: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if status not in {"no_match", "creators_found", "error"}:
        raise ValueError(f"Invalid terminal search status: {status}")
    if status == "no_match":
        candidate = {
            "status": status,
            "search_evidence": search_evidence,
        }
        if not _is_verified_no_match_record(candidate):
            raise ValueError("Unverified no-match evidence cannot be checkpointed.")
    elif status == "creators_found":
        candidate = {
            "status": status,
            "search_evidence": search_evidence,
        }
        if not _is_verified_creators_found_record(candidate):
            raise ValueError("Unverified creator-result evidence cannot be checkpointed.")

    checkpoint_evidence = (
        dict(search_evidence) if search_evidence is not None else None
    )
    if checkpoint_evidence is not None:
        checkpoint_evidence.pop("creator_profiles", None)
        creator_response = checkpoint_evidence.get("creator_search_response")
        if isinstance(creator_response, dict):
            creator_response = dict(creator_response)
            creator_response.pop("creator_profiles", None)
            checkpoint_evidence["creator_search_response"] = creator_response
    evidence_json = (
        json.dumps(checkpoint_evidence, ensure_ascii=False, separators=(",", ":"))
        if checkpoint_evidence is not None
        else None
    )
    completed_at = _now_utc_iso()
    with connection:
        cursor = connection.execute(
            """UPDATE search_combinations
               SET status = ?,
                   error_message = ?,
                   search_evidence_json = ?,
                   csv_exported = 0,
                   completion_time = ?
               WHERE combination_id = ? AND status = 'running'""",
            (
                status,
                error_message,
                evidence_json,
                completed_at,
                combination_id,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Could not save the terminal search outcome.")
        current = connection.execute(
            """SELECT attempt_count FROM search_combinations
               WHERE combination_id = ?""",
            (combination_id,),
        ).fetchone()
        if current is None:
            raise RuntimeError("Finished combination disappeared from the checkpoint.")
        finish_history_attempt(
            connection,
            combination_id,
            int(current["attempt_count"]),
            status,
            error_message,
            search_evidence,
            completed_at,
        )
    record = _checkpoint_record(connection, combination_id)
    if record is None:
        raise RuntimeError("Finished combination disappeared from the checkpoint.")
    return record


def _is_csv_eligible_no_match(record: Dict[str, Any]) -> bool:
    return _is_verified_no_match_record(record)


def _csv_row(
    record: Dict[str, Any],
    follower_presets: List[Dict[str, Any]],
) -> Dict[str, str]:
    follower_preset = record.get("follower_preset")
    if not isinstance(follower_preset, str) or not follower_preset.strip():
        followers_range = record.get("followers_range")
        if isinstance(followers_range, str):
            mapped = _legacy_preset_mapping(
                followers_range.strip(),
                follower_presets,
            )
            follower_preset = mapped["follower_preset"]
    if not isinstance(follower_preset, str) or not follower_preset.strip():
        raise ValueError("The legacy follower preset could not be resolved.")
    follower_preset = follower_preset.strip()

    matches = [
        preset
        for preset in follower_presets
        if isinstance(preset, dict) and
        preset.get("name") == follower_preset
    ]
    if len(matches) != 1:
        raise ValueError(
            "Could not uniquely resolve the discovered follower preset for "
            f"{follower_preset!r}."
        )
    preset = matches[0]
    minimum = record.get("min_followers", preset.get("min_followers"))
    maximum = record.get("max_followers", preset.get("max_followers"))
    if isinstance(minimum, str):
        minimum = int(minimum) if minimum.strip() else None
    if isinstance(maximum, str):
        maximum = int(maximum) if maximum.strip() else None
    if (
        not isinstance(minimum, int) or isinstance(minimum, bool)
        or (
            maximum is not None
            and (
                not isinstance(maximum, int)
                or isinstance(maximum, bool)
            )
        )
    ):
        raise ValueError("The discovered follower range data is invalid.")

    search_evidence = record.get("search_evidence")
    searched_at = (
        search_evidence.get("checked_at")
        if isinstance(search_evidence, dict)
        else None
    )
    if not isinstance(searched_at, str) or not searched_at.strip():
        searched_at = record.get("searched_at")
    if not isinstance(searched_at, str) or not searched_at.strip():
        searched_at = record.get("checked_at")
    if not isinstance(searched_at, str) or not searched_at.strip():
        searched_at = record.get("completion_time")
    if not isinstance(searched_at, str) or not searched_at.strip():
        searched_at = record.get("last_attempt")
    if not isinstance(searched_at, str) or not searched_at.strip():
        raise ValueError("No verified timestamp is available for this result.")

    try:
        search_date = datetime.fromisoformat(
            searched_at.strip().replace("Z", "+00:00")
        ).date().isoformat()
    except ValueError:
        try:
            search_date = date.fromisoformat(searched_at.strip()).isoformat()
        except ValueError as error:
            raise ValueError(
                "The verified search timestamp is not a valid date."
            ) from error

    return {
        "Country": str(record["country"]),
        "State": str(record["state"]),
        "City": str(record["city"]),
        "Niche": str(record["niche"]),
        "Follower Range": follower_preset,
        "Search Date": search_date,
    }


def _no_creator_csv_key(row: Dict[str, str]) -> Tuple[str, ...]:
    follower_preset = row.get("follower_preset") or row.get("Follower Range")
    if not isinstance(follower_preset, str) or not follower_preset.strip():
        followers_range = row.get("followers_range")
        if isinstance(followers_range, str):
            legacy_range_names = {
                "Nano 0–10K": "Nano",
                "Micro 10K–100K": "Micro",
                "Mid 100K–500K": "Mid",
                "Macro 500K–1M": "Macro",
                "Mega 1M+": "Mega",
            }
            follower_preset = legacy_range_names.get(followers_range.strip(), "")
        row = {**row, "follower_preset": follower_preset or ""}
    return tuple(
        str(
            row.get(column)
            or row.get(column.capitalize())
            or row.get("Follower Range" if column == "follower_preset" else "")
            or ""
        ).strip().casefold()
        for column in NO_CREATOR_CSV_KEY_COLUMNS
    )


LEGACY_CURRENT_SEARCH_CSV_COLUMNS = (
    "country",
    "state",
    "city",
    "niche",
    "follower_preset",
    "min_followers",
    "max_followers",
    "status",
    "searched_at",
)
LEGACY_SEARCH_CSV_COLUMNS = (
    "country",
    "state",
    "city",
    "platform",
    "niche",
    "followers_range",
    "result_status",
    "checked_at",
)


def _legacy_preset_mapping(
    followers_range: str,
    follower_presets: List[Dict[str, Any]],
) -> Dict[str, str]:
    for preset in follower_presets:
        if not isinstance(preset, dict):
            continue
        evidence = preset.get("evidence")
        option_text = (
            evidence.get("option_text")
            if isinstance(evidence, dict)
            else None
        )
        if option_text == followers_range:
            minimum = preset.get("min_followers")
            maximum = preset.get("max_followers")
            name = preset.get("name")
            if (
                isinstance(name, str)
                and isinstance(minimum, int)
                and not isinstance(minimum, bool)
                and (
                    maximum is None
                    or (
                        isinstance(maximum, int)
                        and not isinstance(maximum, bool)
                    )
                )
            ):
                return {
                    "follower_preset": name,
                    "min_followers": str(minimum),
                    "max_followers": "" if maximum is None else str(maximum),
                }
        name = preset.get("name")
        if (
            isinstance(name, str)
            and followers_range.strip().casefold().startswith(
                name.strip().casefold() + " "
            )
        ):
            minimum = preset.get("min_followers")
            maximum = preset.get("max_followers")
            if (
                isinstance(minimum, int)
                and not isinstance(minimum, bool)
                and (
                    maximum is None
                    or (
                        isinstance(maximum, int)
                        and not isinstance(maximum, bool)
                    )
                )
            ):
                return {
                    "follower_preset": name,
                    "min_followers": str(minimum),
                    "max_followers": "" if maximum is None else str(maximum),
                }
    return {
        "follower_preset": "",
        "min_followers": "",
        "max_followers": "",
    }


def _migrate_legacy_no_creator_csv(
    path: Path,
    follower_presets: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as input_file:
        reader = csv.DictReader(input_file)
        legacy_columns = reader.fieldnames
        if legacy_columns not in (
            list(LEGACY_CURRENT_SEARCH_CSV_COLUMNS),
            list(LEGACY_SEARCH_CSV_COLUMNS),
        ):
            raise ValueError(
                f"Existing no-creator CSV has an unexpected header: {path}"
            )

        migrated: List[Dict[str, str]] = []
        seen_keys: Set[Tuple[str, ...]] = set()
        for row in reader:
            if any(row.get(column) is None for column in legacy_columns):
                raise ValueError(
                    f"Existing no-creator CSV contains a malformed row: {path}"
                )
            is_current_schema = (
                legacy_columns == list(LEGACY_CURRENT_SEARCH_CSV_COLUMNS)
            )
            status = row["status"] if is_current_schema else row["result_status"]
            if status != "no_creators":
                raise ValueError(
                    f"Existing no-creator CSV contains an unverified status: {path}"
                )
            country = row["country"].strip()
            state = row["state"].strip()
            city = row["city"].strip()
            niche = row["niche"].strip()
            follower_preset = (
                row["follower_preset"].strip()
                if is_current_schema
                else _legacy_preset_mapping(
                    row["followers_range"].strip(),
                    follower_presets,
                )["follower_preset"]
            )
            timestamp = (
                row["searched_at"].strip()
                if is_current_schema
                else row["checked_at"].strip()
            )
            if not all((country, state, city, niche, follower_preset, timestamp)):
                raise ValueError(
                    f"Existing no-creator CSV contains an incomplete row: {path}"
                )
            known_presets = {
                preset.get("name")
                for preset in follower_presets
                if isinstance(preset, dict)
            }
            if follower_preset not in known_presets:
                raise ValueError(
                    "Existing no-creator CSV contains a follower range "
                    "that cannot be mapped reliably to a discovered preset."
                )
            try:
                search_date = datetime.fromisoformat(
                    timestamp.replace("Z", "+00:00")
                ).date().isoformat()
            except ValueError:
                try:
                    search_date = date.fromisoformat(timestamp).isoformat()
                except ValueError as error:
                    raise ValueError(
                        f"Existing no-creator CSV has an invalid search date: {path}"
                    ) from error
            new_row = {
                "Country": country,
                "State": state,
                "City": city,
                "Niche": niche,
                "Follower Range": follower_preset,
                "Search Date": search_date,
            }
            key = _no_creator_csv_key(new_row)
            if not key[0] or not key[1] or not key[2] or not key[3]:
                raise ValueError(
                    f"Existing no-creator CSV contains an incomplete combination: {path}"
                )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            migrated.append(new_row)
    return migrated


def _write_migrated_no_creator_csv(
    path: Path,
    rows: List[Dict[str, str]],
) -> None:
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output_file:
            temporary_path = Path(output_file.name)
            writer = csv.DictWriter(
                output_file,
                fieldnames=SEARCH_CSV_COLUMNS,
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(rows)
            output_file.flush()
            os.fsync(output_file.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def _read_no_creator_csv_keys(
    path: Path,
    follower_presets: Optional[List[Dict[str, Any]]] = None,
) -> Set[Tuple[str, ...]]:
    if not path.exists() or path.stat().st_size == 0:
        return set()

    with path.open("r", encoding="utf-8", newline="") as input_file:
        reader = csv.DictReader(input_file)
        header = reader.fieldnames

    if header in (
        list(LEGACY_CURRENT_SEARCH_CSV_COLUMNS),
        list(LEGACY_SEARCH_CSV_COLUMNS),
    ):
        migrated = _migrate_legacy_no_creator_csv(
            path,
            follower_presets if follower_presets is not None else [],
        )
        _write_migrated_no_creator_csv(path, migrated)
        header = list(SEARCH_CSV_COLUMNS)
    elif header != list(SEARCH_CSV_COLUMNS):
        raise ValueError(
            f"Existing no-creator CSV has an unexpected header: {path}"
        )

    seen_keys: Set[Tuple[str, ...]] = set()
    with path.open("r", encoding="utf-8", newline="") as input_file:
        reader = csv.DictReader(input_file)
        for row in reader:
            if any(row.get(column) is None for column in SEARCH_CSV_COLUMNS):
                raise ValueError(
                    f"Existing no-creator CSV contains a malformed row: {path}"
                )
            key = _no_creator_csv_key(row)
            if any(not value.strip() for value in key):
                raise ValueError(
                    f"Existing no-creator CSV contains an incomplete combination: {path}"
                )
            if not row["Search Date"].strip():
                raise ValueError(
                    f"Existing no-creator CSV contains an incomplete timestamp: {path}"
                )
            try:
                date.fromisoformat(row["Search Date"].strip())
            except ValueError as error:
                raise ValueError(
                    f"Existing no-creator CSV contains an invalid search date: {path}"
                ) from error
            if key in seen_keys:
                raise ValueError(
                    f"Existing no-creator CSV contains duplicate combinations: {path}"
                )
            seen_keys.add(key)
    return seen_keys


def _rebuild_no_match_csv(
    connection: sqlite3.Connection,
    path: Path,
    follower_presets: List[Dict[str, Any]],
    combinations: Optional[List[Dict[str, Any]]] = None,
) -> Set[Tuple[str, ...]]:
    seen_keys = _read_no_creator_csv_keys(path, follower_presets)
    if not path.exists() or path.stat().st_size == 0:
        with path.open("a", encoding="utf-8", newline="") as output_file:
            writer = csv.DictWriter(
                output_file,
                fieldnames=SEARCH_CSV_COLUMNS,
            )
            writer.writeheader()
            output_file.flush()
            os.fsync(output_file.fileno())
    if combinations is None:
        rows = connection.execute(
            """SELECT * FROM search_combinations
               WHERE status = 'no_match' ORDER BY ordinal, combination_id"""
        ).fetchall()
    else:
        rows = []
        seen_ids: Set[str] = set()
        for combination in combinations:
            combination_id = combination["combination_id"]
            if combination_id in seen_ids:
                continue
            seen_ids.add(combination_id)
            row = connection.execute(
                """SELECT * FROM search_combinations
                   WHERE combination_id = ? AND status = 'no_match'""",
                (combination_id,),
            ).fetchone()
            if row is not None:
                rows.append(row)
    for row in rows:
        record = dict(row)
        record["search_evidence"] = (
            json.loads(record["search_evidence_json"])
            if record["search_evidence_json"]
            else None
        )
        if not _is_csv_eligible_no_match(record):
            continue
        _append_verified_no_match_csv_row(
            connection,
            record,
            path,
            follower_presets,
            seen_keys,
        )
    return seen_keys


def _append_verified_no_match_csv_row(
    connection: sqlite3.Connection,
    record: Dict[str, Any],
    path: Path,
    follower_presets: List[Dict[str, Any]],
    seen_keys: Set[Tuple[str, ...]],
) -> None:
    if not _is_csv_eligible_no_match(record):
        raise ValueError("Only verified no-match records may be written to CSV.")
    row = _csv_row(record, follower_presets)
    key = _no_creator_csv_key(row)
    if key not in seen_keys:
        write_header = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8", newline="") as output_file:
            writer = csv.DictWriter(
                output_file,
                fieldnames=SEARCH_CSV_COLUMNS,
                extrasaction="ignore",
            )
            if write_header:
                writer.writeheader()
            writer.writerow(row)
            output_file.flush()
            os.fsync(output_file.fileno())
        seen_keys.add(key)
    with connection:
        connection.execute(
            """UPDATE search_combinations SET csv_exported = 1
               WHERE combination_id = ? AND status = 'no_match'""",
            (record["combination_id"],),
        )


def _classify_search_outcome(
    *,
    browser_connected: bool,
    page_connected: bool,
    timed_out: bool,
    search_completed: bool,
    filters_match: Optional[bool],
    no_match_heading: bool,
    creator_count: Optional[int],
    failed_search_requests: bool,
    offline_banner_visible: Optional[bool],
    response_result: Optional[Dict[str, Any]] = None,
    require_api_response: bool = False,
    browser_online: Optional[bool] = None,
    current_search_request_completed: bool = False,
    request_filters_match: bool = False,
    loading_complete: bool = False,
    result_state_stable: bool = False,
    stale_offline_notice_verified: bool = False,
) -> Tuple[str, Optional[str], Dict[str, Any]]:
    evidence = {
        "search_completed": search_completed,
        "filters_verified": filters_match is True,
        "filter_summary_matches": filters_match is True,
        "failed_search_requests": failed_search_requests,
        "offline_banner_visible": offline_banner_visible,
        "browser_online": browser_online,
        "current_search_request_completed": current_search_request_completed,
        "request_filters_match": request_filters_match,
        "loading_complete": loading_complete,
        "result_state_stable": result_state_stable,
        "stale_offline_notice_verified": stale_offline_notice_verified,
        "creator_search_response": (
            response_result
            if isinstance(response_result, dict)
            else None
        ),
    }
    if not browser_connected or not page_connected:
        evidence.update({"terminal_kind": "unknown"})
        return "error", "Browser or page disconnected during the search.", evidence
    if require_api_response and browser_online is not True:
        evidence.update({"terminal_kind": "offline_or_unknown"})
        return "error", "Browser connectivity is offline or could not be verified.", evidence
    if offline_banner_visible is True and not stale_offline_notice_verified:
        evidence.update({"terminal_kind": "application_error"})
        return (
            "error",
            "The offline warning remains visible without independent "
            "evidence that it is stale.",
            evidence,
        )
    if offline_banner_visible is None:
        evidence.update({
            "terminal_kind": "unverified"
        })
        return (
            "error",
            "The offline notice status could not be verified.",
            evidence,
        )
    if filters_match is not True:
        return "error", "Displayed filter summary did not match the intended combination.", evidence
    if require_api_response and not isinstance(response_result, dict):
        evidence.update({"terminal_kind": "unverified"})
        return (
            "error",
            "No creator-search API response was captured; the result cannot "
            "be classified or saved as zero.",
            evidence,
        )
    if require_api_response and (
        not current_search_request_completed
        or not request_filters_match
        or not loading_complete
        or not result_state_stable
    ):
        evidence.update({"terminal_kind": "pending"})
        return (
            "error",
            "The matching creator-search request, settled loading state, and "
            "stable result state were not all verified.",
            evidence,
        )
    if stale_offline_notice_verified and (
        browser_online is not True
        or not current_search_request_completed
        or not request_filters_match
        or failed_search_requests
        or not loading_complete
        or not result_state_stable
    ):
        evidence.update({"terminal_kind": "application_error"})
        return (
            "error",
            "The offline warning could not be independently proven stale.",
            evidence,
        )
    if isinstance(response_result, dict):
        response_classification = response_result.get("classification")
        if (
            response_classification in {"creators_found", "no_match"} and
            response_result.get("response_completed") is not True
        ):
            evidence.update({"terminal_kind": "pending"})
            return (
                "error",
                "The creator-search response contained a result but did not "
                "explicitly confirm completion.",
                evidence,
            )
        if response_classification == "http_error":
            evidence.update({"terminal_kind": "http_error"})
            return (
                "error",
                "The creator-search request returned an HTTP error "
                f"(status {response_result.get('http_status')}).",
                evidence,
            )
        if response_classification == "application_error":
            evidence.update({"terminal_kind": "application_error"})
            return "error", "The creator-search application returned an application error.", evidence
        if response_classification == "network_error":
            evidence.update({"terminal_kind": "network_error"})
            return (
                "error",
                "The creator-search request failed at the network level.",
                evidence,
            )
        if (
            response_classification in {"unknown", "unverified"}
            and not (
                require_api_response
                and current_search_request_completed
                and request_filters_match
                and loading_complete
                and result_state_stable
                and search_completed
                and (no_match_heading or (
                    isinstance(creator_count, int) and creator_count > 0
                ))
            )
        ):
            evidence.update({"terminal_kind": "unverified"})
            return (
                "error",
                "The creator-search response did not confirm a completed "
                "creator count or zero-result outcome.",
                evidence,
            )
        if response_classification == "creators_found":
            response_count = response_result.get("creator_count")
            if isinstance(response_count, int) and response_count > 0:
                if (
                    isinstance(creator_count, int) and
                    creator_count != response_count
                ):
                    evidence.update({"terminal_kind": "unverified"})
                    return (
                        "error",
                        "The creator-search API count did not match the "
                        "visible creator count.",
                        evidence,
                    )
                if failed_search_requests:
                    return (
                        "error",
                        "A same-origin fetch/XHR request failed during the search.",
                        evidence,
                    )
                evidence.update({
                    "terminal_kind": "creators_found",
                    "creator_count": response_count,
                    "terminal_text": f"Response reported {response_count} creators",
                })
                return "creators_found", None, evidence
        if response_classification == "no_match":
            if response_result.get("creator_count") != 0:
                evidence.update({"terminal_kind": "unverified"})
                return (
                    "error",
                    "The creator-search response did not confirm an exact "
                    "zero-creator count.",
                    evidence,
                )
            if isinstance(creator_count, int) and creator_count > 0:
                evidence.update({"terminal_kind": "unverified"})
                return (
                    "error",
                    "The API reported zero creators while the UI showed "
                    "positive results.",
                    evidence,
                )
            if failed_search_requests:
                return (
                    "error",
                    "A same-origin fetch/XHR request failed during the search.",
                    evidence,
                )
            evidence.update({
                "terminal_kind": "no_match",
                "terminal_text": "Response explicitly reported zero creators",
            })
            return "no_match", None, evidence
        if response_classification == "creators_found":
            evidence.update({"terminal_kind": "unverified"})
            return (
                "error",
                "The creator-search response did not confirm a positive "
                "creator count.",
                evidence,
            )
        if response_classification == "pending":
            evidence.update({"terminal_kind": "pending"})
            if timed_out:
                return "error", "Creator search remained pending after the bounded timeout.", evidence
            return "error", "Creator search response remains pending.", evidence
    if failed_search_requests:
        return "error", "A same-origin fetch/XHR request failed during the search.", evidence
    if timed_out or not search_completed:
        return "error", "Search did not reach a verified terminal result before timeout.", evidence
    if filters_match is not True:
        return "error", "Displayed filter summary did not match the intended combination.", evidence
    if no_match_heading and creator_count is not None and creator_count > 0:
        return "error", "Conflicting no-match and creator-result markers were visible.", evidence
    if no_match_heading:
        evidence.update({
            "terminal_kind": "no_match",
            "terminal_text": "No matches found",
        })
        return "no_match", None, evidence
    if isinstance(creator_count, int) and creator_count > 0:
        evidence.update({
            "terminal_kind": "creators_found",
            "creator_count": creator_count,
            "terminal_text": f"Showing {creator_count} creators",
        })
        return "creators_found", None, evidence
    return "error", "No unambiguous supported terminal result marker was found.", evidence


def _parse_search_terminal_markers(
    heading_texts: List[str],
    visible_texts: List[str],
) -> Tuple[bool, Optional[int], bool]:
    exact_no_match = [
        " ".join(text.split())
        for text in heading_texts
        if " ".join(text.split()) == "No matches found"
    ]
    creator_counts = set()
    for text in visible_texts:
        match = re.fullmatch(
            r"\s*Showing\s+([\d,]+)\s+creators\s*",
            text,
            re.IGNORECASE,
        )
        if match:
            creator_counts.add(int(match.group(1).replace(",", "")))
    ambiguous = len(exact_no_match) > 1 or len(creator_counts) > 1
    creator_count = next(iter(creator_counts)) if len(creator_counts) == 1 else None
    return len(exact_no_match) == 1, creator_count, ambiguous


def _checkpoint_run_candidates(
    connection: sqlite3.Connection,
    combinations: List[Dict[str, Any]],
    rerun_mode: str = "skip",
) -> Tuple[List[Dict[str, Any]], int]:
    if rerun_mode not in {"skip", "all", "zero-results", "failed"}:
        raise ValueError(f"Unsupported re-run mode: {rerun_mode}")
    pending: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    reruns: List[Dict[str, Any]] = []
    for combination in combinations:
        record = _checkpoint_record(
            connection,
            combination["combination_id"],
        )
        if record is None:
            raise RuntimeError("Generated combination is absent from checkpoint.")
        is_no_match = _is_verified_no_match_record(record)
        is_creators_found = _is_verified_creators_found_record(record)
        if is_no_match or is_creators_found:
            if rerun_mode == "all" or (
                rerun_mode == "zero-results" and is_no_match
            ):
                reruns.append(record)
        elif record["status"] == "error":
            if (
                rerun_mode in {"skip", "all", "failed"}
                and record["attempt_count"] < MAX_SEARCH_ATTEMPTS
            ):
                errors.append(record)
        elif record["status"] == "pending":
            if rerun_mode in {"skip", "all"}:
                pending.append(record)
        elif record["status"] == "running":
            raise RuntimeError(
                "A combination remains marked running after checkpoint recovery."
            )
        else:
            raise RuntimeError(
                f"Combination has an unsupported checkpoint status: {record['status']}"
            )
    errors.sort(
        key=lambda record: (
            record["attempt_count"],
            record["last_attempt"] or "",
            record["ordinal"],
        )
    )
    candidates = pending + errors + reruns
    return candidates, len(combinations) - len(candidates)


def _checkpoint_remaining_count(
    connection: sqlite3.Connection,
    combinations: List[Dict[str, Any]],
) -> int:
    remaining = 0
    for combination in combinations:
        record = _checkpoint_record(connection, combination["combination_id"])
        if record is None:
            raise RuntimeError("Generated combination is absent from checkpoint.")
        if not (
            _is_verified_no_match_record(record) or
            _is_verified_creators_found_record(record)
        ):
            remaining += 1
    return remaining


def _begin_filter_popup_snapshot(filter_button: Locator) -> Dict[str, Any]:
    return filter_button.evaluate(
        """trigger => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const controlledIds = [
                ...(trigger.getAttribute("aria-controls") || "").split(/\\s+/),
                ...(trigger.getAttribute("aria-owns") || "").split(/\\s+/),
            ].filter(Boolean);
            const controlledRoots = controlledIds.map(id =>
                document.getElementById(id)
            ).filter(Boolean);
            const popupSelector =
                "[role='dialog'], [role='menu'], [role='listbox'], " +
                "[role='group'], [data-radix-popper-content-wrapper]";
            const visiblePopupRoots = [
                ...controlledRoots.filter(visible),
                ...Array.from(
                    document.body.querySelectorAll(popupSelector)
                ).filter(visible),
            ].filter((element, index, list) =>
                list.indexOf(element) === index
            );
            const isAlreadyOpen =
                trigger.getAttribute("aria-expanded") === "true" ||
                controlledRoots.some(visible);
            const baseline = new WeakSet();
            for (const element of document.body.querySelectorAll("*")) {
                if (
                    visible(element) &&
                    (!isAlreadyOpen ||
                        !visiblePopupRoots.some(root => root.contains(element)))
                ) baseline.add(element);
            }
            window.__filterPopupTrigger = trigger;
            window.__filterPopupControlledIds = controlledIds;
            window.__filterPopupBaseline = baseline;
            return {
                already_open: isAlreadyOpen,
                visible_popup_root_count: visiblePopupRoots.length,
                aria_expanded: trigger.getAttribute("aria-expanded"),
                aria_controls: trigger.getAttribute("aria-controls") || "",
                aria_owns: trigger.getAttribute("aria-owns") || "",
                trigger_html: trigger.outerHTML,
                controlled_roots: controlledRoots.map(element => ({
                    id: element.id,
                    role: element.getAttribute("role") || "",
                    visible: visible(element),
                    outer_html: element.outerHTML.slice(0, 3000),
                })),
                trigger_text: normalize(trigger.innerText || trigger.textContent),
            };
        }"""
    )


def _wait_for_filter_popup(page: Page) -> None:
    page.wait_for_function(
        """() => {
            const trigger = window.__filterPopupTrigger;
            const baseline = window.__filterPopupBaseline;
            if (!trigger || !baseline) return false;
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const selector =
                "button, [role='button'], [role='option'], [role='checkbox'], " +
                "[role='radio'], input[type='checkbox'], input[type='radio']";
            const actionName =
                /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|niche|platform|select all|deselect all)$/i;
            const nameOf = element => normalize(
                element.getAttribute("aria-label") ||
                element.getAttribute("title") ||
                (element.labels && Array.from(element.labels)
                    .map(label => label.innerText || label.textContent)
                    .join(" ")) ||
                element.innerText ||
                element.textContent
            );
            return Array.from(document.body.querySelectorAll(selector)).some(
                element => element !== trigger &&
                    visible(element) &&
                    !baseline.has(element) &&
                    nameOf(element) &&
                    !actionName.test(nameOf(element))
            );
        }""",
        timeout=10000,
    )


def _inspect_filter_popup_structure(page: Page) -> Dict[str, Any]:
    return page.locator("body").evaluate(
        """body => {
            const trigger = window.__filterPopupTrigger;
            const baseline = window.__filterPopupBaseline || new WeakSet();
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const selector =
                "button, [role='button'], [role='option'], [role='checkbox'], " +
                "[role='radio'], input[type='checkbox'], input[type='radio']";
            const actionName =
                /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|niche|platform|select all|deselect all)$/i;
            const nameOf = element => normalize(
                element.getAttribute("aria-label") ||
                element.getAttribute("title") ||
                (element.labels && Array.from(element.labels)
                    .map(label => label.innerText || label.textContent)
                    .join(" ")) ||
                element.innerText ||
                element.textContent
            );
            const isEnabled = element =>
                !element.disabled &&
                element.getAttribute("aria-disabled") !== "true";
            const controls = Array.from(body.querySelectorAll(selector))
                .filter(visible)
                .filter(element => element !== trigger)
                .map(element => ({
                    element,
                    name: nameOf(element),
                    role: element.getAttribute("role") ||
                        (element.tagName.toLowerCase() === "button"
                            ? "button"
                            : element.tagName.toLowerCase()),
                    is_new: !baseline.has(element),
                    enabled: isEnabled(element),
                }));
            const options = controls.filter(control =>
                control.is_new &&
                control.enabled &&
                control.name &&
                !actionName.test(control.name)
            );
            const pathFromBody = element => {
                if (element === body) return ".";
                const parts = [];
                for (let node = element; node && node !== body;) {
                    const parent = node.parentElement;
                    if (!parent) return null;
                    parts.unshift(
                        `*[${Array.from(parent.children).indexOf(node) + 1}]`
                    );
                    node = parent;
                }
                return `./${parts.join("/")}`;
            };
            const nodes = new Set();
            for (const option of options) {
                for (
                    let node = option.element.parentElement;
                    node && node !== body;
                    node = node.parentElement
                ) nodes.add(node);
            }
            const candidates = [];
            for (const element of nodes) {
                const containedOptions = options.filter(option =>
                    element.contains(option.element)
                );
                if (containedOptions.length !== options.length) continue;
                const containedControls = controls.filter(control =>
                    element.contains(control.element)
                );
                const otherControls = containedControls.filter(control =>
                    control.element !== trigger &&
                    (
                        !control.name ||
                        (
                            !actionName.test(control.name) &&
                            !containedOptions.some(option =>
                                option.element === control.element
                            )
                        )
                    )
                );
                if (otherControls.length) continue;
                const scrollableDescendants = [
                    element,
                    ...Array.from(element.querySelectorAll("*")),
                ].filter(node => {
                    const nodeStyle = getComputedStyle(node);
                    return visible(node) &&
                        node.scrollHeight > node.clientHeight + 1 &&
                        ["auto", "scroll"].includes(nodeStyle.overflowY) &&
                        containedOptions.every(option =>
                            node.contains(option.element)
                        );
                }).map(node => ({
                    element: node,
                    path: pathFromBody(node),
                    depth: (() => {
                        let depth = 0;
                        for (
                            let current = node;
                            current && current !== element;
                            current = current.parentElement
                        ) depth++;
                        return depth;
                    })(),
                    scroll_height: node.scrollHeight,
                    client_height: node.clientHeight,
                    overflow_y: getComputedStyle(node).overflowY,
                })).sort((left, right) => right.depth - left.depth);
                const role = element.getAttribute("role") || "";
                const semanticList =
                    ["list", "listbox", "menu", "group"].includes(role) ||
                    ["ul", "ol"].includes(element.tagName.toLowerCase());
                const className = typeof element.className === "string"
                    ? element.className
                    : "";
                const listLikeClass =
                    /(?:list|option|popover|dropdown|menu|overflow|scroll|max-h|grid)/i
                        .test(className);
                const isNew = !baseline.has(element);
                if (
                    !scrollableDescendants.length &&
                    !semanticList &&
                    !listLikeClass &&
                    containedOptions.length < 2 &&
                    !isNew
                ) continue;
                let depth = 0;
                for (
                    let current = element;
                    current && current !== body;
                    current = current.parentElement
                ) depth++;
                candidates.push({
                    element,
                    path: pathFromBody(element),
                    depth,
                    tag_name: element.tagName.toLowerCase(),
                    role,
                    class_name: className,
                    option_count: containedOptions.length,
                    scrollable: scrollableDescendants.length > 0,
                    semantic_list: semanticList,
                    list_like_class: listLikeClass,
                    newly_visible: isNew,
                    scroller: scrollableDescendants[0] || null,
                    other_control_count: otherControls.length,
                });
            }
            candidates.sort((left, right) =>
                Number(right.scrollable) - Number(left.scrollable) ||
                Number(right.semantic_list) - Number(left.semantic_list) ||
                right.depth - left.depth
            );
            const best = candidates[0] || null;
            const ambiguous = Boolean(
                best &&
                candidates.length > 1 &&
                candidates[1].scrollable === best.scrollable &&
                candidates[1].semantic_list === best.semantic_list &&
                candidates[1].depth === best.depth
            );
            const controlledIds = window.__filterPopupControlledIds || [];
            const popupRootElements = [
                ...controlledIds.map(id => document.getElementById(id)),
                ...Array.from(body.querySelectorAll(
                    "[role='dialog'], [role='menu'], [role='listbox'], " +
                    "[role='group'], [data-radix-popper-content-wrapper]"
                )).filter(visible),
            ].filter((element, index, list) =>
                element && list.indexOf(element) === index
            );
            const visiblePopupRoots = popupRootElements.map(element => ({
                path: pathFromBody(element),
                id: element.id || "",
                role: element.getAttribute("role") || "",
                class_name: typeof element.className === "string"
                    ? element.className
                    : "",
                visible: visible(element),
                contains_new_options: options.every(option =>
                    element.contains(option.element)
                ),
                outer_html: element.outerHTML.slice(0, 3000),
            }));
            const selected = best && !ambiguous ? best : null;
            const popupRoot = selected
                ? popupRootElements
                    .filter(root => root.contains(selected.element))
                    .map(root => {
                        let depth = 0;
                        for (
                            let current = root;
                            current && current !== body;
                            current = current.parentElement
                        ) depth++;
                        return { element: root, depth };
                    })
                    .sort((left, right) => right.depth - left.depth)[0]?.element ||
                    null
                : null;
            const popupInputs = popupRoot
                ? Array.from(popupRoot.querySelectorAll(
                    "input, textarea, select"
                )).filter(visible).map(input => ({
                    tag_name: input.tagName.toLowerCase(),
                    type: input.getAttribute("type") || "",
                    value: "value" in input ? input.value || "" : "",
                    placeholder: input.getAttribute("placeholder") || "",
                    aria_label: input.getAttribute("aria-label") || "",
                    name: input.getAttribute("name") || "",
                    attributes: Object.fromEntries(
                        Array.from(input.attributes).map(attribute =>
                            [attribute.name, attribute.value]
                        )
                    ),
                    labels: input.labels
                        ? Array.from(input.labels).map(label =>
                            normalize(label.innerText || label.textContent)
                        )
                        : [],
                }))
                : [];
            const sampleOptions = options.slice(0, 12).map(option => ({
                name: option.name,
                role: option.role,
                tag_name: option.element.tagName.toLowerCase(),
                class_name: typeof option.element.className === "string"
                    ? option.element.className
                    : "",
                outer_html: option.element.outerHTML.slice(0, 1200),
            }));
            return {
                trigger_html: trigger ? trigger.outerHTML : "",
                controlled_ids: controlledIds,
                visible_popup_roots: visiblePopupRoots,
                newly_visible_option_count: options.length,
                option_samples: sampleOptions,
                container_candidates: candidates.slice(0, 12).map(candidate => ({
                    path: candidate.path,
                    tag_name: candidate.tag_name,
                    role: candidate.role,
                    class_name: candidate.class_name,
                    option_count: candidate.option_count,
                    scrollable: candidate.scrollable,
                    semantic_list: candidate.semantic_list,
                    list_like_class: candidate.list_like_class,
                    newly_visible: candidate.newly_visible,
                    other_control_count: candidate.other_control_count,
                    scroller_path: candidate.scroller
                        ? candidate.scroller.path
                        : null,
                    scroll_height: candidate.scroller
                        ? candidate.scroller.scroll_height
                        : null,
                    client_height: candidate.scroller
                        ? candidate.scroller.client_height
                        : null,
                })),
                container_path: selected ? selected.path : null,
                popup_root_path: popupRoot
                    ? pathFromBody(popupRoot)
                    : null,
                popup_input_evidence: popupInputs,
                scroller_path: selected && selected.scroller
                    ? selected.scroller.path
                    : null,
                scrollable: Boolean(selected && selected.scroller),
                option_count: selected ? selected.option_count : 0,
                ambiguous,
                container_html: selected
                    ? selected.element.outerHTML.slice(0, 6000)
                    : "",
            };
        }"""
    )


def _collect_niche_names(
    page: Page,
    container: Locator,
    scroller: Optional[Locator],
) -> Tuple[List[str], bool, bool, Optional[str]]:
    names: Dict[str, str] = {}
    first_element_by_name: Dict[str, int] = {}
    duplicates_found = False

    def collect_visible_options() -> None:
        nonlocal duplicates_found
        records = container.evaluate(
            """container => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const selector =
                    "button, [role='button'], [role='option'], [role='checkbox'], " +
                    "[role='radio'], input[type='checkbox'], input[type='radio']";
                const actionName =
                    /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|niche|platform|select all|deselect all)$/i;
                const nameOf = element => normalize(
                    element.getAttribute("aria-label") ||
                    element.getAttribute("title") ||
                    (element.labels && Array.from(element.labels)
                        .map(label => label.innerText || label.textContent)
                        .join(" ")) ||
                    element.innerText ||
                    element.textContent
                );
                const enabled = element =>
                    !element.disabled &&
                    element.getAttribute("aria-disabled") !== "true";
                window.__nicheOptionElementIds =
                    window.__nicheOptionElementIds || new WeakMap();
                window.__nicheOptionElementSequence =
                    window.__nicheOptionElementSequence || 0;
                return Array.from(container.querySelectorAll(selector))
                    .filter(element =>
                        visible(element) && enabled(element)
                    )
                    .map(element => ({
                        element,
                        name: nameOf(element),
                    }))
                    .filter(record =>
                        record.name && !actionName.test(record.name)
                    )
                    .map(record => {
                        if (!window.__nicheOptionElementIds.has(record.element)) {
                            window.__nicheOptionElementSequence += 1;
                            window.__nicheOptionElementIds.set(
                                record.element,
                                window.__nicheOptionElementSequence
                            );
                        }
                        return {
                            id: window.__nicheOptionElementIds.get(record.element),
                            name: record.name,
                        };
                    });
            }"""
        )
        for record in records:
            name = " ".join(record["name"].split())
            normalized = name.casefold()
            owner = first_element_by_name.get(normalized)
            if owner is None:
                first_element_by_name[normalized] = record["id"]
                names[normalized] = name
            elif owner != record["id"]:
                duplicates_found = True

    scroll_metrics = (
        scroller.evaluate(
            """element => ({
                top: element.scrollTop,
                scroll_height: element.scrollHeight,
                client_height: element.clientHeight,
                overflow_y: getComputedStyle(element).overflowY,
            })"""
        )
        if scroller is not None
        else None
    )
    is_scrollable = bool(
        scroll_metrics and
        scroll_metrics["scroll_height"] > scroll_metrics["client_height"] + 1 and
        scroll_metrics["overflow_y"] in {"auto", "scroll"}
    )

    try:
        if is_scrollable and scroller is not None:
            scroller.evaluate("(element) => { element.scrollTop = 0; }")
            page.wait_for_timeout(120)
        collect_visible_options()

        if not is_scrollable:
            return list(names.values()), True, duplicates_found, None

        stable_bottom_checks = 0
        for _ in range(400):
            metrics = scroller.evaluate(
                """element => ({
                    top: element.scrollTop,
                    max_top: Math.max(
                        0,
                        element.scrollHeight - element.clientHeight
                    ),
                    scroll_height: element.scrollHeight,
                    client_height: element.clientHeight,
                })"""
            )
            previous_height = metrics["scroll_height"]
            previous_count = len(names)
            if metrics["top"] >= metrics["max_top"] - 1:
                page.wait_for_timeout(250)
                collect_visible_options()
                settled = scroller.evaluate(
                    """element => ({
                        top: element.scrollTop,
                        max_top: Math.max(
                            0,
                            element.scrollHeight - element.clientHeight
                        ),
                        scroll_height: element.scrollHeight,
                    })"""
                )
                if (
                    settled["top"] >= settled["max_top"] - 1 and
                    settled["scroll_height"] == previous_height and
                    len(names) == previous_count
                ):
                    stable_bottom_checks += 1
                else:
                    stable_bottom_checks = 0
                if stable_bottom_checks >= 2:
                    return list(names.values()), True, duplicates_found, None
                continue

            next_top = min(
                metrics["top"] + max(1, metrics["client_height"] * 0.7),
                metrics["max_top"],
            )
            scroller.evaluate(
                "(element, top) => { element.scrollTop = top; }",
                next_top,
            )
            page.wait_for_timeout(160)
            updated_top = scroller.evaluate("(element) => element.scrollTop")
            if updated_top <= metrics["top"] + 0.5:
                return (
                    list(names.values()),
                    False,
                    duplicates_found,
                    "The niche options container could not advance while scrolling.",
                )
            collect_visible_options()

        return (
            list(names.values()),
            False,
            duplicates_found,
            "The niche options container reached the scroll safety limit.",
        )
    except PlaywrightError as error:
        return list(names.values()), False, duplicates_found, str(error)


def _discover_niches(page: Page) -> Dict[str, Any]:
    results = _new_niche_results()

    def fail(reason: str, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        results["status"] = "failed"
        results["discovery_errors"].append(reason)
        print(f"Niche discovery error: {reason}")
        if evidence is not None:
            print("Niche popup DOM evidence:")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return results

    if not _is_creator_search_url(page.url) or not _creator_search_page_responsive(page):
        return fail("Creator Search page is not accessible at a valid /creators route.")

    _report_offline_notice(page, "before niche discovery")
    niche_buttons = page.get_by_role("button", name="Niche", exact=True)
    visible_buttons = [
        niche_buttons.nth(index)
        for index in range(niche_buttons.count())
        if niche_buttons.nth(index).is_visible()
    ]
    if len(visible_buttons) != 1 or not visible_buttons[0].is_enabled():
        evidence = page.locator("body").evaluate(
            """body => Array.from(body.querySelectorAll("button"))
                .filter(button => {
                    const style = getComputedStyle(button);
                    const text = (button.innerText || button.textContent || "")
                        .replace(/\\s+/g, " ").trim();
                    return text.toLowerCase().includes("niche") &&
                        button.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                })
                .map(button => ({
                    text: (button.innerText || button.textContent || "")
                        .replace(/\\s+/g, " ").trim(),
                    class_name: button.className || "",
                    outer_html: button.outerHTML,
                }))"""
        )
        return fail(
            f"Expected one enabled visible Niche filter button; found {len(visible_buttons)}.",
            {"visible_niche_button_candidates": evidence},
        )

    niche_button = visible_buttons[0]
    trigger_evidence = _begin_filter_popup_snapshot(niche_button)
    if trigger_evidence["already_open"]:
        return fail(
            "The Niche popup is already open; no click was made to avoid toggling it closed.",
            trigger_evidence,
        )

    try:
        niche_button.click()
        _wait_for_filter_popup(page)
    except PlaywrightError as error:
        evidence = {
            "trigger": trigger_evidence,
            "page_url": page.url,
            "body_html_excerpt": page.locator("body").evaluate(
                "(body) => body.innerHTML.slice(0, 10000)"
            ),
        }
        return fail(f"Could not open the Niche options popup: {error}", evidence)

    _report_offline_notice(page, "after opening Niche popup")
    if not _creator_search_page_responsive(page):
        return fail("Creator Search page became unresponsive after opening Niche.")

    try:
        structure = _inspect_filter_popup_structure(page)
    except PlaywrightError as error:
        return fail(f"Could not inspect the Niche popup DOM: {error}")
    print("Inspected Niche popup structure:")
    print(json.dumps(structure, ensure_ascii=False, indent=2))
    if (
        structure["ambiguous"] or
        not structure["container_path"] or
        not structure["popup_root_path"] or
        structure["option_count"] < 1
    ):
        return fail(
            "The Niche options container could not be uniquely identified from the popup DOM.",
            structure,
        )

    container = page.locator("body").locator(
        f"xpath={structure['container_path']}"
    )
    if container.count() != 1 or not container.is_visible():
        return fail(
            "The identified Niche options container is not uniquely visible.",
            structure,
        )
    scroller: Optional[Locator] = None
    if structure["scroller_path"]:
        scroller = page.locator("body").locator(
            f"xpath={structure['scroller_path']}"
        )
        if scroller.count() != 1 or not scroller.is_visible():
            return fail(
                "The Niche options scroller is not uniquely visible.",
                structure,
            )

    niche_names, scrolling_completed, duplicates_found, traversal_error = (
        _collect_niche_names(page, container, scroller)
    )
    popup_root = page.locator("body").locator(
        f"xpath={structure['popup_root_path']}"
    )
    if popup_root.count() != 1 or not popup_root.is_visible():
        return fail(
            "The Niche popup could not be uniquely closed after discovery.",
            structure,
        )
    try:
        _close_filter_popup(page, popup_root)
    except PlaywrightError as error:
        return fail(f"Could not close the Niche popup after discovery: {error}")
    results.update({
        "total_niches": len(niche_names),
        "niches": niche_names,
        "status": (
            "completed"
            if niche_names and scrolling_completed and traversal_error is None
            else "failed"
        ),
        "scrolling_completed": scrolling_completed,
        "duplicates_found": duplicates_found,
    })
    if traversal_error:
        results["discovery_errors"].append(traversal_error)
    if not niche_names:
        results["discovery_errors"].append(
            "No selectable niche names were collected from the verified container."
        )
    if results["status"] != "completed":
        print("Niche options container DOM evidence:")
        print(container.evaluate("(element) => element.outerHTML"))
    return results


def _discover_platforms(page: Page) -> Dict[str, Any]:
    results = _new_platform_results()

    def fail(reason: str, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        results["status"] = "failed"
        results["discovery_errors"].append(reason)
        print(f"Platform discovery error: {reason}")
        if evidence is not None:
            print("Platform popup DOM evidence:")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return results

    if not _is_creator_search_url(page.url) or not _creator_search_page_responsive(page):
        return fail("Creator Search page is not accessible at a valid /creators route.")

    _report_offline_notice(page, "before platform discovery")
    platform_buttons = page.get_by_role(
        "button",
        name=re.compile(r"^platform(?:\s*[·•]\s*\d+)?$", re.IGNORECASE),
    )
    visible_buttons = [
        platform_buttons.nth(index)
        for index in range(platform_buttons.count())
        if platform_buttons.nth(index).is_visible()
    ]
    if len(visible_buttons) != 1 or not visible_buttons[0].is_enabled():
        return fail(
            "Expected one enabled visible Platform filter button.",
            {"visible_platform_button_count": len(visible_buttons)},
        )

    trigger = visible_buttons[0]
    trigger_evidence = _begin_filter_popup_snapshot(trigger)
    if trigger_evidence["already_open"]:
        return fail(
            "The Platform popup is already open; no click was made to avoid toggling it closed.",
            trigger_evidence,
        )
    try:
        trigger.click()
        _wait_for_filter_popup(page)
        _report_offline_notice(page, "after opening Platform popup")
        if not _creator_search_page_responsive(page):
            return fail("Creator Search page became unresponsive after opening Platform.")
        structure = _inspect_filter_popup_structure(page)
        if (
            structure["ambiguous"] or
            not structure["container_path"] or
            not structure["popup_root_path"] or
            structure["option_count"] < 1
        ):
            return fail(
                "The Platform options container could not be uniquely identified.",
                structure,
            )
        container = page.locator("body").locator(
            f"xpath={structure['container_path']}"
        )
        if container.count() != 1 or not container.is_visible():
            return fail(
                "The identified Platform options container is not uniquely visible.",
                structure,
            )
        scroller: Optional[Locator] = None
        if structure["scroller_path"]:
            scroller = page.locator("body").locator(
                f"xpath={structure['scroller_path']}"
            )
            if scroller.count() != 1 or not scroller.is_visible():
                return fail(
                    "The Platform options scroller is not uniquely visible.",
                    structure,
                )
        platforms, scrolling_completed, duplicates_found, error = (
            _collect_niche_names(page, container, scroller)
        )
        results.update({
            "total_platforms": len(platforms),
            "platforms": platforms,
            "status": (
                "completed"
                if platforms and scrolling_completed and error is None
                else "failed"
            ),
            "scrolling_completed": scrolling_completed,
            "duplicates_found": duplicates_found,
        })
        if error:
            results["discovery_errors"].append(error)
        if not platforms:
            results["discovery_errors"].append(
                "No selectable Platform options were collected."
            )
        if results["status"] != "completed":
            print("Platform options container DOM evidence:")
            print(container.evaluate("(element) => element.outerHTML"))
        popup_root = page.locator("body").locator(
            f"xpath={structure['popup_root_path']}"
        )
        if popup_root.count() == 1 and popup_root.is_visible():
            _close_filter_popup(page, popup_root)
        return results
    except PlaywrightError as error:
        return fail(f"Could not inspect Platform options: {error}")


def _new_follower_preset_results() -> Dict[str, Any]:
    return {
        "total_presets": 0,
        "presets": [],
        "status": "not_started",
        "scrolling_completed": False,
        "duplicates_found": False,
        "discovery_errors": [],
        "popup_input_evidence": [],
    }


def _parse_follower_count(value: str) -> Optional[int]:
    match = re.fullmatch(
        r"\s*([\d,]+(?:\.\d+)?)\s*(k|m|b|thousand|million|billion)?"
        r"\s*(?:followers?)?\s*",
        value,
        re.IGNORECASE,
    )
    if not match:
        return None
    amount = float(match.group(1).replace(",", ""))
    unit = (match.group(2) or "").casefold()
    multiplier = {
        "": 1,
        "k": 1_000,
        "thousand": 1_000,
        "m": 1_000_000,
        "million": 1_000_000,
        "b": 1_000_000_000,
        "billion": 1_000_000_000,
    }[unit]
    return int(round(amount * multiplier))


def _follower_text_values(
    text: str,
) -> Tuple[Optional[int], Optional[int], Optional[bool], bool]:
    quantity = (
        r"[\d,]+(?:\.\d+)?\s*"
        r"(?:k|m|b|thousand|million|billion)?"
    )
    range_matches = list(re.finditer(
        rf"(?P<minimum>{quantity})\s*(?:-|–|—|−|\bto\b)\s*"
        rf"(?P<maximum>{quantity})",
        text,
        re.IGNORECASE,
    ))
    open_matches = list(re.finditer(
        rf"(?P<minimum>{quantity})\s*(?:\+|plus\b|and\s+up\b|or\s+more\b)",
        text,
        re.IGNORECASE,
    ))
    if len(range_matches) == 1 and not open_matches:
        range_match = range_matches[0]
        minimum = _parse_follower_count(range_match.group("minimum"))
        maximum = _parse_follower_count(range_match.group("maximum"))
        if minimum is not None and maximum is not None:
            return minimum, maximum, False, True
        return None, None, None, False
    if len(open_matches) == 1 and not range_matches:
        open_match = open_matches[0]
        minimum = _parse_follower_count(open_match.group("minimum"))
        if minimum is not None:
            return minimum, None, True, True
    return None, None, None, False


def _follower_preset_name(record: Dict[str, Any]) -> Tuple[str, str]:
    value_range = re.compile(
        r"[\d,]+(?:\.\d+)?\s*"
        r"(?:k|m|b|thousand|million|billion)?\s*"
        r"(?:-|–|—|−|\bto\b)\s*[\d,]+(?:\.\d+)?\s*"
        r"(?:k|m|b|thousand|million|billion)?",
        re.IGNORECASE,
    )
    open_ended = re.compile(
        r"[\d,]+(?:\.\d+)?\s*"
        r"(?:k|m|b|thousand|million|billion)?\s*"
        r"(?:\+|plus\b|and\s+up\b|or\s+more\b)",
        re.IGNORECASE,
    )

    def clean_candidate(text: str) -> str:
        text = value_range.sub(" ", text)
        text = open_ended.sub(" ", text)
        text = re.sub(r"\bfollowers?\b", " ", text, flags=re.IGNORECASE)
        return " ".join(text.split()).strip(" \t\r\n()[]{}:;,.–—−-")

    for source, value in (
        ("visible option text", record.get("display_text", "")),
        ("accessible name", record.get("aria_label", "")),
        ("title attribute", record.get("title", "")),
        ("single-option DOM context", record.get("context_text", "")),
    ):
        for line in str(value).splitlines():
            candidate = clean_candidate(line)
            if candidate:
                return candidate, source
    return "", ""


def _derive_follower_preset_values(
    record: Dict[str, Any],
) -> Tuple[Optional[int], Optional[int], Optional[bool], List[str], Optional[str]]:
    display_text = str(record.get("display_text", ""))
    minimum, maximum, open_ended, found = _follower_text_values(display_text)
    if not found:
        return (
            None,
            None,
            None,
            [],
            "Could not parse a complete follower range from this preset's display text.",
        )
    return (
        minimum,
        maximum,
        open_ended,
        ["individual preset display text"],
        None,
    )


def _collect_follower_option_records(
    page: Page,
    container: Locator,
    scroller: Optional[Locator],
) -> Tuple[List[Dict[str, Any]], bool, bool, List[str]]:
    presets_by_name: Dict[str, Dict[str, Any]] = {}
    first_element_by_name: Dict[str, int] = {}
    seen_element_names = set()
    duplicates_found = False
    errors: List[str] = []

    def collect_visible_options() -> None:
        nonlocal duplicates_found
        records = container.evaluate(
            """container => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const selector =
                    "button, [role='button'], [role='option'], [role='checkbox'], " +
                    "[role='radio'], input[type='checkbox'], input[type='radio']";
                const actionName =
                    /^(apply(?: filters?)?|clear|reset|search|close|cancel|back|followers?|select all|deselect all)$/i;
                const nameOf = element => normalize(
                    element.getAttribute("aria-label") ||
                    element.getAttribute("title") ||
                    (element.labels && Array.from(element.labels)
                        .map(label => label.innerText || label.textContent)
                        .join(" ")) ||
                    element.innerText ||
                    element.textContent
                );
                const enabled = element =>
                    !element.disabled &&
                    element.getAttribute("aria-disabled") !== "true";
                const selectableElements = Array.from(
                    container.querySelectorAll(selector)
                ).filter(element =>
                    visible(element) && enabled(element) &&
                    nameOf(element) && !actionName.test(nameOf(element))
                );
                const optionElements = selectableElements.filter(element => {
                    const name = nameOf(element);
                    for (
                        let ancestor = element.parentElement;
                        ancestor && container.contains(ancestor);
                        ancestor = ancestor.parentElement
                    ) {
                        if (
                            selectableElements.includes(ancestor) &&
                            nameOf(ancestor) === name
                        ) return false;
                    }
                    return true;
                });
                window.__followerOptionElementIds =
                    window.__followerOptionElementIds || new WeakMap();
                window.__followerOptionElementSequence =
                    window.__followerOptionElementSequence || 0;
                const attributesOf = (element, source) =>
                    Array.from(element.attributes)
                        .filter(attribute =>
                            /^(data-|aria-|min$|max$|value$|name$)/i.test(attribute.name)
                        )
                        .map(attribute => ({
                            source,
                            name: attribute.name,
                            value: attribute.value,
                        }));
                return optionElements.map(element => {
                    if (!window.__followerOptionElementIds.has(element)) {
                        window.__followerOptionElementSequence += 1;
                        window.__followerOptionElementIds.set(
                            element,
                            window.__followerOptionElementSequence
                        );
                    }
                    let context = element.parentElement;
                    for (let depth = 0; context && depth < 5; depth++) {
                        const contextOptions = optionElements.filter(
                            node => context.contains(node)
                        );
                        if (contextOptions.length === 1) break;
                        context = context.parentElement;
                    }
                    context = context || element.parentElement || element;
                    const associatedInputs = Array.from(
                        context.querySelectorAll("input, textarea, select")
                    ).map(input => ({
                        tag_name: input.tagName.toLowerCase(),
                        type: input.getAttribute("type") || "",
                        value: "value" in input ? input.value || "" : "",
                        placeholder: input.getAttribute("placeholder") || "",
                        aria_label: input.getAttribute("aria-label") || "",
                        name: input.getAttribute("name") || "",
                        visible: visible(input),
                        label_text: input.labels
                            ? Array.from(input.labels).map(label =>
                                normalize(label.innerText || label.textContent)
                            ).join(" ")
                            : "",
                        attributes: attributesOf(input, "associated input"),
                    }));
                    return {
                        element_id: window.__followerOptionElementIds.get(element),
                        display_text: normalize(
                            element.innerText || element.textContent
                        ),
                        aria_label: element.getAttribute("aria-label") || "",
                        title: element.getAttribute("title") || "",
                        role: element.getAttribute("role") ||
                            (element.tagName.toLowerCase() === "button"
                                ? "button"
                                : element.tagName.toLowerCase()),
                        attributes: [
                            ...attributesOf(element, "preset option"),
                            ...attributesOf(context, "single-option DOM context"),
                        ],
                        context_text: normalize(
                            context.innerText || context.textContent
                        ),
                        associated_inputs: associatedInputs,
                        option_html: element.outerHTML.slice(0, 1800),
                        context_html: context.outerHTML.slice(0, 3000),
                    };
                });
            }"""
        )
        for record in records:
            name, name_source = _follower_preset_name(record)
            if not name:
                errors.append(
                    "A selectable follower option had no reliably identifiable display name."
                )
                continue
            element_id = record["element_id"]
            signature = (element_id, name)
            if signature in seen_element_names:
                continue
            seen_element_names.add(signature)
            (
                minimum,
                maximum,
                max_is_open_ended,
                value_sources,
                value_note,
            ) = _derive_follower_preset_values(record)
            if name in presets_by_name:
                if first_element_by_name[name] != element_id:
                    duplicates_found = True
                    existing = presets_by_name[name]
                    if (
                        existing["min_followers"] != minimum or
                        existing["max_followers"] != maximum or
                        existing["max_is_open_ended"] != max_is_open_ended
                    ):
                        errors.append(
                            f"Duplicate preset name {name!r} had conflicting "
                            "follower-range evidence."
                        )
                continue

            first_element_by_name[name] = element_id
            presets_by_name[name] = {
                "name": name,
                "min_followers": minimum,
                "max_followers": maximum,
                "max_is_open_ended": max_is_open_ended,
                "value_note": value_note,
                "evidence": {
                    "name_source": name_source,
                    "option_text": record["display_text"],
                    "accessible_name": record["aria_label"],
                    "title": record["title"],
                    "context_text": record["context_text"],
                    "value_sources": value_sources,
                    "attributes": record["attributes"],
                    "associated_inputs": record["associated_inputs"],
                    "option_html": record["option_html"],
                    "context_html": record["context_html"],
                },
            }

    scroll_metrics = (
        scroller.evaluate(
            """element => ({
                top: element.scrollTop,
                scroll_height: element.scrollHeight,
                client_height: element.clientHeight,
                overflow_y: getComputedStyle(element).overflowY,
            })"""
        )
        if scroller is not None
        else None
    )
    is_scrollable = bool(
        scroll_metrics and
        scroll_metrics["scroll_height"] > scroll_metrics["client_height"] + 1 and
        scroll_metrics["overflow_y"] in {"auto", "scroll"}
    )

    try:
        if is_scrollable and scroller is not None:
            scroller.evaluate("(element) => { element.scrollTop = 0; }")
            page.wait_for_timeout(120)
        collect_visible_options()

        if not is_scrollable:
            return (
                list(presets_by_name.values()),
                True,
                duplicates_found,
                list(dict.fromkeys(errors)),
            )

        stable_bottom_checks = 0
        for _ in range(400):
            metrics = scroller.evaluate(
                """element => ({
                    top: element.scrollTop,
                    max_top: Math.max(
                        0,
                        element.scrollHeight - element.clientHeight
                    ),
                    scroll_height: element.scrollHeight,
                    client_height: element.clientHeight,
                })"""
            )
            previous_height = metrics["scroll_height"]
            previous_count = len(presets_by_name)
            if metrics["top"] >= metrics["max_top"] - 1:
                page.wait_for_timeout(250)
                collect_visible_options()
                settled = scroller.evaluate(
                    """element => ({
                        top: element.scrollTop,
                        max_top: Math.max(
                            0,
                            element.scrollHeight - element.clientHeight
                        ),
                        scroll_height: element.scrollHeight,
                    })"""
                )
                if (
                    settled["top"] >= settled["max_top"] - 1 and
                    settled["scroll_height"] == previous_height and
                    len(presets_by_name) == previous_count
                ):
                    stable_bottom_checks += 1
                else:
                    stable_bottom_checks = 0
                if stable_bottom_checks >= 2:
                    return (
                        list(presets_by_name.values()),
                        True,
                        duplicates_found,
                        list(dict.fromkeys(errors)),
                    )
                continue

            next_top = min(
                metrics["top"] + max(1, metrics["client_height"] * 0.7),
                metrics["max_top"],
            )
            scroller.evaluate(
                "(element, top) => { element.scrollTop = top; }",
                next_top,
            )
            page.wait_for_timeout(160)
            updated_top = scroller.evaluate("(element) => element.scrollTop")
            if updated_top <= metrics["top"] + 0.5:
                errors.append(
                    "The follower preset options container could not advance while scrolling."
                )
                return (
                    list(presets_by_name.values()),
                    False,
                    duplicates_found,
                    list(dict.fromkeys(errors)),
                )
            collect_visible_options()

        errors.append(
            "The follower preset options container reached the scroll safety limit."
        )
        return (
            list(presets_by_name.values()),
            False,
            duplicates_found,
            list(dict.fromkeys(errors)),
        )
    except PlaywrightError as error:
        errors.append(f"Could not collect follower preset DOM data: {error}")
        return (
            list(presets_by_name.values()),
            False,
            duplicates_found,
            list(dict.fromkeys(errors)),
        )


def _discover_follower_presets(page: Page) -> Dict[str, Any]:
    results = _new_follower_preset_results()

    def fail(reason: str, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        results["status"] = "failed"
        results["discovery_errors"].append(reason)
        print(f"Follower preset discovery error: {reason}")
        if evidence is not None:
            print("Follower filter DOM evidence:")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return results

    if not _is_creator_search_url(page.url) or not _creator_search_page_responsive(page):
        return fail("Creator Search page is not accessible at a valid /creators route.")

    _report_offline_notice(page, "before follower preset discovery")
    follower_buttons = page.get_by_role(
        "button",
        name=re.compile(r"\bfollowers?\b", re.IGNORECASE),
    )
    visible_buttons = [
        follower_buttons.nth(index)
        for index in range(follower_buttons.count())
        if follower_buttons.nth(index).is_visible()
    ]
    exact_buttons = [
        button
        for button in visible_buttons
        if " ".join(button.inner_text().split()).casefold()
        in {"follower", "followers"}
    ]
    if len(exact_buttons) == 1:
        follower_button = exact_buttons[0]
    elif len(visible_buttons) == 1:
        follower_button = visible_buttons[0]
    else:
        evidence = page.locator("body").evaluate(
            """body => Array.from(body.querySelectorAll("button, [role='button']"))
                .filter(button => {
                    const style = getComputedStyle(button);
                    const text = (button.innerText || button.textContent || "")
                        .replace(/\\s+/g, " ").trim();
                    const ariaLabel = button.getAttribute("aria-label") || "";
                    const title = button.getAttribute("title") || "";
                    return /\\bfollowers?\\b/i.test(
                        `${text} ${ariaLabel} ${title}`
                    ) &&
                        button.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                })
                .map(button => ({
                    text: (button.innerText || button.textContent || "")
                        .replace(/\\s+/g, " ").trim(),
                    aria_label: button.getAttribute("aria-label") || "",
                    title: button.getAttribute("title") || "",
                    class_name: button.className || "",
                    outer_html: button.outerHTML,
                }))"""
        )
        return fail(
            "Could not uniquely identify one visible follower filter button.",
            {"visible_follower_button_candidates": evidence},
        )

    if not follower_button.is_enabled():
        return fail(
            "The visible follower filter button is disabled.",
            {"button_html": follower_button.evaluate("(element) => element.outerHTML")},
        )

    trigger_evidence = _begin_filter_popup_snapshot(follower_button)
    if trigger_evidence["already_open"]:
        if trigger_evidence["visible_popup_root_count"] == 0:
            return fail(
                "Follower filter reports an open popup, but its DOM root could not be identified.",
                trigger_evidence,
            )
        print("Follower popup is already open; inspecting it without clicking.")
    else:
        if trigger_evidence["visible_popup_root_count"] > 0:
            return fail(
                "A popup is already visible but is not linked to the follower filter; "
                "no control was clicked.",
                trigger_evidence,
            )
        try:
            follower_button.click()
            _wait_for_filter_popup(page)
        except PlaywrightError as error:
            evidence = {
                "trigger": trigger_evidence,
                "page_url": page.url,
                "body_html_excerpt": page.locator("body").evaluate(
                    "(body) => body.innerHTML.slice(0, 10000)"
                ),
            }
            return fail(f"Could not open the follower filter popup: {error}", evidence)

    _report_offline_notice(page, "after follower popup inspection")
    if not _creator_search_page_responsive(page):
        return fail("Creator Search page became unresponsive after opening Followers.")

    try:
        structure = _inspect_filter_popup_structure(page)
    except PlaywrightError as error:
        return fail(f"Could not inspect the follower filter DOM: {error}")
    print("Inspected follower filter popup structure:")
    print(json.dumps(structure, ensure_ascii=False, indent=2))
    if (
        structure["ambiguous"] or
        not structure["container_path"] or
        structure["option_count"] < 1
    ):
        return fail(
            "Follower preset options container could not be uniquely identified.",
            structure,
        )

    container = page.locator("body").locator(
        f"xpath={structure['container_path']}"
    )
    if container.count() != 1 or not container.is_visible():
        return fail(
            "The identified follower preset options container is not uniquely visible.",
            structure,
        )

    scroller: Optional[Locator] = None
    if structure["scroller_path"]:
        scroller = page.locator("body").locator(
            f"xpath={structure['scroller_path']}"
        )
        if scroller.count() != 1 or not scroller.is_visible():
            return fail(
                "The follower preset options scroller is not uniquely visible.",
                structure,
            )

    results["popup_input_evidence"] = structure.get(
        "popup_input_evidence",
        [],
    )
    presets, scrolling_completed, duplicates_found, errors = (
        _collect_follower_option_records(page, container, scroller)
    )
    popup_root_path = structure.get("popup_root_path")
    if not isinstance(popup_root_path, str) or not popup_root_path:
        return fail(
            "The follower popup root could not be identified for safe closing.",
            structure,
        )
    popup_root = page.locator("body").locator(
        f"xpath={popup_root_path}"
    )
    if popup_root.count() != 1 or not popup_root.is_visible():
        return fail(
            "The follower popup could not be uniquely closed after discovery.",
            structure,
        )
    try:
        _close_filter_popup(page, popup_root)
    except PlaywrightError as error:
        return fail(
            f"Could not close the follower popup after discovery: {error}"
        )
    results.update({
        "total_presets": len(presets),
        "presets": presets,
        "scrolling_completed": scrolling_completed,
        "duplicates_found": duplicates_found,
        "discovery_errors": errors,
        "status": (
            "completed"
            if presets and scrolling_completed and not errors
            else "failed"
        ),
    })
    if not presets and not errors:
        results["discovery_errors"].append(
            "No follower presets were collected from the verified options container."
        )
    if results["status"] != "completed":
        print("Follower preset options container DOM evidence:")
        print(container.evaluate("(element) => element.outerHTML"))
    return results


def _print_follower_preset_report(results: Dict[str, Any]) -> None:
    print("\nKRIYAH FOLLOWER PRESET DISCOVERY REPORT")
    print(f"Total presets discovered: {results['total_presets']}")
    print("All preset names and follower values:")
    for preset in results["presets"]:
        print(
            f"- {preset['name']}: min={preset['min_followers']}, "
            f"max={preset['max_followers']}, "
            f"max_is_open_ended={preset['max_is_open_ended']}"
        )
        if preset["value_note"]:
            print(f"  Value note: {preset['value_note']}")
    print(
        "Scrolling completed: "
        f"{'Yes' if results['scrolling_completed'] else 'No'}"
    )
    print(
        "Duplicate names found: "
        f"{'Yes' if results['duplicates_found'] else 'No'}"
    )
    print(f"Discovery status: {results['status']}")
    print(f"JSON output: {FOLLOWER_PRESETS_JSON_PATH}")
    if results["discovery_errors"]:
        print("Discovery errors:")
        for error in results["discovery_errors"]:
            print(f"- {error}")
    else:
        print("Discovery errors: None")


def _print_niche_report(results: Dict[str, Any]) -> None:
    print("\nKRIYAH NICHE DISCOVERY REPORT")
    print(f"Total niches discovered: {results['total_niches']}")
    print("All niche names:")
    print(json.dumps(results["niches"], ensure_ascii=False, indent=2))
    print(
        "Scrolling completed: "
        f"{'Yes' if results['scrolling_completed'] else 'No'}"
    )
    print(
        "Duplicate names found: "
        f"{'Yes' if results['duplicates_found'] else 'No'}"
    )
    print(f"JSON output: {NICHES_JSON_PATH}")
    if results["discovery_errors"]:
        print("Discovery errors:")
        for error in results["discovery_errors"]:
            print(f"- {error}")
    else:
        print("Discovery errors: None")


class SearchAttemptError(RuntimeError):
    def __init__(self, message: str, *, fatal: bool = True) -> None:
        super().__init__(message)
        self.fatal = fatal


def _normalized_button_text(button: Locator) -> str:
    return " ".join(button.inner_text().split())


def _buttons_with_exact_text(container: Locator, text: str) -> List[Locator]:
    buttons = container.locator("button")
    matches = []
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if button.is_visible() and _normalized_button_text(button) == text:
            matches.append(button)
    return matches


def _follower_option_dom_evidence(
    popup_root: Locator,
) -> List[Dict[str, Any]]:
    buttons = popup_root.locator("button")
    evidence = []
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if not button.is_visible():
            continue
        text = _normalized_button_text(button)
        if not _follower_text_values(text)[3]:
            continue
        evidence.append(
            button.evaluate(
                """element => ({
                    text: (element.innerText || element.textContent || "")
                        .replace(/\\s+/g, " ").trim(),
                    class_name: element.getAttribute("class") || "",
                    attributes: Object.fromEntries(
                        Array.from(element.attributes).map(attribute =>
                            [attribute.name, attribute.value]
                        )
                    ),
                    outer_html: element.outerHTML,
                })"""
            )
        )
    return evidence


def _follower_option_selection_states(
    popup_root: Locator,
) -> List[Dict[str, Any]]:
    options = _follower_option_dom_evidence(popup_root)
    class_signatures = [option["class_name"] for option in options]
    states = []
    explicit_selected_values = {"true", "selected", "checked", "on", "active"}
    explicit_unselected_values = {"false", "unselected", "unchecked", "off"}
    observed_unselected_classes = {
        "border-border",
        "bg-card",
        "text-muted-foreground",
    }

    for option in options:
        attributes = option["attributes"]
        selected_attributes = []
        unselected_attributes = []
        for name in (
            "aria-pressed",
            "aria-selected",
            "aria-checked",
            "data-selected",
            "data-state",
        ):
            value = attributes.get(name)
            if not isinstance(value, str):
                continue
            normalized = value.strip().casefold()
            if normalized in explicit_selected_values:
                selected_attributes.append(f'{name}="{value}"')
            elif normalized in explicit_unselected_values:
                unselected_attributes.append(f'{name}="{value}"')

        classes = set(option["class_name"].split())
        has_observed_unselected_classes = observed_unselected_classes <= classes
        target_class = option["class_name"]
        other_class_signatures = [
            signature
            for other in options
            if other["text"] != option["text"]
            for signature in [other["class_name"]]
        ]
        unique_class_outlier = (
            len(other_class_signatures) >= 2
            and len(set(other_class_signatures)) == 1
            and target_class != other_class_signatures[0]
        )

        if selected_attributes:
            status = "Yes"
        elif unselected_attributes:
            status = "No"
        elif unique_class_outlier:
            status = "Yes"
        elif has_observed_unselected_classes:
            status = "No"
        else:
            status = "Unverified"

        states.append({
            **option,
            "status": status,
            "selected_attributes": selected_attributes,
            "unselected_attributes": unselected_attributes,
            "observed_unselected_classes": has_observed_unselected_classes,
            "unique_class_outlier": unique_class_outlier,
        })
    return states


def _visible_follower_popup(page: Page) -> Locator:
    dialogs = page.get_by_role("dialog")
    visible_dialogs = [
        dialogs.nth(index)
        for index in range(dialogs.count())
        if dialogs.nth(index).is_visible()
    ]
    if len(visible_dialogs) != 1:
        raise SearchAttemptError(
            "Could not uniquely re-locate the visible Followers popup."
        )
    return visible_dialogs[0]


def _wait_for_follower_option_selected(
    page: Page,
    option_text: str,
) -> None:
    page.wait_for_function(
        """targetText => {
            const normalize = value =>
                (value || "").replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const dialogs = Array.from(
                document.querySelectorAll('[role="dialog"]')
            ).filter(visible);
            if (dialogs.length !== 1) return false;
            const options = Array.from(
                dialogs[0].querySelectorAll("button")
            ).filter(button =>
                visible(button) &&
                /[\\d,]+(?:\\.\\d+)?\\s*(?:k|m|b|thousand|million|billion)?\\s*(?:-|–|—|−|to)\\s*[\\d,]+(?:\\.\\d+)?\\s*(?:k|m|b|thousand|million|billion)?|[\\d,]+(?:\\.\\d+)?\\s*(?:k|m|b|thousand|million|billion)?\\s*(?:\\+|plus|and\\s+up|or\\s+more)/i.test(
                    normalize(button.innerText || button.textContent)
                )
            );
            const matches = options.filter(button =>
                normalize(button.innerText || button.textContent) === targetText
            );
            if (matches.length !== 1) return false;
            const target = matches[0];
            const values = [
                target.getAttribute("aria-pressed"),
                target.getAttribute("aria-selected"),
                target.getAttribute("aria-checked"),
                target.getAttribute("data-selected"),
                target.getAttribute("data-state"),
            ].filter(value => value !== null).map(value => value.toLowerCase());
            if (values.some(value =>
                /^(true|selected|checked|on|active)$/.test(value)
            )) return true;
            if (values.some(value =>
                /^(false|unselected|unchecked|off)$/.test(value)
            )) return false;
            const peers = options.filter(option => option !== target);
            if (peers.length >= 2) {
                const signatures = peers.map(option =>
                    option.getAttribute("class") || ""
                );
                if (
                    signatures.every(signature => signature === signatures[0]) &&
                    (target.getAttribute("class") || "") !== signatures[0]
                ) return true;
            }
            return false;
        }""",
        arg=option_text,
        timeout=7000,
    )


def _select_verified_follower_option(
    page: Page,
    container: Locator,
    text: str,
    description: str,
) -> Dict[str, Any]:
    matches = _buttons_with_exact_text(container, text)
    if len(matches) != 1:
        raise SearchAttemptError(
            f"Could not uniquely identify {description}; found {len(matches)} exact buttons."
        )
    button = matches[0]
    if not button.is_enabled():
        raise SearchAttemptError(f"{description} is disabled.")

    current_popup = _visible_follower_popup(page)
    states = _follower_option_selection_states(current_popup)
    target_states = [state for state in states if state["text"] == text]
    if len(target_states) != 1:
        raise SearchAttemptError(
            f"Could not uniquely inspect {description}. Follower option DOM "
            f"evidence: {json.dumps(states, ensure_ascii=False)}"
        )

    target_state = target_states[0]
    if target_state["status"] == "Unverified":
        raise SearchAttemptError(
            f"Could not determine whether {description} is selected from "
            "the exposed UI state. Follower option DOM evidence: "
            f"{json.dumps(states, ensure_ascii=False)}"
        )
    if target_state["status"] == "No":
        try:
            button.scroll_into_view_if_needed()
            button.click()
            _wait_for_follower_option_selected(page, text)
        except PlaywrightError as error:
            try:
                fresh_popup = _visible_follower_popup(page)
                fresh_states = _follower_option_selection_states(fresh_popup)
            except (PlaywrightError, SearchAttemptError) as evidence_error:
                fresh_states = [{
                    "evidence_error": type(evidence_error).__name__,
                }]
            raise SearchAttemptError(
                f"{description} did not reach a verified selected state. "
                "Fresh follower option DOM evidence: "
                f"{json.dumps(fresh_states, ensure_ascii=False)}"
            ) from error

    fresh_popup = _visible_follower_popup(page)
    fresh_states = _follower_option_selection_states(fresh_popup)
    selected_states = [
        state for state in fresh_states if state["status"] == "Yes"
    ]
    fresh_target = [
        state for state in selected_states if state["text"] == text
    ]
    if len(fresh_target) != 1 or len(selected_states) != 1:
        raise SearchAttemptError(
            f"{description} was not uniquely verified after selection. "
            "Fresh follower option DOM evidence: "
            f"{json.dumps(fresh_states, ensure_ascii=False)}"
        )
    return fresh_target[0]


def _wait_for_selected_button(
    page: Page,
    button: Locator,
    *,
    stable_container: Optional[Locator] = None,
    exact_text: Optional[str] = None,
) -> None:
    if stable_container is not None and exact_text is not None:
        page.wait_for_function(
            """text => {
                const normalize = value =>
                    (value || "").replace(/\\s+/g, " ").trim();
                    const visible = element => {
                        const style = getComputedStyle(element);
                        return element.getClientRects().length > 0 &&
                            style.visibility !== "hidden" &&
                            style.display !== "none";
                    };
                    const dialogs = Array.from(
                        document.querySelectorAll('[role="dialog"]')
                    ).filter(visible);
                    if (dialogs.length !== 1) return false;
                    const containers = Array.from(
                        dialogs[0].querySelectorAll("div")
                    ).filter(element =>
                        visible(element) &&
                        ["flex", "flex-wrap", "gap-1.5"].every(name =>
                            element.classList.contains(name)
                        )
                    );
                    if (containers.length !== 1) return false;
                    const matches = Array.from(
                        containers[0].querySelectorAll("button")
                    ).filter(option =>
                        visible(option) &&
                        normalize(option.innerText || option.textContent) === text
                    );
                    return matches.length === 1 &&
                        matches[0].getAttribute("aria-pressed") === "true";
            }""",
            arg=exact_text,
            timeout=7000,
        )
        return

    button.evaluate(
        "(element) => { window.__kriyahPendingSelection = element; }"
    )
    try:
        page.wait_for_function(
            """() => {
                const element = window.__kriyahPendingSelection;
                if (!element || !element.isConnected) return false;
                const classes = element.classList;
                if (
                    ["border-primary", "bg-brand-soft", "text-primary"]
                        .every(name => classes.contains(name))
                ) return true;
                return [
                    "aria-pressed", "aria-selected", "aria-checked",
                    "data-selected", "data-state",
                ].some(name =>
                    /^(true|selected|checked|on|active)$/i.test(
                        element.getAttribute(name) || ""
                    )
                );
            }""",
            timeout=7000,
        )
    finally:
        page.evaluate("() => { delete window.__kriyahPendingSelection; }")


def _niche_button_evidence(
    container: Locator,
    exact_text: str,
) -> Dict[str, Any]:
    matches = _buttons_with_exact_text(container, exact_text)
    evidence: Dict[str, Any] = {
        "exact_text": exact_text,
        "visible_match_count": len(matches),
    }
    if len(matches) != 1:
        return evidence
    try:
        button_evidence = matches[0].evaluate(
            """element => {
                const describe = node => node ? ({
                    tag: node.tagName.toLowerCase(),
                    id: node.id || "",
                    role: node.getAttribute("role") || "",
                    aria_label: node.getAttribute("aria-label") || "",
                    class: typeof node.className === "string"
                        ? node.className
                        : "",
                    text: (node.innerText || node.textContent || "")
                        .replace(/\\s+/g, " ").trim().slice(0, 160),
                }) : null;
                const previous = window.__kriyahNicheTargetBefore || null;
                const rect = element.getBoundingClientRect();
                const x = rect.left + rect.width / 2;
                const y = rect.top + rect.height / 2;
                const topmost = document.elementFromPoint(x, y);
                const parentChain = (() => {
                    const chain = [];
                    for (
                        let node = element, depth = 0;
                        node && depth < 4;
                        node = node.parentElement, depth++
                    ) chain.push(describe(node));
                    return chain;
                })();
                return {
                    node: {
                        connected: element.isConnected,
                        same_as_before: previous ? previous === element : null,
                        before_node_connected: previous
                            ? previous.isConnected
                            : null,
                    },
                    text: (element.innerText || element.textContent || "")
                        .replace(/\\s+/g, " ").trim(),
                    aria_pressed: element.getAttribute("aria-pressed"),
                    class: element.getAttribute("class") || "",
                    disabled: element.disabled ||
                        element.getAttribute("aria-disabled") === "true",
                    outer_html: element.outerHTML.slice(0, 1200),
                    parent_chain: parentChain,
                    click_point: {
                        x: Math.round(x),
                        y: Math.round(y),
                        topmost: describe(topmost),
                        topmost_within_target: Boolean(
                            topmost &&
                            (topmost === element || element.contains(topmost))
                        ),
                    },
                };
            }"""
        )
    except PlaywrightError as error:
        evidence["capture_error"] = (
            f"{type(error).__name__}: "
            f"{_redact_diagnostic_text(str(error))}"
        )
        return evidence
    evidence["button"] = button_evidence
    return evidence


def _start_niche_click_probe(button: Locator) -> None:
    button.evaluate(
        """element => {
            const describe = node => node ? ({
                tag: node.tagName.toLowerCase(),
                id: node.id || "",
                role: node.getAttribute("role") || "",
                aria_label: node.getAttribute("aria-label") || "",
                class: typeof node.className === "string"
                    ? node.className
                    : "",
                text: (node.innerText || node.textContent || "")
                    .replace(/\\s+/g, " ").trim().slice(0, 160),
            }) : null;
            window.__kriyahNicheTargetBefore = element;
            const probe = {target: element, event: null};
            const capture = event => {
                const rect = element.getBoundingClientRect();
                const withinTargetRect =
                    event.clientX >= rect.left &&
                    event.clientX <= rect.right &&
                    event.clientY >= rect.top &&
                    event.clientY <= rect.bottom;
                const path = event.composedPath();
                if (!withinTargetRect && !path.includes(element)) return;
                probe.event = {
                    target_hit: path.includes(element),
                    target_is_event_target: event.target === element,
                    event_target: describe(event.target),
                    composed_path: path.slice(0, 6)
                        .filter(node => node instanceof HTMLElement)
                        .map(describe),
                    x: Math.round(event.clientX),
                    y: Math.round(event.clientY),
                    default_prevented_at_capture: event.defaultPrevented,
                    default_prevented_after_handlers: null,
                };
            };
            const bubble = event => {
                if (probe.event) {
                    probe.event.default_prevented_after_handlers =
                        event.defaultPrevented;
                }
            };
            probe.capture = capture;
            probe.bubble = bubble;
            document.addEventListener("click", capture, true);
            window.addEventListener("click", bubble);
            window.__kriyahNicheClickProbe = probe;
        }"""
    )


def _read_niche_click_probe(
    page: Page,
    console_events: List[Dict[str, Any]],
) -> Dict[str, Any]:
    try:
        probe = page.evaluate(
            """() => {
                const probe = window.__kriyahNicheClickProbe;
                if (!probe) return {click_event: null};
                return {
                    click_event: probe.event,
                    original_button_connected_after_click:
                        probe.target.isConnected,
                };
            }"""
        )
    except PlaywrightError as error:
        probe = {"probe_read_error": type(error).__name__}
    probe["console_warnings_or_errors"] = console_events
    return probe


def _clear_niche_click_probe(page: Page) -> None:
    try:
        page.evaluate(
            """() => {
                const probe = window.__kriyahNicheClickProbe;
                if (probe) {
                    document.removeEventListener("click", probe.capture, true);
                    window.removeEventListener("click", probe.bubble);
                }
                delete window.__kriyahNicheClickProbe;
                delete window.__kriyahNicheTargetBefore;
            }"""
        )
    except PlaywrightError:
        pass


def _select_verified_niche_button(
    page: Page,
    container: Locator,
    text: str,
    description: str,
) -> Dict[str, Any]:
    initial = _niche_button_evidence(container, text)
    if initial["visible_match_count"] != 1:
        raise SearchAttemptError(
            f"Could not uniquely identify {description} by its exact visible "
            "text before clicking. Evidence: "
            f"{json.dumps(initial, ensure_ascii=False)}"
        )
    before_button = initial.get("button", {})
    before_pressed = before_button.get("aria_pressed")
    if before_pressed == "true":
        print(
            "[Niche selection evidence] "
            + json.dumps(
                {
                    "phase": "before-and-after",
                    "before": initial,
                    "after": initial,
                },
                ensure_ascii=False,
            )
        )
        return {
            **before_button,
            "selection_click_performed": False,
            "selection_before": initial,
            "selection_after": initial,
        }
    if before_pressed != "false":
        raise SearchAttemptError(
            f"Could not safely select {description}: the exact button's "
            "aria-pressed value was not true or false. "
            f"Evidence: {json.dumps(initial, ensure_ascii=False)}"
        )
    if before_button.get("disabled") is True:
        raise SearchAttemptError(
            f"Could not select {description}: the exact button is disabled. "
            f"Evidence: {json.dumps(initial, ensure_ascii=False)}"
        )

    matches = _buttons_with_exact_text(container, text)
    try:
        matches[0].scroll_into_view_if_needed()
        _, click_container = _identify_niche_popup(page)
        before = _niche_button_evidence(click_container, text)
    except (PlaywrightError, SearchAttemptError) as error:
        raise SearchAttemptError(
            f"Could not reacquire {description} immediately before clicking. "
            f"Initial evidence: {json.dumps(initial, ensure_ascii=False)}. "
            f"Reacquisition error: {type(error).__name__}: {error}"
        ) from error
    if before["visible_match_count"] != 1:
        raise SearchAttemptError(
            f"{description} was not uniquely visible immediately before the "
            "click. Initial evidence: "
            f"{json.dumps(initial, ensure_ascii=False)}. "
            f"Before-click evidence: {json.dumps(before, ensure_ascii=False)}"
        )
    before_button = before.get("button", {})
    if before_button.get("aria_pressed") == "true":
        print(
            "[Niche selection evidence] "
            + json.dumps(
                {
                    "phase": "before-and-after",
                    "before": before,
                    "after": before,
                    "note": "Already selected after reacquiring; no click made.",
                },
                ensure_ascii=False,
            )
        )
        return {
            **before_button,
            "selection_click_performed": False,
            "selection_before": before,
            "selection_after": before,
        }
    if (
        before_button.get("aria_pressed") != "false" or
        before_button.get("disabled") is True
    ):
        raise SearchAttemptError(
            f"Could not safely click {description}: immediately-before-click "
            "evidence was not enabled with aria-pressed='false'. "
            f"Evidence: {json.dumps(before, ensure_ascii=False)}"
        )
    matches = _buttons_with_exact_text(click_container, text)
    if len(matches) != 1:
        raise SearchAttemptError(
            f"Could not reacquire one exact visible button for {description} "
            "immediately before clicking."
        )
    console_events: List[Dict[str, Any]] = []

    def capture_console_message(message: Any) -> None:
        try:
            message_type = message.type
            if message_type not in {"warning", "error"}:
                return
            location = message.location or {}
            source_url = location.get("url", "")
            console_events.append({
                "type": message_type,
                "text": _redact_diagnostic_text(message.text),
                "source": _safe_diagnostic_url(source_url)["url"]
                if source_url
                else "",
                "line": location.get("lineNumber"),
            })
        except (PlaywrightError, AttributeError, ValueError) as error:
            console_events.append({
                "capture_error": type(error).__name__,
            })

    click_error: Optional[PlaywrightError] = None
    page.on("console", capture_console_message)
    try:
        _start_niche_click_probe(matches[0])
        matches[0].click()
        _wait_for_selected_button(
            page,
            matches[0],
            stable_container=click_container,
            exact_text=text,
        )
    except PlaywrightError as error:
        click_error = error
    finally:
        try:
            page.remove_listener("console", capture_console_message)
        except PlaywrightError:
            pass

    try:
        _, fresh_container = _identify_niche_popup(page)
        after = _niche_button_evidence(fresh_container, text)
    except SearchAttemptError as error:
        after = {"popup_reacquisition_error": str(error)}
    interaction = _read_niche_click_probe(page, console_events)
    _clear_niche_click_probe(page)
    print(
        "[Niche click interaction diagnostic] "
        + json.dumps(
            {
                "intended_niche": text,
                "initial_evidence": initial,
                "before_click": before,
                "after_click": after,
                "interaction": interaction,
            },
            ensure_ascii=False,
        )
    )
    if click_error is not None:
        raise SearchAttemptError(
            f"Could not complete the single click or state wait for "
            f"{description}. Before-click evidence: "
            f"{json.dumps(before, ensure_ascii=False)}. After-click evidence: "
            f"{json.dumps(after, ensure_ascii=False)}. Interaction evidence: "
            f"{json.dumps(interaction, ensure_ascii=False)}. "
            f"Playwright error: {type(click_error).__name__}: {click_error}"
        ) from click_error

    after_button = after.get("button", {})
    if (
        after.get("visible_match_count") != 1 or
        after_button.get("aria_pressed") != "true"
    ):
        print(
            "[Niche selection evidence] "
            + json.dumps(
                {"phase": "after-click", "before": before, "after": after},
                ensure_ascii=False,
            )
        )
        raise SearchAttemptError(
            f"{description} was clicked once, but the exact button's "
            "aria-pressed state could not be verified as true after React "
            "updated the popup. No second click was attempted. "
            f"Before-click evidence: {json.dumps(before, ensure_ascii=False)}. "
            f"After-click evidence: {json.dumps(after, ensure_ascii=False)}"
        )
    print(
        "[Niche selection evidence] "
        + json.dumps(
            {
                "phase": "before-and-after",
                "before": before,
                "after": after,
            },
            ensure_ascii=False,
        )
    )
    return {
        **after_button,
        "selection_click_performed": True,
        "selection_before": before,
        "selection_after": after,
    }


def _select_verified_button(
    page: Page,
    container: Locator,
    text: str,
    description: str,
    *,
    rerender_safe: bool = False,
    follower_preset: bool = False,
) -> Dict[str, Any]:
    if follower_preset:
        return _select_verified_follower_option(
            page,
            container,
            text,
            description,
        )

    if rerender_safe:
        return _select_verified_niche_button(
            page,
            container,
            text,
            description,
        )
    else:
        matches = _buttons_with_exact_text(container, text)
    if len(matches) != 1:
        raise SearchAttemptError(
            f"Could not uniquely identify {description}; found {len(matches)} exact buttons."
        )
    button = matches[0]
    evidence = _selection_class_evidence(button)
    if rerender_safe:
        aria_pressed = button.get_attribute("aria-pressed")
        if aria_pressed == "true":
            evidence = {**evidence, "status": "Yes"}
            return {
                **evidence,
                "selection_click_performed": False,
            }
        if aria_pressed == "false":
            evidence = {**evidence, "status": "No"}
        else:
            evidence = {**evidence, "status": "Unverified"}
    clicked = False
    if evidence["status"] == "No":
        try:
            button.scroll_into_view_if_needed()
            button.click()
            clicked = True
            if rerender_safe:
                _wait_for_selected_button(
                    page,
                    button,
                    stable_container=container,
                    exact_text=text,
                )
            else:
                _wait_for_selected_button(page, button)
        except PlaywrightError as error:
            if rerender_safe:
                current_buttons = container.get_by_role(
                    "button",
                    name=text,
                    exact=True,
                )
                current_evidence = []
                for index in range(current_buttons.count()):
                    current_button = current_buttons.nth(index)
                    if current_button.is_visible():
                        current_evidence.append(
                            _selection_class_evidence(current_button)
                        )
                raise SearchAttemptError(
                    f"{description} did not reach the live control's "
                    f"aria-pressed='true' state. Current option evidence: "
                    f"{json.dumps(current_evidence, ensure_ascii=False)}"
                ) from error
            raise SearchAttemptError(
                f"Could not select or verify {description}: {error}"
            ) from error
        if rerender_safe:
            exact_buttons = container.get_by_role(
                "button",
                name=text,
                exact=True,
            )
            matches = [
                exact_buttons.nth(index)
                for index in range(exact_buttons.count())
                if (
                    exact_buttons.nth(index).is_visible()
                    and exact_buttons.nth(index).is_enabled()
                )
            ]
        else:
            matches = _buttons_with_exact_text(container, text)
        if len(matches) != 1:
            raise SearchAttemptError(
                f"{description} could not be re-identified after selection."
            )
        button = matches[0]
        evidence = _selection_class_evidence(button)
    elif evidence["status"] != "Yes":
        raise SearchAttemptError(
            f"{description} selection state is ambiguous; no click was made."
        )
    if evidence["status"] != "Yes":
        if rerender_safe:
            raise SearchAttemptError(
                f"{description} did not reach a verified selected state. "
                "Current live option evidence: "
                f"{json.dumps(evidence, ensure_ascii=False)}"
            )
        raise SearchAttemptError(
            f"{description} did not reach a verified selected state."
        )
    return {
        **evidence,
        "selection_click_performed": clicked,
    }


def _pending_status_message_is_visible(status: Locator) -> bool:
    try:
        return bool(status.evaluate(
            """element => {
                const pattern =
                    /\\b\\d+\\s+filter changes?\\s+not applied yet\\b/i;
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const candidates = [element, ...element.querySelectorAll("*")];
                return candidates.some(candidate => {
                    if (!pattern.test(normalize(
                        candidate.innerText || candidate.textContent
                    ))) return false;
                    const rect = candidate.getBoundingClientRect();
                    if (
                        candidate.getClientRects().length === 0 ||
                        rect.width <= 0 ||
                        rect.height <= 0
                    ) return false;
                    for (
                        let current = candidate;
                        current instanceof HTMLElement;
                        current = current.parentElement
                    ) {
                        const style = getComputedStyle(current);
                        if (
                            current.hidden ||
                            current.getAttribute("aria-hidden") === "true" ||
                            style.display === "none" ||
                            style.visibility === "hidden" ||
                            style.visibility === "collapse" ||
                            Number(style.opacity) === 0
                        ) return false;
                    }
                    return true;
                });
            }"""
        ))
    except AttributeError:
        return status.is_visible()


def _pending_filter_status_if_visible(page: Page) -> Optional[Locator]:
    statuses = page.get_by_role("status")
    visible_pending_statuses = []
    status_evidence = []
    for index in range(statuses.count()):
        status = statuses.nth(index)
        status_region_visible = status.is_visible()
        text = " ".join(status.inner_text().split())
        matches_pending_message = bool(
            PENDING_FILTER_STATUS_PATTERN.search(text)
        )
        pending_text_visible = (
            status_region_visible
            and matches_pending_message
            and _pending_status_message_is_visible(status)
        )
        status_evidence.append({
            "visible": status_region_visible,
            "matches_pending_message": matches_pending_message,
            "pending_text_visible": pending_text_visible,
            "text": text,
            "class": status.get_attribute("class") or "",
        })
        if pending_text_visible:
            visible_pending_statuses.append(status)
    if len(visible_pending_statuses) > 1:
        raise SearchAttemptError(
            "Could not uniquely identify the visible pending-filter status "
            f"container containing {PENDING_FILTER_STATUS_MESSAGE!r}. "
            "Only visible status regions containing that exact message are "
            "candidates. Status DOM evidence: "
            f"{json.dumps(status_evidence, ensure_ascii=False)}"
        )
    return visible_pending_statuses[0] if visible_pending_statuses else None


def _location_pending_filter_status(page: Page) -> Locator:
    pending_status = _pending_filter_status_if_visible(page)
    if pending_status is None:
        raise SearchAttemptError(
            "No visible pending-filter status was found containing a "
            "numbered 'filter change(s) not applied yet' message."
        )
    return pending_status


def _location_apply_filters_button(
    pending_filter_status: Locator,
    *,
    allow_disabled: bool = False,
) -> Locator:
    buttons = pending_filter_status.locator("button")
    exact_name_buttons = pending_filter_status.get_by_role(
        "button",
        name="Apply filters",
        exact=True,
    )
    visible_matches = [
        exact_name_buttons.nth(index)
        for index in range(exact_name_buttons.count())
        if exact_name_buttons.nth(index).is_visible()
    ]
    apply_evidence = []
    for index in range(buttons.count()):
        button = buttons.nth(index)
        text = " ".join(button.inner_text().split())
        visible = button.is_visible()
        enabled = button.is_enabled()
        if "apply" in text.casefold() or text == "Apply filters":
            apply_evidence.append({
                "tag": "button",
                "text": text,
                "visible": visible,
                "enabled": enabled,
                "aria_label": button.get_attribute("aria-label") or "",
                "class": button.get_attribute("class") or "",
            })

    evidence_text = json.dumps(apply_evidence, ensure_ascii=False)
    if len(visible_matches) != 1:
        raise SearchAttemptError(
            "Could not uniquely identify one visible button with the exact "
            "accessible name 'Apply filters' inside the pending-filter status "
            "container. Button DOM evidence: "
            f"{evidence_text}"
        )
    button = visible_matches[0]
    button_text = " ".join(button.inner_text().split())
    button_tag = button.evaluate(
        "(element) => element.tagName.toLowerCase()"
    )
    if button_tag != "button" or button_text != "Apply filters":
        raise SearchAttemptError(
            "The exact accessible-name match is not a native button with exact "
            f"visible text 'Apply filters'. DOM evidence: {evidence_text}"
        )
    if not button.is_enabled() and not allow_disabled:
        raise SearchAttemptError(
            "The unique visible Apply filters button inside the pending-filter "
            f"status container is disabled. Button DOM evidence: {evidence_text}"
        )
    return button


def _wait_for_pending_filter_status_clear(
    page: Page,
    timeout_ms: int = 10000,
) -> None:
    page.wait_for_function(
        """message => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const hasVisiblePendingText = status => {
                const pattern =
                    /\\b\\d+\\s+filter changes?\\s+not applied yet\\b/i;
                const candidates = [status, ...status.querySelectorAll("*")];
                return candidates.some(candidate => {
                    if (!pattern.test(normalize(
                        candidate.innerText || candidate.textContent
                    ))) return false;
                    const rect = candidate.getBoundingClientRect();
                    if (
                        candidate.getClientRects().length === 0 ||
                        rect.width <= 0 ||
                        rect.height <= 0
                    ) return false;
                    for (
                        let current = candidate;
                        current instanceof HTMLElement;
                        current = current.parentElement
                    ) {
                        const style = getComputedStyle(current);
                        if (
                            current.hidden ||
                            current.getAttribute("aria-hidden") === "true" ||
                            style.display === "none" ||
                            style.visibility === "hidden" ||
                            style.visibility === "collapse" ||
                            Number(style.opacity) === 0
                        ) return false;
                    }
                    return true;
                });
            };
            return !Array.from(document.querySelectorAll('[role="status"]'))
                .some(hasVisiblePendingText);
        }""",
        arg=PENDING_FILTER_STATUS_MESSAGE,
        timeout=timeout_ms,
    )


def _confirm_manual_location_apply(page: Page) -> bool:
    pending_status = _pending_filter_status_if_visible(page)
    if pending_status is None:
        print(
            "[Location] No visible pending-update message was found. "
            "The selected Country/State/City will still be verified from "
            "the applied Location control."
        )
        return False

    status_text = " ".join(pending_status.inner_text().split())
    apply_button = _location_apply_filters_button(
        pending_status,
        allow_disabled=True,
    )
    if apply_button.is_enabled():
        instruction = (
            "Click the visible Apply filters button once, wait for the "
            "location update to finish, then press Enter here."
        )
    else:
        instruction = (
            "Wait until the visible Apply filters button becomes enabled, "
            "click it once, wait for the location update to finish, then "
            "press Enter here."
        )
    print(f"[Location] Visible pending update: {status_text}")
    print(f"[Location] {instruction}")
    input("Press Enter after the location update has finished...")

    try:
        _wait_for_pending_filter_status_clear(
            page,
            timeout_ms=MANUAL_LOCATION_APPLY_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError as error:
        raise SearchAttemptError(
            "The visible Location pending-update message did not clear within "
            f"{MANUAL_LOCATION_APPLY_TIMEOUT_MS // 1000} seconds. Confirm that "
            "you clicked the enabled Apply filters button and wait for Kriyah "
            "to finish updating the location."
        ) from error
    if _pending_filter_status_if_visible(page) is not None:
        raise SearchAttemptError(
            "A visible Location pending-update message remains after applying. "
            "Wait for it to clear before continuing."
        )
    print("[Location] Pending-update message cleared.")
    return True


def _require_applied_filter_values(
    page: Page,
    filter_name: str,
    expected_values: Tuple[str, ...],
) -> None:
    try:
        verified = _verify_applied_filter_values_from_ui(
            page,
            filter_name,
            expected_values,
        )
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"{filter_name} filter state could not be verified after applying: "
            f"{error}"
        ) from error
    if not verified:
        raise SearchAttemptError(
            f"{filter_name} selected value(s) were not present in the "
            f"filter controls after Apply filters: "
            f"{expected_values!r}"
        )


def _selected_filter_values_from_popup(
    popup_root: Locator,
    filter_name: str,
) -> Optional[Tuple[str, ...]]:
    if not callable(getattr(type(popup_root), "locator", None)):
        return None

    if filter_name.casefold() == "followers":
        states = _follower_option_selection_states(popup_root)
        if any(state["status"] == "Unverified" for state in states):
            raise SearchAttemptError(
                "Could not verify follower preset selection from the visible "
                "option DOM. Follower option evidence: "
                f"{json.dumps(states, ensure_ascii=False)}"
            )
        selected_values = [
            state["text"]
            for state in states
            if state["status"] == "Yes"
        ]
        if len(selected_values) != 1:
            raise SearchAttemptError(
                "Could not uniquely verify the selected Followers option. "
                f"Selected popup values: {selected_values!r}. "
                "Follower option evidence: "
                f"{json.dumps(states, ensure_ascii=False)}"
            )
        return tuple(selected_values)

    if filter_name.casefold() == "niche":
        containers = popup_root.locator("div.flex.flex-wrap.gap-1\\.5")
        visible_containers = [
            containers.nth(index)
            for index in range(containers.count())
            if containers.nth(index).is_visible()
        ]
        if len(visible_containers) > 1:
            raise SearchAttemptError(
                "Could not uniquely identify the Niche options container "
                "before applying it; live DOM contained "
                f"{len(visible_containers)} visible candidates."
            )
        options_container = (
            visible_containers[0] if visible_containers else popup_root
        )
        states = _niche_option_selection_states(options_container)
        if not states or any(
            state["aria_pressed"] not in {"true", "false"}
            for state in states
        ):
            raise SearchAttemptError(
                "Could not verify Niche selections from live aria-pressed "
                "attributes. Niche option DOM evidence: "
                f"{json.dumps(states, ensure_ascii=False)}"
            )
        selected_values = [
            state["text"]
            for state in states
            if state["aria_pressed"] == "true"
        ]
        if len(selected_values) != 1:
            raise SearchAttemptError(
                "Could not uniquely verify the selected Niche option by "
                "aria-pressed before applying it. "
                f"Selected popup values: {selected_values!r}. "
                "Niche option DOM evidence: "
                f"{json.dumps(states, ensure_ascii=False)}"
            )
        return tuple(selected_values)

    buttons = popup_root.locator("button")
    selected_values = []
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if not button.is_visible():
            continue
        text = _normalized_button_text(button)
        if text.casefold() in {
            "apply filters",
            "reset",
            "clear",
            "close",
            "cancel",
        }:
            continue
        if _selection_class_evidence(button)["status"] == "Yes":
            selected_values.append(text)

    if filter_name.casefold() == "platform":
        if not selected_values or len(set(selected_values)) != len(selected_values):
            raise SearchAttemptError(
                "Could not verify a unique, nonempty Platform selection. "
                f"Selected popup values: {selected_values!r}"
            )
    elif filter_name.casefold() == "location":
        selected_values = [
            value for value in selected_values
            if value.casefold() != "india"
        ]
        if len(selected_values) != 2 or len(set(selected_values)) != 2:
            raise SearchAttemptError(
                "Could not verify the selected State and City before applying "
                f"Location. Selected popup values: {selected_values!r}"
            )
    elif len(selected_values) != 1:
        raise SearchAttemptError(
            f"Could not uniquely verify the selected {filter_name} option "
            f"before applying it. Selected popup values: {selected_values!r}"
        )
    return tuple(selected_values)


def _close_filter_popup(page: Page, popup_root: Locator) -> None:
    if popup_root.is_visible():
        page.keyboard.press("Escape")
        popup_root.wait_for(state="hidden", timeout=7000)


def _parse_applied_location_label(label: str) -> Optional[Tuple[str, str, str]]:
    normalized = " ".join(label.split())
    if re.search(r"\bnot applied yet\b", normalized, re.IGNORECASE):
        return None
    parts = [part.strip() for part in normalized.split(",")]
    if len(parts) != 3 or any(not part for part in parts):
        return None
    city, state, country = parts
    return country, state, city


def _location_values_match(
    selected: Optional[Tuple[str, str, str]],
    expected: Tuple[str, str, str],
) -> bool:
    return (
        selected is not None
        and len(expected) == 3
        and all(value.strip() for value in expected)
        and tuple(_normalize_search_parameter(value) for value in selected)
        == tuple(_normalize_search_parameter(value) for value in expected)
    )


def _read_applied_location_evidence_from_ui(
    page: Page,
) -> Dict[str, Any]:
    triggers = page.locator(
        'button[data-slot="popover-trigger"][aria-haspopup="dialog"]'
    )
    matching_locations = []
    evidence = []
    for index in range(triggers.count()):
        trigger = triggers.nth(index)
        if not trigger.is_visible():
            continue
        label = " ".join(trigger.inner_text().split())
        aria_label = " ".join(
            (trigger.get_attribute("aria-label") or "").split()
        )
        if re.search(r"\bnot applied yet\b", aria_label, re.IGNORECASE):
            evidence.append({
                "label": label,
                "aria_label": aria_label,
                "pending": True,
            })
            continue
        parsed = _parse_applied_location_label(label)
        evidence.append({
            "label": label,
            "aria_label": aria_label,
            "parsed": parsed,
        })
        if parsed is not None:
            identifiers = {}
            for name, key in (
                ("data-country-id", "country_id"),
                ("data-state-id", "state_id"),
                ("data-city-id", "city_id"),
                ("countryid", "country_id"),
                ("stateid", "state_id"),
                ("cityid", "city_id"),
            ):
                value = trigger.get_attribute(name)
                if value and value.strip():
                    identifiers[key] = value.strip()
            matching_locations.append({
                "values": parsed,
                "identifiers": identifiers,
            })
    if len(matching_locations) != 1:
        raise SearchAttemptError(
            "Could not uniquely verify the applied Country, State, and City "
            "from the selected Location control. Available-option lists are "
            "not accepted as selected values. Location-control evidence: "
            f"{json.dumps(evidence, ensure_ascii=False)}"
        )
    return matching_locations[0]


def _read_applied_location_values_from_ui(
    page: Page,
) -> Tuple[str, str, str]:
    return _read_applied_location_evidence_from_ui(page)["values"]


def _read_applied_filter_values_from_ui(
    page: Page,
    filter_name: str,
) -> Tuple[str, ...]:
    if filter_name.casefold() == "location":
        _, state, city = _read_applied_location_values_from_ui(page)
        return state, city

    popup_root, options_container = _open_search_filter_options(
        page,
        filter_name,
    )
    try:
        return _selected_filter_values_from_popup(
            options_container,
            filter_name,
        ) or ()
    finally:
        _close_filter_popup(page, popup_root)


def _verify_manual_location_selection(
    page: Page,
    combination: Dict[str, Any],
) -> None:
    location_evidence = _read_applied_location_evidence_from_ui(page)
    selected_location = location_evidence["values"]
    expected_location = (
        combination["country"],
        combination["state"],
        combination["city"],
    )
    if not _location_values_match(selected_location, expected_location):
        raise SearchAttemptError(
            "The manually selected Country, State, or City changed or could not be "
            "verified. "
            f"Expected {expected_location!r}; found {selected_location!r}."
        )
    for key in ("country_id", "state_id", "city_id"):
        value = location_evidence["identifiers"].get(key)
        if value is not None:
            combination[key] = value


def _verify_applied_filter_values_from_ui(
    page: Page,
    filter_name: str,
    expected_values: Tuple[str, ...],
) -> bool:
    if filter_name.casefold() == "combined filters":
        if len(expected_values) < 4:
            return False
        location_values = _read_applied_filter_values_from_ui(page, "Location")
        niche_values = _read_applied_filter_values_from_ui(page, "Niche")
        follower_values = _read_applied_filter_values_from_ui(
            page,
            "Followers",
        )
        expected_platform_values = expected_values[4:]
        platform_values = (
            _read_applied_filter_values_from_ui(page, "Platform")
            if expected_platform_values
            else ()
        )
        return (
            location_values == expected_values[:2] and
            niche_values == (expected_values[2],) and
            follower_values == (expected_values[3],) and
            platform_values == expected_platform_values
        )
    return (
        _read_applied_filter_values_from_ui(page, filter_name) ==
        expected_values
    )


def _apply_pending_filter_update(
    page: Page,
    filter_name: str,
    expected_values: Optional[Tuple[str, ...]] = None,
    popup_root: Optional[Locator] = None,
    diagnostics: Optional[_NetworkDiagnostics] = None,
    before_apply_phase: Optional[str] = None,
) -> bool:
    deadline = time.monotonic() + FILTER_APPLY_READY_TIMEOUT_SECONDS
    clicked = False
    phase_recorded = False

    def record_before_apply_phase(action: str) -> None:
        nonlocal phase_recorded
        if (
            diagnostics is None or
            before_apply_phase is None or
            phase_recorded
        ):
            return
        diagnostics.mark_phase(
            before_apply_phase,
            details={
                "filter_name": filter_name,
                "apply_action": action,
            },
        )
        phase_recorded = True

    while True:
        try:
            pending_status = _location_pending_filter_status(page)
        except SearchAttemptError as error:
            pending_status = _pending_filter_status_if_visible(page)
            if pending_status is not None:
                raise error
            if expected_values is not None and (
                _verify_applied_filter_values_from_ui(
                    page,
                    filter_name,
                    expected_values,
                )
            ):
                print(
                    f"[{filter_name}] No pending update is visible and the "
                    "resulting filter state is already verified; Apply filters "
                    "was not clicked."
                )
                record_before_apply_phase("no pending update; no click")
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SearchAttemptError(
                    f"{filter_name} has no visible pending status and its "
                    f"resulting filter state {expected_values!r} could not "
                    "be verified."
                ) from error
            page.wait_for_timeout(
                min(
                    FILTER_APPLY_POLL_INTERVAL_MS,
                    max(1, int(remaining * 1000)),
                )
            )
            continue

        apply_button = _location_apply_filters_button(
            pending_status,
            allow_disabled=True,
        )

        if apply_button.is_enabled():
            record_before_apply_phase("clicking Apply filters")
            apply_button.click()
            clicked = True
            print(
                f"[{filter_name}] Clicked Apply filters once; "
                "waiting for the pending operation to finish."
            )
            _wait_for_pending_filter_status_clear(page)
            break

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            status_text = " ".join(pending_status.inner_text().split())
            raise SearchAttemptError(
                f"{filter_name} Apply filters remained disabled while the "
                "pending status was visible; no click was made. "
                f"Status: {status_text!r}"
            )
        print(
            f"[{filter_name}] Apply filters is disabled while an update "
            "is pending; waiting without clicking."
        )
        page.wait_for_timeout(
            min(
                FILTER_APPLY_POLL_INTERVAL_MS,
                max(1, int(remaining * 1000)),
            )
        )

    try:
        if popup_root is not None and popup_root.is_visible():
            page.keyboard.press("Escape")
            popup_root.wait_for(state="hidden", timeout=7000)
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"{filter_name} filter popup did not close cleanly: {error}"
        ) from error

    if expected_values is not None:
        _require_applied_filter_values(page, filter_name, expected_values)
    if clicked:
        print(f"[{filter_name}] Pending-filter status cleared.")
    if popup_root is not None:
        print(f"[{filter_name}] Popup closed.")
    return clicked


def _apply_filter_popup(
    page: Page,
    popup_root: Locator,
    filter_name: str,
    diagnostics: Optional[_NetworkDiagnostics] = None,
    before_apply_phase: Optional[str] = None,
) -> None:
    print(f"[{filter_name}] Locating the visible pending-filter status.")
    print(f"[{filter_name}] Verifying the exact Apply filters action.")
    expected_values = _selected_filter_values_from_popup(
        popup_root,
        filter_name,
    )
    if diagnostics is None and before_apply_phase is None:
        _apply_pending_filter_update(
            page,
            filter_name,
            expected_values,
            popup_root,
        )
    else:
        _apply_pending_filter_update(
            page,
            filter_name,
            expected_values,
            popup_root,
            diagnostics,
            before_apply_phase,
        )


def _wait_for_city_options_after_state(
    page: Page,
    state_name: str,
    previous_city_section_html: str,
    require_change: bool,
) -> None:
    page.wait_for_function(
        """({ stateName, previousCityHtml, requireChange }) => {
            const dialog = document.querySelector('[role="dialog"]');
            if (!dialog) return false;
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const labels = text => Array.from(dialog.querySelectorAll("p"))
                .filter(element => visible(element) &&
                    normalize(element.innerText || element.textContent) === text
                );
            const stateLabels = labels("State/Province");
            const cityLabels = labels("City");
            if (stateLabels.length !== 1 || cityLabels.length !== 1) {
                return false;
            }
            const stateSection = stateLabels[0].parentElement;
            const stateOptions = Array.from(stateSection.querySelectorAll("div"))
                .filter(element =>
                    ["flex", "flex-wrap", "gap-1.5", "max-h-44",
                        "overflow-y-auto", "pr-0.5"]
                        .every(name => element.classList.contains(name))
                );
            if (stateOptions.length !== 1) return false;
            const selectedState = Array.from(
                stateOptions[0].querySelectorAll("button")
            ).filter(button =>
                normalize(button.innerText || button.textContent) === stateName &&
                ["border-primary", "bg-brand-soft", "text-primary"]
                    .every(name => button.classList.contains(name))
            );
            if (selectedState.length !== 1) return false;

            const citySection = cityLabels[0].parentElement;
            const cityText = normalize(citySection.innerText || citySection.textContent);
            const cityInputs = Array.from(
                citySection.querySelectorAll('input[aria-label="Search cities"]')
            ).filter(visible);
            const loading = /\\bloading\\b/i.test(cityText);
            const promptRemains =
                cityText.includes("Type to search, or pick a state to list its cities") ||
                cityText.includes("Pick a country first");
            const sectionChanged =
                !requireChange || citySection.outerHTML !== previousCityHtml;
            return cityInputs.length === 1 &&
                !loading && !promptRemains && sectionChanged;
        }""",
        arg={
            "stateName": state_name,
            "previousCityHtml": previous_city_section_html,
            "requireChange": require_change,
        },
        timeout=15000,
    )


def _select_location_combination(
    page: Page,
    combination: Dict[str, Any],
    apply_changes: bool = True,
) -> None:
    dialog = _ensure_location_dialog(page)
    if dialog is None:
        raise SearchAttemptError("Location popup could not be uniquely opened.")

    india_status, _, state_section_updated = (
        _select_india_and_check_state_search(page)
    )
    if india_status != "Yes" or state_section_updated is not True:
        raise SearchAttemptError(
            "India and the State/Province section were not verified."
        )

    state_labels = _visible_exact_paragraphs(dialog, "State/Province")
    if len(state_labels) != 1:
        raise SearchAttemptError(
            f"Expected one State/Province label; found {len(state_labels)}."
        )
    state_section = state_labels[0].locator("xpath=..")
    if "space-y-1.5" not in set(
        (state_section.get_attribute("class") or "").split()
    ):
        raise SearchAttemptError(
            "State/Province section did not match the verified DOM structure."
        )
    state_container_classes = (
        "flex",
        "flex-wrap",
        "gap-1.5",
        "max-h-44",
        "overflow-y-auto",
        "pr-0.5",
    )
    state_containers = _visible_divs_with_classes(
        state_section,
        state_container_classes,
    )
    state_inputs = state_section.locator(
        'input[placeholder="Search state…"]'
    )
    visible_state_inputs = [
        state_inputs.nth(index)
        for index in range(state_inputs.count())
        if state_inputs.nth(index).is_visible()
    ]
    if len(state_containers) != 1 or len(visible_state_inputs) != 1:
        raise SearchAttemptError(
            "State option container or Search state… input is ambiguous."
        )
    city_labels_before = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels_before) != 1:
        raise SearchAttemptError(
            "Could not uniquely inspect the City section before selecting "
            "the requested state."
        )
    previous_city_section_html = city_labels_before[0].locator(
        "xpath=.."
    ).evaluate("(element) => element.outerHTML")
    try:
        visible_state_inputs[0].fill(combination["state"])
        state_container = state_containers[0]
        state_container.get_by_role(
            "button",
            name=combination["state"],
            exact=True,
        ).first.wait_for(state="visible", timeout=7000)
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"Could not locate state {combination['state']!r}: {error}"
        ) from error
    state_buttons_before = _buttons_with_exact_text(
        state_container,
        combination["state"],
    )
    if len(state_buttons_before) != 1:
        raise SearchAttemptError(
            f"Could not uniquely inspect requested state "
            f"{combination['state']!r} before selecting it."
        )
    state_was_selected = (
        _selection_class_evidence(state_buttons_before[0])["status"] == "Yes"
    )
    state_evidence = _select_verified_button(
        page,
        state_container,
        combination["state"],
        f"state {combination['state']!r}",
    )
    print(
        f"[Location] State {combination['state']!r} selected and verified: "
        f"{state_evidence['status']}."
    )
    try:
        _wait_for_city_options_after_state(
            page,
            combination["state"],
            previous_city_section_html,
            require_change=not state_was_selected,
        )
    except PlaywrightTimeoutError as error:
        raise SearchAttemptError(
            f"City options did not finish updating for selected state "
            f"{combination['state']!r}; the city was not selected."
        ) from error

    city_labels = _visible_exact_paragraphs(dialog, "City")
    if len(city_labels) != 1:
        raise SearchAttemptError(
            f"Expected one City label after state selection; found {len(city_labels)}."
        )
    city_section = city_labels[0].locator("xpath=..")
    if "space-y-1.5" not in set(
        (city_section.get_attribute("class") or "").split()
    ):
        raise SearchAttemptError(
            "City section did not match the verified DOM structure."
        )
    city_inputs = city_section.locator('input[aria-label="Search cities"]')
    visible_city_inputs = [
        city_inputs.nth(index)
        for index in range(city_inputs.count())
        if city_inputs.nth(index).is_visible()
    ]
    city_container_classes = (
        "flex",
        "max-h-44",
        "flex-wrap",
        "gap-1.5",
        "overflow-y-auto",
        "pr-0.5",
    )
    city_containers = _visible_divs_with_classes(
        city_section,
        city_container_classes,
    )
    if len(visible_city_inputs) != 1 or len(city_containers) != 1:
        raise SearchAttemptError(
            "City search input or City-section options container is ambiguous."
        )
    try:
        visible_city_inputs[0].fill(combination["city"])
        city_containers[0].get_by_role(
            "button",
            name=combination["city"],
            exact=True,
        ).first.wait_for(state="visible", timeout=7000)
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"Could not locate city {combination['city']!r} inside City: {error}"
        ) from error
    city_evidence = _select_verified_button(
        page,
        city_containers[0],
        combination["city"],
        f"city {combination['city']!r}",
    )
    print(
        f"[Location] City {combination['city']!r} selected and verified: "
        f"{city_evidence['status']}."
    )

    if apply_changes:
        _apply_filter_popup(page, dialog, "Location")
    else:
        if dialog.is_visible():
            page.keyboard.press("Escape")
            dialog.wait_for(state="hidden", timeout=7000)


def _identify_niche_popup(page: Page) -> Tuple[Locator, Locator]:
    dom_evidence = page.locator("body").evaluate(
        """body => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            return Array.from(body.querySelectorAll('[role="dialog"]'))
                .filter(visible)
                .map(dialog => ({
                    role: dialog.getAttribute("role"),
                    id: dialog.id || "",
                    class: dialog.getAttribute("class") || "",
                    niche_option_containers: Array.from(
                        dialog.querySelectorAll("div")
                    ).filter(element => [
                        "flex", "flex-wrap", "gap-1.5",
                    ].every(name => element.classList.contains(name)))
                        .map(container => {
                            const buttons = Array.from(
                                container.querySelectorAll("button")
                            );
                            return {
                                class: container.getAttribute("class") || "",
                                button_count: buttons.length,
                                aria_pressed_count: buttons.filter(button =>
                                    button.hasAttribute("aria-pressed")
                                ).length,
                                option_names: buttons.slice(0, 6).map(button =>
                                    normalize(button.innerText || button.textContent)
                                ),
                            };
                        }),
                }));
        }"""
    )
    dialogs = page.get_by_role("dialog")
    visible_dialogs = [
        dialogs.nth(index)
        for index in range(dialogs.count())
        if dialogs.nth(index).is_visible()
    ]
    if len(visible_dialogs) != 1:
        raise SearchAttemptError(
            "Could not uniquely identify the visible Niche role=dialog. "
            "Popup DOM evidence: "
            f"{json.dumps(dom_evidence, ensure_ascii=False)}"
        )

    root = visible_dialogs[0]
    containers = root.locator("div.flex.flex-wrap.gap-1\\.5")
    visible_containers = [
        containers.nth(index)
        for index in range(containers.count())
        if containers.nth(index).is_visible()
    ]
    if len(visible_containers) != 1:
        raise SearchAttemptError(
            "Could not uniquely identify the observed Niche options "
            "container inside its visible dialog. Popup DOM evidence: "
            f"{json.dumps(dom_evidence, ensure_ascii=False)}"
        )

    container = visible_containers[0]
    option_buttons = container.locator("button")
    pressed_buttons = container.locator("button[aria-pressed]")
    visible_option_count = sum(
        option_buttons.nth(index).is_visible()
        for index in range(option_buttons.count())
    )
    if (
        option_buttons.count() < 1 or
        pressed_buttons.count() != option_buttons.count() or
        visible_option_count != option_buttons.count()
    ):
        raise SearchAttemptError(
            "The Niche options container did not contain one visible "
            "aria-pressed button per option. Popup DOM evidence: "
            f"{json.dumps(dom_evidence, ensure_ascii=False)}"
        )
    return root, container


def _niche_option_selection_states(container: Locator) -> List[Dict[str, Any]]:
    try:
        buttons = container.locator("button")
        states = []
        for index in range(buttons.count()):
            button = buttons.nth(index)
            if not button.is_visible():
                continue
            text = _normalized_button_text(button)
            if text.casefold() in {
                "apply",
                "apply filters",
                "reset",
                "clear",
                "close",
                "cancel",
            }:
                continue
            aria_pressed = button.get_attribute("aria-pressed")
            if aria_pressed not in {"true", "false"}:
                evidence = _selection_class_evidence(button)
                attributes = evidence.get("attributes")
                if isinstance(attributes, dict):
                    aria_pressed = attributes.get("aria-pressed")
                elif evidence.get("status") in {"Yes", "No"}:
                    aria_pressed = (
                        "true" if evidence["status"] == "Yes" else "false"
                    )
            states.append({
                "text": text,
                "aria_pressed": aria_pressed,
                "class": button.get_attribute("class") or "",
                "outer_html": button.evaluate("(element) => element.outerHTML"),
            })
        return states
    except PlaywrightError as error:
        try:
            container_html = container.evaluate(
                "(element) => element.outerHTML"
            )
        except PlaywrightError as diagnostic_error:
            container_html = (
                f"unavailable ({type(diagnostic_error).__name__})"
            )
        raise SearchAttemptError(
            "Could not read live Niche option selection state "
            f"({type(error).__name__}: {error}). Options-container DOM: "
            f"{container_html}"
        ) from error


def _open_search_filter_options(
    page: Page,
    filter_name: str,
) -> Tuple[Locator, Locator]:
    trigger_pattern = re.compile(
        rf"\b{re.escape(filter_name)}\b",
        re.IGNORECASE,
    )
    triggers = page.get_by_role("button", name=trigger_pattern)
    visible_triggers = [
        triggers.nth(index)
        for index in range(triggers.count())
        if triggers.nth(index).is_visible()
    ]
    if filter_name.casefold() == "followers":
        enabled_triggers = [
            trigger
            for trigger in visible_triggers
            if trigger.is_enabled()
        ]
        follower_trigger_text = re.compile(
            r"^followers?(?:\s*[·•]\s*\d+)?$",
            re.IGNORECASE,
        )
        exact_triggers = [
            trigger
            for trigger in enabled_triggers
            if follower_trigger_text.fullmatch(
                " ".join(trigger.inner_text().split())
            )
            and trigger.get_attribute("aria-haspopup") == "dialog"
        ]
        if len(exact_triggers) == 1:
            selected_trigger = exact_triggers[0]
        elif len(enabled_triggers) == 1:
            selected_trigger = enabled_triggers[0]
        else:
            try:
                candidate_evidence = page.locator("body").evaluate(
                    """body => {
                        const normalize = value => (value || "")
                            .replace(/\\s+/g, " ").trim();
                        const accessibleName = element => {
                            const ariaLabel = element.getAttribute("aria-label");
                            if (ariaLabel) return normalize(ariaLabel);
                            const labelledBy = (
                                element.getAttribute("aria-labelledby") || ""
                            ).split(/\\s+/).filter(Boolean).map(id => {
                                const label = document.getElementById(id);
                                return label
                                    ? normalize(label.innerText || label.textContent)
                                    : "";
                            }).filter(Boolean).join(" ");
                            if (labelledBy) return normalize(labelledBy);
                            const text = normalize(
                                element.innerText || element.textContent
                            );
                            return text || normalize(element.getAttribute("title"));
                        };
                        const selectorFor = element => {
                            if (element.id) return "#" + CSS.escape(element.id);
                            const testId = element.getAttribute("data-testid");
                            if (testId) {
                                return `${element.tagName.toLowerCase()}[data-testid=${
                                    JSON.stringify(testId)
                                }]`;
                            }
                            const parent = element.parentElement;
                            const sameTagIndex = parent
                                ? Array.from(parent.children)
                                    .filter(child => child.tagName === element.tagName)
                                    .indexOf(element) + 1
                                : 1;
                            const classes = typeof element.className === "string"
                                ? element.className.trim().split(/\\s+/)
                                    .filter(Boolean).slice(0, 3)
                                : [];
                            return element.tagName.toLowerCase() +
                                classes.map(name => "." + CSS.escape(name)).join("") +
                                `:nth-of-type(${sameTagIndex})`;
                        };
                        const isVisible = element => {
                            if (element.getClientRects().length === 0) return false;
                            for (
                                let current = element;
                                current instanceof HTMLElement;
                                current = current.parentElement
                            ) {
                                const style = getComputedStyle(current);
                                if (
                                    current.hidden ||
                                    style.display === "none" ||
                                    style.visibility === "hidden" ||
                                    Number(style.opacity) === 0
                                ) return false;
                            }
                            return true;
                        };
                        return Array.from(
                            body.querySelectorAll("button, [role='button']")
                        ).map(button => {
                            const text = normalize(
                                button.innerText || button.textContent
                            );
                            const name = accessibleName(button);
                            const title = normalize(
                                button.getAttribute("title")
                            );
                            if (!/\\bfollowers?\\b/i.test(
                                `${text} ${name} ${title}`
                            )) return null;
                            return {
                                text,
                                accessible_name: name,
                                aria_label: button.getAttribute("aria-label") || "",
                                visible: isVisible(button),
                                enabled: !button.disabled &&
                                    button.getAttribute("aria-disabled") !== "true",
                                selector: selectorFor(button),
                                tag: button.tagName.toLowerCase(),
                                outer_html: button.outerHTML,
                            };
                        }).filter(Boolean);
                    }"""
                )
            except (PlaywrightError, AttributeError, TypeError, ValueError) as error:
                candidate_evidence = {
                    "diagnostic_error": f"{type(error).__name__}: {error}",
                }
            failure_evidence = {
                "visible_accessible_candidates": len(visible_triggers),
                "visible_enabled_candidates": len(enabled_triggers),
                "exact_text_candidates": len(exact_triggers),
                "candidate_buttons": candidate_evidence,
            }
            print(
                "Could not uniquely identify the Followers filter button. "
                "Candidate evidence: "
                + json.dumps(failure_evidence, ensure_ascii=False),
                file=sys.stderr,
            )
            raise SearchAttemptError(
                "Could not uniquely identify one enabled Followers filter button."
            )
    elif len(visible_triggers) == 1 and visible_triggers[0].is_enabled():
        selected_trigger = visible_triggers[0]
    else:
        raise SearchAttemptError(
            f"Could not uniquely identify one enabled {filter_name} filter button."
        )

    trigger = selected_trigger
    snapshot = _begin_filter_popup_snapshot(trigger)
    if snapshot["already_open"]:
        if snapshot["visible_popup_root_count"] == 0:
            raise SearchAttemptError(
                f"{filter_name} popup is open but its DOM root is ambiguous."
            )
    else:
        if snapshot["visible_popup_root_count"] > 0:
            raise SearchAttemptError(
                "Another popup is already visible; no filter button was clicked."
            )
        try:
            trigger.click()
            _wait_for_filter_popup(page)
        except PlaywrightError as error:
            raise SearchAttemptError(
                f"Could not open the {filter_name} popup: {error}"
            ) from error

    if filter_name.casefold() == "niche":
        return _identify_niche_popup(page)

    try:
        structure = _inspect_filter_popup_structure(page)
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"Could not inspect the {filter_name} popup: {error}"
        ) from error
    if (
        structure["ambiguous"] or
        not structure["container_path"] or
        not structure["popup_root_path"]
    ):
        diagnostic_keys = (
            "path",
            "tag_name",
            "role",
            "option_count",
            "scrollable",
            "semantic_list",
            "list_like_class",
            "newly_visible",
            "other_control_count",
            "scroller_path",
        )
        failure_evidence = {
            "ambiguous": structure.get("ambiguous"),
            "newly_visible_option_count": structure.get(
                "newly_visible_option_count"
            ),
            "container_path": structure.get("container_path"),
            "popup_root_path": structure.get("popup_root_path"),
            "container_candidates": [
                {
                    key: candidate.get(key)
                    for key in diagnostic_keys
                    if key in candidate
                }
                for candidate in structure.get("container_candidates", [])
                if isinstance(candidate, dict)
            ],
            "visible_popup_roots": [
                {
                    key: root.get(key)
                    for key in (
                        "path",
                        "id",
                        "role",
                        "class_name",
                        "contains_new_options",
                    )
                    if key in root
                }
                for root in structure.get("visible_popup_roots", [])
                if isinstance(root, dict)
            ],
            "option_samples": [
                {
                    key: option.get(key)
                    for key in ("name", "role", "tag_name")
                    if key in option
                }
                for option in structure.get("option_samples", [])
                if isinstance(option, dict)
            ],
        }
        raise SearchAttemptError(
            f"{filter_name} popup options or root could not be uniquely "
            "identified. Structural evidence: "
            f"{json.dumps(failure_evidence, ensure_ascii=False)}"
        )
    root = page.locator("body").locator(
        f"xpath={structure['popup_root_path']}"
    )
    container = page.locator("body").locator(
        f"xpath={structure['container_path']}"
    )
    if (
        root.count() != 1 or not root.is_visible() or
        container.count() != 1 or not container.is_visible()
    ):
        raise SearchAttemptError(
            f"{filter_name} popup options are not uniquely visible."
        )
    return root, container


def _select_single_filter_option(
    page: Page,
    filter_name: str,
    option_text: str,
    expected_name: str,
    apply_changes: bool = True,
    diagnostics: Optional[_NetworkDiagnostics] = None,
    before_apply_phase: Optional[str] = None,
) -> None:
    popup_root, options_container = _open_search_filter_options(
        page,
        filter_name,
    )
    selection_evidence = _select_verified_button(
        page,
        options_container,
        option_text,
        f"{filter_name} option {expected_name!r}",
        rerender_safe=filter_name.casefold() == "niche",
        follower_preset=filter_name.casefold() == "followers",
    )

    if filter_name.casefold() == "niche":
        if isinstance(selection_evidence, dict) and (
            "selection_after" in selection_evidence
        ):
            popup_root, fresh_options_container = _identify_niche_popup(page)
            after = _niche_button_evidence(
                fresh_options_container,
                option_text,
            )
            before = selection_evidence["selection_before"]
            after_button = after.get("button", {})
            if (
                after.get("visible_match_count") != 1 or
                after_button.get("aria_pressed") != "true"
            ):
                raise SearchAttemptError(
                    f"The exact Niche option {option_text!r} was not verified "
                    "as selected after the click. No second click was "
                    "attempted. Before-click evidence: "
                    f"{json.dumps(before, ensure_ascii=False)}. "
                    "After-click evidence: "
                    f"{json.dumps(after, ensure_ascii=False)}"
                )
            print(
                "[Niche] Exact option click performed: "
                f"{'Yes' if selection_evidence.get('selection_click_performed') is True else 'No; it was already selected'}."
            )
            print(
                "[Niche] Exact intended option verified with "
                "aria-pressed='true': "
                + json.dumps(
                    {"before": before, "after": after},
                    ensure_ascii=False,
                )
            )
        else:
            _, fresh_options_container = _open_search_filter_options(
                page,
                "Niche",
            )
            matching_states = [
                state
                for state in _niche_option_selection_states(
                    fresh_options_container
                )
                if state["text"] == option_text
            ]
            if (
                len(matching_states) != 1 or
                matching_states[0]["aria_pressed"] != "true"
            ):
                raise SearchAttemptError(
                    f"The exact Niche option {option_text!r} could not be "
                    "uniquely verified as selected. "
                    f"Target evidence: {json.dumps(matching_states, ensure_ascii=False)}"
                )
    elif filter_name.casefold() != "followers":
        option_buttons = options_container.locator("button")
        selected_names = []
        for index in range(option_buttons.count()):
            button = option_buttons.nth(index)
            if not button.is_visible():
                continue
            evidence = _selection_class_evidence(button)
            if evidence["status"] == "Unverified":
                raise SearchAttemptError(
                    f"{filter_name} popup contains options with unverified selection state."
                )
            if evidence["status"] == "Yes":
                selected_names.append(_normalized_button_text(button))
        if selected_names != [option_text]:
            raise SearchAttemptError(
                f"{filter_name} popup does not show exactly the intended selected option."
            )
    if apply_changes:
        if diagnostics is None and before_apply_phase is None:
            _apply_filter_popup(page, popup_root, filter_name)
        else:
            _apply_filter_popup(
                page,
                popup_root,
                filter_name,
                diagnostics,
                before_apply_phase,
            )
    else:
        if popup_root.is_visible():
            page.keyboard.press("Escape")
            popup_root.wait_for(state="hidden", timeout=7000)


def _read_selected_niche_id(
    page: Page,
    niche_name: str,
) -> Optional[str]:
    popup_root, options_container = _open_search_filter_options(page, "Niche")
    try:
        matches = _buttons_with_exact_text(options_container, niche_name)
        if len(matches) != 1:
            raise SearchAttemptError(
                f"Could not uniquely verify the selected niche {niche_name!r}."
            )
        evidence = matches[0].evaluate(
            """button => {
                const attributes = [
                    "data-niche-id",
                    "data-id",
                    "value",
                ];
                const ids = attributes
                    .map(name => button.getAttribute(name))
                    .filter(value => value && value.trim())
                    .map(value => value.trim());
                return {
                    selected: button.getAttribute("aria-pressed") === "true",
                    ids: Array.from(new Set(ids)),
                };
            }"""
        )
        if evidence.get("selected") is not True:
            raise SearchAttemptError(
                f"Niche {niche_name!r} is not selected in the live filter UI."
            )
        ids = evidence.get("ids", [])
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            raise SearchAttemptError(
                f"Niche {niche_name!r} exposed ambiguous request IDs: {ids!r}."
            )
        return None
    finally:
        _close_filter_popup(page, popup_root)


def _select_single_platform_option(
    page: Page,
    platform_name: str,
    platform_names: List[str],
) -> Optional[str]:
    if (
        not platform_name
        or not platform_names
        or len({name.casefold() for name in platform_names}) != len(platform_names)
        or platform_name not in platform_names
    ):
        raise SearchAttemptError(
            "The intended Platform is absent from the unique live-discovered "
            "platform options."
        )
    popup_root, options_container = _open_search_filter_options(
        page,
        "Platform",
    )
    try:
        for candidate_name in platform_names:
            matches = _buttons_with_exact_text(
                options_container,
                candidate_name,
            )
            if len(matches) != 1:
                raise SearchAttemptError(
                    f"Could not uniquely locate live Platform option "
                    f"{candidate_name!r}."
                )
            state = _selection_class_evidence(matches[0])["status"]
            if state == "Unverified":
                raise SearchAttemptError(
                    f"Could not verify the selection state of Platform "
                    f"{candidate_name!r}."
                )
            should_be_selected = candidate_name == platform_name
            if (state == "Yes") != should_be_selected:
                _select_verified_button(
                    page,
                    options_container,
                    candidate_name,
                    f"Platform {candidate_name!r}",
                )
                popup_root, options_container = _open_search_filter_options(
                    page,
                    "Platform",
                )

        selected_platforms = _selected_filter_values_from_popup(
            popup_root,
            "Platform",
        )
        if selected_platforms != (platform_name,):
            raise SearchAttemptError(
                "The Platform popup does not show exactly the intended "
                f"platform selected. Expected {(platform_name,)!r}; "
                f"found {selected_platforms!r}."
            )
        matches = _buttons_with_exact_text(options_container, platform_name)
        if len(matches) != 1:
            raise SearchAttemptError(
                f"Could not uniquely read the selected Platform "
                f"{platform_name!r}."
            )
        ids = matches[0].evaluate(
            """button => [
                "data-platform-id",
                "data-id",
                "value",
            ].map(name => button.getAttribute(name))
                .filter(value => value && value.trim())
                .map(value => value.trim())"""
        )
        unique_ids = list(dict.fromkeys(ids))
        if len(unique_ids) > 1:
            raise SearchAttemptError(
                f"Platform {platform_name!r} has ambiguous request IDs."
            )
        return unique_ids[0] if unique_ids else None
    finally:
        if popup_root.is_visible():
            _close_filter_popup(page, popup_root)


def _select_all_platform_options(
    page: Page,
    platform_names: List[str],
) -> List[str]:
    if (
        not platform_names
        or len({name.casefold() for name in platform_names}) != len(platform_names)
    ):
        raise SearchAttemptError(
            "Live platform discovery was empty or contained duplicate options."
        )
    popup_root, options_container = _open_search_filter_options(
        page,
        "Platform",
    )
    platform_ids: List[str] = []
    try:
        for platform_name in platform_names:
            matches = _buttons_with_exact_text(options_container, platform_name)
            if len(matches) != 1:
                raise SearchAttemptError(
                    f"Could not uniquely locate platform {platform_name!r}."
                )
            selected = _selection_class_evidence(matches[0])
            if selected["status"] == "Unverified":
                raise SearchAttemptError(
                    f"Could not verify the current selection state of "
                    f"platform {platform_name!r}."
                )
            if selected["status"] != "Yes":
                _select_verified_button(
                    page,
                    options_container,
                    platform_name,
                    f"platform {platform_name!r}",
                )
            fresh_matches = _buttons_with_exact_text(
                options_container,
                platform_name,
            )
            if (
                len(fresh_matches) != 1
                or _selection_class_evidence(fresh_matches[0])["status"] != "Yes"
            ):
                raise SearchAttemptError(
                    f"Platform {platform_name!r} was not verified as selected."
                )
            ids = fresh_matches[0].evaluate(
                """button => [
                    "data-platform-id",
                    "data-id",
                    "value",
                ].map(name => button.getAttribute(name))
                    .filter(value => value && value.trim())
                    .map(value => value.trim())"""
            )
            unique_ids = list(dict.fromkeys(ids))
            if len(unique_ids) > 1:
                raise SearchAttemptError(
                    f"Platform {platform_name!r} has ambiguous request IDs."
                )
            platform_ids.append(unique_ids[0] if unique_ids else "")

        selected_platforms = _selected_filter_values_from_popup(
            popup_root,
            "Platform",
        )
        if (
            selected_platforms is None
            or set(selected_platforms) != set(platform_names)
            or len(selected_platforms) != len(platform_names)
        ):
            raise SearchAttemptError(
                "The Platform popup does not show exactly all live-discovered "
                f"platforms as selected. Expected {platform_names!r}; "
                f"found {selected_platforms!r}."
            )
        _apply_filter_popup(page, popup_root, "Platform")
        return (
            platform_ids
            if len(platform_ids) == len(platform_names)
            and all(platform_ids)
            else []
        )
    finally:
        if popup_root.is_visible():
            _close_filter_popup(page, popup_root)


def _verify_displayed_filter_summary(
    page: Page,
    combination: Dict[str, Any],
) -> bool:
    try:
        location_values = _read_applied_filter_values_from_ui(page, "Location")
        niche_values = _read_applied_filter_values_from_ui(page, "Niche")
        follower_values = _read_applied_filter_values_from_ui(
            page,
            "Followers",
        )
        expected_platform_values = combination.get("platforms")
        if not isinstance(expected_platform_values, list):
            expected_platform_values = (
                [combination["platform"]]
                if combination.get("platform") is not None
                else []
            )
        platform_values = (
            _read_applied_filter_values_from_ui(page, "Platform")
            if expected_platform_values
            else ()
        )
    except SearchAttemptError as error:
        print(
            "[Filter summary verification] Could not read the selected "
            f"filter controls: {error}",
            file=sys.stderr,
        )
        return False
    expected_location = (
        combination["state"],
        combination["city"],
    )
    expected_niche = (combination["niche"],)
    location_matches = (
        len(location_values) == 2 and
        len(set(location_values)) == 2 and
        set(location_values) == set(expected_location)
    )
    niche_matches = niche_values == expected_niche
    expected_follower_range = (
        combination.get("min_followers"),
        combination.get("max_followers"),
        combination.get("max_is_open_ended"),
    )
    follower_ranges = [
        _follower_text_values(value)[:3]
        for value in follower_values
    ]
    follower_matches = (
        len(follower_values) == 1 and
        expected_follower_range[0] is not None and
        expected_follower_range[2] is not None and
        follower_ranges == [expected_follower_range]
    )
    expected_platform = combination.get("platform")
    platform_matches = (
        (
            expected_platform is None
            and not combination.get("platforms")
        )
        or (
            expected_platform is not None
            and platform_values == (expected_platform,)
        )
        or (
            isinstance(combination.get("platforms"), list)
            and set(platform_values) == set(combination["platforms"])
            and len(platform_values) == len(combination["platforms"])
        )
    )
    verified = (
        location_matches and niche_matches and follower_matches and
        platform_matches
    )
    if not verified:
        print(
            "[Filter summary verification] Selected-control evidence: "
            + json.dumps(
                {
                    "location_values": location_values,
                    "expected_location": expected_location,
                    "location_matches": location_matches,
                    "niche_values": niche_values,
                    "expected_niche": expected_niche,
                    "niche_matches": niche_matches,
                    "follower_values": follower_values,
                    "follower_ranges": follower_ranges,
                    "expected_follower_range": expected_follower_range,
                    "follower_matches": follower_matches,
                    "platform_values": platform_values,
                    "expected_platform": expected_platform,
                    "platform_matches": platform_matches,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
    return verified


def _capture_search_terminal_markers(page: Page) -> Dict[str, Any]:
    no_match_headings = page.get_by_role(
        "heading",
        name="No matches found",
        exact=True,
    )
    heading_texts = [
        "No matches found"
        for index in range(no_match_headings.count())
        if no_match_headings.nth(index).is_visible()
    ]
    creator_count_matches = page.get_by_text(
        re.compile(r"^Showing\s+[\d,]+\s+creators$", re.IGNORECASE),
        exact=True,
    )
    visible_texts: List[str] = []
    for index in range(creator_count_matches.count()):
        match = creator_count_matches.nth(index)
        if not match.is_visible():
            continue
        text = " ".join(match.inner_text().split())
        if text not in visible_texts:
            visible_texts.append(text)
    return {
        "heading_texts": heading_texts,
        "visible_texts": visible_texts,
    }


def _creator_response_json_structure(payload: Any) -> Dict[str, Any]:
    def describe(value: Any, depth: int = 0) -> Dict[str, Any]:
        if isinstance(value, dict):
            result: Dict[str, Any] = {"type": "object"}
            if depth < 3:
                keys = sorted(str(key) for key in value)
                result["fields"] = {
                    key: describe(value[key], depth + 1)
                    for key in keys[:40]
                }
                if len(keys) > 40:
                    result["omitted_field_count"] = len(keys) - 40
            return result
        if isinstance(value, list):
            result = {
                "type": "array",
                "length": len(value),
            }
            if value:
                if isinstance(value[0], dict):
                    result["item_type"] = "object"
                    result["item_fields"] = sorted(
                        str(key) for key in value[0]
                    )[:40]
                else:
                    result["item_type"] = describe(value[0], depth + 1)["type"]
            return result
        if value is None:
            return {"type": "null"}
        if isinstance(value, bool):
            return {"type": "boolean"}
        if isinstance(value, (int, float)):
            return {"type": "number"}
        if isinstance(value, str):
            return {"type": "string"}
        return {"type": type(value).__name__}

    return describe(payload)


def _extract_creator_profile_records(payload: Any) -> List[Dict[str, Any]]:
    identifier_keys = {
        "handle",
        "profileurl",
        "socialaccountid",
        "creatorid",
        "profileid",
    }
    records: Dict[str, Dict[str, Any]] = {}

    def normalized_fields(value: Dict[str, Any]) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        for key, item in value.items():
            fields[re.sub(r"[^a-z0-9]", "", str(key).casefold())] = item
        return fields

    def find_scalar(value: Any, keys: Set[str]) -> Any:
        if isinstance(value, dict):
            fields = normalized_fields(value)
            for key in keys:
                candidate = fields.get(key)
                if isinstance(candidate, (str, int)) and not isinstance(candidate, bool):
                    return candidate
            for nested in value.values():
                candidate = find_scalar(nested, keys)
                if candidate is not None:
                    return candidate
        elif isinstance(value, list):
            for nested in value:
                candidate = find_scalar(nested, keys)
                if candidate is not None:
                    return candidate
        return None

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            fields = normalized_fields(value)
            if identifier_keys.intersection(fields):
                stable_value = next(
                    (
                        fields[key]
                        for key in (
                            "socialaccountid",
                            "creatorid",
                            "profileid",
                            "handle",
                            "profileurl",
                        )
                        if fields.get(key) not in (None, "")
                    ),
                    None,
                )
                profile_key = (
                    str(stable_value)
                    if stable_value is not None
                    else hashlib.sha256(
                        json.dumps(
                            value,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                )
                follower_value = find_scalar(
                    value,
                    {"followercount", "followers", "totalfollowers"},
                )
                if isinstance(follower_value, str):
                    follower_value = re.sub(r"[,\s]", "", follower_value)
                    follower_value = (
                        int(follower_value) if follower_value.isdigit() else None
                    )
                if isinstance(follower_value, bool) or not isinstance(
                    follower_value, int
                ):
                    follower_value = None
                records.setdefault(profile_key, {
                    "profile_key": profile_key,
                    "platform": find_scalar(
                        value,
                        {"platform", "socialplatform", "network"},
                    ),
                    "handle": find_scalar(value, {"handle", "username"}),
                    "display_name": find_scalar(
                        value,
                        {"displayname", "fullname", "name"},
                    ),
                    "profile_url": find_scalar(
                        value,
                        {"profileurl", "profilelink", "url"},
                    ),
                    "follower_count": follower_value,
                    "profile_data": value,
                })
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    visit(payload)
    return list(records.values())


def _summarize_creator_search_response(
    status: int,
    content_type: str,
    payload: Any,
) -> Dict[str, Any]:
    summary: Dict[str, Any] = {
        "http_status": status,
        "content_type": content_type,
        "classification": "http_error" if status >= 400 else "unknown",
        "creator_result_classification": "unknown",
        "creator_count": None,
        "creator_arrays": [],
        "creator_count_fields": [],
        "reported_count_fields": [],
        "has_more": None,
        "response_json_structure": _creator_response_json_structure(payload),
        "response_state_fields": [],
        "response_completed": False,
        "pending": False,
    }
    if status < 200 or status >= 300:
        return summary

    if not isinstance(payload, (dict, list)):
        return summary

    creator_count_keys = {
        "creator_count",
        "creatorcount",
        "creators_count",
        "creatorscount",
        "total_creator_count",
        "totalcreatorcount",
        "total_creators",
        "totalcreators",
    }
    discovery_shape_keys = (
        {str(key).strip().casefold() for key in payload}
        if isinstance(payload, dict)
        else set()
    )
    is_discovery_response = (
        {"items", "hasmore"}.issubset(discovery_shape_keys) and
        bool(discovery_shape_keys.intersection({
            "dbtotal",
            "expectedslots",
            "fillstatus",
        }))
    )
    creator_record_keys = {
        "handle",
        "profileurl",
        "socialaccountid",
    }
    count_values: Set[int] = set()
    creator_arrays: List[Dict[str, Any]] = []
    creator_count_fields: List[Dict[str, Any]] = []
    reported_count_fields: List[Dict[str, Any]] = []
    response_state_fields: List[Dict[str, Any]] = []
    pending = False
    has_more: Optional[bool] = None
    explicit_no_result = False
    explicit_error = False
    response_completed = False
    empty_creator_array = False
    empty_top_level_array = False

    def visit(value: Any, path: str = "$") -> None:
        nonlocal pending, explicit_no_result, explicit_error
        nonlocal response_completed, empty_creator_array
        nonlocal empty_top_level_array, has_more
        if isinstance(value, dict):
            for original_key, item in value.items():
                key = str(original_key).strip().casefold()
                item_path = f"{path}.{original_key}"
                if (
                    path == "$" and
                    key in {"dbtotal", "expectedslots"} and
                    isinstance(item, int) and
                    not isinstance(item, bool) and
                    item >= 0
                ):
                    reported_count_fields.append({
                        "path": item_path,
                        "value": item,
                    })
                if (
                    key in creator_count_keys and
                    isinstance(item, int) and
                    not isinstance(item, bool) and
                    item >= 0
                ):
                    count_values.add(item)
                    creator_count_fields.append({
                        "path": item_path,
                        "value": item,
                    })
                if key == "has_creators" and item is False:
                    explicit_no_result = True
                if key in {"no_creators", "no_results", "no_matches"} and item is True:
                    explicit_no_result = True
                if key in {
                    "pending", "processing", "loading", "in_progress",
                    "queued",
                } and item is True:
                    pending = True
                if path == "$" and key == "hasmore" and isinstance(item, bool):
                    has_more = item
                    pending = pending or item
                    response_completed = response_completed or not item
                if (
                    path == "$" and
                    key in {
                        "complete",
                        "completed",
                        "response_completed",
                        "is_complete",
                        "iscompleted",
                    } and
                    item is True
                ):
                    response_completed = True
                if key in {"status", "state", "phase", "fillstatus"} and isinstance(item, str):
                    state = item.strip().casefold()
                    known_states = {
                        "pending", "processing", "loading",
                        "in_progress", "queued", "partial", "incomplete",
                        "failed", "error",
                        "cancelled", "rejected", "complete", "completed",
                        "done", "success", "succeeded", "finished",
                    }
                    if state in known_states or (path == "$" and key == "fillstatus"):
                        response_state_fields.append({
                            "path": item_path,
                            "value": state,
                        })
                    if state in {
                        "pending", "processing", "loading",
                        "in_progress", "queued", "partial", "incomplete",
                    }:
                        pending = True
                    if state in {"failed", "error", "cancelled", "rejected"}:
                        explicit_error = True
                    if state in {
                        "complete", "completed", "done", "success",
                        "succeeded", "finished",
                    }:
                        response_completed = True
                if key in {"error", "errors", "application_error"}:
                    if isinstance(item, (str, list, dict)) and item:
                        explicit_error = True
                if (
                    key == "items" and
                    isinstance(item, list) and
                    is_discovery_response
                ):
                    item_records = [
                        {
                            str(record_key).strip().casefold()
                            for record_key in record
                        }
                        for record in item
                        if isinstance(record, dict)
                    ]
                    is_creator_array = (
                        not item or
                        (
                            len(item_records) == len(item) and
                            all(
                                fields.intersection(creator_record_keys)
                                for fields in item_records
                            )
                        )
                    )
                    if is_creator_array:
                        creator_arrays.append({
                            "path": item_path,
                            "count": len(item),
                        })
                        if not item:
                            empty_creator_array = True
                        else:
                            count_values.add(len(item))
                if key == "creators" and isinstance(item, list):
                    creator_arrays.append({
                        "path": item_path,
                        "count": len(item),
                    })
                    if not item:
                        empty_creator_array = True
                    else:
                        count_values.add(len(item))
                visit(item, item_path)
        elif isinstance(value, list) and path == "$":
            creator_arrays.append({"path": "$", "count": len(value)})
            if not value:
                empty_top_level_array = True
            else:
                count_values.add(len(value))

    visit(payload)
    summary["creator_arrays"] = creator_arrays
    summary["creator_count_fields"] = creator_count_fields
    summary["reported_count_fields"] = reported_count_fields
    summary["has_more"] = has_more
    summary["response_state_fields"] = response_state_fields
    summary["response_completed"] = response_completed

    reported_db_totals = [
        field["value"]
        for field in reported_count_fields
        if field["path"].casefold().endswith(".dbtotal")
    ]
    explicit_zero_db_total = (
        bool(reported_db_totals) and
        all(value == 0 for value in reported_db_totals)
    )
    db_total_conflicts_with_items = (
        len(count_values) == 1 and
        next(iter(count_values)) > 0 and
        0 in reported_db_totals
    )
    db_total_conflicts_with_zero_count = (
        0 in count_values and
        any(value > 0 for value in reported_db_totals)
    )
    db_total_conflicts_with_empty_items = (
        not count_values and
        empty_creator_array and
        any(value > 0 for value in reported_db_totals)
    )
    if len(count_values) == 1:
        summary["creator_count"] = next(iter(count_values))

    if is_discovery_response and not response_completed and not explicit_error:
        pending = True
    if (
        len(count_values) == 1 and
        next(iter(count_values)) > 0 and
        not db_total_conflicts_with_items
    ):
        summary["creator_result_classification"] = "creators_found"
    elif (
        response_completed and
        not db_total_conflicts_with_empty_items and
        not db_total_conflicts_with_items and
        not db_total_conflicts_with_zero_count and
        (
            explicit_no_result or
            explicit_zero_db_total or
            (
                len(count_values) == 1 and
                next(iter(count_values)) == 0
            ) or
            (
                not count_values and
                (empty_creator_array or empty_top_level_array)
            )
        )
    ):
        summary["creator_result_classification"] = "verified_zero"
        summary["creator_count"] = 0
    elif pending:
        summary["creator_result_classification"] = "pending"
    elif explicit_error:
        summary["creator_result_classification"] = "application_error"

    if (
        db_total_conflicts_with_items or
        db_total_conflicts_with_empty_items or
        db_total_conflicts_with_zero_count
    ):
        summary["classification"] = "unknown"
    elif explicit_error:
        summary["classification"] = "application_error"
    elif pending:
        summary["classification"] = "pending"
    elif len(count_values) == 1:
        creator_count = next(iter(count_values))
        if creator_count > 0 and not explicit_no_result:
            if response_completed:
                summary["classification"] = "creators_found"
            else:
                summary["classification"] = "pending"
        elif creator_count == 0 and response_completed and (
            explicit_no_result or
            bool(creator_count_fields) or
            response_completed
        ):
            summary["classification"] = "no_match"
    elif (
        not count_values and
        response_completed and
        (explicit_no_result or explicit_zero_db_total)
    ):
        summary["creator_count"] = 0
        summary["classification"] = "no_match"
    elif (
        not count_values and
        response_completed and
        (empty_creator_array or empty_top_level_array)
    ):
        summary["creator_count"] = 0
        summary["classification"] = "no_match"
    elif is_discovery_response and not response_completed:
        summary["classification"] = "pending"
    if summary["classification"] == "creators_found":
        summary["creator_profiles"] = _extract_creator_profile_records(payload)
    summary["pending"] = pending
    return summary


def _capture_creator_search_response(response: Any) -> Dict[str, Any]:
    request_method = "unavailable"
    request_url = "unavailable"
    request_query_keys: List[str] = []
    try:
        request = response.request
        request_method = request.method.upper()
        safe_url = _safe_diagnostic_url(response.url)
        request_url = safe_url["url"]
        request_query_keys = safe_url["query_keys"]
    except (PlaywrightError, AttributeError, ValueError):
        pass
    try:
        status = response.status
        content_type = response.headers.get("content-type", "")
    except (PlaywrightError, AttributeError) as error:
        return {
            "http_status": None,
            "content_type": "",
            "classification": "unknown",
            "creator_count": None,
            "pending": False,
            "capture_error": type(error).__name__,
            "request_method": request_method,
            "request_url": request_url,
            "request_query_keys": request_query_keys,
        }
    if not isinstance(status, int) or isinstance(status, bool):
        return {
            "http_status": None,
            "content_type": "",
            "classification": "unknown",
            "creator_count": None,
            "pending": False,
            "request_method": request_method,
            "request_url": request_url,
            "request_query_keys": request_query_keys,
        }
    content_type_text = _redact_diagnostic_text(content_type)
    payload: Any = None
    parsed_json = False
    try:
        payload = response.json()
        parsed_json = True
    except (PlaywrightError, ValueError, json.JSONDecodeError):
        try:
            payload = _redact_diagnostic_text(response.text())
        except (PlaywrightError, AttributeError, ValueError):
            payload = None
    summary = _summarize_creator_search_response(
        status,
        content_type_text,
        payload,
    )
    summary["request_method"] = request_method
    summary["request_url"] = request_url
    summary["request_query_keys"] = request_query_keys
    if not parsed_json:
        summary["response_json_structure"] = {"type": "unavailable"}
    return summary


def _is_creator_search_post_request(request: Any) -> bool:
    try:
        if request.method.upper() != "POST":
            return False
        parsed_url = urlsplit(request.url)
        path_parts = [
            part for part in parsed_url.path.rstrip("/").split("/") if part
        ]
        return (
            parsed_url.hostname == "app.kriyah.ai"
            and len(path_parts) == 6
            and path_parts[0:2] == ["api", "workspaces"]
            and bool(path_parts[2])
            and path_parts[3:] == [
                "creators",
                "discovery",
                "continue",
            ]
        )
    except (PlaywrightError, AttributeError, ValueError):
        return False


def _creator_search_filter_parameters(url: str) -> Dict[str, List[str]]:
    try:
        query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return {}
    allowed = {
        "country",
        "countryid",
        "state",
        "city",
        "stateid",
        "cityid",
        "nicheids",
        "sizetiers",
        "platforms",
    }
    parameters = {
        key.casefold(): [value.strip() for value in values]
        for key, values in query.items()
        if key.casefold() in allowed
    }
    parameters["__unexpected_keys__"] = sorted(
        key.casefold()
        for key in query
        if key.casefold() not in allowed
    )
    return parameters


def _creator_search_response_text_evidence(
    text: Optional[str],
) -> Dict[str, Any]:
    if not isinstance(text, str):
        return {"available": False}
    return {
        "available": True,
        "length": len(text),
        "explicit_no_result_phrase": bool(re.search(
            r"\b(?:no matches found|no creators found|no results found)\b",
            text,
            re.IGNORECASE,
        )),
        "explicit_network_error_phrase": bool(re.search(
            r"\b(?:request failed|network error|service unavailable)\b",
            text,
            re.IGNORECASE,
        )),
    }


def _is_creator_search_results_request(request: Any) -> bool:
    try:
        parsed_url = urlsplit(request.url)
        path_parts = [
            part for part in parsed_url.path.rstrip("/").split("/") if part
        ]
        parameters = _creator_search_filter_parameters(request.url)
        return (
            parsed_url.hostname == "app.kriyah.ai"
            and parsed_url.path.startswith("/")
            and not parsed_url.path.startswith("/api/")
            and path_parts
            and path_parts[-1] == "creators"
            and {"country", "state", "city", "nicheids", "sizetiers"}.issubset(
                parameters
            )
        )
    except (PlaywrightError, AttributeError, ValueError):
        return False


def _normalize_search_parameter(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _normalized_filter_values(values: List[str]) -> Set[str]:
    normalized_values: Set[str] = set()
    for value in values:
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            decoded = None
        candidates = (
            decoded
            if isinstance(decoded, list)
            else value.split(",")
        )
        for candidate in candidates:
            if (
                isinstance(candidate, str)
                and candidate.strip()
            ) or (
                isinstance(candidate, int)
                and not isinstance(candidate, bool)
            ):
                normalized_values.add(
                    _normalize_search_parameter(str(candidate))
                )
    return normalized_values


def _search_request_filter_match(
    parameters: Dict[str, List[str]],
    combination: Dict[str, Any],
) -> Tuple[bool, Dict[str, Any]]:
    expected_location = {
        "country": str(combination.get("country", "")),
        "state": str(combination.get("state", "")),
        "city": str(combination.get("city", "")),
    }
    country_actual = parameters.get("country", [])
    country_expected = _normalize_search_parameter(expected_location["country"])
    country_aliases = {
        country_expected,
        "in" if country_expected == "india" else country_expected,
        "ind" if country_expected == "india" else country_expected,
    }
    location_matches = {
        "country": (
            len(country_actual) == 1
            and _normalize_search_parameter(country_actual[0]) in country_aliases
        ),
        **{
            key: (
                len(parameters.get(key, [])) == 1
                and bool(_normalize_search_parameter(expected))
                and _normalize_search_parameter(parameters[key][0])
                == _normalize_search_parameter(expected)
            )
            for key, expected in expected_location.items()
            if key != "country"
        },
    }

    follower_values = parameters.get("sizetiers", [])
    expected_follower = _normalize_search_parameter(
        str(combination.get("follower_preset", ""))
    )
    follower_matches = (
        len(follower_values) == 1
        and _normalize_search_parameter(follower_values[0]) == expected_follower
    )
    niche_values = parameters.get("nicheids", [])
    expected_niche_id = combination.get("niche_id")
    niche_matches = (
        len(niche_values) == 1
        and bool(niche_values[0].strip())
        and (
            expected_niche_id is None
            or str(expected_niche_id).strip() in niche_values[0]
        )
    )
    expected_platforms = combination.get("platforms")
    if not isinstance(expected_platforms, list):
        expected_platform = combination.get("platform")
        expected_platforms = (
            [expected_platform] if isinstance(expected_platform, str) else []
        )
    platform_matches = True
    expected_platform_ids = combination.get("platform_ids")
    if expected_platforms:
        actual_platforms = _normalized_filter_values(
            parameters.get("platforms", [])
        )
        expected_platform_names = {
            _normalize_search_parameter(value)
            for value in expected_platforms
            if isinstance(value, str) and value.strip()
        }
        expected_platform_ids_normalized = (
            {
                _normalize_search_parameter(value)
                for value in expected_platform_ids
                if isinstance(value, str) and value.strip()
            }
            if isinstance(expected_platform_ids, list)
            and len(expected_platform_ids) == len(expected_platforms)
            else set()
        )
        platform_matches = (
            actual_platforms == expected_platform_names
            or (
                bool(expected_platform_ids_normalized)
                and actual_platforms == expected_platform_ids_normalized
            )
        )

    state_ids = parameters.get("stateid", [])
    city_ids = parameters.get("cityid", [])
    expected_state_id = combination.get("state_id")
    expected_city_id = combination.get("city_id")
    expected_country_id = combination.get("country_id")
    country_ids = parameters.get("countryid", [])
    id_matches = (
        (not country_ids or all(value.strip() for value in country_ids))
        and (
            expected_country_id is None
            or country_ids == [str(expected_country_id)]
        )
        and (not state_ids or all(value.strip() for value in state_ids))
        and (not city_ids or all(value.strip() for value in city_ids))
        and (
            expected_state_id is None
            or state_ids == [str(expected_state_id)]
        )
        and (
            expected_city_id is None
            or city_ids == [str(expected_city_id)]
        )
    )
    evidence = {
        "location_matches": location_matches,
        "niche_filter_present": niche_matches,
        "follower_range_matches": follower_matches,
        "platform_filter_matches": platform_matches,
        "location_ids_present_and_consistent": id_matches,
        "unrequested_filter_keys": parameters.get("__unexpected_keys__", []),
        "required_parameter_keys_present": {
            key: key in parameters
            for key in ("country", "state", "city", "nicheids", "sizetiers")
        },
    }
    return (
        all(location_matches.values())
        and niche_matches
        and follower_matches
        and platform_matches
        and id_matches
        and not evidence["unrequested_filter_keys"]
    ), evidence


def _has_non_creator_search_genuine_failures(
    diagnostics: _NetworkDiagnostics,
) -> bool:
    diagnostics._resolve_cancellations()
    states_by_request_id = {
        state.get("request_id"): state
        for state in diagnostics._request_states.values()
    }
    for event in diagnostics.events:
        if not event.get("is_failure", bool(event.get("failure"))):
            continue
        state = states_by_request_id.get(event.get("request_id"))
        request = state.get("request") if state else None
        if request is not None and _is_creator_search_post_request(request):
            continue
        return True
    return False


def _is_creator_search_post_response(response: Any) -> bool:
    try:
        return _is_creator_search_post_request(response.request)
    except (PlaywrightError, AttributeError):
        return False


def _creator_search_network_error(
    diagnostics: _NetworkDiagnostics,
    after: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    diagnostics._resolve_cancellations()
    for state in diagnostics._request_states.values():
        request = state.get("request")
        failure_event = state.get("failure_event")
        if (
            request is None or
            not _is_creator_search_post_request(request) or
            (
                after is not None and
                state.get("started_at", 0) < after
            ) or
            not isinstance(failure_event, dict) or
            state.get("response_status") is not None or
            failure_event.get("classification") != "genuine_network_failure"
        ):
            continue
        try:
            request_method = request.method.upper()
            request_url = _safe_diagnostic_url(request.url)["url"]
        except (PlaywrightError, AttributeError, ValueError):
            request_method = "unavailable"
            request_url = "unavailable"
        return {
            "request_method": request_method,
            "request_url": request_url,
            "http_status": None,
            "content_type": "",
            "classification": "network_error",
            "network_failure": failure_event.get("failure"),
            "creator_count": None,
            "pending": False,
        }
    return None


def _creator_search_response_from_diagnostics(
    diagnostics: _NetworkDiagnostics,
    after: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    candidates = []
    for state in diagnostics._request_states.values():
        request = state.get("request")
        summary = state.get("response_summary")
        response_at = state.get("response_at")
        if (
            request is None or
            not _is_creator_search_post_request(request) or
            not isinstance(summary, dict) or
            response_at is None or
            (after is not None and response_at < after)
        ):
            continue
        candidates.append((response_at, summary))
    if not candidates:
        return None
    _, latest_summary = max(candidates, key=lambda item: item[0])
    return dict(latest_summary)


def _current_creator_search_response(
    diagnostics: _NetworkDiagnostics,
    combination: Dict[str, Any],
    after: float,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    candidates = []
    mismatches = []
    for state in diagnostics._request_states.values():
        request = state.get("request")
        if (
            request is None
            or not _is_creator_search_results_request(request)
            or state.get("started_at", 0) < after
        ):
            continue
        parameters = _creator_search_filter_parameters(request.url)
        matches, filter_evidence = _search_request_filter_match(
            parameters,
            combination,
        )
        if not matches:
            mismatches.append(filter_evidence)
            continue
        candidates.append((state.get("started_at", 0), state))
    if not candidates:
        return None, {
            "request_found": False,
            "filter_match": False,
            "mismatched_request_count": len(mismatches),
            "filter_evidence": mismatches[-1] if mismatches else None,
        }

    _, state = max(candidates, key=lambda item: item[0])
    status = state.get("response_status")
    completed = (
        state.get("response_at") is not None
        and isinstance(status, int)
        and 200 <= status < 300
    )
    summary = state.get("response_summary")
    result = dict(summary) if isinstance(summary, dict) else {}
    result.update({
        "http_status": status,
        "http_response_completed": completed,
        "classification": (
            result.get("classification", "unknown")
            if completed
            else "http_error" if isinstance(status, int) and status >= 400
            else "pending"
        ),
        "request_parameters": _creator_search_filter_parameters(
            state["request"].url
        ),
    })
    _, filter_evidence = _search_request_filter_match(
        result["request_parameters"],
        combination,
    )
    result["request_filter_evidence"] = filter_evidence
    result["request_filters_match"] = True
    return result, {
        "request_found": True,
        "filter_match": True,
        "http_status": status,
        "response_completed": completed,
        "request_id": state.get("request_id"),
        "filter_evidence": filter_evidence,
        "mismatched_request_count": len(mismatches),
    }
def _start_search_terminal_observer(page: Page) -> None:
    page.evaluate(
        """() => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ").trim();
            const visible = element => {
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const terminalSnapshot = () => {
                const texts = Array.from(document.querySelectorAll(
                    "h1, h2, h3, h4, h5, h6, [role='heading'], p, span, div"
                )).filter(visible).map(element =>
                    normalize(element.innerText || element.textContent)
                ).filter(Boolean);
                const noMatch = texts.some(text =>
                    /(^|\\b)(no matches found|no creators found|no results found|0 creators)(\\b|$)/i.test(text)
                );
                const creatorCount = texts.some(text =>
                    /^Showing\\s+[\\d,]+\\s+creators$/i.test(text)
                );
                return noMatch || creatorCount;
            };
            const matches = node => {
                const roots = [];
                if (node.nodeType === Node.TEXT_NODE && node.parentElement) {
                    roots.push(node.parentElement);
                } else if (node.nodeType === Node.ELEMENT_NODE) {
                    roots.push(node);
                }
                const elements = roots.flatMap(root => [
                    root,
                    ...Array.from(root.querySelectorAll("*")),
                ]);
                const noMatch = elements.some(element =>
                    visible(element) &&
                    element.matches(
                        "h1, h2, h3, h4, h5, h6, [role='heading']"
                    ) &&
                    /(^|\\b)(no matches found|no creators found|no results found|0 creators)(\\b|$)/i.test(
                        normalize(element.innerText || element.textContent)
                    )
                );
                const creatorCount = elements.some(element =>
                    visible(element) &&
                    /^Showing\\s+[\\d,]+\\s+creators$/i.test(
                        normalize(element.innerText || element.textContent)
                    )
                );
                const creatorCard = elements.some(element =>
                    visible(element) &&
                    /creator|profile-card|profile card/i.test(
                        [
                            element.className && typeof element.className === "string"
                                ? element.className
                                : "",
                            element.getAttribute("data-testid") || "",
                            element.getAttribute("aria-label") || "",
                        ].join(" ")
                    )
                );
                return noMatch || creatorCount || creatorCard;
            };
            const state = { terminal_marker_mutated: false };
            const observer = new MutationObserver(records => {
                for (const record of records) {
                    if (
                        record.target === document.body ||
                        record.target === document.documentElement
                    ) continue;
                    if (Array.from(record.addedNodes).some(matches)) {
                        state.terminal_marker_mutated = true;
                        break;
                    }
                    if (
                        record.type === "characterData" &&
                        matches(record.target)
                    ) {
                        state.terminal_marker_mutated = true;
                        break;
                    }
                }
            });
            observer.observe(document.body, {
                childList: true,
                characterData: true,
                subtree: true,
            });
            window.__kriyahSearchTerminalState = state;
            window.__kriyahSearchTerminalObserver = observer;
        }"""
    )


def _stop_search_terminal_observer(page: Page) -> None:
    try:
        page.evaluate(
            """() => {
                window.__kriyahSearchTerminalObserver?.disconnect();
                delete window.__kriyahSearchTerminalObserver;
                delete window.__kriyahSearchTerminalState;
            }"""
        )
    except PlaywrightError:
        pass


def _execute_search_combination(
    page: Page,
    browser: Any,
    combination: Dict[str, Any],
    niche_names: List[str],
    follower_presets: List[Dict[str, Any]],
    preserve_manual_location: bool = False,
    platform_names: Optional[List[str]] = None,
) -> Tuple[str, Optional[str], Dict[str, Any]]:
    if page.is_closed() or not browser.is_connected():
        raise SearchAttemptError("Browser or page is disconnected.")
    if not _is_creator_search_url(page.url) or not _creator_search_page_responsive(page):
        raise SearchAttemptError("Creator Search page is not responsive at a valid Creator Search route.")

    try:
        online_before = page.evaluate("() => navigator.onLine")
    except (PlaywrightError, AttributeError):
        online_before = None
    if online_before is not True:
        raise SearchAttemptError(
            "The browser reports offline or its connectivity could not be "
            "verified; no filters or Search action were attempted."
        )
    if _offline_message_visible(page) is True:
        print(
            "An offline notice is visible before search. It will only be "
            "treated as stale if this combination's request succeeds and "
            "the result state independently settles."
        )

    diagnostics = _NetworkDiagnostics(page)
    try:
        diagnostics.start()
        if diagnostics.navigator_on_line is not True:
            raise SearchAttemptError(
                "Browser connectivity is offline or could not be verified; "
                "no filters or Search action were attempted."
            )
        return _execute_search_combination_with_diagnostics(
            page,
            browser,
            combination,
            niche_names,
            follower_presets,
            diagnostics,
            preserve_manual_location,
            platform_names,
        )
    finally:
        diagnostics.stop()


def _verify_filter_application_ready(
    page: Page,
    combination: Dict[str, Any],
    diagnostics: _NetworkDiagnostics,
) -> None:
    for check_index in range(2):
        navigation_events: List[Dict[str, Any]] = []

        def capture_main_frame_navigation(frame: Any) -> None:
            try:
                if frame != page.main_frame:
                    return
                navigation_events.append(
                    _creator_search_route_evidence(frame.url)
                )
            except (PlaywrightError, AttributeError):
                navigation_events.append({
                    "is_creator_search_route": False,
                    "pathname": "unavailable",
                    "query_keys": [],
                    "hash_present": False,
                    "hash_value": None,
                })

        try:
            page.on("framenavigated", capture_main_frame_navigation)
        except (PlaywrightError, AttributeError):
            capture_main_frame_navigation = None

        page_closed_before_check = page.is_closed()
        page_was_open_before_check = not page_closed_before_check
        url_before_responsiveness_check = (
            None if page_closed_before_check else page.url
        )
        before_matches_expected = (
            isinstance(url_before_responsiveness_check, str)
            and _is_creator_search_url(url_before_responsiveness_check)
        )
        route_settled_before_check = (
            _wait_for_creator_search_route_settled(page)
            if page_was_open_before_check
            else False
        )
        before_equals_after = False
        responsiveness_check_passed = False
        responsiveness_check_ran = False
        responsiveness_check_exception_types: List[str] = []
        if (
            page_was_open_before_check and
            before_matches_expected
        ):
            responsiveness_check_ran = True
            responsiveness_check_passed = _creator_search_page_responsive(
                page,
                require_expected_url=False,
                diagnostic_exception_types=(
                    responsiveness_check_exception_types
                ),
            )
        page_closed_after_check = page.is_closed()
        url_after_responsiveness_check = (
            None if page_closed_after_check else page.url
        )
        if capture_main_frame_navigation is not None:
            try:
                page.remove_listener(
                    "framenavigated",
                    capture_main_frame_navigation,
                )
            except (PlaywrightError, AttributeError):
                pass
        after_matches_expected = (
            isinstance(url_after_responsiveness_check, str)
            and _is_creator_search_url(url_after_responsiveness_check)
        )
        before_equals_after = (
            url_before_responsiveness_check ==
            url_after_responsiveness_check
        )
        url_stable_during_check = (
            before_matches_expected and
            after_matches_expected
        )
        if (
            page_closed_before_check or
            page_closed_after_check or
            not url_stable_during_check or
            not route_settled_before_check or
            not responsiveness_check_passed
        ):
            failed_checks = []
            if page_closed_before_check:
                failed_checks.append("page_closed_before_check")
            if page_closed_after_check:
                failed_checks.append("page_closed_after_check")
            if not before_matches_expected:
                failed_checks.append("url_before_responsiveness_check")
            if not after_matches_expected:
                failed_checks.append("url_after_responsiveness_check")
            if not route_settled_before_check:
                failed_checks.append("route_not_settled")
            if not responsiveness_check_passed:
                failed_checks.append("page_responsiveness")
            observed_url = (
                url_after_responsiveness_check
                or url_before_responsiveness_check
            )
            try:
                if observed_url is None:
                    raise ValueError("Page URL was unavailable.")
                safe_actual_url = _safe_diagnostic_url(observed_url)
                actual_path = urlsplit(safe_actual_url["url"]).path
            except (PlaywrightError, AttributeError, ValueError) as error:
                safe_actual_url = {
                    "url": f"unavailable ({type(error).__name__})",
                    "query_keys": [],
                }
                actual_path = "unavailable"
            try:
                page_title = _redact_diagnostic_text(page.title())
            except (PlaywrightError, AttributeError) as error:
                page_title = f"unavailable ({type(error).__name__})"
            try:
                ready_state = page.evaluate("() => document.readyState")
            except (PlaywrightError, AttributeError) as error:
                ready_state = f"unavailable ({type(error).__name__})"
            navigation_in_progress = (
                True
                if ready_state == "loading"
                else False
                if ready_state in {"interactive", "complete"}
                else "unknown"
            )

            captured_navigation_details = []
            navigation_request_ids = set()
            for state in diagnostics._request_states.values():
                request = state.get("request")
                if request is None:
                    continue
                try:
                    redirected_from = request.redirected_from
                except (PlaywrightError, AttributeError):
                    redirected_from = None
                if not state.get("is_navigation") and redirected_from is None:
                    continue
                request_id = state.get("request_id")
                if request_id is not None:
                    navigation_request_ids.add(request_id)
                try:
                    request_url = _safe_diagnostic_url(request.url)["url"]
                    request_method = request.method
                except (PlaywrightError, AttributeError, ValueError) as error:
                    request_url = f"unavailable ({type(error).__name__})"
                    request_method = "unavailable"
                detail = {
                    "request_id": request_id,
                    "is_navigation": state.get("is_navigation"),
                    "url": request_url,
                    "method": request_method,
                }
                if redirected_from is not None:
                    try:
                        detail["redirected_from"] = _safe_diagnostic_url(
                            redirected_from.url
                        )["url"]
                    except (PlaywrightError, AttributeError, ValueError) as error:
                        detail["redirected_from"] = (
                            f"unavailable ({type(error).__name__})"
                        )
                captured_navigation_details.append(detail)
            recent_network_events = [
                event
                for event in diagnostics.events[-20:]
                if event.get("event") in {"request", "response", "requestfailed"}
            ]
            correlated_navigation_events = [
                event
                for event in recent_network_events
                if event.get("request_id") in navigation_request_ids
            ]
            print(
                "[Search readiness] Creator Search URL stability diagnostics: "
                + json.dumps(
                    {
                        "expected_creator_search_url": _safe_diagnostic_url(
                            CREATOR_SEARCH_URL
                        )["url"],
                        "actual_page_url": safe_actual_url["url"],
                        "actual_url_query_keys": safe_actual_url["query_keys"],
                        "actual_route": (
                            _creator_search_route_evidence(observed_url)
                            if observed_url
                            else None
                        ),
                        "before_route": (
                            _creator_search_route_evidence(
                                url_before_responsiveness_check
                            )
                            if isinstance(url_before_responsiveness_check, str)
                            else None
                        ),
                        "after_route": (
                            _creator_search_route_evidence(
                                url_after_responsiveness_check
                            )
                            if isinstance(url_after_responsiveness_check, str)
                            else None
                        ),
                        "main_frame_url": (
                            _creator_search_route_evidence(page.main_frame.url)
                            if not page.is_closed()
                            else None
                        ),
                        "main_frame_navigation_events": navigation_events,
                        "route_settled_before_check": (
                            route_settled_before_check
                        ),
                        "current_url_path": actual_path,
                        "url_before_responsiveness_check": (
                            _safe_diagnostic_url(
                                url_before_responsiveness_check
                            )["url"]
                            if url_before_responsiveness_check
                            else None
                        ),
                        "url_after_responsiveness_check": (
                            _safe_diagnostic_url(
                                url_after_responsiveness_check
                            )["url"]
                            if url_after_responsiveness_check
                            else None
                        ),
                        "before_matches_expected": before_matches_expected,
                        "after_matches_expected": after_matches_expected,
                        "before_equals_after": before_equals_after,
                        "page_was_open_before_check": (
                            page_was_open_before_check
                        ),
                        "responsiveness_check_ran": (
                            responsiveness_check_ran
                        ),
                        "responsiveness_check_skipped_reason": (
                            None
                            if responsiveness_check_ran
                            else (
                                "page_closed_before_check"
                                if not page_was_open_before_check
                                else "before_url_did_not_match_expected"
                            )
                        ),
                        "responsiveness_check_exception_type": (
                            responsiveness_check_exception_types[0]
                            if responsiveness_check_exception_types
                            else None
                        ),
                        "url_stable_during_responsiveness_check": (
                            url_stable_during_check
                        ),
                        "responsiveness_check_passed": (
                            responsiveness_check_passed
                        ),
                        "failed_checks": failed_checks,
                        "page_title": page_title,
                        "document_ready_state": ready_state,
                        "navigation_in_progress_estimate": navigation_in_progress,
                        "captured_navigation_or_redirect_details": (
                            captured_navigation_details
                        ),
                        "correlated_navigation_events": (
                            correlated_navigation_events
                        ),
                        "recent_network_events": recent_network_events,
                    },
                    ensure_ascii=False,
                )
            )
            if page_closed_before_check or page_closed_after_check:
                failure_message = (
                    "Creator Search page closed during readiness verification; "
                    "Search was not clicked."
                )
            elif not url_stable_during_check:
                failure_message = (
                    "Creator Search main-frame URL was not at a valid "
                    "/creators route during readiness verification; "
                    "Search was not clicked."
                )
            elif not route_settled_before_check:
                failure_message = (
                    "Creator Search main-frame route did not settle before "
                    "readiness verification completed; Search was not clicked."
                )
            else:
                failure_message = (
                    "Creator Search page did not pass its responsiveness "
                    "check; Search was not clicked."
                )
            raise SearchAttemptError(failure_message)
        if _offline_message_visible(page) is not False:
            raise SearchAttemptError(
                "Offline status is visible or unknown after filter application; "
                "Search was not clicked."
            )
        try:
            online = page.evaluate("() => navigator.onLine")
        except PlaywrightError as error:
            raise SearchAttemptError(
                "Could not verify browser connectivity after filter "
                f"application: {error}"
            ) from error
        if online is not True:
            raise SearchAttemptError(
                "Browser connectivity is offline or unknown after filter "
                "application; Search was not clicked."
            )
        if _pending_filter_status_if_visible(page) is not None:
            raise SearchAttemptError(
                "A filter update is still pending; Search was not clicked."
            )
        if not _verify_displayed_filter_summary(page, combination):
            raise SearchAttemptError(
                "The Country, State, City, Niche, and Follower selections "
                "could not be verified after filter application; "
                "Search was not clicked."
            )
        if check_index == 0:
            try:
                page.wait_for_timeout(500)
            except PlaywrightError as error:
                raise SearchAttemptError(
                    "Could not verify a stable application state before Search: "
                    f"{error}"
                ) from error
    print(
        "[Search readiness] Creator Search page, applied filter values, "
        "online state, and absence of pending filter updates remained "
        "verified for 500 ms."
    )


def _raise_for_network_diagnostic_issues(
    diagnostics: _NetworkDiagnostics,
) -> None:
    if diagnostics.has_genuine_failures():
        raise SearchAttemptError(
            "A genuine Kriyah HTTP or connection failure occurred while "
            "applying filters; Search was not clicked."
        )
    unresolved_cancellations = diagnostics.unresolved_cancellations()
    if unresolved_cancellations:
        raise SearchAttemptError(
            "An ERR_ABORTED Kriyah request could not be tied to a successful "
            "response, confirmed navigation, or successful replacement; "
            "application state is uncertain and Search was not clicked. "
            "Cancellation evidence: "
            f"{json.dumps(unresolved_cancellations, ensure_ascii=False)}"
        )


def _search_result_timeout_seconds() -> float:
    raw_value = os.environ.get(
        "KRIYAH_SEARCH_TIMEOUT_SECONDS",
        str(DEFAULT_SEARCH_RESULT_TIMEOUT_SECONDS),
    )
    try:
        timeout = float(raw_value)
    except ValueError as error:
        raise ValueError(
            "KRIYAH_SEARCH_TIMEOUT_SECONDS must be a number from 5 to 900."
        ) from error
    if not 5 <= timeout <= 900:
        raise ValueError(
            "KRIYAH_SEARCH_TIMEOUT_SECONDS must be between 5 and 900."
        )
    return timeout


def _search_network_state(
    diagnostics: _NetworkDiagnostics,
    after: float,
) -> Tuple[bool, bool, float, Optional[int]]:
    relevant_states = []
    for state in diagnostics._request_states.values():
        request = state.get("request")
        if (
            request is None
            or state.get("started_at", 0) < after
            or not (
                _is_creator_search_results_request(request)
                or _is_creator_search_post_request(request)
            )
        ):
            continue
        relevant_states.append(state)
    pending = any(
        state.get("response_at") is None
        and state.get("failed_at") is None
        for state in relevant_states
    )
    latest_continuation = max(
        (
            state
            for state in relevant_states
            if _is_creator_search_post_request(state.get("request"))
            and state.get("response_at") is not None
        ),
        key=lambda item: item["response_at"],
        default=None,
    )
    if (
        latest_continuation is not None
        and isinstance(latest_continuation.get("response_summary"), dict)
        and latest_continuation["response_summary"].get("pending") is True
    ):
        pending = True
    last_activity = max(
        (
            timestamp
            for state in relevant_states
            for timestamp in (
                state.get("started_at"),
                state.get("response_at"),
                state.get("failed_at"),
            )
            if isinstance(timestamp, (int, float))
        ),
        default=0.0,
    )
    last_request_id = max(
        (
            state.get("request_id")
            for state in relevant_states
            if isinstance(state.get("request_id"), int)
        ),
        default=None,
    )
    return pending, bool(relevant_states), last_activity, last_request_id


def _wait_for_search_result_state(
    page: Page,
    diagnostics: _NetworkDiagnostics,
    combination: Dict[str, Any],
    apply_started_at: float,
) -> Dict[str, Any]:
    deadline = time.monotonic() + _search_result_timeout_seconds()
    stable_since: Optional[float] = None
    stable_signature: Optional[str] = None
    last_result: Dict[str, Any] = {}

    while time.monotonic() < deadline:
        if page.is_closed():
            return {
                "browser_online": None,
                "loading_complete": False,
                "result_state_stable": False,
                "timed_out": False,
                "error": "The page closed while waiting for search results.",
            }
        try:
            browser_online = page.evaluate("() => navigator.onLine")
        except (PlaywrightError, AttributeError):
            browser_online = None
        if browser_online is not True:
            return {
                "browser_online": browser_online,
                "loading_complete": False,
                "result_state_stable": False,
                "timed_out": False,
                "error": "The browser reports offline or connectivity is unknown.",
            }

        response_result, request_evidence = _current_creator_search_response(
            diagnostics,
            combination,
            apply_started_at,
        )
        network_pending, has_requests, last_activity, request_id = (
            _search_network_state(diagnostics, apply_started_at)
        )
        result_state = _capture_apply_result_state(page)
        markers = _capture_search_terminal_markers(page)
        no_match, creator_count, ambiguous = _parse_search_terminal_markers(
            markers["heading_texts"],
            markers["visible_texts"],
        )
        try:
            terminal_mutated = page.evaluate(
                """() => Boolean(
                    window.__kriyahSearchTerminalState &&
                    window.__kriyahSearchTerminalState.terminal_marker_mutated
                )"""
            )
        except (PlaywrightError, AttributeError):
            terminal_mutated = False

        loading_complete = not result_state.get("loading_texts")
        other_errors = [
            text
            for text in result_state.get("application_errors", [])
            if not re.search(r"you're offline|you are offline", text, re.I)
        ]
        terminal_present = no_match or creator_count is not None
        response_completed = bool(
            isinstance(response_result, dict)
            and response_result.get("http_response_completed") is True
        )
        request_filters_match = request_evidence.get("filter_match") is True
        failed_requests = diagnostics.has_genuine_failures()
        ready = (
            response_completed
            and request_filters_match
            and not network_pending
            and loading_complete
            and not other_errors
            and terminal_present
            and terminal_mutated
            and not ambiguous
            and not failed_requests
        )
        signature = json.dumps(
            {
                "request_id": request_id,
                "terminal": markers,
                "loading": result_state.get("loading_texts"),
                "other_errors": other_errors,
            },
            sort_keys=True,
        )
        now = time.monotonic()
        if ready and has_requests:
            if stable_signature != signature:
                stable_signature = signature
                stable_since = now
            elif (
                stable_since is not None
                and now - stable_since >= SEARCH_RESULT_STABILITY_SECONDS
                and now - last_activity >= SEARCH_RESULT_STABILITY_SECONDS
            ):
                offline_notice = _offline_message_visible(page)
                return {
                    "browser_online": browser_online,
                    "response_result": response_result,
                    "request_evidence": request_evidence,
                    "markers": markers,
                    "no_match_heading": no_match,
                    "creator_count": creator_count,
                    "loading_complete": loading_complete,
                    "result_state_stable": True,
                    "timed_out": False,
                    "offline_notice_visible": offline_notice,
                    "stale_offline_notice_verified": (
                        offline_notice is True
                        and browser_online is True
                        and response_completed
                        and request_filters_match
                        and not failed_requests
                        and loading_complete
                        and not network_pending
                        and terminal_mutated
                    ),
                    "terminal_mutated": terminal_mutated,
                    "failed_search_requests": failed_requests,
                }
        else:
            stable_signature = None
            stable_since = None
        last_result = {
            "browser_online": browser_online,
            "response_result": response_result,
            "request_evidence": request_evidence,
            "markers": markers,
            "no_match_heading": no_match,
            "creator_count": creator_count,
            "loading_complete": loading_complete,
            "result_state_stable": False,
            "timed_out": False,
            "offline_notice_visible": None,
            "stale_offline_notice_verified": False,
            "terminal_mutated": terminal_mutated,
            "network_pending": network_pending,
            "failed_search_requests": failed_requests,
            "page_state": result_state,
        }
        page.wait_for_timeout(SEARCH_RESULT_POLL_INTERVAL_MS)

    last_result.update({
        "timed_out": True,
        "result_state_stable": False,
        "error": (
            "Creator search did not reach a stable terminal state within "
            f"{_search_result_timeout_seconds():g} seconds."
        ),
    })
    try:
        last_result["offline_notice_visible"] = _offline_message_visible(page)
    except (PlaywrightError, AttributeError):
        last_result["offline_notice_visible"] = None
    return last_result


def _execute_search_combination_with_diagnostics(
    page: Page,
    browser: Any,
    combination: Dict[str, Any],
    niche_names: List[str],
    follower_presets: List[Dict[str, Any]],
    diagnostics: _NetworkDiagnostics,
    preserve_manual_location: bool = False,
    platform_names: Optional[List[str]] = None,
) -> Tuple[str, Optional[str], Dict[str, Any]]:

    if preserve_manual_location:
        _verify_manual_location_selection(page, combination)
    else:
        _select_location_combination(page, combination, False)
    if combination["niche"] not in niche_names:
        raise SearchAttemptError("Intended niche is absent from the validated niche results.")
    _select_single_filter_option(
        page,
        "Niche",
        combination["niche"],
        combination["niche"],
        False,
    )
    platform = combination.get("platform")
    if platform is not None:
        if platform_names is None or platform not in platform_names:
            raise SearchAttemptError(
                "Intended platform is absent from the validated platform results."
            )
        platform_id = _select_single_platform_option(
            page,
            platform,
            platform_names,
        )
        combination["platforms"] = [platform]
        if platform_id is not None:
            combination["platform_ids"] = [platform_id]
        else:
            combination.pop("platform_ids", None)

    preset = next(
        (
            candidate
            for candidate in follower_presets
            if candidate["name"] == combination["follower_preset"]
        ),
        None,
    )
    if preset is None:
        raise SearchAttemptError(
            "Intended follower preset is absent from validated discovery results."
        )
    option_text = preset.get("evidence", {}).get("option_text")
    if not isinstance(option_text, str) or not option_text.strip():
        raise SearchAttemptError(
            "Follower preset display text was not preserved in discovery evidence."
        )
    parsed_range = _derive_follower_preset_values({
        "display_text": option_text,
    })
    if (
        parsed_range[0] != combination["min_followers"] or
        parsed_range[1] != combination["max_followers"] or
        parsed_range[2] != preset["max_is_open_ended"] or
        parsed_range[4] is not None
    ):
        raise SearchAttemptError(
            "Follower preset display text does not match its saved expected range."
        )
    _select_single_filter_option(
        page,
        "Followers",
        option_text,
        combination["follower_preset"],
        False,
    )

    filters_match_before = _verify_displayed_filter_summary(page, combination)
    if not filters_match_before:
        raise SearchAttemptError(
            "No unique semantic group verified the displayed State, City, "
            "Niche, and Follower filter summary; Search was not clicked."
        )

    _raise_for_network_diagnostic_issues(diagnostics)
    niche_id = _read_selected_niche_id(page, combination["niche"])
    if niche_id is not None:
        combination["niche_id"] = niche_id

    search_result: Dict[str, Any] = {}
    apply_clicked = False
    apply_started_at = time.monotonic()
    try:
        _start_search_terminal_observer(page)
        diagnostics.mark_phase("immediately_before_apply_filters")
        apply_clicked = _apply_pending_filter_update(
            page,
            "Combined filters",
            (
                combination["state"],
                combination["city"],
                combination["niche"],
                option_text,
                *(
                    combination["platforms"]
                    if isinstance(combination.get("platforms"), list)
                    else (platform,) if platform is not None else ()
                ),
            ),
            diagnostics=diagnostics,
            before_apply_phase="before_final_apply_filters",
        )
        diagnostics.mark_phase(
            "after_final_apply_filters",
            details={"apply_filters_clicked": apply_clicked},
        )
        if apply_clicked:
            _verify_filter_application_ready(page, combination, diagnostics)
            search_result = _wait_for_search_result_state(
                page,
                diagnostics,
                combination,
                apply_started_at,
            )
            if search_result.get("result_state_stable"):
                diagnostics.mark_phase(
                    "terminal_creator_result_marker",
                    details={
                        "observed_by": "matching request, settled loading, "
                        "and stable terminal UI state"
                    },
                )
        if not apply_clicked or search_result.get("timed_out"):
            diagnostics.mark_phase(
                "apply_search_observation_timeout",
                details={"apply_filters_clicked": apply_clicked},
            )
    except PlaywrightError as error:
        raise SearchAttemptError(
            f"Apply Filters/search interaction failed: {error}"
        ) from error
    finally:
        _stop_search_terminal_observer(page)

    browser_connected = browser.is_connected()
    page_connected = not page.is_closed()
    markers = search_result.get(
        "markers",
        _capture_search_terminal_markers(page)
        if page_connected
        else {"heading_texts": [], "visible_texts": []},
    )
    no_match_heading, creator_count, ambiguous_markers = (
        _parse_search_terminal_markers(
            markers["heading_texts"],
            markers["visible_texts"],
        )
    )
    unresolved_search_cancellations = diagnostics.unresolved_cancellations()
    failed_search_requests = (
        diagnostics.has_genuine_failures() or
        bool(unresolved_search_cancellations)
    )
    creator_response_result, request_evidence = _current_creator_search_response(
        diagnostics,
        combination,
        apply_started_at,
    )
    if creator_response_result is None:
        creator_response_result = {
            "classification": "unverified",
            "http_status": None,
            "content_type": "",
            "creator_count": None,
            "pending": False,
            "reason": (
                "No completed creator-search response was captured after "
                "Apply Filters."
            ),
        }
    offline_after = search_result.get("offline_notice_visible")
    if offline_after is None and page_connected:
        offline_after = _offline_message_visible(page)
    if offline_after is True:
        print(
            "The offline warning is visible; it is only accepted as stale "
            "when the matching request and settled, stable result independently "
            "verify this search."
        )
    search_completed = (
        apply_clicked
        and search_result.get("result_state_stable") is True
        and not ambiguous_markers
    )
    current_search_request_completed = bool(
        request_evidence.get("response_completed")
    )
    request_filters_match = request_evidence.get("filter_match") is True
    browser_online = search_result.get("browser_online")
    loading_complete = search_result.get("loading_complete") is True
    result_state_stable = search_result.get("result_state_stable") is True
    stale_offline_notice_verified = (
        search_result.get("stale_offline_notice_verified") is True
    )
    status, error_message, evidence = _classify_search_outcome(
        browser_connected=browser_connected,
        page_connected=page_connected,
        timed_out=search_result.get("timed_out") is True,
        search_completed=search_completed,
        filters_match=filters_match_before and request_filters_match,
        no_match_heading=no_match_heading,
        creator_count=creator_count,
        failed_search_requests=bool(failed_search_requests),
        offline_banner_visible=offline_after,
        response_result=creator_response_result,
        require_api_response=True,
        browser_online=browser_online,
        current_search_request_completed=current_search_request_completed,
        request_filters_match=request_filters_match,
        loading_complete=loading_complete,
        result_state_stable=result_state_stable,
        stale_offline_notice_verified=stale_offline_notice_verified,
    )
    evidence["request_filter_evidence"] = request_evidence
    evidence["terminal_marker_mutated"] = search_result.get(
        "terminal_mutated"
    )
    evidence["network_pending"] = search_result.get("network_pending")
    if status == "creators_found":
        profile_records = creator_response_result.get("creator_profiles")
        if isinstance(profile_records, list):
            evidence["creator_profiles"] = profile_records
    evidence["apply_filters_clicked"] = apply_clicked
    if ambiguous_markers:
        error_message = "Multiple or conflicting terminal result markers were visible."
    elif unresolved_search_cancellations:
        error_message = (
            "An ERR_ABORTED request remained unexplained; search state is "
            "unknown and the result was not classified as creators found or "
            "no creators."
        )
    return status, error_message, evidence


def _save_search_failure_diagnostics(
    page: Page,
    combination: Dict[str, Any],
    error_message: Optional[str],
    diagnostics_dir: Optional[Path] = None,
    diagnostic_details: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    combination_id = str(combination.get("combination_id", "unknown"))[:12]
    basename = f"kriyah_search_failure_{timestamp}_{combination_id}"
    output_directory = diagnostics_dir or Path(__file__).parent
    screenshot_path = output_directory / f"{basename}.png"
    diagnostic_path = output_directory / f"{basename}.json"
    screenshot_error: Optional[str] = None
    try:
        if page.is_closed():
            screenshot_error = "Page was closed before a screenshot could be captured."
        else:
            page.screenshot(path=str(screenshot_path), full_page=True)
    except (OSError, PlaywrightError) as error:
        screenshot_error = f"{type(error).__name__}: {_redact_diagnostic_text(str(error))}"

    try:
        page_url = _safe_diagnostic_url(page.url)["url"]
    except (AttributeError, PlaywrightError, ValueError):
        page_url = "unavailable"
    diagnostic = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "combination_id": combination.get("combination_id"),
        "country": combination.get("country"),
        "state": combination.get("state"),
        "city": combination.get("city"),
        "niche": combination.get("niche"),
        "follower_preset": combination.get("follower_preset"),
        "status": "FAILED",
        "error_message": _redact_diagnostic_text(error_message or "Unknown search error"),
        "page_url": page_url,
        "screenshot_path": str(screenshot_path) if screenshot_error is None else None,
        "screenshot_error": screenshot_error,
    }
    if diagnostic_details is not None:
        diagnostic["diagnostic_details"] = diagnostic_details
    try:
        _save_results_json(diagnostic_path, diagnostic)
    except OSError as error:
        print(
            "Could not save search failure diagnostics "
            f"{diagnostic_path}: {error}",
            file=sys.stderr,
        )
    if screenshot_error:
        print(
            f"Could not capture search failure screenshot: {screenshot_error}",
            file=sys.stderr,
        )
    return {
        "diagnostic_path": str(diagnostic_path),
        "screenshot_path": (
            str(screenshot_path) if screenshot_error is None else ""
        ),
    }


def _manual_location_diagnostic_details(
    page: Page,
    diagnostics: _NetworkDiagnostics,
) -> Dict[str, Any]:
    try:
        ui_state = page.evaluate(
            """() => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const isVisible = element => {
                    if (element.getClientRects().length === 0) return false;
                    const rect = element.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) return false;
                    for (
                        let current = element;
                        current instanceof HTMLElement;
                        current = current.parentElement
                    ) {
                        const style = getComputedStyle(current);
                        if (
                            current.hidden ||
                            current.getAttribute("aria-hidden") === "true" ||
                            style.display === "none" ||
                            style.visibility === "hidden" ||
                            style.visibility === "collapse" ||
                            Number(style.opacity) === 0
                        ) return false;
                    }
                    return true;
                };
                return {
                    navigator_on_line: navigator.onLine,
                    document_ready_state: document.readyState,
                    pending_status_regions: Array.from(
                        document.querySelectorAll('[role="status"]')
                    ).map(element => ({
                        visible: isVisible(element),
                        text: normalize(element.innerText || element.textContent),
                        class: element.getAttribute("class") || "",
                    })),
                    location_controls: Array.from(document.querySelectorAll(
                        'button[data-slot="popover-trigger"]' +
                        '[aria-haspopup="dialog"]'
                    )).map(element => ({
                        visible: isVisible(element),
                        label: normalize(element.innerText || element.textContent),
                        aria_label: normalize(
                            element.getAttribute("aria-label") || ""
                        ),
                        country_id: element.getAttribute("data-country-id"),
                        state_id: element.getAttribute("data-state-id"),
                        city_id: element.getAttribute("data-city-id"),
                    })),
                };
            }"""
        )
    except (PlaywrightError, AttributeError) as error:
        ui_state = {"capture_error": f"{type(error).__name__}: {error}"}
    safe_network_events = [
        {
            key: event.get(key)
            for key in (
                "event",
                "url",
                "method",
                "status",
                "content_type",
                "failure",
                "failure_kind",
                "classification",
            )
            if key in event
        }
        for event in diagnostics.events[-50:]
    ]
    return {
        "ui_state": ui_state,
        "network_events": safe_network_events,
        "network_event_count": len(diagnostics.events),
    }


def _run_creator_search_batch(
    page: Page,
    browser: Any,
    combinations: List[Dict[str, Any]],
    niche_results: Dict[str, Any],
    follower_results: Dict[str, Any],
    connection: sqlite3.Connection,
    csv_path: Path,
    max_searches: int,
    delay_seconds: float,
    preserve_manual_location: bool = False,
    rerun_mode: str = "skip",
    platform_results: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    follower_presets = follower_results["presets"]
    exported_keys = _rebuild_no_match_csv(
        connection,
        csv_path,
        follower_presets,
        combinations,
    )
    candidates, skipped_count = _checkpoint_run_candidates(
        connection,
        combinations,
        rerun_mode,
    )
    run_counts = {
        "attempted": 0,
        "no_match": 0,
        "creators_found": 0,
        "error": 0,
        "skipped": skipped_count,
    }
    niche_names = niche_results["niches"]
    platform_names = (
        platform_results["platforms"] if platform_results is not None else None
    )

    for candidate in candidates[:max_searches]:
        combination_id = candidate["combination_id"]
        current = _begin_search_attempt(connection, combination_id)
        _save_checkpoint_meta(connection, len(combinations))
        run_counts["attempted"] += 1
        try:
            status, error_message, evidence = _execute_search_combination(
                page,
                browser,
                current,
                niche_names,
                follower_presets,
                preserve_manual_location,
                platform_names,
            )
        except SearchAttemptError as error:
            status = "error"
            error_message = str(error)
            evidence = {
                "search_completed": False,
                "filters_verified": False,
                "filter_summary_matches": False,
            }
            fatal_error = error.fatal
        except (PlaywrightError, RuntimeError, ValueError) as error:
            status = "error"
            error_message = f"Unexpected Playwright/UI error: {error}"
            evidence = {
                "search_completed": False,
                "filters_verified": False,
                "filter_summary_matches": False,
            }
            fatal_error = True
        else:
            fatal_error = status == "error"

        if status == "error":
            evidence["failure_diagnostics"] = _save_search_failure_diagnostics(
                page,
                current,
                error_message,
            )
        if status == "no_match":
            evidence["checked_at"] = _now_utc_iso()
        finished = _finish_search_attempt(
            connection,
            combination_id,
            status,
            error_message,
            evidence,
        )
        if status == "no_match":
            _append_verified_no_match_csv_row(
                connection,
                finished,
                csv_path,
                follower_presets,
                exported_keys,
            )
        run_counts[status] += 1
        outcome_labels = {
            "no_match": "VERIFIED_ZERO",
            "creators_found": "CREATORS_FOUND",
            "pending": "PENDING",
            "application_error": "APPLICATION_ERROR",
            "http_error": "HTTP_ERROR",
            "network_error": "NETWORK_ERROR",
            "unverified": "UNKNOWN",
            "unknown": "UNKNOWN",
        }
        terminal_kind = evidence.get("terminal_kind")
        outcome_label = (
            outcome_labels.get(terminal_kind, "UNKNOWN")
            if status == "error"
            else outcome_labels[status]
        )
        print(
            f"Combination {current.get('platform') or '(unspecified platform)'} / "
            f"{current['state']} / {current['city']} / "
            f"{current['niche']} / {current['follower_preset']}: "
            f"{outcome_label}"
        )
        if status == "error" and error_message:
            print(f"  Error: {error_message}")
        if fatal_error:
            break
        if run_counts["attempted"] < max_searches:
            time.sleep(delay_seconds)

    _save_checkpoint_meta(connection, len(combinations))
    return run_counts


def _save_checkpoint_meta(
    connection: sqlite3.Connection,
    total_combinations: int,
) -> None:
    with connection:
        connection.execute(
            """INSERT INTO checkpoint_meta (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            ("total_combinations", str(total_combinations)),
        )
        connection.execute(
            """INSERT INTO checkpoint_meta (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            ("updated_at", _now_utc_iso()),
        )


def _print_search_run_report(
    total_combinations: int,
    run_counts: Dict[str, int],
    remaining: int,
    progress_path: Optional[Path] = None,
) -> None:
    print("\nKRIYAH CREATOR SEARCH RUN REPORT")
    print(f"Total possible combinations: {total_combinations}")
    print(f"Combinations attempted in this run: {run_counts['attempted']}")
    print(f"Completed no-match searches: {run_counts['no_match']}")
    print(f"Creator-found searches: {run_counts['creators_found']}")
    print(f"Failed searches: {run_counts['error']}")
    print(
        "Combinations skipped because already completed: "
        f"{run_counts['skipped']}"
    )
    print(f"Remaining combinations: {remaining}")
    print(f"No-match CSV: {NO_MATCH_CSV_PATH}")
    print(f"Progress database: {progress_path or SEARCH_PROGRESS_PATH}")


def _run_follower_discovery_entrypoint() -> None:
    results = _new_follower_preset_results()
    report_printed = False

    def save_and_report() -> None:
        nonlocal report_printed
        try:
            _save_results_json(FOLLOWER_PRESETS_JSON_PATH, results)
        except OSError as error:
            save_error = f"Could not save follower preset results: {error}"
            results["status"] = "failed"
            results["discovery_errors"].append(save_error)
            print(save_error, file=sys.stderr)
        _print_follower_preset_report(results)
        report_printed = True

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                try:
                    page.goto(
                        LOGIN_URL,
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                except PlaywrightError as error:
                    print(
                        f"Could not open the Kriyah login page: {error}",
                        file=sys.stderr,
                    )

                print("Please log in to Kriyah manually in the browser.")
                input("Press Enter after you finish logging in...")
                try:
                    if not _is_creator_search_url(page.url):
                        page.goto(
                            CREATOR_SEARCH_URL,
                            wait_until="domcontentloaded",
                            timeout=60000,
                        )
                    print(f"Current URL: {page.url}")
                    if (
                        not _is_creator_search_url(page.url) or
                        not _creator_search_page_responsive(page)
                    ):
                        results["status"] = "failed"
                        results["discovery_errors"].append(
                            "Creator Search page was not responsive at the expected URL."
                        )
                    else:
                        print("Creator Search URL verified: Yes")
                        connection_status = _stabilize_connection_after_login(
                            page,
                            "follower discovery",
                        )
                        if connection_status is False:
                            results = _discover_follower_presets(page)
                        else:
                            results["status"] = "failed"
                            results["discovery_errors"].append(
                                "Kriyah connection did not stabilize as ONLINE "
                                f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'})."
                            )
                except PlaywrightError as error:
                    print(
                        f"Could not complete follower preset discovery: {error}",
                        file=sys.stderr,
                    )
                    results["status"] = "failed"
                    results["discovery_errors"].append(
                        f"Playwright error before follower preset discovery completed: {error}"
                    )
                save_and_report()
                input("Press Enter to close the browser...")
            finally:
                browser.close()
    except (PlaywrightError, RuntimeError) as error:
        print(f"Could not start or control the browser: {error}", file=sys.stderr)
        results["status"] = "failed"
        results["discovery_errors"].append(
            f"Could not start or control the browser: {error}"
        )
        if not report_printed:
            save_and_report()
    except EOFError:
        print("Terminal input ended; closing the browser.", file=sys.stderr)
        if not report_printed:
            results["status"] = "failed"
            results["discovery_errors"].append(
                "Terminal input ended before follower preset discovery completed."
            )
            save_and_report()
    except KeyboardInterrupt:
        print("\nInterrupted; closing the browser.", file=sys.stderr)
        if not report_printed:
            results["status"] = "failed"
            results["discovery_errors"].append(
                "Discovery was interrupted before completion."
            )
            save_and_report()


def _run_platform_discovery_entrypoint() -> None:
    if PLATFORMS_JSON_PATH.exists():
        raise FileExistsError(
            "Refusing to overwrite existing platform discovery results: "
            f"{PLATFORMS_JSON_PATH}"
        )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
                print(
                    "Chromium is visible. Log in to Kriyah manually; "
                    "no credentials are read or stored."
                )
                input("Press Enter after manual login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected during manual login."
                    )
                if not _is_creator_search_url(page.url):
                    page.goto(
                        CREATOR_SEARCH_URL,
                        wait_until="domcontentloaded",
                    )
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page was not responsive after login."
                    )
                connection_status = _stabilize_connection_after_login(
                    page,
                    "platform discovery",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE; "
                        "platform discovery was not started."
                    )
                results = _discover_platforms(page)
                if (
                    results.get("status") != "completed" or
                    results.get("scrolling_completed") is not True or
                    not results.get("platforms")
                ):
                    raise SearchAttemptError(
                        "Platform discovery did not complete: "
                        + "; ".join(results.get("discovery_errors", []))
                    )
                _save_results_json(PLATFORMS_JSON_PATH, results)
                print(
                    f"Discovered {len(results['platforms'])} platforms: "
                    f"{', '.join(results['platforms'])}"
                )
                print(f"Platform JSON: {PLATFORMS_JSON_PATH}")
            finally:
                browser.close()
    except (
        EOFError,
        KeyboardInterrupt,
        OSError,
        PlaywrightError,
        RuntimeError,
        SearchAttemptError,
        ValueError,
    ) as error:
        print(f"Platform discovery stopped safely: {error}", file=sys.stderr)


def _run_discovery_workflow_entrypoint() -> None:
    state_results = _load_city_results(RESULTS_JSON_PATH)
    discovery_started = False
    discovery_published = False
    stage = "browser startup"

    def preserve_incomplete_state(reason: str) -> None:
        if not discovery_started or discovery_published:
            return
        state_results["discovery_status"] = "interrupted"
        state_results["discovery_error"] = reason
        try:
            _save_city_results(RESULTS_JSON_PATH, state_results)
        except OSError as error:
            print(
                "Could not persist the incomplete state/city discovery marker: "
                f"{error}",
                file=sys.stderr,
            )

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                try:
                    page.goto(
                        LOGIN_URL,
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                except PlaywrightError as error:
                    raise SearchAttemptError(
                        f"Could not open the Kriyah login page: {error}"
                    ) from error

                print(
                    "Chromium is visible. Log in to Kriyah manually; "
                    "no credentials are read or stored."
                )
                input("Press Enter only after login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected during manual login."
                    )
                if not _is_creator_search_url(page.url):
                    page.goto(
                        CREATOR_SEARCH_URL,
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page was not responsive at the expected URL."
                    )

                connection_status = _stabilize_connection_after_login(
                    page,
                    "unified discovery workflow",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE "
                        f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                        "discovery was not started."
                    )

                discovery_started = True
                state_results["discovery_status"] = "in_progress"
                state_results["discovery_error"] = (
                    "Unified discovery workflow is in progress."
                )
                _save_city_results(RESULTS_JSON_PATH, state_results)

                stage = "India state/city"
                print("\n[Discovery 1/4] Discovering India states and cities.")
                state_results = _discover_all_state_cities(
                    page,
                    state_results,
                    defer_completion=True,
                )
                state_options = state_results.get("state_options")
                completed_states = state_results.get("completed_states")
                state_stage_complete = (
                    state_results.get("discovery_status") == "in_progress" and
                    isinstance(state_options, list) and
                    bool(state_options) and
                    state_results.get("total_states_discovered") ==
                    len(state_options) and
                    isinstance(completed_states, dict) and
                    all(
                        _valid_completed_state(completed_states.get(name))
                        for name in state_options
                    )
                )
                if not state_stage_complete:
                    reason = state_results.get("discovery_error")
                    if not isinstance(reason, str) or not reason.strip():
                        failed_states = state_results.get("failed_states")
                        reason = (
                            json.dumps(failed_states, ensure_ascii=False)
                            if isinstance(failed_states, dict) and failed_states
                            else "Not every discovered state has a verified city list."
                        )
                    raise SearchAttemptError(
                        f"India state/city discovery did not complete: {reason}"
                    )

                location_dialogs = _visible_location_dialog(page)
                if len(location_dialogs) != 1:
                    raise SearchAttemptError(
                        "Could not uniquely identify the Location dialog to close "
                        "after state/city discovery."
                    )
                _close_filter_popup(page, location_dialogs[0])

                stage = "niche"
                print("\n[Discovery 2/4] Discovering creator niches.")
                niche_results = _discover_niches(page)
                if (
                    niche_results.get("status") != "completed" or
                    niche_results.get("scrolling_completed") is not True or
                    not niche_results.get("niches")
                ):
                    reasons = niche_results.get("discovery_errors")
                    detail = (
                        "; ".join(str(reason) for reason in reasons)
                        if isinstance(reasons, list) and reasons
                        else "Niche options were not fully discovered."
                    )
                    raise SearchAttemptError(
                        f"Niche discovery did not complete: {detail}"
                    )
                niche_popup_root, _ = _identify_niche_popup(page)
                _close_filter_popup(page, niche_popup_root)

                stage = "platform"
                print("\n[Discovery 3/4] Discovering social platforms.")
                platform_results = _discover_platforms(page)
                if (
                    platform_results.get("status") != "completed" or
                    platform_results.get("scrolling_completed") is not True or
                    not platform_results.get("platforms")
                ):
                    reasons = platform_results.get("discovery_errors")
                    detail = (
                        "; ".join(str(reason) for reason in reasons)
                        if isinstance(reasons, list) and reasons
                        else "Platform options were not fully discovered."
                    )
                    raise SearchAttemptError(
                        f"Platform discovery did not complete: {detail}"
                    )

                stage = "follower range"
                print("\n[Discovery 4/4] Discovering follower ranges.")
                follower_results = _discover_follower_presets(page)
                if (
                    follower_results.get("status") != "completed" or
                    follower_results.get("scrolling_completed") is not True or
                    not follower_results.get("presets")
                ):
                    reasons = follower_results.get("discovery_errors")
                    detail = (
                        "; ".join(str(reason) for reason in reasons)
                        if isinstance(reasons, list) and reasons
                        else "Follower ranges were not fully discovered."
                    )
                    raise SearchAttemptError(
                        f"Follower-range discovery did not complete: {detail}"
                    )

                stage = "discovery validation"
                state_results["discovery_status"] = "completed"
                state_results["discovery_error"] = None
                combinations = _build_search_combinations(
                    state_results,
                    niche_results,
                    follower_results,
                    platform_results,
                )
                if not combinations:
                    raise SearchAttemptError(
                        "Discovery returned no valid creator-filter combinations."
                    )

                stage = "publishing discovered data"
                _save_results_json(NICHES_JSON_PATH, niche_results)
                _save_results_json(
                    FOLLOWER_PRESETS_JSON_PATH,
                    follower_results,
                )
                _save_results_json(PLATFORMS_JSON_PATH, platform_results)
                # Publish the city dataset last; its completed status gates search.
                _save_city_results(RESULTS_JSON_PATH, state_results)
                discovery_published = True

                _print_city_results_summary(state_results)
                _print_niche_report(niche_results)
                _print_follower_preset_report(follower_results)
                print(
                    "All discovery stages completed and validated. "
                    f"Available combinations: {len(combinations)}"
                )
                print(f"State/city JSON: {RESULTS_JSON_PATH}")
                print(f"Niche JSON: {NICHES_JSON_PATH}")
                print(f"Platform JSON: {PLATFORMS_JSON_PATH}")
                print(f"Follower-range JSON: {FOLLOWER_PRESETS_JSON_PATH}")
                try:
                    input("Press Enter to close the browser...")
                except EOFError:
                    print(
                        "Terminal input ended; closing the browser.",
                        file=sys.stderr,
                    )
                except KeyboardInterrupt:
                    print("\nClosing the browser after discovery completed.")
            finally:
                browser.close()
    except EOFError:
        reason = f"Discovery workflow interrupted during {stage}: terminal input ended."
        print(reason, file=sys.stderr)
        preserve_incomplete_state(reason)
    except KeyboardInterrupt:
        reason = f"Discovery workflow interrupted during {stage}."
        print(reason, file=sys.stderr)
        preserve_incomplete_state(reason)
    except (
        SearchAttemptError,
        PlaywrightError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
    ) as error:
        reason = f"Discovery workflow failed during {stage}: {error}"
        print(reason, file=sys.stderr)
        preserve_incomplete_state(reason)


def _small_test_is_completed(connection: sqlite3.Connection) -> bool:
    rows = connection.execute(
        """SELECT status, search_evidence_json FROM search_combinations
           ORDER BY ordinal LIMIT 2"""
    ).fetchall()
    if len(rows) != 2:
        return False
    for row in rows:
        evidence = (
            json.loads(row["search_evidence_json"])
            if row["search_evidence_json"]
            else None
        )
        record = {"status": row["status"], "search_evidence": evidence}
        if not (
            _is_verified_no_match_record(record) or
            _is_verified_creators_found_record(record)
        ):
            return False
    return True


def _manual_location_progress_path(
    country: str,
    state: str,
    city: str,
) -> Path:
    identity = json.dumps(
        [country.strip().casefold(), state.strip().casefold(), city.strip().casefold()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    location_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return Path(__file__).with_name(
        f"kriyah_manual_location_{location_id}.sqlite3"
    )


def _validate_current_no_creator_csv(
    path: Path,
    follower_presets: List[Dict[str, Any]],
) -> None:
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r", encoding="utf-8", newline="") as input_file:
        header = csv.DictReader(input_file).fieldnames
    allowed_headers = (
        list(SEARCH_CSV_COLUMNS),
        list(LEGACY_CURRENT_SEARCH_CSV_COLUMNS),
        list(LEGACY_SEARCH_CSV_COLUMNS),
    )
    if header not in allowed_headers:
        raise ValueError(
            "The existing no-creator CSV has an unsupported schema; refusing "
            f"to change it: {path}"
        )
    _read_no_creator_csv_keys(path, follower_presets)


def _run_manual_location_search_entrypoint(
    max_searches: int,
    delay_seconds: float,
    confirm_large_run: bool,
    rerun_mode: str = "skip",
    all_combinations: bool = False,
) -> None:
    combinations: List[Dict[str, Any]] = []
    connection: Optional[sqlite3.Connection] = None
    run_counts = {
        "attempted": 0,
        "no_match": 0,
        "creators_found": 0,
        "error": 0,
        "skipped": 0,
    }
    progress_path: Optional[Path] = None
    location: Optional[Tuple[str, str, str]] = None
    try:
        if max_searches < 1 and not all_combinations:
            raise ValueError("--max-searches must be greater than zero.")
        if delay_seconds < 0:
            raise ValueError("--delay-seconds cannot be negative.")
        if (
            (all_combinations or max_searches > DEFAULT_SEARCH_LIMIT) and
            not confirm_large_run
        ):
            raise ValueError(
                "A full or larger manual-location run requires "
                "--confirm-large-run."
            )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
                print(
                    "Chromium is visible. Log in manually; credentials are "
                    "not read or stored."
                )
                input("Press Enter after manual login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected during manual login."
                    )
                if not _is_creator_search_url(page.url):
                    page.goto(
                        CREATOR_SEARCH_URL,
                        wait_until="domcontentloaded",
                    )
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page was not responsive after login."
                    )

                connection_status = _stabilize_connection_after_login(
                    page,
                    "manual-location search",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE "
                        f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                        "no search was started."
                    )

                location_diagnostics = _NetworkDiagnostics(page)
                location_diagnostics.start()
                try:
                    print(
                        "In the browser, manually select the intended "
                        "Country, State, and City. Do not select any other "
                        "filters; the automation will not change your "
                        "location and will check whether Apply is required."
                    )
                    input(
                        "Press Enter after selecting the intended Country, "
                        "State, and City..."
                    )
                    try:
                        _confirm_manual_location_apply(page)
                        location = _read_applied_location_values_from_ui(page)
                    except (SearchAttemptError, PlaywrightError) as error:
                        diagnostic_details = (
                            _manual_location_diagnostic_details(
                                page,
                                location_diagnostics,
                            )
                        )
                        saved_diagnostics = _save_search_failure_diagnostics(
                            page,
                            {
                                "combination_id": "manual-location",
                                "country": None,
                                "state": None,
                                "city": None,
                            },
                            str(error),
                            diagnostic_details=diagnostic_details,
                        )
                        print(
                            "[Location diagnostics] "
                            f"Screenshot: {saved_diagnostics['screenshot_path'] or 'unavailable'}; "
                            f"JSON: {saved_diagnostics['diagnostic_path']}"
                        )
                        raise
                finally:
                    location_diagnostics.stop()
                niche_results = _discover_niches(page)
                _print_niche_report(niche_results)
                if niche_results["status"] != "completed":
                    raise SearchAttemptError(
                        "Live niche discovery did not complete; no search "
                        "was started."
                    )
                follower_results = _discover_follower_presets(page)
                _print_follower_preset_report(follower_results)
                if follower_results["status"] != "completed":
                    raise SearchAttemptError(
                        "Live follower-preset discovery did not complete; "
                        "no search was started."
                    )
                platform_results = _discover_platforms(page)
                print(
                    "[Platform discovery] "
                    + json.dumps(platform_results, ensure_ascii=False)
                )
                if (
                    platform_results.get("status") != "completed"
                    or platform_results.get("scrolling_completed") is not True
                    or not platform_results.get("platforms")
                ):
                    raise SearchAttemptError(
                        "Live platform discovery did not complete; no search "
                        "was started."
                    )
                matching_combinations = _build_manual_location_combinations(
                    *location,
                    niche_results,
                    follower_results,
                    None,
                    platform_results["platforms"],
                )
                _save_results_json(NICHES_JSON_PATH, niche_results)
                _save_results_json(PLATFORMS_JSON_PATH, platform_results)
                _validate_current_no_creator_csv(
                    NO_MATCH_CSV_PATH,
                    follower_results["presets"],
                )
                expected_combination_count = len(matching_combinations)
                if all_combinations:
                    max_searches = expected_combination_count
                if max_searches > len(matching_combinations):
                    raise ValueError(
                        f"--max-searches cannot exceed "
                        f"{len(matching_combinations)} for the selected city."
                    )
                print(
                    "Manual location verified from the Location UI: "
                    f"Country={location[0]}; State={location[1]}; "
                    f"City={location[2]}."
                )
                print(
                    f"Validated combinations for this city: "
                    f"{len(platform_results['platforms'])} live-discovered "
                    f"platforms × {len(niche_results['niches'])} "
                    f"live-discovered niches × "
                    f"{len(MANUAL_FOLLOWER_RANGES)} follower presets = "
                    f"{len(matching_combinations)}. Each search selects and "
                    "verifies exactly one platform."
                )

                progress_path = SEARCH_PROGRESS_PATH
                connection = _open_search_checkpoint(
                    progress_path,
                    matching_combinations,
                )

                print(f"Maximum searches this run: {max_searches}")
                print(f"Delay between searches: {delay_seconds:g} seconds")
                print(f"Location-scoped progress database: {progress_path}")
                run_counts = _run_creator_search_batch(
                    page=page,
                    browser=browser,
                    combinations=matching_combinations,
                    niche_results=niche_results,
                    follower_results=follower_results,
                    connection=connection,
                    csv_path=NO_MATCH_CSV_PATH,
                    max_searches=max_searches,
                    delay_seconds=delay_seconds,
                    preserve_manual_location=True,
                    rerun_mode=rerun_mode,
                    platform_results=platform_results,
                )
                remaining = _checkpoint_remaining_count(
                    connection,
                    matching_combinations,
                )
                _print_search_run_report(
                    len(matching_combinations),
                    run_counts,
                    remaining,
                    progress_path,
                )
                try:
                    input("Press Enter to close the browser...")
                except EOFError:
                    print(
                        "Terminal input ended; closing the browser.",
                        file=sys.stderr,
                    )
            finally:
                browser.close()
    except EOFError:
        print(
            "Terminal input ended before manual-location search completed; "
            "no unverified result was marked complete.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        print(
            "\nManual-location search interrupted; saved progress can be resumed.",
            file=sys.stderr,
        )
    except (
        SearchAttemptError,
        PlaywrightError,
        OSError,
        sqlite3.Error,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
    ) as error:
        print(
            f"Manual-location search stopped safely: {error}",
            file=sys.stderr,
        )
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error as error:
                print(
                    f"Could not close the location progress database: {error}",
                    file=sys.stderr,
                )


def _run_search_entrypoint(
    max_searches: int,
    delay_seconds: float,
    confirm_large_run: bool,
    rerun_mode: str = "skip",
) -> None:
    combinations: List[Dict[str, Any]] = []
    connection: Optional[sqlite3.Connection] = None
    run_counts = {
        "attempted": 0,
        "no_match": 0,
        "creators_found": 0,
        "error": 0,
        "skipped": 0,
    }
    remaining = 0
    report_printed = False
    try:
        combinations = _load_search_combinations()
        total_combinations = len(combinations)
        if max_searches < 1:
            raise ValueError("--max-searches must be greater than zero.")
        if max_searches > total_combinations:
            raise ValueError(
                f"--max-searches cannot exceed {total_combinations}."
            )
        if delay_seconds < 0:
            raise ValueError("--delay-seconds cannot be negative.")
        if max_searches > DEFAULT_SEARCH_LIMIT:
            if not confirm_large_run:
                raise ValueError(
                    "Runs above the two-combination test limit require "
                    "--confirm-large-run."
                )
            if not SEARCH_PROGRESS_PATH.exists():
                raise ValueError(
                    "Run and successfully complete the default two-combination "
                    "test before enabling a larger run."
                )

        connection = _open_search_checkpoint(
            SEARCH_PROGRESS_PATH,
            combinations,
        )
        if (
            max_searches > DEFAULT_SEARCH_LIMIT and
            not _small_test_is_completed(connection)
        ):
            raise ValueError(
                "The first two combinations do not both have verified completed "
                "results; larger runs remain disabled."
            )

        assert connection is not None
        print(f"Total possible combinations: {total_combinations}")
        print(f"Maximum searches this run: {max_searches}")
        print(f"Delay between searches: {delay_seconds:g} seconds")
        print("Chromium will remain visible; no automatic full sweep is enabled.")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                try:
                    page = browser.new_page()
                    try:
                        page.goto(LOGIN_URL, wait_until="domcontentloaded")
                    except PlaywrightError as error:
                        raise SearchAttemptError(
                            f"Could not open the Kriyah login page: {error}"
                        ) from error
                    print("Please log in to Kriyah manually in the browser.")
                    input("Press Enter after you finish logging in...")

                    if page.is_closed() or not browser.is_connected():
                        raise SearchAttemptError(
                            "Browser or page disconnected during manual login."
                        )
                    if not _is_creator_search_url(page.url):
                        page.goto(
                            CREATOR_SEARCH_URL,
                            wait_until="domcontentloaded",
                        )
                    print(f"Current URL: {page.url}")
                    if (
                        not _is_creator_search_url(page.url) or
                        not _creator_search_page_responsive(page)
                    ):
                        raise SearchAttemptError(
                            "Creator Search page was not responsive at the expected URL."
                        )

                    connection_status = _stabilize_connection_after_login(
                        page,
                        "creator search",
                    )
                    if connection_status is not False:
                        raise SearchAttemptError(
                            "Kriyah connection did not stabilize as ONLINE "
                            f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                            "no search combination was attempted."
                        )

                    _report_offline_notice(page, "before creator-search batch")
                    niche_results = json.loads(
                        NICHES_JSON_PATH.read_text(encoding="utf-8")
                    )
                    follower_results = json.loads(
                        FOLLOWER_PRESETS_JSON_PATH.read_text(encoding="utf-8")
                    )
                    platform_results = json.loads(
                        PLATFORMS_JSON_PATH.read_text(encoding="utf-8")
                    )
                    run_counts = _run_creator_search_batch(
                        page=page,
                        browser=browser,
                        combinations=combinations,
                        niche_results=niche_results,
                        follower_results=follower_results,
                        connection=connection,
                        csv_path=NO_MATCH_CSV_PATH,
                        max_searches=max_searches,
                        delay_seconds=delay_seconds,
                        rerun_mode=rerun_mode,
                        platform_results=platform_results,
                    )
                except (
                    OSError,
                    ValueError,
                    sqlite3.Error,
                    PlaywrightError,
                    RuntimeError,
                    TypeError,
                    KeyError,
                ) as error:
                    print(f"Search run stopped safely: {error}", file=sys.stderr)
                except EOFError:
                    print(
                        "Terminal input ended; closing the browser.",
                        file=sys.stderr,
                    )
                except KeyboardInterrupt:
                    print(
                        "\nInterrupted; saved checkpoint progress will be resumed next run."
                    )

                try:
                    remaining = _checkpoint_remaining_count(
                        connection,
                        combinations,
                    )
                except (sqlite3.Error, RuntimeError) as error:
                    print(
                        f"Could not calculate remaining combinations: {error}",
                        file=sys.stderr,
                    )
                    remaining = len(combinations)
                _print_search_run_report(
                    len(combinations),
                    run_counts,
                    remaining,
                )
                report_printed = True
                try:
                    input("Press Enter to close the browser...")
                except EOFError:
                    print(
                        "Terminal input ended; closing the browser.",
                        file=sys.stderr,
                    )
                except KeyboardInterrupt:
                    print("\nClosing the browser after interruption.")
            finally:
                browser.close()
    except (OSError, ValueError, sqlite3.Error, PlaywrightError, RuntimeError) as error:
        print(f"Search run failed safely: {error}", file=sys.stderr)
    except EOFError:
        print("Terminal input ended; closing the browser.", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nInterrupted; saved checkpoint progress will be resumed next run.")
    finally:
        if connection is not None:
            try:
                remaining = _checkpoint_remaining_count(
                    connection,
                    combinations,
                )
            except (sqlite3.Error, RuntimeError) as error:
                print(
                    f"Could not calculate remaining combinations: {error}",
                    file=sys.stderr,
                )
                remaining = len(combinations)
            if not report_printed:
                _print_search_run_report(
                    len(combinations),
                    run_counts,
                    remaining,
                )
            connection.close()
        elif combinations and not report_printed:
            _print_search_run_report(
                len(combinations),
                run_counts,
                len(combinations),
            )


def _capture_apply_result_state(page: Page) -> Dict[str, Any]:
    return page.evaluate(
        """() => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const visible = element => {
                if (!(element instanceof HTMLElement)) return false;
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const bodyText = normalize(document.body.innerText);
            const loading = Array.from(document.querySelectorAll(
                "[role='progressbar'], [aria-busy='true'], " +
                "[class*='loading' i], [class*='spinner' i], " +
                "[class*='skeleton' i]"
            )).filter(visible).map(element => normalize(
                element.innerText || element.getAttribute("aria-label") || ""
            )).filter(Boolean);
            const noResults = Array.from(document.querySelectorAll(
                "h1, h2, h3, h4, h5, h6, [role='heading'], p, span, div"
            )).filter(visible).map(element => normalize(
                element.innerText || element.textContent
            )).filter(text =>
                /(^|\\b)(no matches found|no creators found|no results found|0 creators)(\\b|$)/i.test(text)
            );
            const appErrors = Array.from(document.querySelectorAll(
                "p, span, div, section, [role='alert']"
            )).filter(visible).map(element => normalize(
                element.innerText || element.textContent
            )).filter(text =>
                /offline|network|connection|unable|failed|error|try again|went wrong/i.test(text)
            ).slice(0, 20);
            return {
                loading_texts: loading,
                no_result_texts: Array.from(new Set(noResults)),
                application_errors: Array.from(new Set(appErrors)),
                body_text_sample: bodyText.slice(0, 5000),
            };
        }"""
    )


def _capture_search_phase_state(page: Page) -> Dict[str, Any]:
    try:
        state = page.evaluate(
            """() => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ").trim();
                const visible = element => {
                    if (!(element instanceof HTMLElement)) return false;
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const textOf = element => normalize(
                    element.innerText || element.textContent
                );
                const loading = Array.from(document.querySelectorAll(
                    "[role='progressbar'], [aria-busy='true'], " +
                    "[class*='loading' i], [class*='spinner' i], " +
                    "[class*='skeleton' i]"
                )).filter(visible).map(element => normalize(
                    element.innerText || element.getAttribute("aria-label") || ""
                )).filter(Boolean);
                const noResults = Array.from(document.querySelectorAll(
                    "h1, h2, h3, h4, h5, h6, [role='heading'], p, span, div"
                )).filter(visible).map(textOf).filter(text =>
                    /(^|\\b)(no matches found|no creators found|no results found|0 creators)(\\b|$)/i.test(text)
                );
                const errors = Array.from(document.querySelectorAll(
                    "p, span, div, section, [role='alert']"
                )).filter(visible).map(textOf).filter(text =>
                    /offline|network|connection|unable|failed|error|try again|went wrong/i.test(text)
                ).slice(0, 20);
                const headings = Array.from(document.querySelectorAll(
                    "h1, h2, h3, h4, h5, h6, [role='heading']"
                )).filter(visible).map(textOf).filter(
                    text => text === "No matches found"
                );
                const creatorCounts = Array.from(document.querySelectorAll(
                    "body *"
                )).filter(visible).map(textOf).filter(text =>
                    /^Showing\\s+[\\d,]+\\s+creators$/i.test(text)
                );
                return {
                    loading_indicators: Array.from(new Set(loading)),
                    no_result_candidates: Array.from(new Set(noResults)),
                    application_errors: Array.from(new Set(errors)),
                    terminal_creator_markers: {
                        heading_texts: Array.from(new Set(headings)),
                        visible_texts: Array.from(new Set(creatorCounts)),
                    },
                };
            }"""
        )
        if not isinstance(state, dict):
            raise TypeError("Phase-state capture returned a non-dictionary.")
    except (PlaywrightError, AttributeError, TypeError, ValueError) as error:
        return {"diagnostic_capture_error": type(error).__name__}

    for key in (
        "loading_indicators",
        "no_result_candidates",
        "application_errors",
    ):
        state[key] = [
            _redact_diagnostic_text(text)
            for text in state.get(key, [])
        ]
    return state


def _one_combination_apply_once(
    page: Page,
    combination: Dict[str, Any],
    niche_names: List[str],
    follower_presets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if page.is_closed() or not _creator_search_page_responsive(page):
        raise SearchAttemptError("Creator Search page is not responsive.")

    offline = _offline_message_visible(page)
    if offline is not False:
        raise SearchAttemptError(
            "The offline notice is visible or its status is unknown; "
            "no filter changes were applied."
        )

    diagnostics = _NetworkDiagnostics(page)
    diagnostics.start()
    apply_started_at: Optional[float] = None

    def print_creator_search_api_evidence() -> None:
        response_evidence = (
            _creator_search_response_from_diagnostics(
                diagnostics,
                after=apply_started_at,
            )
            or _creator_search_network_error(
                diagnostics,
                after=apply_started_at,
            )
        )
        if response_evidence is not None:
            print(
                "[Creator-search API evidence] "
                + json.dumps(response_evidence, ensure_ascii=False)
            )

    try:
        if diagnostics.navigator_on_line is not True:
            raise SearchAttemptError(
                "Browser connectivity is offline or could not be verified."
            )

        print(
            "Selected combination: "
            f"Country=India; State={combination['state']}; "
            f"City={combination['city']}; Niche={combination['niche']}; "
            f"Followers={combination['follower_preset']}."
        )

        _select_location_combination(
            page,
            combination,
            apply_changes=False,
        )
        print("[Location] Selected and verified India, State, and City.")

        if combination["niche"] not in niche_names:
            raise SearchAttemptError(
                "Intended niche is absent from the validated niche results."
            )
        _select_single_filter_option(
            page,
            "Niche",
            combination["niche"],
            combination["niche"],
            apply_changes=False,
        )
        print(f"[Niche] Selected and verified {combination['niche']}.")

        preset = next(
            (
                candidate
                for candidate in follower_presets
                if candidate["name"] == combination["follower_preset"]
            ),
            None,
        )
        if preset is None:
            raise SearchAttemptError(
                "Intended follower preset is absent from validated discovery results."
            )
        follower_option_text = preset.get("evidence", {}).get("option_text")
        if not isinstance(follower_option_text, str) or not follower_option_text.strip():
            raise SearchAttemptError(
                "Follower preset display text was not preserved."
            )
        _select_single_filter_option(
            page,
            "Followers",
            follower_option_text,
            combination["follower_preset"],
            apply_changes=False,
        )
        print(
            "[Followers] Selected and verified "
            f"{combination['follower_preset']} ({follower_option_text})."
        )

        filters_match = _verify_displayed_filter_summary(page, combination)
        print("[Country] Successfully selected and verified India.")
        print(
            f"[State/City/Niche/Followers] Displayed summary verified: "
            f"{'Yes' if filters_match else 'No'}"
        )
        if not filters_match:
            raise SearchAttemptError(
                "No unique semantic summary verified all selected filters."
            )

        print("[Apply Filters] Applying the pending combined filter update.")
        apply_started_at = time.monotonic()
        apply_clicked = _apply_pending_filter_update(
            page,
            "Combined filters",
            (
                combination["state"],
                combination["city"],
                combination["niche"],
                follower_option_text,
            ),
        )
        print(
            "[Apply Filters] Clicked: "
            f"{'Yes' if apply_clicked else 'No; no pending update'}"
        )
        try:
            _verify_filter_application_ready(page, combination, diagnostics)
        except SearchAttemptError:
            print_creator_search_api_evidence()
            raise
        if _has_non_creator_search_genuine_failures(diagnostics):
            print_creator_search_api_evidence()
            raise SearchAttemptError(
                "A genuine non-search Kriyah HTTP or connection failure "
                "occurred while applying filters."
            )
        unresolved_cancellations = diagnostics.unresolved_cancellations()
        if unresolved_cancellations:
            print_creator_search_api_evidence()
            raise SearchAttemptError(
                "An ERR_ABORTED request could not be tied to a successful "
                "response, confirmed navigation, or successful replacement; "
                "application state is unknown. Cancellation evidence: "
                f"{json.dumps(unresolved_cancellations, ensure_ascii=False)}"
            )

        _start_search_terminal_observer(page)
        try:
            page.wait_for_function(
                """() => Boolean(
                    window.__kriyahSearchTerminalState &&
                    window.__kriyahSearchTerminalState.terminal_marker_mutated
                )""",
                timeout=45000,
            )
            timed_out = False
        except PlaywrightTimeoutError:
            timed_out = True
        finally:
            markers = _capture_search_terminal_markers(page)
            _stop_search_terminal_observer(page)

        no_match_heading, creator_count, ambiguous = (
            _parse_search_terminal_markers(
                markers["heading_texts"],
                markers["visible_texts"],
            )
        )
        unresolved_cancellations = diagnostics.unresolved_cancellations()
        failed_requests = (
            _has_non_creator_search_genuine_failures(diagnostics) or
            bool(unresolved_cancellations)
        )
        offline_after = _offline_message_visible(page)
        result_state = _capture_apply_result_state(page)
        filters_match_after = _verify_displayed_filter_summary(page, combination)
        creator_search_response = (
            _creator_search_response_from_diagnostics(
                diagnostics,
                after=apply_started_at,
            )
            or _creator_search_network_error(
                diagnostics,
                after=apply_started_at,
            )
        )
        if creator_search_response is None:
            creator_search_response = {
                "classification": "unverified",
                "http_status": None,
                "content_type": "",
                "creator_count": None,
                "pending": False,
                "reason": "No completed creator-search response was captured.",
            }
        print(
            "[Creator-search API evidence] "
            + json.dumps(creator_search_response, ensure_ascii=False)
        )

        response_classification = creator_search_response.get("classification")
        if response_classification == "http_error":
            outcome = "HTTP_ERROR"
            error = (
                "The creator-search request returned HTTP "
                f"{creator_search_response.get('http_status')}."
            )
        elif response_classification == "application_error":
            outcome = "APPLICATION_ERROR"
            error = "The creator-search application returned an error."
        elif response_classification == "network_error":
            outcome = "NETWORK_ERROR"
            error = "The creator-search request failed at the network level."
        elif response_classification == "pending" or result_state["loading_texts"]:
            outcome = "PENDING"
            error = None
        elif failed_requests:
            outcome = "UNVERIFIED"
            error = (
                "A Kriyah request failed or was cancelled; no terminal "
                "creator-search outcome is trusted."
            )
        elif (
            offline_after is not False or
            ambiguous or
            not filters_match_after
        ):
            outcome = "UNVERIFIED"
            error = (
                "Connectivity, result markers, or the applied filter "
                "summary could not be verified."
            )
        elif (
            response_classification == "creators_found" and
            isinstance(creator_search_response.get("creator_count"), int) and
            creator_search_response["creator_count"] > 0
        ):
            outcome = "CREATORS_FOUND"
            error = None
        elif (
            response_classification == "no_match" and
            creator_search_response.get("creator_count") == 0
        ):
            outcome = "ZERO_CREATORS"
            error = None
        else:
            outcome = "UNVERIFIED"
            error = (
                "The actual creator-search response did not explicitly "
                "confirm creators or zero creators."
            )

        return {
            "outcome": outcome,
            "error": error,
            "timed_out": timed_out,
            "creator_count": creator_count,
            "no_match_heading": no_match_heading,
            "filters_match_before": filters_match,
            "filters_match_after": filters_match_after,
            "failed_requests": failed_requests,
            "unresolved_cancellations": unresolved_cancellations,
            "offline_after": offline_after,
            "apply_clicked": apply_clicked,
            "creator_search_response": creator_search_response,
            "result_state": result_state,
        }
    finally:
        diagnostics.stop()


def _run_one_filter_combination_entrypoint() -> None:
    screenshot_path = Path(__file__).with_name(
        "kriyah_one_filter_combination_"
        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    )
    try:
        combinations = _load_search_combinations()
        if not combinations:
            raise SearchAttemptError("No validated filter combination is available.")

        niche_results = json.loads(NICHES_JSON_PATH.read_text(encoding="utf-8"))
        follower_results = json.loads(
            FOLLOWER_PRESETS_JSON_PATH.read_text(encoding="utf-8")
        )
        available_niches = niche_results["niches"]
        tested_niche = "Entrepreneurship"
        if tested_niche not in available_niches:
            tested_niche = available_niches[0]
            print(
                "Entrepreneurship is unavailable; using the first "
                f"validated niche instead: {tested_niche}"
            )
        combination = next(
            (
                candidate
                for candidate in combinations
                if candidate["niche"] == tested_niche
            ),
            None,
        )
        if combination is None:
            raise SearchAttemptError(
                f"No validated filter combination exists for {tested_niche!r}."
            )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page(
                    viewport={"width": 1440, "height": 1000}
                )
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
                print(
                    "Chromium is visible. Log in manually; credentials are "
                    "not read or stored. The test will continue after login."
                )
                try:
                    page.wait_for_function(
                        """() => location.hostname === "app.kriyah.ai" &&
                            !/\\/login\\/?$/i.test(location.pathname)""",
                        timeout=300000,
                    )
                except PlaywrightTimeoutError as error:
                    raise SearchAttemptError(
                        "Manual login was not detected within five minutes; "
                        "no filters were changed."
                    ) from error
                if not _is_creator_search_url(page.url):
                    page.goto(
                        CREATOR_SEARCH_URL,
                        wait_until="domcontentloaded",
                    )
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page was not responsive at the expected URL."
                    )

                connection_status = _stabilize_connection_after_login(
                    page,
                    "single-combination test",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE "
                        f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                        "no filters were changed."
                    )

                result = _one_combination_apply_once(
                    page,
                    combination,
                    available_niches,
                    follower_results["presets"],
                )
                page.screenshot(
                    path=str(screenshot_path),
                    full_page=True,
                )

                print("\nKRIYAH ONE-COMBINATION RESULT")
                print(f"Country: {combination['country']}")
                print(f"State: {combination['state']}")
                print(f"City: {combination['city']}")
                print(f"Niche: {combination['niche']}")
                print("Niche selection succeeded: Yes")
                print("Niche selection confirmed by: aria-pressed='true'")
                print(f"Follower range: {combination['follower_preset']}")
                print(
                    "Apply Filters clicked: "
                    f"{'Yes' if result['apply_clicked'] else 'No; no pending update'}"
                )
                response_result = result.get("creator_search_response")
                if (
                    isinstance(response_result, dict) and
                    response_result.get("http_status") is not None
                ):
                    print(
                        "Creator-search response received: Yes "
                        f"(HTTP {response_result.get('http_status')})"
                    )
                    print(
                        "Creator-search request: "
                        f"{response_result.get('request_method')} "
                        f"{response_result.get('request_url')}"
                    )
                    print(
                        "Creator-search response Content-Type: "
                        f"{response_result.get('content_type')}"
                    )
                elif (
                    isinstance(response_result, dict) and
                    response_result.get("request_url")
                ):
                    print(
                        "Creator-search request observed without an HTTP "
                        "response: "
                        f"{response_result.get('request_method')} "
                        f"{response_result.get('request_url')}"
                    )
                else:
                    print("Creator-search response received: No")
                    print("Creator-search request succeeded: No response observed")
                print(f"Outcome: {result['outcome']}")
                if result["creator_count"] is not None:
                    print(f"Creator count: {result['creator_count']}")
                if result["error"]:
                    print(f"Error: {result['error']}")
                if result["result_state"]["application_errors"]:
                    print(
                        "Application errors: "
                        + " | ".join(
                            result["result_state"]["application_errors"]
                        )
                    )
                if result["result_state"]["loading_texts"]:
                    print(
                        "Loading indicators: "
                        + " | ".join(result["result_state"]["loading_texts"])
                    )
                print(f"Screenshot: {screenshot_path}")
                input("Press Enter to close the browser...")
            finally:
                browser.close()
    except (
        SearchAttemptError,
        PlaywrightError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        json.JSONDecodeError,
    ) as error:
        print(
            f"One-combination test stopped safely: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
        )
        if not screenshot_path.exists():
            print("Screenshot: not created.", file=sys.stderr)
    except EOFError:
        print("Terminal input ended; closing the browser.", file=sys.stderr)
    except KeyboardInterrupt:
        print(
            "\nOne-combination test interrupted; Chromium will close safely.",
            file=sys.stderr,
        )


def _print_live_filter_diagnostics(page: Page, filter_name: str) -> None:
    print(f"[{filter_name}] Visible filter DOM diagnostics:")
    try:
        evidence = page.locator("body").evaluate(
            """body => {
                const normalize = value => (value || "")
                    .replace(/\\s+/g, " ")
                    .trim();
                const visible = element => {
                    const style = getComputedStyle(element);
                    return element.getClientRects().length > 0 &&
                        style.visibility !== "hidden" &&
                        style.display !== "none";
                };
                const status = Array.from(
                    body.querySelectorAll('[role="status"]')
                ).map(element => ({
                    visible: visible(element),
                    text: normalize(element.innerText),
                    class: typeof element.className === "string"
                        ? element.className
                        : "",
                }));
                const dialogs = Array.from(
                    body.querySelectorAll('[role="dialog"]')
                ).filter(visible).map(element => ({
                    text: normalize(element.innerText).slice(0, 1200),
                    class: typeof element.className === "string"
                        ? element.className
                        : "",
                }));
                const controls = Array.from(
                    body.querySelectorAll("button")
                ).filter(visible).map(element => ({
                    text: normalize(element.innerText),
                    ariaLabel: element.getAttribute("aria-label") || "",
                    enabled: !element.disabled,
                })).filter(control =>
                    /^(location|niche|followers|india|reset|apply filters)$/i
                        .test(control.ariaLabel || control.text)
                );
                return {status, dialogs, controls};
            }"""
        )
        print(json.dumps({
            "url": page.url,
            "dom": evidence,
        }, ensure_ascii=False, indent=2))
    except PlaywrightError as error:
        print(f"Could not capture filter DOM diagnostics: {error}", file=sys.stderr)


def _run_filter_verification_steps(
    page: Page,
    combination: Dict[str, Any],
    follower_option_text: str,
) -> None:
    steps = [
        (
            "Location",
            lambda: _select_location_combination(page, combination),
        ),
        (
            "Niche",
            lambda: _select_single_filter_option(
                page,
                "Niche",
                combination["niche"],
                combination["niche"],
            ),
        ),
    ]
    if combination.get("platform") is not None:
        steps.append((
            "Platform",
            lambda: _select_single_filter_option(
                page,
                "Platform",
                combination["platform"],
                combination["platform"],
            ),
        ))
    steps.append(
        (
            "Followers",
            lambda: _select_single_filter_option(
                page,
                "Followers",
                follower_option_text,
                combination["follower_preset"],
            ),
        )
    )
    for filter_name, select_and_apply in steps:
        print(f"\n[{filter_name}] Starting live filter verification.")
        try:
            select_and_apply()
        except (
            SearchAttemptError,
            PlaywrightError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            print(f"[{filter_name}] FAILED: {error}", file=sys.stderr)
            _print_live_filter_diagnostics(page, filter_name)
            raise SearchAttemptError(
                f"Live filter verification stopped at {filter_name}: {error}"
            ) from error
        print(
            f"[{filter_name}] Selection verified and Apply confirmation passed."
        )


def _run_live_filter_verification(page: Page) -> None:
    combinations = _load_search_combinations()
    if not combinations:
        raise SearchAttemptError(
            "No validated combination is available for filter verification."
        )
    combination = combinations[0]

    try:
        follower_results = json.loads(
            FOLLOWER_PRESETS_JSON_PATH.read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError) as error:
        raise SearchAttemptError(
            f"Could not read the existing follower preset data: {error}"
        ) from error
    preset = next(
        (
            candidate
            for candidate in follower_results.get("presets", [])
            if isinstance(candidate, dict) and
            candidate.get("name") == combination["follower_preset"]
        ),
        None,
    )
    evidence = preset.get("evidence") if isinstance(preset, dict) else None
    follower_option_text = (
        evidence.get("option_text")
        if isinstance(evidence, dict)
        else None
    )
    if not isinstance(follower_option_text, str) or not follower_option_text.strip():
        raise SearchAttemptError(
            "The verified follower preset display text is unavailable."
        )
    parsed_range = _derive_follower_preset_values({
        "display_text": follower_option_text,
    })
    if (
        parsed_range[0] != combination["min_followers"] or
        parsed_range[1] != combination["max_followers"] or
        parsed_range[2] != combination["max_is_open_ended"] or
        parsed_range[4] is not None
    ):
        raise SearchAttemptError(
            "Follower preset display text does not match the saved range."
        )

    print(
        "[Preflight] Creator Search page is responsive; testing verified "
        "Location, Niche, and Followers controls."
    )
    print(
        "[Plan] India → "
        f"{combination['state']} → {combination['city']} → "
        f"{combination['niche']} → {combination['follower_preset']} "
        f"({follower_option_text})"
    )
    print("[Safety] This mode never clicks Search and never opens the checkpoint.")
    _run_filter_verification_steps(
        page,
        combination,
        follower_option_text,
    )
    print(
        "\nLIVE FILTER VERIFICATION PASSED: Location, Niche, and Followers "
        "each applied and cleared the pending status."
    )


def _run_live_filter_verification_entrypoint() -> None:
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                try:
                    page.goto(LOGIN_URL, wait_until="domcontentloaded")
                except PlaywrightError as error:
                    raise SearchAttemptError(
                        f"Could not open the Kriyah login page: {error}"
                    ) from error

                print(
                    "Chromium is visible. Log in to Kriyah manually; "
                    "no credentials are read or stored."
                )
                input("Press Enter only after login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected during manual login."
                    )
                if not _is_creator_search_url(page.url):
                    page.goto(
                        CREATOR_SEARCH_URL,
                        wait_until="domcontentloaded",
                    )
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page is not responsive at the expected URL."
                    )

                connection_status = _stabilize_connection_after_login(
                    page,
                    "live filter verification",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE "
                        f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                        "filter verification was not run."
                    )

                network_diagnostics = _NetworkDiagnostics(page)
                try:
                    network_diagnostics.start()
                    _run_live_filter_verification(page)
                except (
                    SearchAttemptError,
                    PlaywrightError,
                    OSError,
                    TypeError,
                    ValueError,
                ) as error:
                    print(
                        f"Live filter verification stopped safely: {error}",
                        file=sys.stderr,
                    )
                finally:
                    network_diagnostics.stop()
                try:
                    input("Press Enter to close the browser...")
                except EOFError:
                    print(
                        "Terminal input ended; closing the browser.",
                        file=sys.stderr,
                    )
            finally:
                browser.close()
    except EOFError:
        print(
            "Terminal input ended before login was confirmed; no filters were changed.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        print(
            "\nLive filter verification interrupted; Chromium will close safely.",
            file=sys.stderr,
        )
    except (PlaywrightError, RuntimeError, OSError, ValueError) as error:
        print(f"Live filter verification failed safely: {error}", file=sys.stderr)


def _filter_interface_snapshot(page: Page) -> Dict[str, Any]:
    return page.evaluate(
        """() => {
            const normalize = value => (value || "")
                .replace(/\\s+/g, " ")
                .trim();
            const visible = element => {
                if (!(element instanceof HTMLElement)) return false;
                const style = getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.visibility !== "hidden" &&
                    style.display !== "none";
            };
            const cssEscape = value => {
                if (window.CSS && CSS.escape) return CSS.escape(value);
                return value.replace(/[^a-zA-Z0-9_-]/g, "\\\\$&");
            };
            const stableSelector = element => {
                if (element.id) return "#" + cssEscape(element.id);
                for (const attr of ["data-testid", "data-cy", "aria-label", "name"]) {
                    const value = element.getAttribute(attr);
                    if (value) return `[${attr}=${JSON.stringify(value)}]`;
                }
                const role = element.getAttribute("role");
                if (role) return `${element.tagName.toLowerCase()}[role="${role}"]`;
                return element.tagName.toLowerCase();
            };
            const elementDetails = element => {
                const rect = element.getBoundingClientRect();
                const role = element.getAttribute("role") || "";
                const ariaLabel = normalize(element.getAttribute("aria-label") || "");
                const text = normalize(element.innerText);
                let playwrightLocator = stableSelector(element);
                if (role && ariaLabel) {
                    playwrightLocator =
                        `page.get_by_role("${role}", name=${JSON.stringify(ariaLabel)}, exact=True)`;
                } else if (role) {
                    playwrightLocator =
                        `page.get_by_role("${role}", name=${JSON.stringify(text)}, exact=True)`;
                } else if (element.id) {
                    playwrightLocator = `page.locator(${JSON.stringify("#" + cssEscape(element.id))})`;
                }
                return {
                    selector: stableSelector(element),
                    tag: element.tagName.toLowerCase(),
                    role: role,
                    aria_label: ariaLabel,
                    text: text.slice(0, 300),
                    playwright_locator: playwrightLocator,
                    visible: visible(element),
                    enabled: !element.matches(":disabled"),
                    id: element.id || "",
                    rect: {
                        x: Math.round(rect.x),
                        y: Math.round(rect.y),
                        width: Math.round(rect.width),
                        height: Math.round(rect.height),
                    },
                };
            };

            const filterNames = [
                "Country", "State", "City", "Location",
                "Creator Niche", "Niche", "Followers Range", "Followers"
            ];
            const filterControls = [];
            for (const element of document.querySelectorAll(
                "button, [role='button'], [role='combobox'], [role='textbox'], " +
                "[role='searchbox'], input, select, label, " +
                "p, span, div, section"
            )) {
                if (!visible(element)) continue;
                const text = normalize(element.innerText || element.value);
                const label = normalize(element.getAttribute("aria-label") || "");
                const combined = normalize(`${text} ${label}`);
                if (filterNames.some(name =>
                    combined.toLowerCase().includes(name.toLowerCase())
                )) {
                    filterControls.push(elementDetails(element));
                }
            }

            const applyCandidates = Array.from(
                document.querySelectorAll("button, [role='button']")
            ).filter(element => {
                if (!visible(element)) return false;
                const text = normalize(element.innerText);
                const label = normalize(element.getAttribute("aria-label") || "");
                return /^apply\\s+filters?$/i.test(text) ||
                    /^apply\\s+filters?$/i.test(label);
            }).map(elementDetails);

            const loadingCandidates = [];
            for (const element of document.querySelectorAll(
                "[role='progressbar'], [role='status'], [aria-busy='true'], " +
                "[class*='loading' i], [class*='spinner' i], [class*='skeleton' i]"
            )) {
                if (!visible(element)) continue;
                const text = normalize(element.innerText);
                const busy = element.getAttribute("aria-busy") === "true";
                const className = typeof element.className === "string"
                    ? element.className : "";
                if (busy || /loading|please wait|fetching|spinner/i.test(
                    `${text} ${className}`
                )) loadingCandidates.push(elementDetails(element));
            }

            const noResultsCandidates = [];
            const errorCandidates = [];
            for (const element of document.querySelectorAll(
                "p, span, div, section, h1, h2, h3, li"
            )) {
                if (!visible(element)) continue;
                const text = normalize(element.innerText);
                if (!text || text.length > 300) continue;
                if (/((no|0)\\s*(creator|creators|result|results)|nothing to show|no matches|didn['’]?t find)/i.test(text)) {
                    noResultsCandidates.push(elementDetails(element));
                }
                if (/((unable|failed|error|went wrong)|try again|network|offline|connection)/i.test(text)) {
                    errorCandidates.push(elementDetails(element));
                }
            }

            const resultCandidates = [];
            for (const element of document.querySelectorAll(
                "main, [role='main'], [role='list'], [aria-live], " +
                "[class*='creator' i], [class*='result' i], " +
                "[class*='card' i], [class*='grid' i]"
            )) {
                if (!visible(element)) continue;
                const rect = element.getBoundingClientRect();
                const textLength = normalize(element.innerText).length;
                const children = element.children.length;
                if (rect.width < 80 || rect.height < 80) continue;
                resultCandidates.push({
                    ...elementDetails(element),
                    child_count: children,
                    text_length: textLength,
                });
            }

            const dialogs = Array.from(document.querySelectorAll(
                "[role='dialog'], [aria-modal='true'], dialog"
            )).filter(visible).map(elementDetails);

            return {
                url: location.href,
                title: document.title,
                filter_controls: filterControls,
                apply_candidates: applyCandidates,
                result_candidates: resultCandidates,
                loading_candidates: loadingCandidates,
                no_results_candidates: noResultsCandidates,
                error_candidates: errorCandidates,
                dialogs: dialogs,
                visible_text_sample: normalize(document.body.innerText).slice(0, 6000),
            };
        }"""
    )


def _print_filter_interface_report(
    snapshot: Dict[str, Any],
    screenshot_path: Path,
    network_events: List[Dict[str, Any]],
    navigator_on_line: Optional[bool],
) -> None:
    print("\nKRIYAH FILTER INTERFACE INSPECTION")
    print(f"Page URL: {_safe_diagnostic_url(snapshot.get('url', '') )['url']}")
    print(f"Page title: {snapshot.get('title', '')}")
    print(f"Navigator online: {'Yes' if navigator_on_line is True else ('No' if navigator_on_line is False else 'Unknown')}")

    filter_records = snapshot.get("filter_controls", [])
    print("\nRequired filter identification:")
    for filter_name in (
        "Country",
        "State",
        "City",
        "Creator Niche",
        "Followers Range",
    ):
        matches = [
            record
            for record in filter_records
            if filter_name.casefold() in (
                f"{record.get('text', '')} "
                f"{record.get('aria_label', '')}"
            ).casefold()
        ]
        if filter_name == "Creator Niche":
            matches = [
                record
                for record in matches
                if record
            ] or [
                record
                for record in filter_records
                if "niche" in (
                    f"{record.get('text', '')} "
                    f"{record.get('aria_label', '')}"
                ).casefold()
            ]
        if filter_name == "Followers Range":
            matches = [
                record
                for record in filter_records
                if "followers" in (
                    f"{record.get('text', '')} "
                    f"{record.get('aria_label', '')}"
                ).casefold()
            ]
        print(f"  {filter_name}:")
        if not matches:
            print("    Not identified.")
        else:
            for record in matches:
                print(f"    {json.dumps(record, ensure_ascii=False)}")

    for label, key in (
        ("Filter names and controls", "filter_controls"),
        ("Apply Filters button", "apply_candidates"),
        ("Results container candidates", "result_candidates"),
        ("Loading indicator candidates", "loading_candidates"),
        ("No-results message candidates", "no_results_candidates"),
        ("Error indicator candidates", "error_candidates"),
        ("Open dialog candidates", "dialogs"),
    ):
        records = snapshot.get(key, [])
        print(f"\n{label}:")
        if not records:
            print("  Not identified.")
        else:
            for index, record in enumerate(records, start=1):
                print(f"  {index}. {json.dumps(record, ensure_ascii=False)}")

    print("\nNetwork failures:")
    failures = [
        event
        for event in network_events
        if event.get("is_failure", bool(event.get("failure")))
    ]
    if failures:
        for failure in failures:
            print("  " + json.dumps(failure, ensure_ascii=False))
    else:
        print("  No relevant Kriyah fetch/XHR failures observed during inspection.")

    print("\nRequest cancellations:")
    cancellations = [
        event
        for event in network_events
        if event.get("event") == "requestfailed" and
        event.get("classification", "").startswith("cancelled_")
    ]
    unresolved = [
        event
        for event in network_events
        if event.get("classification") == "unknown_cancellation"
    ]
    for cancellation in cancellations + unresolved:
        print("  " + json.dumps(cancellation, ensure_ascii=False))
    if not cancellations and not unresolved:
        print("  No ERR_ABORTED requests observed during inspection.")

    print(f"\nScreenshot: {screenshot_path}")
    print(
        "Safety: Inspection mode did not click Apply Filters, did not click "
        "Search, and did not perform any creator search."
    )


def _run_filter_interface_inspection_entrypoint() -> None:
    screenshot_path = Path(__file__).with_name(
        f"kriyah_filter_interface_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                try:
                    page.goto(LOGIN_URL, wait_until="domcontentloaded")
                except PlaywrightError as error:
                    raise SearchAttemptError(
                        f"Could not open the Kriyah login page: {error}"
                    ) from error

                print(
                    "Chromium is visible. Log in manually; credentials are "
                    "not read or stored."
                )
                input("Press Enter only after login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected during manual login."
                    )
                if not _is_creator_search_url(page.url):
                    page.goto(CREATOR_SEARCH_URL, wait_until="domcontentloaded")
                if (
                    not _is_creator_search_url(page.url) or
                    not _creator_search_page_responsive(page)
                ):
                    raise SearchAttemptError(
                        "Creator Search page was not responsive at the expected URL."
                    )

                connection_status = _stabilize_connection_after_login(
                    page,
                    "filter interface inspection",
                )
                if connection_status is not False:
                    raise SearchAttemptError(
                        "Kriyah connection did not stabilize as ONLINE "
                        f"(status: {'OFFLINE' if connection_status else 'UNKNOWN'}); "
                        "filter inspection was not run."
                    )

                diagnostics = _NetworkDiagnostics(page)
                try:
                    diagnostics.start()
                    snapshot = _filter_interface_snapshot(page)

                    for filter_name in ("Location", "Niche", "Followers"):
                        try:
                            buttons = page.get_by_role(
                                "button",
                                name=re.compile(
                                    rf"\b{re.escape(filter_name)}\b",
                                    re.IGNORECASE,
                                ),
                            )
                            visible_buttons = [
                                buttons.nth(index)
                                for index in range(buttons.count())
                                if buttons.nth(index).is_visible()
                            ]
                            if len(visible_buttons) != 1:
                                continue
                            visible_buttons[0].click()
                            page.wait_for_timeout(500)
                            popup_snapshot = _filter_interface_snapshot(page)
                            for key in (
                                "filter_controls",
                                "apply_candidates",
                                "loading_candidates",
                                "no_results_candidates",
                                "error_candidates",
                                "dialogs",
                            ):
                                for record in popup_snapshot.get(key, []):
                                    existing = snapshot.get(key, [])
                                    if record not in existing:
                                        existing.append(record)
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(250)
                        except PlaywrightError as error:
                            print(
                                f"Could not inspect {filter_name} popup: "
                                f"{type(error).__name__}: {error}",
                                file=sys.stderr,
                            )

                    page.screenshot(
                        path=str(screenshot_path),
                        full_page=True,
                    )
                    _print_filter_interface_report(
                        snapshot,
                        screenshot_path,
                        diagnostics.events,
                        diagnostics.navigator_on_line,
                    )
                finally:
                    diagnostics.stop()
                try:
                    input("Press Enter to close the browser...")
                except (EOFError, KeyboardInterrupt):
                    print("Closing the browser.")
            finally:
                browser.close()
    except (SearchAttemptError, PlaywrightError, RuntimeError, OSError, ValueError) as error:
        print(
            f"Filter interface inspection stopped safely: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
        )
    except EOFError:
        print("Terminal input ended; closing the browser.", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nFilter interface inspection interrupted; Chromium will close safely.")


def _wait_for_offline_diagnostics_to_stop(page: Page, browser: Any) -> None:
    stop_requested = threading.Event()

    def wait_for_enter() -> None:
        try:
            input("Press Enter to stop diagnostics and close Chromium...")
        except (EOFError, OSError):
            print(
                "Terminal input ended; stopping passive diagnostics.",
                file=sys.stderr,
            )
        finally:
            stop_requested.set()

    threading.Thread(target=wait_for_enter, daemon=True).start()
    while not stop_requested.is_set():
        if page.is_closed() or not browser.is_connected():
            print("Page or browser closed; stopping passive diagnostics.")
            return
        try:
            page.wait_for_timeout(250)
        except PlaywrightError as error:
            print(
                "Passive diagnostics stopped because the page became "
                f"unavailable ({type(error).__name__}).",
                file=sys.stderr,
            )
            return


def _run_offline_diagnostics_entrypoint() -> None:
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                page = browser.new_page()
                try:
                    page.goto(LOGIN_URL, wait_until="domcontentloaded")
                except PlaywrightError as error:
                    raise SearchAttemptError(
                        "Could not open the Kriyah login page "
                        f"({type(error).__name__})."
                    ) from error

                print(
                    "Chromium is visible. Log in manually; credentials are "
                    "not read or stored."
                )
                input("Press Enter only after login is complete...")
                if page.is_closed() or not browser.is_connected():
                    raise SearchAttemptError(
                        "Browser or page disconnected before diagnostics started."
                    )

                diagnostics = _NetworkDiagnostics(page)
                try:
                    diagnostics.start(report_online=False)
                    _stabilize_connection_after_login(
                        page,
                        "passive offline diagnostics",
                    )
                    print(
                        "Current page: "
                        f"{_safe_diagnostic_url(page.url)['url']}"
                    )
                    snapshot = _capture_offline_diagnostic_snapshot(
                        page,
                        diagnostics.navigator_on_line,
                    )
                    notice_visible = (
                        snapshot.get("offline_notice_visible")
                        if isinstance(snapshot, dict)
                        else None
                    )
                    network_evidence = diagnostics.connectivity_evidence(
                        notice_visible
                    )
                    if not isinstance(network_evidence, dict):
                        network_evidence = {
                            "status": "UNKNOWN",
                            "diagnostic_error": (
                                "Connectivity diagnostics did not return "
                                "a structured evidence report."
                            ),
                        }
                    print(
                        "[Offline diagnostic network evidence] "
                        + json.dumps(
                            network_evidence,
                            ensure_ascii=False,
                        )
                    )
                    print(
                        "[Safety] Passive diagnostics only: no navigation, "
                        "reload, filter selection, Apply, Search, or retries."
                    )
                    _wait_for_offline_diagnostics_to_stop(page, browser)
                finally:
                    diagnostics.stop()
            finally:
                browser.close()
    except EOFError:
        print(
            "Terminal input ended; closing passive diagnostics.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        print(
            "\nPassive diagnostics interrupted; Chromium will close safely.",
            file=sys.stderr,
        )
    except (PlaywrightError, RuntimeError, OSError, ValueError) as error:
        print(
            "Offline diagnostics stopped safely "
            f"({type(error).__name__}).",
            file=sys.stderr,
        )


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Run bounded Kriyah searches, filter verification, or passive "
            "offline diagnostics."
        )
    )
    parser.add_argument(
        "--mode",
        choices=(
            "search",
            "discovery",
            "platform-discovery",
            "follower-discovery",
            "filter-verification",
            "offline-diagnostics",
            "filter-interface-inspection",
            "one-filter-combination",
            "manual-location-search",
            "dashboard",
        ),
        default="search",
        help=(
            "Run creator searches (default), follower discovery, or the "
            "filter-only live verification or passive offline diagnostics."
            " Use filter-interface-inspection to inspect selectors and "
            "capture the filtering interface without applying filters."
            " Use one-filter-combination to test exactly one combination "
            "through Apply Filters."
            " Use manual-location-search to preserve one manually selected "
            "India city and automate its live-discovered niche/follower "
            "combinations. "
            "Use platform-discovery to discover platform options without "
            "re-running location/niche discovery. Use dashboard to view local "
            "history and export CSV or Excel."
        ),
    )
    parser.add_argument(
        "--max-searches",
        type=int,
        default=DEFAULT_SEARCH_LIMIT,
        help="Maximum combinations to attempt; defaults to a two-combination test.",
    )
    parser.add_argument(
        "--all-manual-combinations",
        action="store_true",
        help=(
            "In manual-location-search mode, attempt every discovered niche and "
            "follower-range combination for the selected city."
        ),
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=DEFAULT_SEARCH_DELAY_SECONDS,
        help="Delay between combinations; defaults to five seconds.",
    )
    parser.add_argument(
        "--confirm-large-run",
        action="store_true",
        help=(
            "Required for runs above two combinations; regular search mode "
            "also requires the first two combinations to have verified results."
        ),
    )
    parser.add_argument(
        "--rerun-mode",
        choices=("skip", "all", "zero-results", "failed"),
        default="skip",
        help=(
            "Skip completed combinations by default, or re-run all completed "
            "combinations, only zero-result combinations, or only failed "
            "combinations."
        ),
    )
    parser.add_argument(
        "--dashboard-database",
        type=Path,
        default=SEARCH_PROGRESS_PATH,
        help="SQLite progress database to display in dashboard mode.",
    )
    parser.add_argument(
        "--dashboard-host",
        default="127.0.0.1",
        help="Dashboard bind address (defaults to localhost only).",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=8765,
        help="Dashboard port (defaults to 8765).",
    )
    args = parser.parse_args(argv)
    if args.all_manual_combinations and args.mode != "manual-location-search":
        parser.error("--all-manual-combinations requires --mode manual-location-search")
    if args.mode == "discovery":
        _run_discovery_workflow_entrypoint()
        return
    if args.mode == "platform-discovery":
        if PLATFORMS_JSON_PATH.exists():
            parser.error(
                f"Refusing to overwrite the existing platform discovery results: "
                f"{PLATFORMS_JSON_PATH}"
            )
        _run_platform_discovery_entrypoint()
        return
    if args.mode == "one-filter-combination":
        _run_one_filter_combination_entrypoint()
        return
    if args.mode == "manual-location-search":
        _run_manual_location_search_entrypoint(
            max_searches=args.max_searches,
            delay_seconds=args.delay_seconds,
            confirm_large_run=args.confirm_large_run,
            rerun_mode=args.rerun_mode,
            all_combinations=args.all_manual_combinations,
        )
        return
    if args.mode == "dashboard":
        serve_dashboard(
            args.dashboard_database,
            host=args.dashboard_host,
            port=args.dashboard_port,
        )
        return
    if args.mode == "filter-interface-inspection":
        _run_filter_interface_inspection_entrypoint()
        return
    if args.mode == "filter-verification":
        _run_live_filter_verification_entrypoint()
        return
    if args.mode == "offline-diagnostics":
        _run_offline_diagnostics_entrypoint()
        return
    if args.mode == "follower-discovery":
        if FOLLOWER_PRESETS_JSON_PATH.exists():
            parser.error(
                f"Refusing to overwrite the existing follower discovery results: "
                f"{FOLLOWER_PRESETS_JSON_PATH}"
            )
        _run_follower_discovery_entrypoint()
        return
    _run_search_entrypoint(
        max_searches=args.max_searches,
        delay_seconds=args.delay_seconds,
        confirm_large_run=args.confirm_large_run,
        rerun_mode=args.rerun_mode,
    )


if __name__ == "__main__":
    main()
