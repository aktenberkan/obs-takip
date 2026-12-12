#!/usr/bin/env python3
"""Read-only Chromium render test for the SABIS login flow.

Starts with a fresh browser context and opens OBS directly, allowing Chromium
to follow the normal redirects and execute the login page JavaScript.
It never enters credentials, submits forms, solves security challenges, logs
cookies, or stores raw HTML.
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

OBS_URL = "https://obs.sabis.sakarya.edu.tr/Ders"
REPORT_PATH = Path("obs-browser-render-probe.json")
ALLOWED_HOSTS = {
    "obs.sabis.sakarya.edu.tr",
    "giris.sabis.sakarya.edu.tr",
}
CHALLENGE_MARKERS = (
    "quick security check",
    "verify you are human",
    "checking your browser",
    "just a moment",
    "cf-turnstile",
    "cf-chl-widget",
    "cf-chl-",
)


def safe_url(value: str) -> str:
    """Keep only origin and path; remove all query and fragment values."""
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def sanitize_message(value: str) -> str:
    """Remove URL/query values from diagnostic messages."""
    message = str(value).splitlines()[0][:400]
    message = re.sub(r"https?://[^\s\"']+", "[URL REDACTED]", message)
    message = re.sub(
        r"(?i)(code|state|session_state|tab_id|client_data|session_code|execution)="
        r"[^&\s]+",
        r"\1=[REDACTED]",
        message,
    )
    return message


def inspect_dom(page) -> dict:
    return page.evaluate(
        """() => {
          const safeUrl = (value) => {
            try {
              const u = new URL(value, window.location.href);
              return u.origin + u.pathname;
            } catch (_) { return ""; }
          };
          const isVisible = (e) => {
            const s = getComputedStyle(e);
            return !!(e.getClientRects().length &&
              s.visibility !== "hidden" && s.display !== "none");
          };
          const inputs = Array.from(document.querySelectorAll("input"))
            .slice(0, 30)
            .map((e) => ({
              type: (e.getAttribute("type") || "").toLowerCase(),
              id: e.id || "",
              name: e.name || "",
              autocomplete: e.getAttribute("autocomplete") || "",
              visible: isVisible(e)
            }));
          const forms = Array.from(document.querySelectorAll("form"))
            .slice(0, 10)
            .map((f) => ({
              id: f.id || "",
              method: (f.method || "get").toLowerCase(),
              action: safeUrl(f.action || window.location.href),
              field_names: Array.from(f.querySelectorAll("input"))
                .map((e) => e.name || e.id || "")
                .filter(Boolean)
                .slice(0, 30)
            }));
          const bodyText = (document.body?.innerText || "").toLowerCase();
          const htmlText = document.documentElement.innerHTML.toLowerCase();
          const markers = [
            "quick security check", "verify you are human",
            "checking your browser", "just a moment",
            "cf-turnstile", "cf-chl-widget", "cf-chl-"
          ];
          return {
            title: document.title || "",
            ready_state: document.readyState,
            input_count: document.querySelectorAll("input").length,
            password_input_count:
              document.querySelectorAll('input[type="password"]').length,
            username_input_count:
              document.querySelectorAll(
                'input[autocomplete="username"], input[name="username"], input#username'
              ).length,
            kc_form_login_present: !!document.querySelector("#kc-form-login"),
            forms,
            inputs,
            script_count: document.scripts.length,
            script_sources: Array.from(document.scripts)
              .map((s) => s.src ? safeUrl(s.src) : "")
              .filter(Boolean)
              .slice(0, 20),
            challenge_markers: markers.filter((marker) =>
              bodyText.includes(marker) || htmlText.includes(marker))
          };
        }"""
    )


def main() -> int:
    report = {
        "probe": "sabis-keycloak-browser-render",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_url": safe_url(OBS_URL),
        "credentials_sent": False,
        "forms_submitted": False,
        "cookie_values_logged": False,
        "query_values_logged": False,
        "raw_html_saved": False,
        "browser_network_events": [],
        "browser_errors": [],
    }

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    locale="tr-TR",
                    timezone_id="Europe/Istanbul",
                    viewport={"width": 1440, "height": 1000},
                )
                page = context.new_page()

                def record_response(response):
                    if response.request.is_navigation_request():
                        report["browser_network_events"].append({
                            "kind": "navigation_response",
                            "status": response.status,
                            "url": safe_url(response.url),
                        })

                def record_failed_request(request):
                    report["browser_network_events"].append({
                        "kind": "request_failed",
                        "resource_type": request.resource_type,
                        "url": safe_url(request.url),
                        "failure": sanitize_message(request.failure or ""),
                    })

                def record_page_error(error):
                    report["browser_errors"].append({
                        "kind": "page_error",
                        "message": sanitize_message(error),
                    })

                def record_console(message):
                    if message.type == "error":
                        report["browser_errors"].append({
                            "kind": "console_error",
                            "message": sanitize_message(message.text),
                        })

                page.on("response", record_response)
                page.on("requestfailed", record_failed_request)
                page.on("pageerror", record_page_error)
                page.on("console", record_console)

                navigation_response = None
                try:
                    navigation_response = page.goto(
                        OBS_URL,
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                except PlaywrightTimeoutError:
                    report["navigation_timeout"] = True

                report["browser_navigation"] = {
                    "status_code": (
                        navigation_response.status
                        if navigation_response is not None
                        else None
                    ),
                    "final_url": safe_url(page.url),
                    "final_host_allowed": (
                        (urlsplit(page.url).hostname or "").lower()
                        in ALLOWED_HOSTS
                    ),
                }

                try:
                    page.wait_for_function(
                        """() => !!document.querySelector(
                          '#kc-form-login, input[type="password"]'
                        )""",
                        timeout=20000,
                    )
                except PlaywrightTimeoutError:
                    report["login_form_wait_timeout"] = True

                # Give the SPA a brief additional window to finish hydration.
                page.wait_for_timeout(3000)
                report["rendered_page"] = inspect_dom(page)

                dom = report["rendered_page"]
                if dom["challenge_markers"]:
                    report["result"] = "cloudflare_or_security_challenge"
                elif dom["kc_form_login_present"] and dom["password_input_count"]:
                    report["result"] = "sabis_login_form_rendered"
                elif dom["password_input_count"] and dom["username_input_count"]:
                    report["result"] = "sabis_login_inputs_rendered"
                elif dom["input_count"] > 0:
                    report["result"] = "page_rendered_without_expected_login_fields"
                else:
                    report["result"] = "keycloak_page_without_rendered_login_form"

                context.close()
            finally:
                browser.close()

    except Exception as exc:
        report["result"] = "browser_render_probe_error"
        report["error_type"] = type(exc).__name__
        report["error_message_sanitized"] = sanitize_message(exc)

    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
