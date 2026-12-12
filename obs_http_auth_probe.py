#!/usr/bin/env python3
"""One-shot, credential-safe test of the normal SABIS/Keycloak form flow.

Credentials are read only from GitHub Actions secrets. They are posted to the
loginAction supplied by the identity provider. No CAPTCHA/Turnstile challenge
is clicked, altered, or bypassed. No passwords, cookies, session values, raw
HTML, or query-string values are printed or stored.
"""

import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import requests

OBS_URL = "https://obs.sabis.sakarya.edu.tr/Ders"
REPORT_PATH = Path("obs-http-auth-probe.json")
TIMEOUT = (10, 25)

LOGIN_ACTION_PATTERN = re.compile(
    r"""(?:loginAction|login_action)\s*["']?\s*[:=]\s*["']([^"']{1,2000})["']""",
    flags=re.I,
)
COURSE_CARD_PATTERN = re.compile(
    r"""<div\b[^>]*class=["'][^"']*\bcard-custom\b[^"']*\bcard-stretch\b""",
    flags=re.I | re.S,
)
CHALLENGE_MARKERS = (
    "quick security check",
    "verify you are human",
    "cf-turnstile",
    "cf-chl-widget",
    "checking your browser",
)


def safe_url(value: str) -> str:
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def redirect_summary(response: requests.Response) -> list:
    return [
        {"status": item.status_code, "url": safe_url(item.url)}
        for item in list(response.history) + [response]
    ]


def classify_page(response: requests.Response) -> dict:
    body = response.text or ""
    lowered = body.lower()
    final_host = (urlsplit(response.url).hostname or "").lower()
    cards = len(COURSE_CARD_PATTERN.findall(body))
    challenge_hits = [marker for marker in CHALLENGE_MARKERS if marker in lowered]

    error_markers = (
        "invaliduser",
        "invalid username",
        "invalid username or password",
        "invalid_credentials",
        "account is disabled",
        "account is locked",
        "expired code",
        "session expired",
        "bad credentials",
        "kullanıcı adı veya şifre hatalı",
        "kullanıcı adı ya da şifre hatalı",
        "geçersiz kullanıcı adı",
        "geçersiz şifre",
        "giriş başarısız",
        "zorunlu alan",
        "required field",
    )
    credential_error_hits = [
        marker for marker in error_markers if marker in lowered
    ]
    title_match = re.search(
        r"<title[^>]*>(.*?)</title>", body, flags=re.I | re.S
    )
    page_title = (
        html.unescape(title_match.group(1)).strip()[:120]
        if title_match
        else ""
    )
    login_action_present = bool(
        LOGIN_ACTION_PATTERN.search(body)
    )

    if challenge_hits:
        page_type = "cloudflare_challenge"
    elif cards > 0 and "__requestverificationtoken" in lowered:
        page_type = "obs_authenticated_html"
    elif credential_error_hits:
        page_type = "keycloak_credential_error"
    elif final_host == "giris.sabis.sakarya.edu.tr":
        page_type = (
            "keycloak_login_still_required"
            if login_action_present
            else "keycloak_identity_page"
        )
    elif final_host == "obs.sabis.sakarya.edu.tr":
        page_type = "obs_response_without_expected_course_cards"
    else:
        page_type = "other_response"

    return {
        "page_type": page_type,
        "status_code": response.status_code,
        "final_url": safe_url(response.url),
        "redirect_chain": redirect_summary(response),
        "page_title": page_title,
        "course_card_count": cards,
        "cloudflare_indicators": challenge_hits,
        "credential_error_markers": credential_error_hits,
        "generic_login_error_markers": [
            marker
            for marker in (
                "alert",
                "error",
                "invalid",
                "hata",
                "geçersiz",
                "zorunlu",
                "required",
            )
            if marker in lowered
        ][:10],
        "login_action_still_present": login_action_present,
        "messages_per_field_present": "messagesperfield" in lowered,
        "login_form_markers": {
            marker: marker in lowered
            for marker in (
                'id="kc-form-login"',
                'name="username"',
                'name="password"',
                "invaliduser",
                "messagesperfield",
            )
        },
        "password_input_count": len(
            re.findall(r"""<input\b[^>]*type=["']password["']""", body, flags=re.I)
        ),
        "form_count": len(re.findall(r"<form\b", body, flags=re.I)),
        "antiforgery_token_field_present": (
            "__requestverificationtoken" in lowered
        ),
        "raw_html_saved": False,
    }


def main() -> int:
    username = os.getenv("OKUL_NO", "")
    password = os.getenv("OKUL_SIFRE", "")

    report = {
        "probe": "obs-keycloak-form-auth",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_url": safe_url(OBS_URL),
        "credentials_available": bool(username and password),
        "credentials_logged": False,
        "cookies_logged": False,
        "query_values_logged": False,
        "raw_html_saved": False,
        "form_field_names_sent": [],
    }

    if not username or not password:
        report["result"] = "skipped_missing_github_secrets"
    else:
        try:
            with requests.Session() as session:
                session.headers.update(
                    {
                        "Accept": "text/html,application/xhtml+xml",
                        "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
                    }
                )

                initial = session.get(
                    OBS_URL,
                    timeout=TIMEOUT,
                    allow_redirects=True,
                )
                title_match = re.search(
                    r"<title[^>]*>(.*?)</title>",
                    initial.text or "",
                    flags=re.I | re.S,
                )
                report["initial_page"] = {
                    "status_code": initial.status_code,
                    "final_url": safe_url(initial.url),
                    "redirect_chain": redirect_summary(initial),
                    "page_title": (
                        html.unescape(title_match.group(1)).strip()[:120]
                        if title_match
                        else ""
                    ),
                }

                match = LOGIN_ACTION_PATTERN.search(initial.text or "")
                if not match:
                    report["result"] = "login_action_not_found"
                    report["initial_classification"] = classify_page(initial)
                else:
                    action_value = match.group(1)
                    action_value = (
                        action_value
                        .replace("\\/", "/")
                        .replace("\\u0026", "&")
                        .replace("&amp;", "&")
                    )
                    login_action = urljoin(initial.url, action_value)
                    parts = urlsplit(login_action)

                    # Never submit credentials to an unexpected host/path.
                    if (
                        (parts.hostname or "").lower()
                        != "giris.sabis.sakarya.edu.tr"
                        or "/login-actions/authenticate" not in parts.path
                    ):
                        report["result"] = "refused_unexpected_login_action"
                        report["login_action_path"] = safe_url(login_action)
                    else:
                        report["login_action_path"] = safe_url(login_action)
                        report["login_action_query_parameter_names"] = sorted(
                            {key for key, _ in parse_qsl(parts.query, keep_blank_values=True)}
                        )

                        # The user's screenshot shows the "Beni Hatırla" checkbox
                        # unchecked, so submit only the two populated credential fields.
                        payload = {
                            "username": username,
                            "password": password,
                        }
                        headers = {
                            "Origin": "https://giris.sabis.sakarya.edu.tr",
                            "Referer": initial.url,
                            "User-Agent": (
                                "Mozilla/5.0 (X11; Linux x86_64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/131.0.0.0 Safari/537.36"
                            ),
                            "Sec-Fetch-Site": "same-origin",
                            "Sec-Fetch-Mode": "navigate",
                            "Sec-Fetch-Dest": "document",
                        }

                        login_response = session.post(
                            login_action,
                            data=payload,
                            headers=headers,
                            timeout=TIMEOUT,
                            allow_redirects=True,
                        )

                        # Record only response metadata and cookie NAMES, never
                        # cookie values or the raw Set-Cookie header.
                        cookie_names_set = sorted(
                            {
                                cookie.name
                                for cookie in session.cookies
                            }
                        )
                        response_cookie_names = []
                        for response_item in list(login_response.history) + [login_response]:
                            for cookie in response_item.cookies:
                                if cookie.name not in response_cookie_names:
                                    response_cookie_names.append(cookie.name)

                        report["result"] = "login_post_completed"
                        report["form_field_names_sent"] = list(payload.keys())
                        report["post_response_headers"] = {
                            key.lower(): login_response.headers.get(key)
                            for key in (
                                "Content-Type",
                                "Location",
                                "Set-Cookie",
                                "Cache-Control",
                            )
                            if key.lower() != "set-cookie" and login_response.headers.get(key)
                        }
                        report["session_cookie_names"] = cookie_names_set
                        report["response_cookie_names"] = sorted(response_cookie_names)
                        report["post_result"] = classify_page(login_response)
                        report["credential_post_attempted"] = True
        except requests.RequestException as exc:
            report["result"] = "connection_error"
            report["error_type"] = type(exc).__name__
        except Exception as exc:
            report["result"] = "probe_error"
            report["error_type"] = type(exc).__name__

    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
