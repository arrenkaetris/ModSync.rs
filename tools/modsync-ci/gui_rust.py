#!/usr/bin/env python3
"""Install a supplied converted TOML through the production Rust egui desktop.

Requires Python 3.11+, xvfb-run, xauth, tesseract, pyautogui, pytesseract and
Pillow. Evidence is private under --work-dir; --report contains no OCR beyond
the numeric "Base build" summary line and no mod names. The supplied game/workspace are real writable install targets. Failures
leave application recovery state intact; this driver never retries an install.

With --complete-guide the driver selects all admitted components, verifies the base
receipt, runs fresh remaining-phase validation and installation in the same desktop,
and verifies the final cumulative receipt and actual game manifest.

Subset installs: --deselect GUID (repeatable, reviewed policy skips) and
--exclude-widescreen install a defined subset of the converted TOML. The
driver never edits the supplied file: it writes IsSelected into a private copy
(the GUI honors authored IsSelected when any component is selected, via
Guide::load_for_install) and skips "Select all" when that would re-select a
deselected base component. Deselected components are reported, never covered.

The "Base build: N of M mods selected" count the GUI shows is the application's
(`selection::counts` after `game::enforce_selectable` and the dependency rules), so a
subset run asks the same binary (`modsync selection --json`) before launching and
refuses any difference from the plan. The desktop starts in wizard mode (Welcome page), so the
driver pre-seeds a declined telemetry config in the fresh settings directory so the prompt
normally never shows, still dismisses it if it appears, then clicks the "Summary / selection" nav button and
verifies the page by OCR (the "Base build" line or the page's controls) before reading it,
re-locating and re-clicking every 10 s (the buttons are disabled while the app is busy; a busy
indicator in the top bar pauses the clicks) for up to 300 s (later transitions get 90 s) and
failing with `summary_page_not_reached` if it never appears. The OCR of the Base build line
is then retried and the lines read, a screenshot and the attempts are recorded in
`selection_summary` before a mismatch is raised. Every later page transition (Validation / install,
Run validation, Install selected mods, Next, Create snapshot and install) goes through the same
`transition()` helper with its own page marker and failure reason.
"""

import argparse
import faulthandler
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

import gui_diag
import live_output


WORKER_LOGS = (("worker", "driver.log", gui_diag.TAIL_LINES),)
SUMMARY_WINDOW_SECONDS = 60
SUMMARY_CROP = (0.0, 0.05, 1.0, 0.95)
SUMMARY_OCR_LOG_LINES = 4
SUMMARY_OCR_TAIL_LINES = 12
SUMMARY_OCR_LINE_CHARS = 120
SUMMARY_TAIL_KEYWORDS = re.compile(
    r"base\s*build|selected|\bmods?\b|sharing|summary|telemetry|select\s*all|wizard|"
    r"getting\s*started|validation|pause|install|snapshot", re.IGNORECASE)
EDIT_GATE_PATTERN = re.compile(r"Pause\s*sharing\s*before\s*editing", re.IGNORECASE)
SUMMARY_NAV_LABEL = "Summary / selection"
SUMMARY_NAV_PATTERN = r"Summary\s*\S{0,2}\s*sel\w*"
NAV_WINDOW_SECONDS = 90
FIRST_NAV_WINDOW_SECONDS = 300
NAV_RETRY_SECONDS = 10
NAV_BUSY_PROBE_SECONDS = 30
NAV_SETTLE_SECONDS = 0.7
NAV_HOVER_SECONDS = 0.5
NAV_PARK_DELAY_SECONDS = 0.5
NAV_FULL_LOG_EVERY = 5
NAV_LOG_LINES = 80
TOP_BAR_FRACTION = 0.15
BUSY_PATTERN = re.compile(
    r"\b(?:Loading|Parsing|Working|Busy|Resolving|Syncing|Saving|Scanning|"
    r"Initiali[sz]ing|Please\s*wait)\w*", re.IGNORECASE)
BUSY_TEXT_CHARS = 80
SUMMARY_PAGE_MARKER = re.compile(
    r"Base\s*build|Select\s*all\b|Select\s*category|Select\s*multiple\s*categories|"
    r"All\s*categories|Load\s*a\s*guide\s*first", re.IGNORECASE)
VALIDATION_NAV_LABEL = "Validation / install"
VALIDATION_PAGE_MARKER = re.compile(r"Run\s*validation|Analyze\s*conflicts|Install\s*selected\s*mods", re.IGNORECASE)
VALIDATION_STARTED_MARKER = re.compile(
    r"Validating\b|Starting\s*validation|Validation\s*(?:completed|passed)", re.IGNORECASE)
FRESH_VALIDATION_STARTED_MARKER = re.compile(
    r"^\s*(?:Validating\b|Starting\s*validation\b)", re.IGNORECASE)
INSTALL_REVIEW_MARKER = re.compile(r"Ready\s*to\s*Install", re.IGNORECASE)
INSTALL_CONFIRMATION_MARKER = re.compile(
    r"Create\s*snap|snap\w*\s*needs|Install\s*selected\s*mods\s*\?", re.IGNORECASE)
INSTALL_START_PATTERN = r"snap\w*\s*and\s*inst\w*|Create\s*snap\w*\s*and"
INSTALL_START_FRAGMENTS = re.compile(
    r"^\W*(?:cr\w*|sn\w*|\w*shot|\w*hot|an|and|ins\w*|\w*tall\w*|na)\W*$", re.IGNORECASE)
INSTALL_START_ANCHOR = re.compile(r"^\W*c?anc\w{0,3}\W*$", re.IGNORECASE)
INSTALL_START_OCR_SCALES = (2, 3, 1)
FRAGMENT_GAP_HEIGHTS = 6
FRAGMENT_ROW_HEIGHTS = 0.7
FRAGMENT_ANCHORLESS_MIN = 3
FRAGMENT_ANCHORLESS_SHARE = 0.6
WORD_BOX_REGION = (0.2, 0.2, 0.8, 0.8)
WORD_BOX_LIMIT = 150
CONFIRMATION_OCR_SCALES = (2, 1)
CONFIRMATION_RECLICK_SECONDS = 45
CONFIRMATION_RECLICKS = 1
CONFIRMATION_NOISE_LINES = 3
CHANGED_FRAME_LOG_LINES = 150
INSTALLATION_STARTED_MARKER = re.compile(
    r"Installing\b(?!\s*multiple)|What.?s\s*Happening|Stop\s*Install|Installation\s*complete", re.IGNORECASE)
INSTALLATION_COMPLETE_PATTERN = r"Installation\s*complete(?!d)"
INSTALLATION_FAILURE_MARKER = re.compile(
    r"Install\s*stopped|completed\s*with\s*errors|reported\s*errors|\[Error\]", re.IGNORECASE)
INSTALLATION_COMPONENT_STEP_PATTERN = re.compile(
    r"(?:\[Error\]\s*)?(?:Error\s*:\s*)?(?P<component>.+?)\s*/\s*step\s+"
    r"(?P<step>\d+)\s*\((?P<action>[^)]*)\)", re.IGNORECASE)
PATCHER_ERROR_PATTERN = re.compile(r"\[Error\]|Could\s+not\s+find\s+the\s+file", re.IGNORECASE)
# Successful structured receipts preserve the original vendor's failure_regex
# strings. A bare quoted "Error: " array value is provenance, not an error.
# Match only that empty label followed by a JSON delimiter; quoted messages
# containing actual error details and all unquoted error markers stay visible.
QUOTED_ERROR_PATTERN_LABEL = re.compile(
    r'''["'“”‘’]\s*ERROR\s*:\s*["'“”‘’](?=\s*[,}\]])''', re.IGNORECASE)
NEXT_PATTERN = r"\bNext\b"
PAUSE_SHARING_PATTERN = r"Pause\s*sharing\s*to\s*edit"
PAUSE_SHARING_RETRY_SECONDS = 5
TELEMETRY_PROMPT = re.compile(
    r"Telemetry\s*preference|Allow\s*configured|Keep\s*tele\w*\s*off", re.IGNORECASE)
TELEMETRY_KEEP_PATTERN = r"Keep\s*tele\w*(?:\s*off)?|\btele\w*\s*off\b"
TELEMETRY_PROMPT_WINDOW_SECONDS = 20
TELEMETRY_RETRY_SECONDS = 3
TELEMETRY_CONFIG_NAME = "telemetry_config.json"
SUMMARY_SCREENSHOT = "selection-summary.png"
SUMMARY_PATTERN = re.compile(r"Base\s*build\s*:?\s*(\d+)\s*of\s*(\d+)\s*mods?\s*selected", re.IGNORECASE)
SUMMARY_FRAGMENT = re.compile(r"Base\s*build.{0,70}", re.IGNORECASE)
QUERY_TIMEOUT_SECONDS = 120
OCR_CALL_TIMEOUT_SECONDS = 45
OCR_ATTEMPTS = 3
OCR_RETRY_PAUSE_SECONDS = 1.0
OCR_TIMEOUT_MESSAGE = "Tesseract process timeout"
BANNER_OCR_SCALES = (1, 2)


class Blocked(Exception):
    pass


class AutomationClient:
    """Line-delimited JSON client for ModSync's opt-in `--automation-socket` bridge."""

    def __init__(self, path, timeout=30.0):
        self.path = Path(path)
        self.timeout = timeout
        self._sock = None
        self._token = None
        self._file = None

    def connect(self, limit, check=lambda: None, clock=time.monotonic, sleep=time.sleep):
        while clock() < limit:
            check()
            try:
                if os.name == "posix" and hasattr(socket, "AF_UNIX") and not self.path.is_file():
                    if self.path.exists():
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        sock.settimeout(max(0.5, min(self.timeout, limit - clock())))
                        sock.connect(str(self.path))
                        self._sock = sock
                        self._file = sock.makefile("r", encoding="utf-8")
                        return True
                elif self.path.is_file():
                    address = self.path.read_text(encoding="utf-8").strip()
                    if address.startswith("{"):
                        descriptor = json.loads(address)
                        host, port = "127.0.0.1", descriptor["port"]
                        self._token = descriptor["token"]
                    else:
                        host, port = address.rsplit(":", 1)
                    if host == "127.0.0.1":
                        sock = socket.create_connection(
                            (host, int(port)),
                            timeout=max(0.5, min(self.timeout, limit - clock())),
                        )
                        self._sock = sock
                        self._file = sock.makefile("r", encoding="utf-8")
                        return True
            except (OSError, ValueError, KeyError):
                # Descriptor may be empty or half-written while the GUI starts; retry.
                pass
            sleep(0.05)
        return False

    def close(self):
        try:
            if self._file is not None:
                self._file.close()
        except OSError:
            pass
        try:
            if self._sock is not None:
                self._sock.close()
        except OSError:
            pass
        self._file = None
        self._sock = None

    def request(self, payload, deadline=None):
        if self._sock is None or self._file is None:
            raise Blocked("automation_socket_not_connected")
        if deadline is not None and hasattr(time, "time"):
            self._sock.settimeout(max(0.5, min(self.timeout, deadline - time.monotonic())))
        if self._token is not None:
            payload = {**payload, "token": self._token}
        raw_req = json.dumps(payload, separators=(",", ":")) + "\n"
        try:
            self._sock.sendall(raw_req.encode("utf-8"))
            line = self._file.readline()
        except OSError as error:
            raise Blocked("desktop_exited_before_completion") from error
        if not line:
            raise Blocked("desktop_exited_before_completion")
        try:
            response = json.loads(line)
        except ValueError as error:
            raise Blocked("automation_protocol_error: invalid_json") from error
        if not isinstance(response, dict) or "snapshot" not in response:
            raise Blocked("automation_protocol_error: " + str(response.get("error") if isinstance(response, dict) else line)[:120])
        return response

    def snapshot(self, deadline=None):
        return self.request({"cmd": "snapshot"}, deadline=deadline)["snapshot"]

    def scroll_into_view(self, control_id, deadline=None):
        return self.request({"cmd": "scroll_into_view", "id": control_id}, deadline=deadline)

    def click(self, control_id, deadline=None):
        return self.request({"cmd": "click", "id": control_id}, deadline=deadline)

    def set_text(self, control_id, text, deadline=None):
        return self.request({"cmd": "set_text", "id": control_id, "text": text}, deadline=deadline)

    def key(self, key_name, deadline=None):
        return self.request({"cmd": "key", "key": key_name}, deadline=deadline)


def check_semantic_failures(snap, result):
    logs = [str(line) for line in snap.get("recent_logs", []) if str(line).strip()]
    status = str(snap.get("validation_status", "")).strip()
    combined = "\n".join([*logs, status] if status else logs)
    if snap.get("installing_failed") or snap.get("phase_failed") or INSTALLATION_FAILURE_MARKER.search(combined):
        record_installation_failure(result, logs or ([status] if status else []))
        raise Blocked("installation_stopped")
    visible_failure_text = QUOTED_ERROR_PATTERN_LABEL.sub(
        lambda match: re.sub(r"[^\n]", " ", match.group()), combined)
    failure = re.search(
        r"validation (?:failed|stopped|did not complete)|installation (?:failed|stopped|review blocked)|"
        r"review remains open|requires? review|unreviewed|"
        r"result discarded|not applied|recovery required|\bERROR\s*:",
        visible_failure_text, re.IGNORECASE,
    )
    if failure:
        result["visible_failure"] = {
            "stage": result.get("stage"),
            "matched": failure.group()[:160],
            "ocr_context": combined[max(0, failure.start() - 80):failure.end() + 160],
        }
        raise Blocked("visible_review_validation_or_install_error")


def control_entry(snap, control_id):
    for item in snap.get("controls", ()):
        if item.get("id") == control_id:
            return item
    return None


def wait_for_semantic_selection_summary(client, plan, result, private, deadline, check_time,
                                        window=SUMMARY_WINDOW_SECONDS):
    expected = (plan["base_selected"], plan["base_total"])
    summary = {"expected": "Base build: %d of %d mods selected" % expected,
               "observed": [], "attempts": 0, "matched": False, "ocr_tail": "",
               "mode": "automation_socket"}
    result["selection_summary"] = summary
    limit = min(deadline, time.monotonic() + window)
    while True:
        check_time()
        snap = client.snapshot(deadline)
        check_semantic_failures(snap, result)
        summary["attempts"] += 1
        line = " ".join(str(snap.get("selection_summary") or "").split())
        if line:
            summary["ocr_tail"] = line
            for fragment in SUMMARY_FRAGMENT.finditer(line):
                shown = " ".join(fragment.group(0).split())
                found = SUMMARY_PATTERN.search(shown)
                if found and (int(found.group(1)), int(found.group(2))) == expected:
                    summary["matched"] = True
                if shown not in summary["observed"]:
                    summary["observed"] = (summary["observed"] + [shown])[-6:]
        save(private / "selection-summary.json", summary)
        if summary["matched"]:
            return summary
        if time.monotonic() >= limit:
            raise Blocked("selection_summary_does_not_match_expected_subset")
        time.sleep(0.05)


def drive_semantic(args, private, result, plan, client, deadline, check_time, mark):
    events = []

    def record_event(control_id, label, snap):
        entry = control_entry(snap, control_id)
        rect = entry.get("rect", [0, 0, 0, 0]) if entry else [0, 0, 0, 0]
        cx = int((rect[0] + rect[2]) / 2)
        cy = int((rect[1] + rect[3]) / 2)
        events.append({"control": label, "id": control_id, "coordinates": (cx, cy), "matched": label})
        save(private / "clicks.json", events)
        print("gui_rust: semantic click %r (%s) at (%d, %d)" % (label, control_id, cx, cy), flush=True)
        return cx, cy

    def clear_gates(snap):
        if "first_run_telemetry" in snap.get("modals", ()):
            res = client.click("modal.telemetry.keep_off", deadline)
            record_event("modal.telemetry.keep_off", "Keep telemetry off", snap)
            return res["snapshot"]
        if snap.get("sharing_edit_blocked"):
            pause = control_entry(snap, "sharing.pause_to_edit")
            if pause and pause.get("enabled"):
                res = client.click("sharing.pause_to_edit", deadline)
                record_event("sharing.pause_to_edit", "Pause sharing to edit", snap)
                return res["snapshot"]
        return None

    def semantic_transition(name, control_id, label, predicate, reason,
                            window=NAV_WINDOW_SECONDS, retry=True, scroll_first=False,
                            require_click=False):
        result["stage"] = name + "_navigation"
        mark()
        navigation = {"label": label, "id": control_id, "mode": "automation_socket",
                      "attempts": 0, "reached": False, "label_not_found": 0,
                      "clicks": [], "ocr_tail": "", "window_seconds": window,
                      "busy_waits": 0, "busy_text": "", "retry": retry, "label_clicks": 0}
        result[name + "_navigation"] = navigation
        evidence = name + "-navigation"
        started = time.monotonic()
        limit = min(deadline, started + window)
        last_click = started - NAV_RETRY_SECONDS
        scrolled = False

        while True:
            check_time()
            snap = client.snapshot(deadline)
            navigation["attempts"] += 1
            check_semantic_failures(snap, result)
            if (not require_click or navigation["label_clicks"] > 0) and predicate(snap):
                navigation["reached"] = True
                save(private / (evidence + ".json"), navigation)
                return snap
            gated = clear_gates(snap)
            if gated is not None:
                continue
            now = time.monotonic()
            if snap.get("busy"):
                navigation["busy_waits"] += 1
                navigation["busy_text"] = "busy"
            entry = control_entry(snap, control_id)
            if entry is None:
                navigation["label_not_found"] += 1
            else:
                if scroll_first and not scrolled:
                    snap = client.scroll_into_view(control_id, deadline)["snapshot"]
                    entry = control_entry(snap, control_id)
                    scrolled = True
                can_click = bool(entry and entry.get("enabled")) and not snap.get("busy")
                due = (navigation["label_clicks"] == 0
                       or (retry and now - last_click >= 1.0)
                       or (not retry and navigation["label_clicks"] == 1 and now - last_click >= 10.0))
                if can_click and due:
                    cx, cy = record_event(control_id, label, snap)
                    res = client.click(control_id, deadline)
                    last_click = now
                    navigation["label_clicks"] += 1
                    navigation["clicks"] = (navigation["clicks"] + [{
                        "control": label, "id": control_id, "x": cx, "y": cy,
                        "after_seconds": round(now - started, 2), "matched": label}])[-12:]
                    snap = res["snapshot"]
                    check_semantic_failures(snap, result)
                    if predicate(snap):
                        navigation["reached"] = True
                        save(private / (evidence + ".json"), navigation)
                        return snap
                    continue
            if now >= limit:
                save(private / (evidence + ".json"), navigation)
                raise Blocked(reason)
            time.sleep(0.05)

    def wait_until(stage_name, predicate, reason, window=None):
        result["stage"] = stage_name
        mark()
        limit = min(deadline, time.monotonic() + (window or args.timeout))
        while True:
            check_time()
            snap = client.snapshot(deadline)
            check_semantic_failures(snap, result)
            gated = clear_gates(snap)
            if gated is not None:
                snap = gated
            if predicate(snap):
                return snap
            if time.monotonic() >= limit:
                raise Blocked(reason)
            time.sleep(0.05)

    mark("install")
    semantic_transition(
        "summary", "nav.summary", SUMMARY_NAV_LABEL,
        lambda s: s.get("utility") is True and s.get("page") == 1 and not s.get("sharing_edit_blocked"),
        "summary_page_not_reached", window=FIRST_NAV_WINDOW_SECONDS,
    )
    if plan["click_select_all"]:
        snap = wait_until(
            "Select all",
            lambda s: not s.get("busy") and bool((control_entry(s, "selection.select_all") or {}).get("enabled")),
            "visible_control_missing", window=NAV_WINDOW_SECONDS,
        )
        record_event("selection.select_all", "Select all", snap)
        res = client.click("selection.select_all", deadline)
        if not res.get("ok"):
            raise Blocked("visible_control_missing")
        wait_until("Select all", lambda s: not s.get("busy"), "gui_timeout", window=NAV_WINDOW_SECONDS)
    if plan["subset"]:
        result["stage"] = "selection_summary"
        mark()
        wait_for_semantic_selection_summary(client, plan, result, private, deadline, check_time)
    semantic_transition(
        "validation_page", "nav.validation", VALIDATION_NAV_LABEL,
        lambda s: s.get("utility") is True and s.get("page") == 2 and not s.get("sharing_edit_blocked"),
        "validation_page_not_reached",
    )
    if plan.get("needs_process_trust"):
        snap = wait_until(
            "Trust this guide to run external programs",
            lambda s: not s.get("busy") and bool((control_entry(s, "validation.trust_processes") or {}).get("enabled")),
            "visible_control_missing", window=NAV_WINDOW_SECONDS,
        )
        trust = control_entry(snap, "validation.trust_processes")
        if trust and trust.get("checked") is not True:
            record_event("validation.trust_processes", "Trust this guide to run external programs", snap)
            res = client.click("validation.trust_processes", deadline)
            if not res.get("ok") or (control_entry(res["snapshot"], "validation.trust_processes") or {}).get("checked") is not True:
                raise Blocked("visible_control_missing")
        result["external_program_trust"] = "native_checkbox_in_fresh_desktop"
    semantic_transition(
        "validation_start", "validation.run", "Run validation",
        lambda s: bool(s.get("validation_active") or s.get("validated") or s.get("validation_passed") is not None),
        "validation_not_started", retry=False, require_click=True,
    )
    wait_until(
        "validation",
        lambda s: (not s.get("validation_active") and not s.get("busy")
                   and s.get("validated") is True and s.get("validation_passed") is True),
        "visible_control_missing",
    )
    semantic_transition(
        "install_review", "validation.install_selected", "Install selected mods",
        lambda s: s.get("utility") is False and s.get("wizard_page") == "InstallStart",
        "install_review_not_reached",
    )
    semantic_transition(
        "install_confirmation", "wizard.next", "Next",
        lambda s: "install_confirmation_modal" in s.get("modals", ()),
        "install_confirmation_not_reached", retry=False, require_click=True,
    )
    semantic_transition(
        "installation_start", "modal.install.confirm", "Create snapshot and install",
        lambda s: ("install_confirmation_modal" not in s.get("modals", ())
                   and (s.get("installing_active")
                        or s.get("wizard_page") in ("Installing", "BaseInstallComplete", "Finished")
                        or s.get("completed_base") is not None
                        or s.get("finished") is True)),
        "installation_not_started", retry=False, require_click=True,
    )
    wait_until(
        "installation",
        lambda s: (not s.get("installing_active") and not s.get("busy")
                   and (s.get("completed_base") is not None
                        or s.get("finished") is True
                        or any(re.search(INSTALLATION_COMPLETE_PATTERN, line, re.IGNORECASE)
                               for line in s.get("recent_logs", ())))),
        "visible_control_missing",
    )
    result["ui_completed"] = True
    mark(stage="receipt")
    if not getattr(args, "complete_guide", False):
        verify_receipt(args, result, check_time, plan["expected_components"])
        return

    phases = []

    def record_phase(phase, installed, cumulative, validation, confirmation):
        verify_receipt(args, result, check_time, cumulative)
        phases.append({
            "phase": phase,
            "expected_guids": sorted(installed),
            "completed_guids": result["completed_guids"],
            "validation_passed": validation,
            "snapshot_confirmed": (
                result[confirmation + "_navigation"]["reached"]
                and result[("installation_start" if phase == "base" else
                            "remaining_installation_start") + "_navigation"]["reached"]
            ),
            "ui_completed": True,
            "receipt_sha256": result["receipt_sha256"],
            "verified_game_files": result["verified_game_files"],
        })
        result["phases"] = phases
        result["status"] = "blocked"
        result["ui_completed"] = False

    record_phase("base", plan["base_guids"], plan["base_guids"], True, "install_confirmation")
    if plan["remaining_guids"]:
        semantic_transition(
            "base_completion", "wizard.next", "Continue",
            lambda s: s.get("wizard_page") == "BaseInstallComplete",
            "base_completion_page_not_reached",
        )
        if plan["widescreen_notice"]:
            semantic_transition(
                "widescreen_notice", "wizard.next", "Next",
                lambda s: s.get("wizard_page") == "WidescreenNotice",
                "widescreen_notice_not_reached",
            )
        semantic_transition(
            "remaining_selection", "wizard.next", "Next",
            lambda s: (s.get("utility") is False
                       and s.get("wizard_page") == "WidescreenModSelection"
                       and int(s.get("selected_widescreen", 0)) > 0),
            "remaining_selection_not_reached",
        )
        # Drive remaining-phase validation inline on Page::WidescreenModSelection
        # via scroll_into_view + click on validation.run without utility-tab detour.
        semantic_transition(
            "remaining_validation_start", "validation.run", "Run validation",
            lambda s: (s.get("utility") is False
                       and s.get("wizard_page") == "WidescreenModSelection"
                       and bool(s.get("validation_active") or s.get("validated")
                                or s.get("validation_passed") is not None)),
            "remaining_validation_not_started",
            retry=False, scroll_first=True, require_click=True,
        )
        wait_until(
            "remaining_validation",
            lambda s: (s.get("utility") is False
                       and s.get("wizard_page") == "WidescreenModSelection"
                       and not s.get("validation_active") and not s.get("busy")
                       and s.get("validated") is True and s.get("validation_passed") is True),
            "visible_control_missing",
        )
        semantic_transition(
            "remaining_confirmation", "wizard.next", "Next",
            lambda s: "install_confirmation_modal" in s.get("modals", ()),
            "remaining_confirmation_not_reached", retry=False, require_click=True,
        )
        semantic_transition(
            "remaining_installation_start", "modal.install.confirm", "Create snapshot and install",
            lambda s: ("install_confirmation_modal" not in s.get("modals", ())
                       and (s.get("installing_active")
                            or s.get("wizard_page") in ("WidescreenInstalling", "WidescreenComplete", "Finished")
                            or s.get("finished") is True)),
            "remaining_installation_not_started", retry=False, require_click=True,
        )
        wait_until(
            "remaining_installation",
            lambda s: (not s.get("installing_active") and not s.get("busy")
                       and (s.get("finished") is True
                            or s.get("wizard_page") in ("WidescreenComplete", "Finished")
                            or any(re.search(INSTALLATION_COMPLETE_PATTERN, line, re.IGNORECASE)
                                   for line in s.get("recent_logs", ())))),
            "visible_control_missing",
        )
        record_phase("remaining", plan["remaining_guids"], plan["expected_components"],
                     True, "remaining_confirmation")
        result["widescreen_phase"] = "completed_and_verified"
    elif plan["widescreen_phase"] == "pending":
        result["widescreen_phase"] = "not_installed_due_to_policy"
    verify_receipt(args, result, check_time, plan["expected_components"])
    result["ui_completed"] = True
    result["complete_guide"] = True


EXECUTE_RUNNER_PATHS = ("execute_request_dir", "execute_xvfb", "execute_wine",
                        "execute_wineserver", "execute_wine_prefix")


def patcher_arguments(args):
    backend = getattr(args, "patcher_engine", None)
    patcher = getattr(args, "patcher", None)
    if patcher is not None and backend != "holo-patcher":
        raise Blocked("patcher_path_requires_holo_patcher_backend")
    if backend == "holo-patcher" and patcher is None:
        raise Blocked("holo_patcher_requires_explicit_executable")
    result = [] if backend is None else ["--patcher-engine", backend]
    if patcher is not None:
        path = Path(patcher).resolve(strict=True)
        if not (path.is_file() or (path.is_dir() and (path / "PyKotor/Tools/HoloPatcher/src/holopatcher/__main__.py").is_file())):
            raise Blocked("patcher_executable_missing")
        result += ["--patcher", str(path)]
    if backend in ("holo-patcher", "mod-packaged") and not execute_runner_arguments(args):
        raise Blocked("external_backend_requires_execute_runner")
    return result


def execute_runner_arguments(args):
    """Validate explicitly supplied runner paths without creating or changing anything."""
    supplied = {name: getattr(args, name, None) for name in EXECUTE_RUNNER_PATHS}
    if not any(value is not None for value in supplied.values()):
        return []
    if any(value is None for value in supplied.values()):
        raise Blocked("execute_runner_requires_all_five_paths")
    paths = {}
    for name, value in supplied.items():
        raw = Path(value).absolute()
        if ".." in raw.parts or any(path.is_symlink() for path in (raw, *raw.parents)):
            raise Blocked("execute_runner_symlink_or_noncanonical_path_" + name)
        path = raw.resolve(strict=True)
        if name in ("execute_request_dir", "execute_wine_prefix"):
            if not path.is_dir():
                raise Blocked("execute_runner_directory_required_" + name)
        elif not path.is_file() or not os.access(path, os.X_OK):
            raise Blocked("execute_runner_executable_required_" + name)
        paths[name] = path
    request, prefix = paths["execute_request_dir"], paths["execute_wine_prefix"]
    if prefix == request or not prefix.is_relative_to(request):
        raise Blocked("execute_wine_prefix_must_be_proper_child_of_request_directory")
    roots = (args.game_dir.resolve(strict=True), args.archives.resolve(strict=True))
    for name, path in paths.items():
        if any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots):
            raise Blocked("execute_runner_overlaps_game_or_archives_" + name)
    return [argument for name in EXECUTE_RUNNER_PATHS
            for argument in ("--" + name.replace("_", "-"), str(paths[name]))]


def strip_ocr_path_prefix(value):
    text = " ".join(str(value).split())
    component = text
    for separator in re.finditer(r":\s+", text):
        prefix = text[:separator.start()]
        if re.search(r"/|\\\\|\.\s*modsync|(?:^|\s)[A-Za-z]\s*:", prefix, re.IGNORECASE):
            candidate = text[separator.end():].strip()
            if candidate:
                component = candidate
    return component


def installation_failure_details(lines):
    relevant = []
    failed_component = None
    failed_step = None
    patcher_error_line = None
    for line in lines:
        line = " ".join(str(line).split())
        if not line:
            continue
        component_step = INSTALLATION_COMPONENT_STEP_PATTERN.search(line)
        if component_step:
            failed_component = strip_ocr_path_prefix(component_step.group("component"))
            failed_step = component_step.group("step")
            relevant.append(line)
        if INSTALLATION_FAILURE_MARKER.search(line):
            relevant.append(line)
        if patcher_error_line is None and PATCHER_ERROR_PATTERN.search(line):
            patcher_error_line = line
            relevant.append(line)
    return {
        "failure_ocr_lines": list(dict.fromkeys(relevant)),
        "failed_component": failed_component,
        "failed_step": failed_step,
        "patcher_error_line": patcher_error_line,
    }


def record_installation_failure(result, lines):
    result.update(installation_failure_details(lines))
    tail = [" ".join(str(line).split())[:240] for line in lines if str(line).strip()]
    if tail:
        result["failure_ocr_tail"] = tail[-40:]


def describe_error(error):
    message = " ".join(str(error).split())[:200]
    return type(error).__name__ + (": " + message if message else "")


def ocr_data(pytesseract, region, deadline, check=lambda: None, clock=time.monotonic,
             sleep=time.sleep, psm=11):
    for attempt in range(OCR_ATTEMPTS):
        try:
            return pytesseract.image_to_data(
                region,
                config=f"--psm {psm}", output_type=pytesseract.Output.DICT,
                timeout=max(0.1, min(OCR_CALL_TIMEOUT_SECONDS, deadline - clock())),
            )
        except RuntimeError as error:
            if OCR_TIMEOUT_MESSAGE not in str(error):
                raise
            if attempt + 1 == OCR_ATTEMPTS:
                raise Blocked("ocr_timeout") from error
            sleep(OCR_RETRY_PAUSE_SECONDS)
            check()


def clean_ocr_lines(lines):
    read = [" ".join(text.split())[:SUMMARY_OCR_LINE_CHARS] for text, _ in lines]
    return [text for text in read if text]


def ocr_word_boxes(data):
    """(text, left, top, right, bottom) of every non-blank word of an OCR data dict."""
    return [(data["text"][index], data["left"][index], data["top"][index],
             data["left"][index] + data["width"][index],
             data["top"][index] + data["height"][index])
            for index in range(len(data["text"])) if data["text"][index].strip()]


def central_word_boxes(words, scale, frame_width, frame_height, region=WORD_BOX_REGION,
                       limit=WORD_BOX_LIMIT):
    """Words whose centre lies in `region` of the frame, as screenshot-pixel boxes."""
    kept = []
    for text, left, top, right, bottom in words:
        horizontal = (left + right) / (2 * scale * frame_width)
        vertical = (top + bottom) / (2 * scale * frame_height)
        if region[0] <= horizontal <= region[2] and region[1] <= vertical <= region[3]:
            kept.append({"text": text[:SUMMARY_OCR_LINE_CHARS], "x": int(left / scale),
                         "y": int(top / scale), "w": int((right - left) / scale),
                         "h": int((bottom - top) / scale)})
    return sorted(kept, key=lambda box: (box["y"], box["x"]))[:limit]


def word_rows(words):
    """Group word boxes into visual rows by vertical centre."""
    rows = []
    for word in sorted(words, key=lambda item: item[2] + item[4]):
        centre = (word[2] + word[4]) / 2
        height = word[4] - word[2]
        if rows and abs(centre - rows[-1]["centre"]) <= max(height, rows[-1]["height"]) * FRAGMENT_ROW_HEIGHTS:
            rows[-1]["words"].append(word)
            rows[-1]["height"] = max(rows[-1]["height"], height)
        else:
            rows.append({"centre": centre, "height": height, "words": [word]})
    return rows


def fragment_cluster(row_words, fragments, edge, height):
    """Fragment words chained leftwards from `edge`, each within a bounded gap of the previous."""
    chosen = []
    for word in sorted(row_words, key=lambda item: item[3], reverse=True):
        if not fragments.match(word[0]) or word[3] > edge + height:
            continue
        if edge - word[3] > height * FRAGMENT_GAP_HEIGHTS:
            break
        chosen.append(word)
        edge = word[1]
    return chosen


def fragment_control_point(words, fragments, anchor):
    """Centre of a button label that OCR split into fragments, as (x, y, matched) or None.

    A button whose label Tesseract cannot read as one phrase still shows as several
    short words on one row. With a visible `anchor` word on that row (the neighbouring
    button) the fragments chained leftwards from it identify the control; without one the
    row must be mostly fragments and hold at least FRAGMENT_ANCHORLESS_MIN of them.
    """
    for row in word_rows(words):
        height = max(word[4] - word[2] for word in row["words"])
        anchors = [word for word in row["words"] if anchor.match(word[0])]
        if anchors:
            edge = min(word[1] for word in anchors)
            others = [word for word in row["words"] if word not in anchors]
            chosen = fragment_cluster(others, fragments, edge, height)
            enough = len(chosen) >= 1
        else:
            candidates = [word for word in row["words"] if fragments.match(word[0])]
            if not candidates:
                continue
            chosen = fragment_cluster(row["words"], fragments, max(word[3] for word in candidates), height)
            enough = (len(chosen) >= FRAGMENT_ANCHORLESS_MIN
                      and len(chosen) >= FRAGMENT_ANCHORLESS_SHARE * len(row["words"]))
        if not enough:
            continue
        left = min(word[1] for word in chosen)
        right = max(word[3] for word in chosen)
        top = min(word[2] for word in chosen)
        bottom = max(word[4] for word in chosen)
        matched = " ".join(word[0] for word in sorted(chosen, key=lambda item: item[1]))
        return (left + right) / 2, (top + bottom) / 2, "fragments: " + matched[:SUMMARY_OCR_LINE_CHARS]
    return None


def top_bar_lines(data, lines, frame_height, fraction=TOP_BAR_FRACTION):
    """Cleaned OCR lines whose top edge lies in the top `fraction` of the frame."""
    limit = frame_height * fraction
    kept = []
    for text, indices in lines:
        if indices and min(data["top"][index] for index in indices) < limit:
            kept.append(text)
    return clean_ocr_lines([(text, None) for text in kept])


def busy_text(read):
    """First status line that reads as a busy/loading indicator, else an empty string."""
    for text in read:
        if BUSY_PATTERN.search(text):
            return text[:BUSY_TEXT_CHARS]
    return ""


def nav_log_lines(read, relevant, attempt, failed=False):
    """Lines to print for one navigation attempt: everything on the 1st, every Nth and on failure."""
    if failed or attempt == 1 or attempt % NAV_FULL_LOG_EVERY == 0:
        return read[:NAV_LOG_LINES]
    return (relevant or read)[:SUMMARY_OCR_LOG_LINES]


def nav_click_due(now, next_click, busy, busy_cleared, last_click):
    """Whether to click the nav item now.

    Idle: click once the retry cadence has elapsed, or at once when a busy indicator just
    cleared (the control has most likely been enabled). Busy: do not click, except for a
    probe every NAV_BUSY_PROBE_SECONDS so a false-positive OCR read cannot block forever.
    """
    if busy:
        return now - last_click >= NAV_BUSY_PROBE_SECONDS
    return busy_cleared or now >= next_click


def single_click_due(label_clicks, now, last_click, page_visible,
                     reclick_seconds=CONFIRMATION_RECLICK_SECONDS, reclicks=CONFIRMATION_RECLICKS):
    """Whether a control that must not be re-clicked on a cadence is due for its next click.

    The first click is always due. Afterwards one guarded re-click is allowed, only once
    `reclick_seconds` have passed since the last click and only while the page the control
    lives on is still visible and unchanged (the click evidently did nothing).
    """
    if label_clicks == 0:
        return True
    return label_clicks <= reclicks and page_visible and now - last_click >= reclick_seconds


def new_lines(baseline, read):
    """Lines of `read` the baseline frame did not have."""
    known = set(baseline)
    return [text for text in read if text not in known]


def changed_frame_record(attempt, baseline, read, limit=CHANGED_FRAME_LOG_LINES):
    """Bounded record of a frame that differed from the baseline, for failure diagnostics."""
    return {"attempt": attempt, "line_count": len(read),
            "new_lines": new_lines(baseline, read)[:limit], "ocr_lines": read[:limit]}


def filtered_ocr_tail(read):
    kept = [text for text in read if SUMMARY_TAIL_KEYWORDS.search(text)]
    return "\n".join(kept[-SUMMARY_OCR_TAIL_LINES:])


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def save(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def seed_telemetry_config(settings):
    settings.mkdir(mode=0o700, parents=True, exist_ok=True)
    value = {
        "enabled": False,
        "user_consented": False,
        "consent_date": None,
        "anonymous_user_id": str(uuid.uuid4()),
        "environment": "production",
        "collect_usage_data": True,
        "collect_performance_metrics": True,
        "collect_crash_reports": True,
        "collect_machine_info": False,
        "enable_otlp_exporter": True,
        "endpoint": "",
        "session_id": str(uuid.uuid4()),
        "is_first_run": False,
    }
    path = settings / TELEMETRY_CONFIG_NAME
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def table_key(document):
    return "thisMod" if "thisMod" in document else "Components"


def review_owners(value, depth=0):
    """Visit real Component/Options owners, never retained provenance metadata."""
    if depth > 64:
        raise Blocked("draft_review_owner_nesting_exceeds_bound")
    if isinstance(value, list):
        for owner in value:
            yield from review_owners(owner, depth)
        return
    if not isinstance(value, dict):
        raise Blocked("draft_review_owner_malformed")
    yield value
    options = value.get("Options", [])
    if not isinstance(options, list):
        raise Blocked("draft_review_options_malformed")
    for option in options:
        yield from review_owners(option, depth + 1)


def review_required(value):
    for owner in review_owners(value):
        if "DraftReview" in owner:
            review = owner["DraftReview"]
            if not isinstance(review, dict) or review.get("RequiresReview") is not False:
                return True
        elif "DRAFT INSTRUCTIONS: parsed from guide prose" in str(owner.get("InstallationWarning", "")):
            return True
    return False


def query_run(runner, command, private, **options):
    """Keep injectable query adapters; production queries stream both file channels."""
    if runner is not subprocess.run:
        return runner(command, **options)
    capture = options.pop("capture_output", False)
    text = options.pop("text", False)
    timeout = options.pop("timeout", None)
    stdout = stderr = None
    try:
        if capture:
            stdout = (private / "selection-query-stdout.log").open("wb")
            stderr = (private / "selection-query-stderr.log").open("wb")
            options.update(stdout=stdout, stderr=stderr)
        process = live_output.Popen(command, **options)
        try:
            process.wait(timeout=timeout)
        except BaseException:
            process.kill()
            process.wait()
            raise
        process.check_output()
        result = subprocess.CompletedProcess(command, process.returncode)
        if capture:
            stdout.close()
            stderr.close()
            paths = (private / "selection-query-stdout.log", private / "selection-query-stderr.log")
            if any(path.stat().st_size > 16 * 1024 ** 2 for path in paths):
                raise Blocked("selection_query_output_exceeds_16_MiB_bound")
            result.stdout, result.stderr = [path.read_bytes() for path in paths]
            if text:
                result.stdout = result.stdout.decode("utf-8", errors="replace")
                result.stderr = result.stderr.decode("utf-8", errors="replace")
        return result
    finally:
        if stdout is not None:
            stdout.close()
        if stderr is not None:
            stderr.close()


def query_application_reviews(binary, driven_input, components, private, run=subprocess.run):
    """Validate existing receipts with the production reader; never apply its operations."""
    owners = list(review_owners(components))
    if len(owners) > 10000:
        raise Blocked("draft_review_owner_count_exceeds_bound")
    identities = [str(owner.get("Guid", "")).lower() for owner in owners]
    present = [identity for identity in identities if identity]
    if len(set(present)) != len(present):
        raise Blocked("draft_review_owner_identities_duplicate")
    home = private / "review-query-home"
    home.mkdir(mode=0o700, exist_ok=True)
    environment = {key: os.environ[key] for key in
                   ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT", "WINDIR") if key in os.environ}
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "TMPDIR"):
        directory = home / name.lower()
        directory.mkdir(mode=0o700, exist_ok=True)
        environment[name] = str(directory)
    verified = []
    for index, (owner, identity) in enumerate(zip(owners, identities)):
        if "DraftReview" not in owner:
            continue
        if not identity:
            raise Blocked("draft_review_owner_identity_missing")
        output = private / ("review-query-%04d.json" % index)
        log = private / ("review-query-%04d.log" % index)
        command = [str(binary), "guide-draft-review", str(driven_input), identity]
        try:
            with output.open("w", encoding="utf-8") as stdout, log.open("w", encoding="utf-8") as stderr:
                completed = query_run(run, command, private, cwd=private, env=environment, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, timeout=QUERY_TIMEOUT_SECONDS)
            if completed.returncode or output.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("query failed or output exceeds bound")
            report = json.loads(output.read_text(encoding="utf-8"))
            if (report.get("requiresReview") is not False
                    or str(report.get("diagnostics", {}).get("ComponentGuid", "")).lower() != identity):
                raise ValueError("owner review not approved")
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
            raise Blocked("application_draft_review_query_rejected_owner") from None
        verified.append(identity)
    return {"status": "verified", "owners_checked": len(verified), "guids": verified}


def plan_selection(components, deselect=(), exclude_widescreen=False, complete_guide=False,
                   profile_excluded=()):
    """Decide exactly which components the GUI will install, or refuse.

    Complete mode drives both phases. A validated repository profile keeps all
    definitions while selecting its admitted GUIDs; those explicit exclusions
    are separate from policy skips and uncovered widescreen components. Legacy
    mode remains a single base phase. Draft review is checked on selected
    components only; the driver never authorizes it.
    """
    if complete_guide and exclude_widescreen:
        raise Blocked("complete_guide_conflicts_with_exclude_widescreen")
    identities = [str(component.get("Guid", "")).lower() for component in components]
    requested = [str(value).lower() for value in deselect]
    if len(set(requested)) != len(requested):
        raise Blocked("deselect_guid_duplicate")
    if not set(requested) <= set(identities):
        raise Blocked("deselect_guid_not_in_input")
    policy = set(requested)
    profile_excluded = set(profile_excluded)
    if not profile_excluded <= set(identities):
        raise Blocked("profile_exclusion_guid_not_in_input")
    if profile_excluded and not complete_guide:
        raise Blocked("install_profile_requires_complete_guide")
    if policy & profile_excluded:
        raise Blocked("profile_exclusion_also_reported_as_policy_skip")
    widescreen = {identity for identity, component in zip(identities, components)
                  if component.get("WidescreenOnly") is True}
    not_installed = set() if complete_guide else widescreen - policy
    selection = []
    for identity, component in zip(identities, components):
        if identity in policy or identity in profile_excluded:
            selection.append(False)
        elif identity in widescreen:
            selection.append(complete_guide or (component.get("IsSelected") is True and not exclude_widescreen))
        else:
            selection.append(True)
    if review_required([component for component, keep in zip(components, selection) if keep]):
        raise Blocked("draft_review_receipts_require_human_source_review_driver_cannot_authorize")
    if not complete_guide and any(keep and identity in widescreen for identity, keep in zip(identities, selection)):
        raise Blocked("full_input_contains_separate_widescreen_phase_driver_supports_single_phase_only")
    deselected = {identity for identity, keep in zip(identities, selection) if not keep}
    for component, keep in zip(components, selection):
        if keep and deselected & {str(each).lower() for each in component.get("Dependencies", [])}:
            raise Blocked("selected_component_depends_on_deselected_component")
    if not any(selection):
        raise Blocked("no_component_left_selected")
    base = [identity not in widescreen for identity in identities]
    plan = {
        "selection": selection,
        "identities": identities,
        "expected_components": [identity for identity, keep in zip(identities, selection) if keep],
        "skipped_by_reviewed_policy": sorted(policy),
        "excluded_widescreen": sorted(not_installed),
        "widescreen_phase": ("pending" if complete_guide else "not_covered_by_gui_lane") if widescreen else "none_in_input",
        "base_total": sum(base),
        "base_selected": sum(keep and is_base for keep, is_base in zip(selection, base)),
        "subset": bool(policy or not_installed or profile_excluded),
        "click_select_all": not any(identity in policy | profile_excluded for identity, is_base
                                    in zip(identities, base) if is_base),
    }
    if complete_guide:
        plan["click_select_all"] = False
        plan["base_guids"] = [identity for identity, keep in zip(identities, selection)
                              if keep and identity not in widescreen]
        plan["remaining_guids"] = [identity for identity, keep in zip(identities, selection)
                                   if keep and identity in widescreen]
        if not plan["base_guids"]:
            raise Blocked("complete_guide_requires_nonempty_base_phase")
    return plan


def query_application_phase_plan(binary, driven_input, plan, private, complete_guide=False,
                                 run=subprocess.run):
    """Use the production core's read-only phase plan; never infer native deferrals.

    The same private, selected guide is subsequently opened by the desktop. Every
    selected GUID and both complete membership partitions must agree before any
    GUI process starts. A phase plan is planning evidence, never draft approval.
    """
    home = private / "phase-query-home"
    home.mkdir(mode=0o700, exist_ok=True)
    environment = {key: os.environ[key] for key in
                   ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT", "WINDIR") if key in os.environ}
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "TMPDIR"):
        directory = home / name.lower()
        directory.mkdir(mode=0o700, exist_ok=True)
        environment[name] = str(directory)
    output = private / "phase-plan.json"
    log = private / "phase-plan.log"
    command = [str(binary), "phase-plan", str(driven_input)]
    before = digest(driven_input)
    try:
        with output.open("w", encoding="utf-8") as stdout, log.open("w", encoding="utf-8") as stderr:
            completed = query_run(run, command, private, cwd=private, env=environment, stdin=subprocess.DEVNULL,
                            stdout=stdout, stderr=stderr, timeout=QUERY_TIMEOUT_SECONDS)
        if (completed.returncode or output.stat().st_size > 4 * 1024 * 1024
                or log.stat().st_size > 4 * 1024 * 1024 or digest(driven_input) != before):
            raise ValueError("phase query failed, changed input, or exceeded its output bound")
        document = json.loads(output.read_text(encoding="utf-8"))
        if (set(document) != {"schema_version", "execution_order", "base", "remaining",
                              "base_all", "remaining_all", "installed"}
                or type(document["schema_version"]) is not int or document["schema_version"] != 1
                or document["installed"] is not False):
            raise ValueError("invalid phase-plan schema")

        def identities(name):
            values = document[name]
            if (not isinstance(values, list) or len(values) > 10000
                    or any(not isinstance(value, str) or not value or len(value) > 256 for value in values)):
                raise ValueError("invalid phase-plan identities")
            values = [value.lower() for value in values]
            if len(set(values)) != len(values):
                raise ValueError("duplicate phase-plan identities")
            return values

        execution, base, remaining, base_all, remaining_all = (
            identities(name) for name in ("execution_order", "base", "remaining", "base_all", "remaining_all"))
        original = plan["identities"]
        expected = plan["expected_components"]
        base_members, remaining_members = set(base_all), set(remaining_all)
        if (len(set(original)) != len(original) or len(set(expected)) != len(expected)
                or set(execution) != set(expected) or len(execution) != len(expected)
                or base_members & remaining_members or base_members | remaining_members != set(original)
                or len(base_all) + len(remaining_all) != len(original)
                or execution != base + remaining
                or base != [identity for identity in execution if identity in base_members]
                or remaining != [identity for identity in execution if identity in remaining_members]):
            raise ValueError("application phase partition or selected execution prefix differs from plan")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        raise Blocked("application_phase_plan_query_failed_or_differs_from_selection") from None
    if not complete_guide and remaining:
        raise Blocked("full_input_contains_separate_widescreen_phase_driver_supports_single_phase_only")
    if complete_guide and not base:
        raise Blocked("complete_guide_requires_nonempty_base_phase")
    plan.update(expected_components=execution, base_guids=base, remaining_guids=remaining,
                base_total=len(base_all), base_selected=len(base),
                widescreen_phase=(("pending" if complete_guide else "not_covered_by_gui_lane")
                                  if remaining_all else "none_in_input"))
    plan["click_select_all"] = (not complete_guide
        and not set(base_all) & set(plan["skipped_by_reviewed_policy"]))
    return {"status": "matched", "schema_version": 1, "selected_components": len(execution),
            "base_selected": len(base), "remaining_selected": len(remaining),
            "base_total": len(base_all), "remaining_total": len(remaining_all),
            "phase_plan_sha256": digest(output), "installed": False}


def query_application_selection(binary, driven_input, game_dir, select_all, private,
                                run=subprocess.run):
    """Ask the real binary what the desktop will show: `modsync selection --json`.

    The GUI count is `selection::counts` after the application's own rules
    (`game::enforce_selectable` unselects AspyrExclusive components unless the game is
    the Aspyr K2, and unselecting cascades to dependents), so it is read from the same
    code rather than re-derived. `select_all` mirrors the "Select all" click
    (`select_visible` over every base component, then the dependency closure).
    Returns (lowercase GUIDs of every selected node, counts).
    """
    home = private / "selection-query-home"
    home.mkdir(mode=0o700, exist_ok=True)
    environment = os.environ.copy()
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
        directory = home / name.lower()
        directory.mkdir(mode=0o700, exist_ok=True)
        environment[name] = str(directory)
    command = [str(binary), "selection", "--input", str(driven_input), "--game-dir", str(game_dir),
               "--use-file-selection", "--json"]
    if select_all:
        command += ["--select-visible-search", ""]
    log = private / "selection-query.log"
    try:
        completed = query_run(run, command, private, cwd=private, env=environment, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=QUERY_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        log.write_text(type(error).__name__ + "\n", encoding="utf-8")
        raise Blocked("application_selection_query_failed") from None
    log.write_text((completed.stderr or "") + "\n" + str(completed.returncode) + "\n", encoding="utf-8")
    try:
        if completed.returncode:
            raise ValueError("exit")
        document = json.loads(completed.stdout)
        counts = {name: int(document["counts"][name]) for name in ("selected", "total")}
        selected = [str(guid).lower() for guid in document["selected"]]
    except (ValueError, KeyError, TypeError):
        raise Blocked("application_selection_query_failed") from None
    return selected, counts


def reconcile_selection(plan, application_selected, counts, result=None):
    """Make the plan's summary numbers the application's own, or refuse a different subset.

    The application may only agree with the plan. Anything it unselects (Aspyr-exclusive
    mods on a non-Aspyr game, dependents of those) or adds is listed by GUID and blocks
    before the desktop starts: the driver never installs or reports a different subset
    than the one it was asked for.
    """
    expected = set(plan["expected_components"])
    top = set(plan["identities"])
    chosen = set(application_selected) & top
    oracle = {
        "status": "matched" if chosen == expected else "differs_from_plan",
        "application_base_selected": counts["selected"], "application_base_total": counts["total"],
        "plan_base_selected": plan["base_selected"], "plan_base_total": plan["base_total"],
        "unselected_by_application": sorted(expected - chosen),
        "selected_by_application": sorted(chosen - expected),
    }
    if result is not None:
        result["selection_oracle"] = oracle
    if oracle["status"] != "matched":
        raise Blocked("application_selection_differs_from_plan")
    plan["base_selected"], plan["base_total"] = counts["selected"], counts["total"]
    return plan


def wait_for_selection_summary(observe, plan, result, private, window=SUMMARY_WINDOW_SECONDS,
                               clock=time.monotonic, sleep=time.sleep):
    """Retry OCR for `window` seconds until the expected Base build line shows.

    Each attempt prints its number and the first OCR lines (flushed) and the last
    attempt's text is kept in summary["ocr_tail"].

    Only OCR noise is tolerated by retrying; a different count is never accepted. The
    expected line, every distinct Base build fragment read, the attempts and a
    screenshot are recorded in result["selection_summary"] before a mismatch is raised.
    """
    expected = (plan["base_selected"], plan["base_total"])
    summary = {"expected": "Base build: %d of %d mods selected" % expected,
               "observed": [], "attempts": 0, "matched": False, "ocr_tail": ""}
    result["selection_summary"] = summary
    limit = clock() + window
    while True:
        shot, data, lines = observe()
        summary["attempts"] += 1
        read = clean_ocr_lines(lines)
        relevant = [text for text in read if SUMMARY_TAIL_KEYWORDS.search(text)]
        print("gui_rust: selection summary attempt %d (%d lines, %d relevant): %s" % (
            summary["attempts"], len(read), len(relevant),
            " | ".join((relevant or read)[:SUMMARY_OCR_LOG_LINES]) or "<no text>"),
            flush=True)
        summary["ocr_tail"] = filtered_ocr_tail(read)
        candidates = [text for text, _ in lines]
        if isinstance(data, dict) and all(
            key in data for key in ("text", "left", "top", "width", "height")
        ):
            for row in word_rows(ocr_word_boxes(data)):
                candidates.append(
                    " ".join(word[0] for word in sorted(row["words"], key=lambda item: item[1]))
                )
        for text in candidates:
            for fragment in SUMMARY_FRAGMENT.finditer(text):
                shown = " ".join(fragment.group(0).split())
                found = SUMMARY_PATTERN.search(shown)
                if found and (int(found.group(1)), int(found.group(2))) == expected:
                    summary["matched"] = True
                if shown not in summary["observed"]:
                    summary["observed"] = (summary["observed"] + [shown])[-6:]
        if summary["matched"] or clock() >= limit:
            shot.save(private / SUMMARY_SCREENSHOT)
            summary["screenshot"] = SUMMARY_SCREENSHOT
        save(private / "selection-summary.json", summary)
        if summary["matched"]:
            return summary
        if clock() >= limit:
            raise Blocked("selection_summary_does_not_match_expected_subset")
        sleep(0.5)


def rewrite_selection(text, selection):
    """Return text with IsSelected written per top-level component, changing nothing else."""
    document = tomllib.loads(text)
    key = table_key(document)
    header = "[[" + key + "]]"
    index = -1
    inside = False
    lines = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            inside = stripped == header
            lines.append(line)
            if inside:
                index += 1
                if index >= len(selection):
                    raise Blocked("selection_rewrite_incomplete")
                lines.append("IsSelected = " + ("true" if selection[index] else "false") + "\n")
            continue
        if inside and re.fullmatch(r"IsSelected\s*=\s*(true|false)", stripped):
            continue
        lines.append(line)
    rewritten = "".join(lines)
    updated = tomllib.loads(rewritten)
    if index + 1 != len(selection) or len(updated[key]) != len(selection):
        raise Blocked("selection_rewrite_incomplete")
    if [component.get("IsSelected") for component in updated[key]] != selection:
        raise Blocked("selection_rewrite_mismatch")
    for part in (document, updated):
        for component in part[key]:
            component.pop("IsSelected", None)
    if updated != document:
        raise Blocked("selection_rewrite_changed_other_fields")
    return rewritten


def stop(process):
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    except ProcessLookupError:
        process.wait()
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def drive(args, private, result):
    plan = json.loads((private / "selection-plan.json").read_text(encoding="utf-8"))
    driven_input = private / "input.toml"
    deadline = time.monotonic() + args.timeout
    process = None
    events = []
    progress = {"phase": "preflight"}
    frame = {"height": 1}
    pyautogui = pytesseract = ImageGrab = None

    def mark(phase=None, stage=None):
        progress["phase"] = phase or progress["phase"]
        gui_diag.mark_phase(private, progress["phase"], stage or result.get("stage"))

    def check_time():
        if time.monotonic() >= deadline:
            raise Blocked("gui_timeout")
        if process is not None and process.poll() is not None:
            raise Blocked("desktop_exited_before_completion")

    def observe(scale=2, box=None, invert=False, psm=11):
        check_time()
        shot = ImageGrab.grab(xdisplay=os.environ["DISPLAY"])
        shot.save(private / "latest.png")
        region = shot
        if box is not None:
            region = shot.crop((int(shot.width * box[0]), int(shot.height * box[1]),
                                int(shot.width * box[2]), int(shot.height * box[3])))
        if invert:
            from PIL import ImageOps
            region = ImageOps.invert(region.convert("L"))
        if scale != 1:
            region = region.resize((region.width * scale, region.height * scale))
        frame["height"] = region.height
        data = ocr_data(pytesseract, region, deadline, check_time, psm=psm)
        groups = {}
        for index, word in enumerate(data["text"]):
            if word.strip():
                key = tuple(data[field][index] for field in
                            ("block_num", "par_num", "line_num"))
                groups.setdefault(key, []).append(index)
        lines = [(" ".join(data["text"][index] for index in indices), indices)
                 for indices in groups.values()]
        text = "\n".join(line for line, _ in lines)
        (private / "latest-ocr.txt").write_text(text, encoding="utf-8")
        if progress["phase"] == "first_screenshot":
            mark("install")
        if INSTALLATION_FAILURE_MARKER.search(text):
            record_installation_failure(result, text.splitlines())
            raise Blocked("installation_stopped")
        visible_failure_text = QUOTED_ERROR_PATTERN_LABEL.sub(
            lambda match: re.sub(r"[^\n]", " ", match.group()), text)
        failure = re.search(
            r"validation (?:failed|stopped|did not complete)|installation (?:failed|stopped|review blocked)|"
            r"review remains open|requires? review|unreviewed|inputs changed|"
            r"result discarded|not applied|recovery required|\bERROR\s*:",
            visible_failure_text, re.IGNORECASE,
        )
        if failure:
            result["visible_failure"] = {
                "stage": result.get("stage"),
                "matched": failure.group()[:160],
                "ocr_context": text[max(0, failure.start() - 80):failure.end() + 160],
            }
            raise Blocked("visible_review_validation_or_install_error")
        return shot, data, lines

    summary_attempts = [0]

    def observe_summary():
        attempt = summary_attempts[0]
        summary_attempts[0] += 1
        mode = attempt % 5
        if mode == 0:
            return observe(scale=1, box=SUMMARY_CROP)
        if mode == 1:
            return observe(scale=2, box=SUMMARY_CROP, invert=True, psm=6)
        if mode == 2:
            return observe(scale=1)
        if mode == 3:
            return observe(scale=2, invert=True, psm=6)
        return observe()

    last_hit = {}

    def find_control(shot, data, lines, pattern, scale=2):
        matches = []
        for text, indices in lines:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            cursor = 0
            matching = []
            for index in indices:
                end = cursor + len(data["text"][index])
                if cursor < match.end() and end > match.start():
                    matching.append(index)
                cursor = end + 1
            if not matching:
                continue
            left = min(data["left"][index] for index in matching)
            top = min(data["top"][index] for index in matching)
            right = max(data["left"][index] + data["width"][index] for index in matching)
            bottom = max(data["top"][index] + data["height"][index] for index in matching)
            width, height = pyautogui.size()
            matched = " ".join(text[match.start():match.end()].split())[:SUMMARY_OCR_LINE_CHARS]
            matches.append((len(text), (left + right) / (2 * scale) * width / shot.width,
                            (top + bottom) / (2 * scale) * height / shot.height, matched))
        if not matches:
            return None
        _, horizontal, vertical, matched = min(matches)
        last_hit["text"] = matched
        return horizontal, vertical

    def find_fragment_control(shot, data, scale, fragments):
        hit = fragment_control_point(ocr_word_boxes(data), *fragments)
        if hit is None:
            return None
        horizontal, vertical, matched = hit
        width, height = pyautogui.size()
        last_hit["text"] = matched
        return (horizontal / scale * width / shot.width,
                vertical / scale * height / shot.height)

    def locate(label, optional=False, window=None, pattern=None, scales=(2,)):
        limit = min(deadline, time.monotonic() + (window or (4 if optional else args.timeout)))
        pattern = pattern or r"\s*".join(re.escape(token) for token in
                                         re.findall(r"\w+|[^\w\s]", label))
        attempt = 0
        while time.monotonic() < limit:
            scale = scales[attempt % len(scales)]
            attempt += 1
            shot, data, lines = observe(scale=scale)
            point = find_control(shot, data, lines, pattern, scale)
            if point is not None:
                shot.save(private / f"{len(events):02d}-observed.png")
                return point
            time.sleep(0.5)
        if optional:
            return None
        raise Blocked("visible_control_missing")

    def press(point, label):
        pyautogui.moveTo(*point)
        time.sleep(NAV_HOVER_SECONDS)
        pyautogui.mouseDown()
        time.sleep(0.15)
        pyautogui.mouseUp()
        time.sleep(NAV_PARK_DELAY_SECONDS)
        width, height = pyautogui.size()
        pyautogui.moveTo(max(5, width - 5), max(5, height - 5))
        matched = last_hit.get("text", "")
        events.append({"control": label, "coordinates": point, "matched": matched})
        save(private / "clicks.json", events)
        print("gui_rust: click %r at (%d, %d) matched %r" % (label, point[0], point[1], matched),
              flush=True)
        time.sleep(NAV_SETTLE_SECONDS)

    def click(label, optional=False, window=None, pattern=None, scales=(2,)):
        result["stage"] = label
        mark()
        point = locate(label, optional, window, pattern, scales=scales)
        if point is None:
            return
        press(point, label)

    def telemetry_point(shot, data, lines):
        if not any(TELEMETRY_PROMPT.search(text) for text, _ in lines):
            return None
        return find_control(shot, data, lines, TELEMETRY_KEEP_PATTERN)

    def dismiss_telemetry_prompt():
        result["stage"] = "Keep telemetry off"
        mark()
        started = time.monotonic()
        limit = min(deadline, started + TELEMETRY_PROMPT_WINDOW_SECONDS)
        last_press = None
        seen = False
        while time.monotonic() < limit:
            shot, data, lines = observe()
            visible = any(TELEMETRY_PROMPT.search(text) for text, _ in lines)
            if seen and not visible:
                return
            seen = seen or visible
            now = time.monotonic()
            if visible and (last_press is None or now - last_press >= TELEMETRY_RETRY_SECONDS):
                point = telemetry_point(shot, data, lines)
                if point is not None:
                    last_press = now
                    press(point, "Keep telemetry off")
                    continue
            time.sleep(0.5)

    def transition(name, label, marker, reason, pattern=None, window=NAV_WINDOW_SECONDS,
                   scales=(2,), retry=True, page_marker=None, fragments=None,
                   fresh_after_click=False):
        """Click `label` until `marker` is read on screen, or block with `reason`.

        The desktop ignores clicks on disabled controls (it is busy loading, saving the
        telemetry choice or changing sharing) and a modal prompt swallows them, so one click
        proves nothing: each frame dismisses the telemetry prompt and the sharing edit gate
        when shown, checks the marker, and re-locates and re-clicks the control every
        NAV_RETRY_SECONDS, or as soon as a busy indicator in the top bar clears. While one
        is showing it only waits (plus a probe click every NAV_BUSY_PROBE_SECONDS). The
        record (clicks with coordinates and matched text, a keyword-filtered OCR tail, busy
        text, and on failure every OCR line and the screenshot name) is kept in
        result["<name>_navigation"].

        With retry=False the click is not repeated on a cadence (a second click can land on
        the modal's backdrop and close what the first one opened): the control is pressed
        once and the frames are only polled, apart from one guarded re-click after
        CONFIRMATION_RECLICK_SECONDS when `page_marker` is still on screen. Each frame is OCRed
        at the next of `scales`. On failure the last frame that differed from the first one
        is kept in "changed_frame", together with "ocr_words" (boxes of the words near the
        screen centre, where the modal sits). With `fragments` (a fragment and an anchor
        regex) a control whose label OCR split into several words is also located from
        those words when the full-phrase pattern finds nothing.
        With `fresh_after_click`, a marker must be new since the initial frame and
        observed after this transition clicked its label; prior phase logs cannot qualify.
        """
        result["stage"] = name + "_navigation"
        mark()
        pattern = pattern or r"\s*".join(re.escape(token) for token in
                                         re.findall(r"\w+|[^\w\s]", label))
        navigation = {"label": label, "attempts": 0, "reached": False,
                      "label_not_found": 0, "clicks": [], "ocr_tail": "",
                      "window_seconds": window, "busy_waits": 0, "busy_text": "",
                      "retry": retry, "label_clicks": 0}
        result[name + "_navigation"] = navigation
        evidence = name + "-navigation"
        started = time.monotonic()
        limit = min(deadline, started + window)
        next_click = started
        last_pause = None
        last_click = started
        was_busy = False
        baseline = None
        changed = None

        def record(point, control):
            navigation["clicks"] = (navigation["clicks"] + [{
                "control": control, "x": int(point[0]), "y": int(point[1]),
                "after_seconds": round(time.monotonic() - started, 1),
                "matched": last_hit.get("text", "")}])[-12:]

        while True:
            scale = scales[navigation["attempts"] % len(scales)]
            shot, data, lines = observe(scale=scale)
            navigation["attempts"] += 1
            read = clean_ocr_lines(lines)
            if baseline is None:
                baseline = read
            elif new_lines(baseline, read):
                changed = changed_frame_record(navigation["attempts"], baseline, read)
            relevant = [text for text in read if SUMMARY_TAIL_KEYWORDS.search(text)]
            navigation["ocr_tail"] = filtered_ocr_tail(read)
            status = busy_text(top_bar_lines(data, lines, frame["height"]))
            print("gui_rust: %s navigation attempt %d (%d lines, %d relevant): %s" % (
                name, navigation["attempts"], len(read), len(relevant),
                " | ".join(nav_log_lines(read, relevant, navigation["attempts"])) or "<no text>"),
                flush=True)
            marker_lines = new_lines(baseline, read) if fresh_after_click else read
            if ((not fresh_after_click or navigation["label_clicks"] > 0)
                    and any(marker.search(text) for text in marker_lines)):
                navigation["reached"] = True
                if fresh_after_click:
                    navigation["fresh_marker_after_click"] = [
                        text for text in marker_lines if marker.search(text)][:8]
                shot.save(private / (evidence + ".png"))
                save(private / (evidence + ".json"), navigation)
                return
            now = time.monotonic()
            point = telemetry_point(shot, data, lines)
            if point is not None:
                press(point, "Keep telemetry off")
                record(point, "Keep telemetry off")
                continue
            if (any(EDIT_GATE_PATTERN.search(text) for text in read)
                    and (last_pause is None or now - last_pause >= PAUSE_SHARING_RETRY_SECONDS)):
                point = find_control(shot, data, lines, PAUSE_SHARING_PATTERN)
                if point is not None:
                    last_pause = now
                    press(point, "Pause sharing to edit")
                    record(point, "Pause sharing to edit")
                    continue
            busy_cleared = was_busy and not status
            was_busy = bool(status)
            if status:
                navigation["busy_text"] = status
                navigation["busy_waits"] += 1
                print("gui_rust: waiting: app busy (%s)" % status, flush=True)
            if retry or navigation["label_clicks"] == 0:
                click_due = nav_click_due(now, next_click, bool(status), busy_cleared, last_click)
            else:
                click_due = not status and single_click_due(
                    navigation["label_clicks"], now, last_click,
                    page_marker is not None and any(page_marker.search(text) for text in read)
                    and len(new_lines(baseline, read)) <= CONFIRMATION_NOISE_LINES)
            if click_due:
                point = find_control(shot, data, lines, pattern, scale)
                if point is None and fragments is not None:
                    point = find_fragment_control(shot, data, scale, fragments)
                if point is not None:
                    next_click = now + NAV_RETRY_SECONDS
                    last_click = now
                    navigation["label_clicks"] += 1
                    press(point, label)
                    record(point, label)
                    continue
                navigation["label_not_found"] += 1
            if now >= limit:
                navigation["changed_frame"] = changed
                shot.save(private / (evidence + ".png"))
                navigation["screenshot"] = evidence + ".png"
                navigation["ocr_lines"] = read[:NAV_LOG_LINES]
                navigation["top_bar"] = top_bar_lines(data, lines, frame["height"])
                navigation["ocr_scale"] = scale
                navigation["ocr_words"] = central_word_boxes(
                    ocr_word_boxes(data), scale, shot.width, shot.height)
                save(private / (evidence + ".json"), navigation)
                last = navigation["clicks"][-1] if navigation["clicks"] else None
                print("gui_rust: %s after %d attempts; last click %s; busy %s; screenshot %s; "
                      "OCR lines: %s" % (
                          reason, navigation["attempts"], json.dumps(last),
                          json.dumps(navigation["busy_text"] or None), navigation["screenshot"],
                          " | ".join(nav_log_lines(read, relevant, navigation["attempts"], True))
                          or "<none>"), flush=True)
                raise Blocked(reason)
            time.sleep(0.5)

    command = [str(args.binary), "gui", "--stream-output", "--allow-multiple-instances",
               "--input", str(driven_input), "--game-dir", str(args.game_dir),
               "--source-dir", str(args.archives),
               "--settings-dir", str(private / "settings")]
    command.extend(patcher_arguments(args))
    command.extend(execute_runner_arguments(args))
    result["launch_command"] = command.copy()
    plan["needs_process_trust"] = plan.get("needs_process_trust", False) or getattr(args, "patcher_engine", None) in ("holo-patcher", "mod-packaged")
    seed_telemetry_config(private / "settings")
    save(private / "command.json", command)
    environment = os.environ.copy()
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
        directory = private / name.lower()
        directory.mkdir(mode=0o700)
        environment[name] = str(directory)
    environment.pop("WAYLAND_DISPLAY", None)
    environment.pop("DBUS_SESSION_BUS_ADDRESS", None)
    environment["WINIT_UNIX_BACKEND"] = "x11"
    environment["LIBGL_ALWAYS_SOFTWARE"] = "1"
    os.environ["OMP_THREAD_LIMIT"] = "1"
    auto_dir = None
    socket_path = private / "auto.sock"
    if len(os.fsencode(str(socket_path))) > 90:
        auto_dir = Path(tempfile.mkdtemp(prefix="ms-auto-"))
        auto_dir.chmod(0o700)
        socket_path = auto_dir / "auto.sock"
    launch_argv = [*command, "--automation-socket", str(socket_path)]
    client = AutomationClient(socket_path)
    try:
        with (private / "desktop.log").open("wb") as log:
            process = live_output.Popen(launch_argv, cwd=private, env=environment,
                                       stdout=log, stderr=subprocess.STDOUT)
            mark("first_screenshot")
            probe_seconds = 0.25 if not hasattr(time, "time") else min(15.0, max(1.0, deadline - time.monotonic()))
            if client.connect(min(deadline, time.monotonic() + probe_seconds),
                              check=check_time, clock=time.monotonic, sleep=time.sleep):
                drive_semantic(args, private, result, plan, client, deadline, check_time, mark)
            else:
                client.close()
                for module in ("pyautogui", "pytesseract", "PIL"):
                    if importlib.util.find_spec(module) is None:
                        raise Blocked("missing_python_dependency_" + module)
                import pyautogui as _pyautogui
                import pytesseract as _pytesseract
                from PIL import ImageGrab as _image_grab
                pyautogui = _pyautogui
                pytesseract = _pytesseract
                ImageGrab = _image_grab
                pyautogui.FAILSAFE = True
                pyautogui.PAUSE = 0.15
                dismiss_telemetry_prompt()
                transition("summary", SUMMARY_NAV_LABEL, SUMMARY_PAGE_MARKER, "summary_page_not_reached",
                           pattern=SUMMARY_NAV_PATTERN, window=FIRST_NAV_WINDOW_SECONDS)
                if plan["click_select_all"]:
                    click("Select all")
                if plan["subset"]:
                    result["stage"] = "selection_summary"
                    mark()
                    wait_for_selection_summary(observe_summary, plan, result, private)
                transition("validation_page", VALIDATION_NAV_LABEL, VALIDATION_PAGE_MARKER,
                           "validation_page_not_reached")
                if plan.get("needs_process_trust"):
                    # Actual native screenshots can OCR the leading g as q at 2x.
                    # Require the whole checkbox label; retry native scale as well.
                    click("Trust this guide to run external programs", window=NAV_WINDOW_SECONDS,
                          pattern=r"\bTrust\s+this\s+[gq]uide\s+to\s+run\s+external\s+programs\b",
                          scales=(2, 1))
                    result["external_program_trust"] = "native_checkbox_in_fresh_desktop"
                transition("validation_start", "Run validation", VALIDATION_STARTED_MARKER,
                           "validation_not_started")
                result["stage"] = "validation"
                mark()
                locate("Validation passed", scales=BANNER_OCR_SCALES)
                transition("install_review", "Install selected mods", INSTALL_REVIEW_MARKER,
                           "install_review_not_reached")
                transition("install_confirmation", "Next", INSTALL_CONFIRMATION_MARKER,
                           "install_confirmation_not_reached", pattern=NEXT_PATTERN,
                           scales=CONFIRMATION_OCR_SCALES, retry=False, page_marker=INSTALL_REVIEW_MARKER)
                transition("installation_start", "Create snapshot and install",
                           INSTALLATION_STARTED_MARKER, "installation_not_started",
                           pattern=INSTALL_START_PATTERN, scales=INSTALL_START_OCR_SCALES,
                           fragments=(INSTALL_START_FRAGMENTS, INSTALL_START_ANCHOR))
                result["stage"] = "installation"
                mark()
                locate("Installation complete", pattern=INSTALLATION_COMPLETE_PATTERN,
                       scales=BANNER_OCR_SCALES)
                result["ui_completed"] = True
                mark(stage="receipt")
                if not getattr(args, "complete_guide", False):
                    verify_receipt(args, result, check_time, plan["expected_components"])
                else:
                    phases = []

                    def record_phase(phase, installed, cumulative, validation, confirmation):
                        verify_receipt(args, result, check_time, cumulative)
                        phases.append({"phase": phase, "expected_guids": sorted(installed),
                            "completed_guids": result["completed_guids"],
                            "validation_passed": validation,
                            "snapshot_confirmed": (result[confirmation + "_navigation"]["reached"]
                                and result[("installation_start" if phase == "base" else
                                            "remaining_installation_start") + "_navigation"]["reached"]),
                            "ui_completed": True, "receipt_sha256": result["receipt_sha256"],
                            "verified_game_files": result["verified_game_files"]})
                        result["phases"] = phases
                        # A base receipt is intermediate evidence, never terminal success.
                        result["status"] = "blocked"
                        result["ui_completed"] = False

                    record_phase("base", plan["base_guids"], plan["base_guids"], True,
                                 "install_confirmation")
                    if plan["remaining_guids"]:
                        transition("base_completion", "Continue",
                            re.compile(r"Base\s*Installation\s*Complete", re.IGNORECASE),
                            "base_completion_page_not_reached")
                        if plan["widescreen_notice"]:
                            transition("widescreen_notice", "Next",
                                re.compile(r"Widescreen\s*Mods", re.IGNORECASE),
                                "widescreen_notice_not_reached", pattern=NEXT_PATTERN)
                        transition("remaining_selection", "Next",
                            re.compile(r"\d+\s*widescreen\s*mods\s*selected", re.IGNORECASE),
                            "remaining_selection_not_reached", pattern=NEXT_PATTERN)
                        # The wizard embeds validation below the full widescreen
                        # list; its controls can be below the viewport. The existing
                        # utility tab exposes the same phase-aware validation without
                        # changing selection, wizard position, or completed_base.
                        transition("remaining_validation_page", VALIDATION_NAV_LABEL,
                                   VALIDATION_PAGE_MARKER, "remaining_validation_page_not_reached",
                                   window=FIRST_NAV_WINDOW_SECONDS)
                        transition("remaining_validation_start", "Run validation",
                                   FRESH_VALIDATION_STARTED_MARKER,
                                   "remaining_validation_not_started", retry=False,
                                   fresh_after_click=True)
                        result["stage"] = "remaining_validation"
                        mark()
                        locate("Validation passed", scales=BANNER_OCR_SCALES)
                        transition("remaining_wizard_return", "Return to wizard",
                                   re.compile(r"Widescreen\s*Mod\s*Selection", re.IGNORECASE),
                                   "remaining_wizard_not_reached")
                        transition("remaining_confirmation", "Next", INSTALL_CONFIRMATION_MARKER,
                                   "remaining_confirmation_not_reached", pattern=NEXT_PATTERN,
                                   scales=CONFIRMATION_OCR_SCALES, retry=False,
                                   page_marker=re.compile(r"widescreen\s*mods\s*selected", re.IGNORECASE))
                        transition("remaining_installation_start", "Create snapshot and install",
                                   INSTALLATION_STARTED_MARKER, "remaining_installation_not_started",
                                   pattern=INSTALL_START_PATTERN, scales=INSTALL_START_OCR_SCALES,
                                   fragments=(INSTALL_START_FRAGMENTS, INSTALL_START_ANCHOR))
                        result["stage"] = "remaining_installation"
                        mark()
                        locate("Installation complete", pattern=INSTALLATION_COMPLETE_PATTERN,
                               scales=BANNER_OCR_SCALES)
                        record_phase("remaining", plan["remaining_guids"], plan["expected_components"],
                                     True, "remaining_confirmation")
                        result["widescreen_phase"] = "completed_and_verified"
                    elif plan["widescreen_phase"] == "pending":
                        result["widescreen_phase"] = "not_installed_due_to_policy"
                    # Re-read the final cumulative receipt and all actual files after both phases.
                    verify_receipt(args, result, check_time, plan["expected_components"])
                    result["ui_completed"] = True
                    result["complete_guide"] = True
    finally:
        client.close()
        if auto_dir is not None:
            shutil.rmtree(auto_dir, ignore_errors=True)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process is not None:
            process.check_output()


def verify_receipt(args, result, check_time, expected_ids):
    result["stage"] = "receipt"
    key = hashlib.sha256(os.fsencode(str(args.game_dir))).hexdigest()[:16]
    state = args.game_dir.parent / (".modsync-" + key)
    path = state / "completion.json"
    if (state / "pending").exists() or not path.is_file() or path.is_symlink():
        raise Blocked("completion_receipt_missing_or_recovery_pending")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt.get("game") != str(args.game_dir) or receipt.get("mods") != str(args.archives):
        raise Blocked("completion_roots_mismatch")
    actual = receipt.get("components", [])
    actual_ids = [str(component["Guid"]).lower() for component in actual]
    expected_ids = [str(identity).lower() for identity in expected_ids]
    if len(actual_ids) != len(expected_ids) or set(actual_ids) != set(expected_ids):
        raise Blocked("completion_does_not_cover_full_input")
    files = receipt.get("files")
    if not isinstance(files, dict) or not files:
        raise Blocked("completion_manifest_empty")
    for relative, checksum in files.items():
        check_time()
        target = args.game_dir / relative
        if (not target.resolve().is_relative_to(args.game_dir)
                or target.is_symlink() or not target.is_file() or digest(target) != checksum):
            raise Blocked("completion_game_manifest_mismatch")
    observed = set()
    for directory, directories, filenames in os.walk(args.game_dir, followlinks=False):
        check_time()
        for name in directories + filenames:
            target = Path(directory) / name
            if target.is_symlink():
                raise Blocked("completion_tree_contains_symlink")
        for name in filenames:
            observed.add(str((Path(directory) / name).relative_to(args.game_dir)))
    if observed != set(files):
        raise Blocked("completion_manifest_file_set_mismatch")
    result["receipt_sha256"] = digest(path)
    result["completed_guids"] = sorted(actual_ids)
    result["completed_components"] = len(actual)
    result["verified_game_files"] = len(files)
    result["status"] = "installed"
    result["reason"] = "native_gui_completed_and_receipt_verified"


def checked_install_profile(args, components):
    """Authenticate selected-profile intent without converting exclusions into lost coverage."""
    path = getattr(args, "install_profile_receipt", None)
    if path is None:
        return None
    if not getattr(args, "complete_guide", False):
        raise Blocked("install_profile_requires_complete_guide")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("invalid profile receipt file")
        import install_profiles
        receipt = json.loads(path.read_text(encoding="utf-8"))
        selected = install_profiles.validate_receipt(receipt)
        identities = [str(component.get("Guid", "")).lower() for component in components]
        if (receipt["admitted_input_sha256"] != digest(args.input)
                or identities != receipt["original_guids"]
                or len(components) != receipt["retained_definition_count"]
                or [component.get("IsSelected") is True for component in components]
                   != [identity in selected for identity in identities]):
            raise ValueError("profile receipt differs from the actual selected input")
        return receipt
    except (OSError, ValueError, KeyError, TypeError):
        raise Blocked("install_profile_receipt_invalid_or_differs_from_input") from None


def execute(args, result):
    for name in ("binary", "input", "game_dir", "archives"):
        setattr(args, name, getattr(args, name).resolve(strict=True))
    execute_runner_arguments(args)
    patcher_arguments(args)
    if not args.binary.is_file() or not os.access(args.binary, os.X_OK):
        raise Blocked("executable_required")
    if args.input.suffix.lower() != ".toml":
        raise Blocked("converted_full_toml_required")
    input_text = args.input.read_text(encoding="utf-8")
    document = tomllib.loads(input_text)
    components = document.get(table_key(document), [])
    if not isinstance(components, list) or not components:
        raise Blocked("converted_components_missing")
    identities = [component.get("Guid") for component in components]
    if any(not identity for identity in identities) or len(set(identities)) != len(identities):
        raise Blocked("component_identities_missing_or_duplicate")
    owner_ids = [str(owner.get("Guid", "")).lower() for owner in review_owners(components)]
    present_owner_ids = [identity for identity in owner_ids if identity]
    if len(set(present_owner_ids)) != len(present_owner_ids):
        raise Blocked("draft_review_owner_identities_duplicate")
    complete_guide = getattr(args, "complete_guide", False)
    native_phase_plan = ("K1WidescreenSchedule" in document or any(
        "K1WidescreenBinding" in owner or (isinstance(owner.get("Instructions"), list) and any(
            isinstance(step, dict) and step.get("Action") == "K1Widescreen"
            for step in owner["Instructions"]))
        for owner in review_owners(components)))
    profile = checked_install_profile(args, components)
    profile_excluded = (set(profile["excluded_guids"]) | set(profile["platform_inactive_guids"])
                        if profile else set())
    plan = plan_selection(components, args.deselect, args.exclude_widescreen, complete_guide,
                          profile_excluded=profile_excluded)
    if profile:
        plan["install_profile"] = profile
        result["install_profile"] = profile
        result["profile_excluded_guids"] = profile["excluded_guids"]
        result["platform_inactive_guids"] = profile["platform_inactive_guids"]
    if not args.game_dir.is_dir() or not args.archives.is_dir():
        raise Blocked("real_game_and_archive_directories_required")
    args.work_dir = args.work_dir.resolve()
    roots = (args.game_dir, args.archives, args.input, args.binary)
    if any(args.work_dir.is_relative_to(root) or root.is_relative_to(args.work_dir) for root in roots):
        raise Blocked("work_directory_overlaps_inputs")
    if args.game_dir.is_relative_to(args.archives) or args.archives.is_relative_to(args.game_dir):
        raise Blocked("game_and_archive_directories_overlap")
    key = hashlib.sha256(os.fsencode(str(args.game_dir))).hexdigest()[:16]
    state = args.game_dir.parent / (".modsync-" + key)
    if (state / "completion.json").exists() or (state / "pending").exists():
        raise Blocked("existing_completion_or_pending_recovery_requires_operator_review")
    for executable in ("xvfb-run", "Xvfb", "xauth", "tesseract"):
        if shutil.which(executable) is None:
            raise Blocked("missing_dependency_" + executable)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix="gui-rust-", dir=args.work_dir))
    private.chmod(0o700)
    result["evidence_directory"] = str(private)
    result["input_sha256"] = digest(args.input)
    result["binary_sha256"] = digest(args.binary)
    result["component_count"] = len(components)
    result["coverage"] = ("subset" if plan["skipped_by_reviewed_policy"]
                          or plan["excluded_widescreen"] else "full")
    result["expected_components"] = len(plan["expected_components"])
    for name in ("skipped_by_reviewed_policy", "excluded_widescreen", "widescreen_phase"):
        result[name] = plan[name]
    (private / "input.toml").write_text(
        rewrite_selection(input_text, plan["selection"]) if plan["subset"] or complete_guide or native_phase_plan else input_text,
        encoding="utf-8")
    result["driven_input_sha256"] = digest(private / "input.toml")
    if native_phase_plan:
        result["phase_oracle"] = query_application_phase_plan(
            args.binary, private / "input.toml", plan, private, complete_guide)
        result["expected_components"] = len(plan["expected_components"])
        result["widescreen_phase"] = plan["widescreen_phase"]
    # The real loader checks receipt identity after the selection rewrite. Nested
    # InputComponent/Recipe snapshots remain provenance, not installation owners.
    result["review_oracle"] = query_application_reviews(
        args.binary, private / "input.toml",
        [component for component, keep in zip(components, plan["selection"]) if keep], private)
    if complete_guide:
        def needs_process(component):
            return (any(str(step.get("Action", "")).casefold() in ("execute", "run")
                        for step in component.get("Instructions", []) if isinstance(step, dict))
                    or any(needs_process(option) for option in component.get("Options", [])
                           if isinstance(option, dict) and option.get("IsSelected") is True))
        plan["needs_process_trust"] = getattr(args, "patcher_engine", None) in ("holo-patcher", "mod-packaged") or any(needs_process(component)
            for component, keep in zip(components, plan["selection"]) if keep)
        metadata = document.get("metadata", {})
        warning = metadata.get("widescreenWarningContent", metadata.get("WidescreenWarningContent",
            document.get("widescreenWarningContent", document.get("WidescreenWarningContent", ""))))
        plan["widescreen_notice"] = isinstance(warning, str) and bool(warning.strip())
    save(private / "selection-plan.json", plan)
    if plan["subset"] or complete_guide:
        selected, counts = query_application_selection(
            args.binary, private / "input.toml", args.game_dir, plan["click_select_all"], private)
        try:
            reconcile_selection(plan, selected, counts, result)
        finally:
            save(private / "selection-plan.json", plan)
    command = ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1600x1200x24 -nolisten tcp",
               sys.executable, str(Path(__file__).resolve()),
               *sys.argv[1:], "--private-worker", str(private)]
    process = None
    code = None
    timed_out = False
    failure = None
    try:
        with (private / "driver.log").open("wb") as log:
            process = live_output.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            try:
                code = process.wait(timeout=args.timeout + 15)
            except subprocess.TimeoutExpired:
                timed_out = True
                raise Blocked("isolated_desktop_timeout") from None
        process.check_output()
        worker = private / "result.json"
        if not worker.is_file():
            raise Blocked("isolated_worker_failed_before_report")
        result.update(json.loads(worker.read_text(encoding="utf-8")))
        if code or result.get("status") != "installed":
            raise Blocked(result.get("reason", "isolated_worker_failed"))
        if result.get("completed_components") != len(plan["expected_components"]):
            raise Blocked("completion_does_not_cover_expected_subset")
        if digest(args.input) != result["input_sha256"]:
            raise Blocked("input_changed_during_install")
    except BaseException as error:
        failure = error
        raise
    finally:
        stop(process)
        if failure is not None:
            result["worker_diagnostics"] = gui_diag.collect(
                private, WORKER_LOGS, code if code is not None or process is None else process.returncode,
                timed_out, (private / "result.json").is_file(), failure,
                paths={private: "$EVIDENCE", args.work_dir: "$WORK_DIR"})
            if "selection_summary" in result:
                result["worker_diagnostics"]["selection_summary"] = result["selection_summary"]
            for key in sorted(result):
                if key.endswith("_navigation"):
                    result["worker_diagnostics"][key] = result[key]
            if not (private / "result.json").is_file():
                result["stage"] = (result["worker_diagnostics"]["stage"]
                                   or result["worker_diagnostics"]["phase"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "input", "game-dir", "archives", "work-dir", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in EXECUTE_RUNNER_PATHS:
        parser.add_argument("--" + name.replace("_", "-"), type=Path,
                            help="explicit Windows Execute runner path; supply all five runner "
                                 "paths together (external-program trust remains required)")
    parser.add_argument("--patcher-engine", choices=("ody-patcher", "holo-patcher", "mod-packaged"))
    parser.add_argument("--patcher", type=Path)
    parser.add_argument("--deselect", action="append", default=[], metavar="GUID",
                        help="reviewed policy skip: written IsSelected=false into a private copy and "
                             "reported as skipped_by_reviewed_policy, never as covered (repeatable)")
    parser.add_argument("--exclude-widescreen", action="store_true",
                        help="deselect widescreen-only components in the private copy and report them "
                             "as not covered; without it a selected widescreen component is refused")
    parser.add_argument("--install-profile-receipt", type=Path,
                        help="validated repository profile receipt matching the complete input and selected GUIDs")
    parser.add_argument("--complete-guide", action="store_true",
                        help="drive and verify both native base and remaining installation phases")
    parser.add_argument("--timeout", type=float, required=True, help="Total GUI time budget in seconds")
    parser.add_argument("--private-worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    result = {"schema_version": 1, "mode": "gui", "implementation": "rust",
              "status": "blocked", "stage": "preflight", "ui_completed": False,
              "source_contract": ["src/ui/validation_page.rs", "src/ui.rs",
                                  "src/ui/installing_page.rs", "src/recovery.rs",
                                  "src/checkpoint/finalize.rs"],
              "limitations": ["Widescreen components are never installed in default single-phase mode; "
                              "--complete-guide requires both native phase receipts",
                              "Draft review cannot be authorized by this driver",
                              "Full guide coverage must be established by the caller",
                              "A failed install requires application recovery before retry"]}
    destination = args.report.absolute()
    if args.private_worker:
        destination = args.private_worker / "result.json"
    elif destination.exists() or destination.is_symlink() or any(
        destination.resolve().is_relative_to(path.resolve()) for path in
        (args.game_dir, args.archives, args.input, args.binary)
    ):
        print("gui_rust: report must be new and outside inputs", file=sys.stderr)
        return 2
    try:
        if not 0 < args.timeout < 604800:
            raise Blocked("timeout_must_be_positive_and_under_one_week")
        if args.private_worker:
            faulthandler.enable()
            gui_diag.mark_phase(args.private_worker, "preflight")
            for name in ("binary", "input", "game_dir", "archives"):
                setattr(args, name, getattr(args, name).resolve(strict=True))
            execute_runner_arguments(args)
            drive(args, args.private_worker, result)
        else:
            execute(args, result)
    except (Exception, KeyboardInterrupt) as error:
        result["status"] = "blocked"
        result["reason"] = (str(error) if isinstance(error, Blocked)
                            else describe_error(error))
        if args.private_worker:
            import traceback
            trace = traceback.format_exc()
            (args.private_worker / "failure.txt").write_text(trace, encoding="utf-8")
            print(trace, file=sys.stderr, flush=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    save(destination, result)
    if not args.private_worker:
        diagnostics = result.get("worker_diagnostics")
        if diagnostics:
            print("\n".join(gui_diag.render_group(diagnostics)), flush=True)
        print(json.dumps({key: value for key, value in result.items() if key != "worker_diagnostics"}
                         if diagnostics else result))
    return 0 if result["status"] == "installed" else 1


if __name__ == "__main__":
    sys.exit(main())
