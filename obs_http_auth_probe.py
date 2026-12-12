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
from html.parser import HTMLParser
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


class OIDCFormParser(HTMLParser):
    """Read the OIDC auto-submit form into memory; never print field values."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.current_form = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            self.current_form = {
                "method": (values.get("method") or "get").lower(),
                "action": values.get("action", ""),
                "fields": {},
                "field_names": [],
            }
        elif tag == "input" and self.current_form is not None:
            name = values.get("name")
            input_type = (values.get("type") or "text").lower()
            if name and input_type == "hidden":
                self.current_form["fields"][name] = values.get("value", "")
                self.current_form["field_names"].append(name)

    def handle_endtag(self, tag):
        if tag == "form" and self.current_form is not None:
            self.forms.append(self.current_form)
            self.current_form = None


def extract_oidc_form(response: requests.Response):
    parser = OIDCFormParser()
    parser.feed(response.text or "")
    return parser.forms[0] if parser.forms else None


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

    oidc_form_match = re.search(
        r"""<title[^>]*>\s*OIDC Form_Post Response\s*</title>""",
        body,
        flags=re.I,
    )
    oidc_callback_match = re.search(
        r"""<form\b[^>]*action=["']https://obs\.sabis\.sakarya\.edu\.tr/signin-oidc["']""",
        body,
        flags=re.I,
    )

    if challenge_hits:
        page_type = "cloudflare_challenge"
    elif oidc_form_match and oidc_callback_match:
        page_type = "oidc_form_post_response"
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
        "field_validation_indicators": {
            field: (
                bool(re.search(
                    r"""["']?""" + re.escape(field) + r"""["']?\\s*[:=]\\s*["'][^"']{1,180}["']""",
                    body,
                    flags=re.I,
                ))
                and "required" in lowered
            )
            for field in ("username", "password", "credentialId")
        },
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

                        # Match the three field names observed in Chrome DevTools.
                        # credentialId is sent empty unless a remembered credential
                        # is explicitly selected in the browser.
                        payload = {
                            "username": username,
                            "password": password,
                            "credentialId": "",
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
                        report["form_field_names_sent"] = list(payload.keys())
                        report["credential_id_was_empty"] = True

                        # The current SABIS identity page is a JavaScript shell.
                        # If that shell appears after the credential POST, load its
                        # public same-origin module once and inspect the rendered
                        # page state markers. Do not replay the credential request.
                        # If it remains a JS shell, stop safely rather than guessing
                        # application-specific client behaviour or retrying passwords.
                        if (
                            classify_page(login_response)["page_type"]
                            == "identity_provider_js_shell"
                        ):
                            report["js_shell_after_credential_post"] = True
                            bundle_match = re.search(
                                r"""<script[^>]+src=["']([^"']+\.js)["']""",
                                login_response.text or "",
                                flags=re.I,
                            )
                            if bundle_match:
                                bundle_url = urljoin(
                                    login_response.url, bundle_match.group(1)
                                )
                                bundle_host = (urlsplit(bundle_url).hostname or "").lower()
                                if bundle_host == "giris.sabis.sakarya.edu.tr":
                                    bundle_response = session.get(
                                        bundle_url,
                                        headers={
                                            "User-Agent": headers["User-Agent"],
                                            "Accept": "*/*",
                                        },
                                        timeout=TIMEOUT,
                                    )
                                    report["post_login_bundle"] = {
                                        "status_code": bundle_response.status_code,
                                        "response_bytes": len(bundle_response.content),
                                        "contains_form_login_marker": (
                                            "kc-form-login" in bundle_response.text.lower()
                                        ),
                                        "contains_auth_form_endpoint": (
                                            "login-actions/authenticate"
                                            in bundle_response.text.lower()
                                        ),
                                    }
                            # A client-rendered login shell is not the OIDC
                            # auto-submit response. Do not assume auth succeeded.
                            report["result"] = "keycloak_login_spa_shell_after_post"
                            report["keycloak_post_result"] = classify_page(login_response)
                            report["credential_post_attempted"] = True

                        # Keycloak may answer with an OIDC Form_Post Response.
                        # A browser auto-submits its hidden form to OBS /signin-oidc;
                        # Requests must explicitly perform that second POST.
                        keycloak_result = classify_page(login_response)
                        report["keycloak_post_result"] = keycloak_result

                        oidc_result = None
                        if keycloak_result["page_type"] == "identity_provider_js_shell":
                            report["result"] = "keycloak_login_spa_shell_after_post"
                        elif keycloak_result["page_type"] == "oidc_form_post_response":
                            oidc_form = extract_oidc_form(login_response)
                            if oidc_form is None:
                                report["result"] = "oidc_form_parse_failed"
                            else:
                                callback_url = urljoin(
                                    login_response.url, oidc_form["action"]
                                )
                                callback_parts = urlsplit(callback_url)
                                field_names = sorted(oidc_form["fields"].keys())

                                report["oidc_callback_path"] = safe_url(callback_url)
                                report["oidc_callback_method"] = oidc_form["method"]
                                report["oidc_hidden_field_names"] = field_names

                                # Require the expected OBS callback and the core
                                # OIDC fields before forwarding one-time values.
                                required_fields = {"code", "state", "iss"}
                                callback_allowed = (
                                    (callback_parts.hostname or "").lower()
                                    == "obs.sabis.sakarya.edu.tr"
                                    and callback_parts.path == "/signin-oidc"
                                    and oidc_form["method"] == "post"
                                    and required_fields.issubset(
                                        set(oidc_form["fields"])
                                    )
                                )

                                if not callback_allowed:
                                    report["result"] = "refused_unexpected_oidc_callback"
                                else:
                                    callback_headers = {
                                        "Origin": "https://giris.sabis.sakarya.edu.tr",
                                        "User-Agent": headers["User-Agent"],
                                        "Sec-Fetch-Site": "cross-site",
                                        "Sec-Fetch-Mode": "navigate",
                                        "Sec-Fetch-Dest": "document",
                                    }
                                    callback_response = session.post(
                                        callback_url,
                                        data=oidc_form["fields"],
                                        headers=callback_headers,
                                        timeout=TIMEOUT,
                                        allow_redirects=False,
                                    )

                                    callback_meta = {
                                        "status_code": callback_response.status_code,
                                        "final_url": safe_url(callback_response.url),
                                        "redirect_location": (
                                            safe_url(urljoin(
                                                callback_response.url,
                                                callback_response.headers["Location"]
                                            ))
                                            if callback_response.headers.get("Location")
                                            else None
                                        ),
                                        "response_cookie_names": sorted({
                                            cookie.name
                                            for cookie in callback_response.cookies
                                        }),
                                    }

                                    next_response = callback_response
                                    if (
                                        callback_response.is_redirect
                                        and callback_response.headers.get("Location")
                                    ):
                                        next_url = urljoin(
                                            callback_response.url,
                                            callback_response.headers["Location"],
                                        )
                                        next_response = session.get(
                                            next_url,
                                            headers={
                                                "User-Agent": headers["User-Agent"],
                                                "Accept": "text/html,application/xhtml+xml",
                                            },
                                            timeout=TIMEOUT,
                                            allow_redirects=True,
                                        )

                                    oidc_result = classify_page(next_response)
                                    report["oidc_callback_result"] = callback_meta
                                    report["obs_landing_result"] = oidc_result
                                    report["result"] = (
                                        "authenticated_obs_html"
                                        if oidc_result["page_type"] == "obs_authenticated_html"
                                        else "oidc_callback_completed_but_obs_not_confirmed"
                                    )
                        else:
                            report["result"] = "keycloak_post_did_not_return_oidc_form"

                        # Do not log cookie names: correlation/nonce cookie
                        # names can themselves contain per-session identifiers.
                        report["session_cookie_count"] = len(session.cookies)
                        report["session_cookie_categories"] = sorted({
                            "aspnet_correlation"
                            if cookie.name.startswith(".AspNetCore.Correlation.")
                            else "aspnet_oidc_nonce"
                            if cookie.name.startswith(".AspNetCore.OpenIdConnect.Nonce.")
                            else cookie.name
                            for cookie in session.cookies
                            if not cookie.name.startswith(".AspNetCore.Correlation.")
                            and not cookie.name.startswith(".AspNetCore.OpenIdConnect.Nonce.")
                        } | {
                            "aspnet_correlation"
                            for cookie in session.cookies
                            if cookie.name.startswith(".AspNetCore.Correlation.")
                        } | {
                            "aspnet_oidc_nonce"
                            for cookie in session.cookies
                            if cookie.name.startswith(".AspNetCore.OpenIdConnect.Nonce.")
                        })
                        report["credentials_logged"] = False
                        report["oidc_hidden_values_logged"] = False
                        report["cookies_logged"] = False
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
