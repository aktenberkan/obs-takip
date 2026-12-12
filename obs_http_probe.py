#!/usr/bin/env python3
"""Read-only connectivity probe for Sakarya OBS.

No credentials, cookies, browser tokens, or form values are sent or saved.
The report contains only status, sanitized redirect URLs, page classification,
and structural indicators.
"""

import html as html_lib
import json
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

import requests

OBS_URL = "https://obs.sabis.sakarya.edu.tr/Ders"
REPORT_PATH = Path("obs-http-probe.json")
TIMEOUT = (10, 25)

CHALLENGE_MARKERS = (
    "quick security check",
    "verify you are human",
    "checking your browser",
    "just a moment",
    "cf-turnstile",
    "cf-chl-widget",
    "cf-chl-",
)
LOGIN_MARKERS = (
    "sign in to sabis",
    "sabis adresinde oturum açın",
    "kullanıcı adı",
    "username",
)


def sanitized_url(value: str) -> str:
    """Remove query strings and fragments; keep only scheme, host, and path."""
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def count_matches(pattern: str, text: str) -> int:
    return len(re.findall(pattern, text, flags=re.IGNORECASE | re.DOTALL))


class SafeStructureParser(HTMLParser):
    """Collect non-secret HTML structure and summaries of inline scripts."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.inputs = []
        self.forms = []
        self.scripts = []
        self.modulepreloads = []
        self.iframes = []
        self.inline_script_summaries = []
        self._inline_script = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)

        if tag == "input" and len(self.inputs) < 20:
            field = {}
            for key in ("type", "id", "name", "autocomplete", "placeholder", "aria-label"):
                value = values.get(key)
                if value:
                    field[key] = value[:100]
            self.inputs.append(field)

        elif tag == "form" and len(self.forms) < 10:
            action = values.get("action", "")
            self.forms.append(
                {
                    "method": (values.get("method") or "get").lower(),
                    "action": sanitized_url(urljoin(self.base_url, action)) if action else "",
                }
            )

        elif tag == "script":
            if values.get("src") and len(self.scripts) < 15:
                self.scripts.append(
                    sanitized_url(urljoin(self.base_url, values["src"]))
                )
            elif not values.get("src"):
                self._inline_script = {
                    "type": (values.get("type") or "text/javascript")[:80],
                    "source": "",
                }

        elif (
            tag == "link"
            and "modulepreload" in (values.get("rel") or "").lower().split()
            and values.get("href")
            and len(self.modulepreloads) < 15
        ):
            self.modulepreloads.append(
                sanitized_url(urljoin(self.base_url, values["href"]))
            )

        elif tag == "iframe" and len(self.iframes) < 10:
            src = values.get("src", "")
            self.iframes.append(
                {
                    "title": (values.get("title") or "")[:100],
                    "src": sanitized_url(urljoin(self.base_url, src)) if src else "",
                }
            )

    def handle_data(self, data):
        if self._inline_script is not None:
            remaining = 250000 - len(self._inline_script["source"])
            if remaining > 0:
                self._inline_script["source"] += data[:remaining]

    def handle_endtag(self, tag):
        if tag == "script" and self._inline_script is not None:
            source = self._inline_script.pop("source")
            lowered = source.lower()
            login_action_values = re.findall(
                r"""(?:loginAction|login_action)\s*["']?\s*[:=]\s*["'`]([^"'`]{1,2000})["'`]""",
                source,
                flags=re.I,
            )
            login_action_paths = []
            login_action_query_keys = []
            for value in login_action_values:
                resolved = urljoin(self.base_url, value.replace("\\/", "/"))
                parts = urlsplit(resolved)
                candidate = sanitized_url(resolved)
                if candidate not in login_action_paths:
                    login_action_paths.append(candidate)
                for key, _ in parse_qsl(parts.query, keep_blank_values=True):
                    if key not in login_action_query_keys:
                        login_action_query_keys.append(key)
                if len(login_action_paths) >= 5:
                    break

            bootstrap_keys = sorted(
                {
                    value
                    for value in re.findall(
                        r"""["'](pageId|loginAction|login_action|realm|url|user|username|password|rememberMe|messagesPerField)["']\s*:""",
                        source,
                        flags=re.I,
                    )
                }
            )

            input_name_literals = sorted(
                {
                    value.lower()
                    for value in re.findall(
                        r"""(?:name|id)\s*[:=]\s*["'`](username|password|user|email|login|rememberMe|credential)["'`]""",
                        source,
                        flags=re.I,
                    )
                }
            )
            dynamic_imports = [
                sanitized_url(urljoin(self.base_url, value))
                for value in re.findall(
                    r"""import\s*\(\s*["'`]([^"'`]{1,200})["'`]""",
                    source,
                )[:8]
            ]

            routes = re.findall(
                r"""["'`]((?:https?://|/)[^"'`\s<>]{1,160})["'`]""",
                source,
            )
            route_candidates = []
            for value in routes:
                if any(word in value.lower() for word in ("login", "auth", "token", "session")):
                    candidate = sanitized_url(urljoin(self.base_url, value))
                    if candidate not in route_candidates:
                        route_candidates.append(candidate)
                if len(route_candidates) >= 8:
                    break

            self.inline_script_summaries.append(
                {
                    "type": self._inline_script["type"],
                    "length": len(source),
                    "markers": [
                        marker
                        for marker in (
                            "import(",
                            "fetch(",
                            "username",
                            "password",
                            "login-actions",
                            "modulepreload",
                        )
                        if marker in lowered
                    ],
                    "login_related_route_candidates": route_candidates,
                    "login_action_paths": login_action_paths,
                    "login_action_query_parameter_names": login_action_query_keys,
                    "bootstrap_data_keys": bootstrap_keys,
                    "input_name_literals": input_name_literals,
                    "dynamic_import_paths": dynamic_imports,
                    "source_saved": False,
                }
            )
            self._inline_script = None


def analyze_identity_scripts(
    session: requests.Session,
    script_urls: list,
) -> list:
    """Inspect public login-page bundles for form and endpoint structure only."""
    analyses = []

    for url in script_urls[:6]:
        try:
            script_response = session.get(url, timeout=TIMEOUT)
            source = script_response.text or ""
            lowered = source.lower()

            markers = [
                marker
                for marker in (
                    "type=password",
                    'type:"password"',
                    'type:"text"',
                    "autocomplete",
                    "username",
                    "password",
                    "login-actions/authenticate",
                    "urlsearchparams",
                    "formdata",
                    "fetch(",
                    "axios",
                    "application/x-www-form-urlencoded",
                )
                if marker in lowered
            ]

            route_values = re.findall(
                r"""["'`]((?:https?://|/)[^"'`\s<>]{1,180})["'`]""",
                source,
            )
            auth_routes = []
            for value in route_values:
                lower_value = value.lower()
                if any(
                    marker in lower_value
                    for marker in ("login", "auth", "token", "session", "credential")
                ):
                    candidate = sanitized_url(urljoin(url, value))
                    if candidate not in auth_routes:
                        auth_routes.append(candidate)
                if len(auth_routes) >= 12:
                    break

            field_names = sorted(
                {
                    value.lower()
                    for value in re.findall(
                        r"""["'](username|password|user|email|login|credential)["']""",
                        source,
                        flags=re.I,
                    )
                }
            )

            fetch_contexts = []
            for match in re.finditer(r"fetch\s*\(", source, flags=re.I):
                start = max(0, match.start() - 180)
                end = min(len(source), match.start() + 420)
                fetch_contexts.append(
                    re.sub(r"\s+", " ", source[start:end])[:600]
                )
                if len(fetch_contexts) >= 5:
                    break

            analyses.append(
                {
                    "url": sanitized_url(url),
                    "status_code": script_response.status_code,
                    "content_type": script_response.headers.get("Content-Type", ""),
                    "response_bytes": len(script_response.content),
                    "markers": markers,
                    "login_related_route_candidates": auth_routes,
                    "field_name_literals": field_names,
                    "fetch_call_contexts": fetch_contexts,
                    "source_saved": False,
                }
            )
        except requests.RequestException as exc:
            analyses.append(
                {
                    "url": sanitized_url(url),
                    "error_type": type(exc).__name__,
                    "source_saved": False,
                }
            )

    return analyses


def inspect_response(response: requests.Response, session: requests.Session) -> dict:
    html = response.text or ""
    lowered = html.lower()
    final_parts = urlsplit(response.url)
    content_type = response.headers.get("Content-Type", "")

    structure = SafeStructureParser(response.url)
    structure.feed(html)
    plain_text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_lib.unescape(html))).lower()
    page_markers = {
        marker: marker in lowered or marker in plain_text
        for marker in (
            "quick security check",
            "verify you are human",
            "kc-form-login",
            "kc-page-title",
            "login-actions",
            "username",
            "password",
            "kullanıcı adı",
            "şifre",
        )
    }

    challenge_hits = [
        marker for marker in CHALLENGE_MARKERS if marker in lowered
    ]
    cf_mitigated = response.headers.get("cf-mitigated", "")
    if cf_mitigated.lower() == "challenge" and "cf-mitigated" not in challenge_hits:
        challenge_hits.append("cf-mitigated: challenge")

    course_cards = count_matches(
        r"""<div\b[^>]*class=["'][^"']*\bcard-custom\b[^"']*\bcard-stretch\b""",
        html,
    )
    password_fields = count_matches(
        r"""<input\b[^>]*type=["']password["']""",
        html,
    )
    username_like_fields = count_matches(
        r"""<input\b[^>]*(?:autocomplete=["']username|name=["'][^"']*(?:user|login)|id=["'][^"']*(?:user|login))""",
        html,
    )
    antiforgery_present = (
        "__RequestVerificationToken".lower() in lowered
        or "requestverificationtoken" in lowered
    )

    if challenge_hits:
        page_type = "cloudflare_challenge"
    elif course_cards > 0 and antiforgery_present:
        page_type = "obs_grade_html"
    elif password_fields > 0:
        page_type = "sabis_login_form"
    elif (
        (final_parts.hostname or "").lower() == "giris.sabis.sakarya.edu.tr"
        and structure.scripts
        and not structure.inputs
    ):
        page_type = "identity_provider_js_shell"
    elif (final_parts.hostname or "").lower() == "giris.sabis.sakarya.edu.tr":
        page_type = "sabis_login_or_identity_provider"
    elif "text/html" in content_type.lower():
        page_type = "other_html"
    else:
        page_type = "non_html_or_unknown"

    redirects = []
    for item in list(response.history) + [response]:
        redirects.append(
            {
                "status": item.status_code,
                "url": sanitized_url(item.url),
            }
        )

    interesting_headers = {}
    for header in ("Server", "CF-Mitigated", "CF-Cache-Status", "CF-Ray"):
        value = response.headers.get(header)
        if value:
            interesting_headers[header.lower()] = value

    body_match = re.search(r"<body[^>]*>(.*?)</body>", html, flags=re.I | re.S)
    body_html = body_match.group(1) if body_match else html
    body_html = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", body_html, flags=re.I | re.S)
    visible_text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_lib.unescape(body_html))).strip()

    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "requested_url": sanitized_url(OBS_URL),
        "final_url": sanitized_url(response.url),
        "status_code": response.status_code,
        "content_type": content_type,
        "response_bytes": len(response.content),
        "page_title": (
            html_lib.unescape(re.search(
                r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S
            ).group(1)).strip()[:160]
            if re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
            else ""
        ),
        "visible_text_preview": visible_text[:700],
        "page_type": page_type,
        "redirect_chain": redirects,
        "cloudflare_indicators": challenge_hits,
        "course_card_count": course_cards,
        "password_field_count": password_fields,
        "username_like_field_count": username_like_fields,
        "html_input_structure": structure.inputs,
        "html_forms": structure.forms,
        "script_sources": structure.scripts,
        "modulepreload_sources": structure.modulepreloads,
        "inline_script_summaries": structure.inline_script_summaries,
        "identity_script_analysis": analyze_identity_scripts(
            session, structure.scripts + structure.modulepreloads
        ),
        "iframe_structure": structure.iframes,
        "page_markers": page_markers,
        "antiforgery_token_field_present": antiforgery_present,
        "session_cookie_count": len(session.cookies),
        "response_headers": interesting_headers,
        "credentials_sent": False,
        "cookies_sent": False,
        "raw_html_saved": False,
    }


def main() -> int:
    report = {
        "probe": "obs-http-connectivity",
        "purpose": "Read-only, unauthenticated HTTP connectivity check",
    }

    try:
        with requests.Session() as session:
            session.headers.update(
                {
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
                }
            )
            response = session.get(
                OBS_URL,
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            report.update(inspect_response(response, session))
    except requests.RequestException as exc:
        report.update(
            {
                "checked_at_utc": datetime.now(timezone.utc).isoformat(),
                "requested_url": sanitized_url(OBS_URL),
                "page_type": "connection_error",
                "error_type": type(exc).__name__,
                "credentials_sent": False,
                "cookies_sent": False,
                "raw_html_saved": False,
            }
        )

    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))

    # The probe itself succeeded when it produced a diagnostic report. The
    # page classification is an observation, not a workflow pass/fail signal.
    return 0


if __name__ == "__main__":
    sys.exit(main())
