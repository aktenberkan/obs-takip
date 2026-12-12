#!/usr/bin/env python3
"""Run the existing OBS grade-diff workflow through a persistent Steel browser profile.

A human can complete a Cloudflare check in Steel's live view if SABIS asks for
reauthentication. No CAPTCHA-solving service or challenge bypass is enabled.
"""

import os
import sys
import time

from playwright.sync_api import sync_playwright
from steel import Steel

from grade_tracker import (
    OBS_URL,
    COURSE_CARD_SELECTOR,
    find_grade_table_rows,
    load_old_snapshot,
    find_changes,
    send_messages_in_chunks,
    save_snapshot,
    telegram_gonder,
)


class PlaywrightElement:
    def __init__(self, locator):
        self.locator = locator

    @property
    def text(self):
        try:
            return (self.locator.inner_text(timeout=5000) or "").strip()
        except Exception:
            return (self.locator.text_content(timeout=5000) or "").strip()

    def find_elements(self, by, selector):
        nested = self.locator.locator(selector)
        return [PlaywrightElement(nested.nth(i)) for i in range(nested.count())]


class PlaywrightPageAdapter:
    def __init__(self, page):
        self.page = page

    @property
    def current_url(self):
        return self.page.url

    def find_elements(self, by, selector):
        matches = self.page.locator(selector)
        return [PlaywrightElement(matches.nth(i)) for i in range(matches.count())]


def wait_for_courses(page, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if page.locator(COURSE_CARD_SELECTOR).count() > 0:
            return True
        time.sleep(2)
    return False


def wait_for_profile_ready(client, profile_id, timeout_seconds=90):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        profile = client.profiles.get(profile_id)
        if profile.status == "READY":
            return
        if profile.status == "FAILED":
            raise RuntimeError("Steel profile save failed.")
        time.sleep(2)
    raise TimeoutError("Steel profile did not become READY in time.")


def main():
    api_key = os.getenv("STEEL_API_KEY", "")
    profile_id = os.getenv("STEEL_PROFILE_ID", "")
    if not api_key or not profile_id:
        raise RuntimeError("STEEL_API_KEY and STEEL_PROFILE_ID are required.")
    if not os.getenv("TG_TOKEN") or not os.getenv("TG_CHAT_ID"):
        raise RuntimeError("Telegram secrets are required.")

    client = Steel()
    session = client.sessions.create(
        profile_id=profile_id,
        persist_profile=True,
        api_timeout=900000,
    )
    browser = None
    courses = None

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(session.websocket_url)
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(OBS_URL, wait_until="domcontentloaded", timeout=60000)

            if not wait_for_courses(page, 35):
                # Human-in-the-loop reauthentication. The signed URL is sent
                # only to the configured Telegram chat and is never logged.
                telegram_gonder(
                    "🔐 SABİS yeniden doğrulama istiyor.\n"
                    "Bulut tarayıcısını açıp gerekiyorsa Cloudflare kontrolünü "
                    "kendin tamamla; ardından SABİS'e giriş yap.\n\n"
                    + session.debug_url
                )
                if not wait_for_courses(page, 540):
                    raise TimeoutError(
                        "SABİS login/course cards were not reached after manual reauthentication."
                    )

            courses = find_grade_table_rows(PlaywrightPageAdapter(page))
            old_snapshot = load_old_snapshot()
            messages = find_changes(old_snapshot, courses)

            # Send first; persist the new baseline only after Telegram succeeds.
            send_messages_in_chunks(messages)
            save_snapshot(courses)

            print("Authenticated Steel session read {} course cards.".format(len(courses)))
            if messages:
                print("Grade updates sent: {}".format(len(messages)))
            else:
                print("No grade changes; snapshot refreshed.")

    except Exception as exc:
        # No login URL, cookies, page HTML, or credentials are printed.
        try:
            telegram_gonder(
                "⚠️ OBS not kontrolü tamamlanamadı. Hata türü: "
                + type(exc).__name__
            )
        except Exception:
            pass
        raise
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        client.sessions.release(session.id)

    wait_for_profile_ready(client, profile_id)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Steel grade check failed: {}".format(type(exc).__name__))
        sys.exit(1)
