#!/usr/bin/env python3
"""Create a Steel browser profile after a person signs in through the live view.

No CAPTCHA solver is enabled. The person completes any Cloudflare check and
signs into SABIS manually in the interactive remote browser.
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
    required = ("STEEL_API_KEY", "TG_TOKEN", "TG_CHAT_ID")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise RuntimeError("Missing required GitHub secrets: " + ", ".join(missing))

    client = Steel()
    session = client.sessions.create(
        persist_profile=True,
        api_timeout=900000,
    )
    profile_id = session.profile_id
    browser = None
    authenticated = False
    course_count = 0

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(session.websocket_url)
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()

            page.goto(OBS_URL, wait_until="domcontentloaded", timeout=60000)

            # The live-view URL contains a control token. Send it only to the
            # already-configured Telegram chat; never print it into public logs.
            telegram_gonder(
                "🔐 SABİS bulut tarayıcısı hazır.\n\n"
                "1) Bu bağlantıyı aç: Cloudflare kontrolü çıkarsa kendin tamamla.\n"
                "2) SABİS'e normal şekilde giriş yap.\n"
                "3) Ders/not kartlarının açıldığını görünce bu sayfayı kapatma; "
                "işlem otomatik tamamlanacak.\n\n"
                + session.debug_url
            )

            deadline = time.monotonic() + 600
            last_count = 0
            while time.monotonic() < deadline:
                count = page.locator(COURSE_CARD_SELECTOR).count()
                if count:
                    courses = find_grade_table_rows(PlaywrightPageAdapter(page))
                    course_count = len(courses)
                    authenticated = course_count > 0
                    if authenticated:
                        break
                if count != last_count:
                    last_count = count
                time.sleep(2)

        if not authenticated:
            raise TimeoutError("SABİS course cards were not reached during the manual login window.")
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        client.sessions.release(session.id)

    if not authenticated:
        raise RuntimeError("SABİS authentication was not confirmed; profile ID was not shared.")

    wait_for_profile_ready(client, profile_id)
    telegram_gonder(
        "✅ SABİS oturumu kaydedildi.\n"
        "GitHub repository → Settings → Secrets and variables → Actions → New repository secret\n\n"
        "Name: STEEL_PROFILE_ID\n"
        "Value: " + profile_id + "\n\n"
        "Bu değer eklendikten sonra 15 dakikalık bot Steel bulut tarayıcısını kullanacak."
    )
    print("Steel browser profile saved and authentication confirmed.")
    print("Course cards verified: {}".format(course_count))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Avoid printing exception messages, which may contain temporary URLs.
        try:
            if os.getenv("TG_TOKEN") and os.getenv("TG_CHAT_ID"):
                telegram_gonder(
                    "⚠️ SABİS bulut tarayıcı kurulumu tamamlanamadı. "
                    "GitHub Actions loglarında hata türünü kontrol et: "
                    + type(exc).__name__
                )
        finally:
            print("Steel profile setup failed: {}".format(type(exc).__name__))
        sys.exit(1)
