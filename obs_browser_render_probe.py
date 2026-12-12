#!/usr/bin/env python3
"""Render the SABIS Keycloak JavaScript login shell in headless Chromium.

This is a read-only diagnostic: it does not type or submit credentials, solve
security challenges, save page HTML, or print cookie/session/query values.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

OBS_URL = "https://obs.sabis.sakarya.edu.tr/Ders"
REPORT_PATH = Path("obs-browser-render-probe.json")
TIMEOUT = (10, 25)
ALLOWED_HOSTS = {"obs.sabis.sakarya.edu.tr", "giris.sabis.sakarya.edu.tr"}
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
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def transfer_cookies(session: requests.Session, context) -> int:
    """Transfer session cookies in memory without exposing their values."""
    browser_cookies = []
    for cookie in session.cookies:
        domain = (cookie.domain or "").lstrip(".").lower()
        if domain not in ALLOWED_HOSTS and domain != "sabis.sakarya.edu.tr":
            continue

        item = {
            "name": cookie.name,
            "value": cookie.value,
            "path": cookie.path or "/",
            "secure": bool(cookie.secure),
            "httpOnly": "HttpOnly" in cookie._rest,
        }
        if cookie.domain_specified:
            item["domain"] = cookie.domain
        else:
            item["url"] = "https://{}{}".format(domain, cookie.path or "/")

        if cookie.expires is not None:
            item["expires"] = int(cookie.expires)

        same_site = cookie._rest.get("SameSite")
        if isinstance(same_site, str):
            normalized = same_site.strip().lower()
            if normalized in {"strict", "lax", "none"}:
                item["sameSite"] = normalized.capitalize()

        browser_cookies.append(item)

    if browser_cookies:
        context.add_cookies(browser_cookies)
    return len(browser_cookies)


def inspect_dom(page) -> dict:
    return page.evaluate(
        """() => {
          const safeUrl = (value) => {
            try {
              const u = new URL(value, window.location.href);
              return u.origin + u.pathname;
            } catch (_) { return ""; }
          };
          const inputs = Array.from(document.querySelectorAll("input"))
            .slice(0, 30)
            .map((e) => ({
              tag: e.tagName.toLowerCase(),
              type: (e.getAttribute("type") || "").toLowerCase(),
              id: e.id || "",
              name: e.name || "",
              autocomplete: e.getAttribute("autocomplete") || "",
              visible: !!(e.getClientRects().length &&
                getComputedStyle(e).visibility !== "hidden" &&
                getComputedStyle(e).display !== "none")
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
            challenge_markers: [
              "quick security check", "verify you are human",
              "checking your browser", "just a moment",
              "cf-turnstile", "cf-chl-widget", "cf-chl-"
            ].filter((marker) => bodyText.includes(marker) ||
              htmlText.includes(marker))
          };
        }"""
    )


def main() -> int:
    report = {
        "probe": "sabis-keycloak-browser-render",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_url": safe_url(OBS_URL),
        "credentials_sent": False,
        "cookie_values_logged": False,
        "query_values_logged": False,
        "raw_html_saved": False,
    }

    try:
        with requests.Session() as session:
            session.headers.update({
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
            })
            response = session.get(
                OBS_URL, timeout=TIMEOUT, allow_redirects=True
            )
            final_parts = urlsplit(response.url)
            final_host = (final_parts.hostname or "").lower()
            report["http_bootstrap"] = {
                "status_code": response.status_code,
                "final_url": safe_url(response.url),
                "final_host_allowed": final_host in ALLOWED_HOSTS,
                "session_cookie_count": len(session.cookies),
                "cloudflare_markers": [
                    marker for marker in CHALLENGE_MARKERS
                    if marker in (response.text or "").lower()
                ],
            }

            if (
                response.status_code >= 400
                or final_host != "giris.sabis.sakarya.edu.tr"
                or "/login-actions/authenticate" not in final_parts.path
            ):
                report["result"] = "unexpected_http_bootstrap_destination"
            else:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context(
                            locale="tr-TR",
                            timezone_id="Europe/Istanbul",
                            viewport={"width": 1440, "height": 1000},
                        )
                        report["browser_cookie_count"] = transfer_cookies(
                            session, context
                        )
                        page = context.new_page()
                        page_response = page.goto(
                            OBS_URL,
                            wait_until="domcontentloaded",
                            timeout=45000,
                        )
                        report["browser_navigation"] = {
                            "status_code": (
                                page_response.status if page_response else None
                            ),
                            "final_url": safe_url(page.url),
                        }

                        try:
                            page.wait_for_function(
                                """() => !!document.querySelector(
                                  '#kc-form-login, input[type="password"]'
                                )""",
                                timeout=18000,
                            )
                        except PlaywrightTimeoutError:
                            pass

                        dom = inspect_dom(page)
                        report["rendered_page"] = dom

                        if dom["challenge_markers"]:
                            report["result"] = "cloudflare_or_security_challenge"
                        elif dom["kc_form_login_present"] and dom["password_input_count"]:
                            report["result"] = "sabis_login_form_rendered"
                        elif dom["password_input_count"] and dom["username_input_count"]:
                            report["result"] = "sabis_login_inputs_rendered"
                        else:
                            report["result"] = "keycloak_page_without_rendered_login_form"

                        context.close()
                    finally:
                        browser.close()
    except requests.RequestException as exc:
        report["result"] = "http_connection_error"
        report["error_type"] = type(exc).__name__
    except Exception as exc:
        report["result"] = "browser_render_probe_error"
        report["error_type"] = type(exc).__name__
        # Keep a short exception description, but redact possible URLs,
        # query parameters, cookies, and other session-specific data.
        message = str(exc).splitlines()[0][:300]
        message = re.sub(r"https?://\\S+", "[URL REDACTED]", message)
        message = re.sub(r"(?i)(code|state|session_state|tab_id|client_data)=[^&\\s]+", r"\\1=[REDACTED]", message)
        report["error_message_sanitized"] = message

    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
