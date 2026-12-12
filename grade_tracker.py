import json
import os
import time
from collections import Counter, defaultdict
from typing import Dict, List, Optional

import requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

# GitHub Actions Secrets
KULLANICI_ADI = os.getenv("OKUL_NO", "")
SIFRE = os.getenv("OKUL_SIFRE", "")
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

# OBS settings
# Start from the actual OBS page. The OBS application redirects to the current
# central SABİS identity provider when authentication is required.
OBS_URL = "https://obs.sabis.sakarya.edu.tr/Ders"

# The identity-provider form has changed over time. Prefer semantic attributes,
# then fall back to visible text/email inputs within the password field's form.
USERNAME_SELECTORS = [
    'input[autocomplete="username"]',
    'input[name*="username" i]',
    'input[id*="username" i]',
    'input[name*="user" i]',
    'input[id*="user" i]',
    'input[placeholder*="kullanıcı" i]',
    'input[aria-label*="kullanıcı" i]',
    'input[placeholder*="öğrenci" i]',
    'input[aria-label*="öğrenci" i]',
]
PASSWORD_SELECTOR = 'input[type="password"]'
FALLBACK_USERNAME_SELECTOR = (
    'input:not([type]), input[type="text"], input[type="email"], input[type="tel"]'
)
LOGIN_CLICKABLE_SELECTOR = 'button, input[type="submit"], [role="button"], [onclick], .btn'

# SABİS /Ders page: each course is rendered as a separate card.
COURSE_CARD_SELECTOR = "div.card.card-custom.card-stretch"
COURSE_CODE_SELECTOR = ".symbol-label"
COURSE_NAME_SELECTOR = "a.font-size-h5, a.text-dark.font-weight-bolder"
COURSE_TABLE_SELECTOR = "table.table"

# This state file exists only in the runner workspace and is synchronized
# to the user's separate PRIVATE state repository by the workflow.
STATE_FILE = "son_durum.txt"
STATE_FORMAT = "obs-grade-snapshot-v2"


def normalize_text(value: str) -> str:
    """Collapse whitespace and normalize Turkish characters for comparisons."""
    value = " ".join((value or "").split()).strip().lower()
    translation = str.maketrans(
        {
            "ç": "c",
            "ğ": "g",
            "ı": "i",
            "ö": "o",
            "ş": "s",
            "ü": "u",
        }
    )
    return value.translate(translation)


def element_text(parent, selector: str) -> str:
    """Return an element's normalized visible text, or an empty string."""
    elements = parent.find_elements(By.CSS_SELECTOR, selector)
    if not elements:
        return ""
    return " ".join(elements[0].text.split()).strip()


def telegram_gonder(mesaj: str) -> None:
    """Send a Telegram message and fail the workflow if Telegram rejects it."""
    response = requests.post(
        "https://api.telegram.org/bot{}/sendMessage".format(TG_TOKEN),
        data={"chat_id": TG_CHAT_ID, "text": mesaj},
        timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError("Telegram mesajı gönderilemedi: {}".format(result))


def visible_elements(scope, selector: str):
    """Return visible, enabled elements matching a CSS selector."""
    return [
        element
        for element in scope.find_elements(By.CSS_SELECTOR, selector)
        if element.is_displayed() and element.is_enabled()
    ]


def find_password_input(driver):
    """Find the visible password field on the current central login page."""
    elements = visible_elements(driver, PASSWORD_SELECTOR)
    return elements[0] if elements else None


def login_or_courses_ready(driver) -> bool:
    """The direct OBS URL may show grades or redirect to the central login form."""
    return bool(find_password_input(driver)) or bool(
        visible_elements(driver, COURSE_CARD_SELECTOR)
    )


def find_login_fields(driver):
    """Locate username/password fields without depending on brittle element IDs."""
    password_input = find_password_input(driver)
    if password_input is None:
        raise RuntimeError(
            "OBS oturum açma ekranında görünür şifre alanı bulunamadı. "
            "Mevcut URL: {}".format(driver.current_url.split("?")[0])
        )

    forms = password_input.find_elements(By.XPATH, "./ancestor::form[1]")
    form = forms[0] if forms else None
    # In non-standard layouts the username field may be a sibling outside the
    # password field's nearest DIV, so search the whole page when no form exists.
    scope = form if form is not None else driver

    username_input = None
    for selector in USERNAME_SELECTORS:
        candidates = visible_elements(scope, selector)
        candidates = [item for item in candidates if item != password_input]
        if candidates:
            username_input = candidates[0]
            break

    if username_input is None:
        candidates = visible_elements(scope, FALLBACK_USERNAME_SELECTOR)
        candidates = [
            item for item in candidates
            if item != password_input
            and item.get_attribute("type") not in ("hidden", "password", "submit", "button")
        ]
        if candidates:
            username_input = candidates[0]

    if username_input is None:
        raise RuntimeError(
            "OBS oturum açma ekranı bulundu ancak kullanıcı adı alanı "
            "otomatik belirlenemedi. Form alanlarının HTML yapısı değişmiş olabilir."
        )

    return username_input, password_input, form


def submit_login_form(driver, form) -> None:
    """Submit the credential form, including layouts using a custom DIV button."""
    # Some SABİS versions render the submit control as a DIV with an onclick
    # handler instead of a native <button>. Search the page for the visible
    # credential action, but avoid the separate e-Devlet entry point.
    for element in driver.find_elements(By.CSS_SELECTOR, LOGIN_CLICKABLE_SELECTOR):
        if not element.is_displayed() or not element.is_enabled():
            continue

        href = (element.get_attribute("href") or "").lower()
        label = " ".join(
            [
                element.text or "",
                element.get_attribute("aria-label") or "",
                element.get_attribute("title") or "",
                element.get_attribute("value") or "",
            ]
        ).strip().lower()

        if "edevlet" in href or "e-devlet" in label:
            continue

        if any(word in label for word in ("giriş", "oturum aç", "login", "sign in")):
            print("Giriş formu üzerindeki gönderme kontrolü kullanılıyor.")
            try:
                element.click()
                return
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", element)
                    return
                except Exception:
                    print("Özel giriş kontrolü tıklanamadı; form gönderimi deneniyor.")

    # requestSubmit fires the normal submit event and runs native validation.
    if form is not None:
        driver.execute_script(
            """
            const form = arguments[0];
            if (typeof form.requestSubmit === "function") {
                form.requestSubmit();
            } else {
                form.submit();
            }
            """,
            form,
        )
        return

    raise RuntimeError(
        "Kullanıcı bilgileri bulundu ancak form gönderme kontrolü belirlenemedi."
    )


def find_grade_table_rows(driver) -> Dict[str, dict]:
    """Read grades from the individual course cards on SABİS /Ders.

    Actual page structure (confirmed from the supplied HTML):
      card -> .symbol-label (course code)
           -> a.font-size-h5 (course name)
           -> table.table -> tbody tr -> td[ratio, assessment type, grade]

    Duplicate assessment types are distinguished by their weight and occurrence
    number, e.g. 'Proje / Tasarım (%7,2) #2'. Blank grades are deliberately
    retained so a later blank-to-grade transition is detected.
    """
    cards = driver.find_elements(By.CSS_SELECTOR, COURSE_CARD_SELECTOR)
    courses: Dict[str, dict] = {}

    for card in cards:
        course_code = element_text(card, COURSE_CODE_SELECTOR)
        course_name = element_text(card, COURSE_NAME_SELECTOR)
        if not course_code and not course_name:
            continue

        tables = card.find_elements(By.CSS_SELECTOR, COURSE_TABLE_SELECTOR)
        if not tables:
            # Ignore unrelated cards that happen to share some CSS classes.
            continue

        table = tables[0]
        rows = table.find_elements(By.CSS_SELECTOR, "tbody tr")
        if not rows:
            # A fallback for a table whose rows are not wrapped in <tbody>.
            rows = table.find_elements(By.CSS_SELECTOR, "tr")

        parsed_rows = []
        for row in rows:
            cells = row.find_elements(By.CSS_SELECTOR, "td")
            if len(cells) < 3:
                continue

            ratio = " ".join(cells[0].text.split()).strip()
            assessment_type = " ".join(cells[1].text.split()).strip()
            grade = " ".join(cells[2].text.split()).strip()
            if not assessment_type:
                continue

            parsed_rows.append(
                {
                    "ratio": ratio,
                    "assessment_type": assessment_type,
                    "grade": grade,
                }
            )

        if not parsed_rows:
            # A course card without assessable rows is not useful for tracking.
            continue

        # Count identical (assessment type, ratio) rows first. This makes labels
        # unambiguous when a course has several projects/homeworks with same weight.
        totals = Counter(
            (normalize_text(item["assessment_type"]), normalize_text(item["ratio"]))
            for item in parsed_rows
        )
        occurrences = defaultdict(int)
        grade_values = {}

        for item in parsed_rows:
            assessment_type = item["assessment_type"]
            ratio = item["ratio"]
            identity = (normalize_text(assessment_type), normalize_text(ratio))
            occurrences[identity] += 1

            label = assessment_type
            if ratio:
                label += " (%{})".format(ratio)
            if totals[identity] > 1:
                label += " #{}".format(occurrences[identity])

            grade_values[label] = item["grade"]

        # Course code remains the stable identity across runs. Course name is
        # used as a fallback in case the page omits the code.
        course_key = course_code or course_name
        unique_key = course_key
        suffix = 2
        while unique_key in courses:
            unique_key = "{}#{}".format(course_key, suffix)
            suffix += 1

        courses[unique_key] = {
            "name": course_name or course_code or "Bilinmeyen ders",
            "code": course_code,
            "grades": grade_values,
        }

    if not courses:
        raise RuntimeError(
            "SABİS girişinden sonra ders kartları okunamadı. "
            "Beklenen kart seçicisi: '{}'. Sayfa URL: {}. "
            "Girişin tamamlandığını ve /Ders sayfasının açıldığını kontrol edin."
            .format(COURSE_CARD_SELECTOR, driver.current_url)
        )

    print("{} ders kartı ve not satırları okundu.".format(len(courses)))
    return courses


def load_old_snapshot() -> Optional[dict]:
    """Load structured state; return None for old MD5 / older JSON formats."""
    if not os.path.exists(STATE_FILE):
        return None

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (json.JSONDecodeError, OSError):
        # Earlier versions stored only an MD5 hash or a different state format.
        return None

    if not isinstance(data, dict) or data.get("format") != STATE_FORMAT:
        return None
    if not isinstance(data.get("courses"), dict):
        return None
    return data


def save_snapshot(courses: Dict[str, dict]) -> None:
    snapshot = {"format": STATE_FORMAT, "courses": courses}
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(snapshot, file, ensure_ascii=False, indent=2)
        file.write("\n")


def make_course_message(old_course: Optional[dict], new_course: dict) -> str:
    course_name = new_course.get("name", "Bilinmeyen ders")
    course_code = new_course.get("code", "")
    old_grades = (old_course or {}).get("grades", {})
    new_grades = new_course.get("grades", {})

    course_lines = ["📚 Ders: {}".format(course_name)]
    if course_code:
        course_lines.append("🔖 Kod: {}".format(course_code))

    if old_course is None:
        lines = ["🆕 Yeni ders kaydı"] + course_lines + ["📝 Mevcut not bilgileri:"]
        for label, value in new_grades.items():
            if value:
                lines.append("• {}: {}".format(label, value))
        if len(lines) == len(course_lines) + 2:
            lines.append("• Henüz not girilmemiş.")
        return "\n".join(lines)

    changed_fields = []
    all_labels = list(dict.fromkeys(list(old_grades.keys()) + list(new_grades.keys())))
    for label in all_labels:
        old_value = old_grades.get(label, "")
        new_value = new_grades.get(label, "")
        if old_value != new_value:
            old_display = old_value if old_value else "—"
            new_display = new_value if new_value else "—"
            changed_fields.append(
                "• {}: {} → {}".format(label, old_display, new_display)
            )

    if not changed_fields:
        return ""

    return "\n".join(
        ["🚨 SABİS NOT GÜNCELLEMESİ"] + course_lines + ["📝 Değişen notlar:"] + changed_fields
    )


def find_changes(old_snapshot: Optional[dict], new_courses: Dict[str, dict]) -> List[str]:
    # Old MD5-only / older JSON snapshots cannot identify individual grades.
    # The first run with this format creates a baseline without a mass alert.
    if old_snapshot is None:
        print(
            "İlk yeni formatlı kayıt oluşturuluyor; bu çalışmada bildirim gönderilmeyecek."
        )
        return []

    old_courses = old_snapshot.get("courses", {})
    messages = []
    for course_key, new_course in new_courses.items():
        old_course = old_courses.get(course_key)
        message = make_course_message(old_course, new_course)
        if message:
            messages.append(message)
    return messages


def send_messages_in_chunks(messages: List[str]) -> None:
    if not messages:
        return

    header = "🎓 OBS NOT TAKİP BİLDİRİMİ\n\n"
    current = header
    for message in messages:
        addition = message + "\n\n"
        if len(current) + len(addition) > 3800 and current != header:
            telegram_gonder(current.rstrip())
            current = header
        current += addition

    if current != header:
        telegram_gonder(current.rstrip())


def write_page_diagnostics(driver, page_name: str) -> None:
    """Write safe page diagnostics without recording form values or credentials."""
    diagnostic = {
        "page": page_name,
        "url": driver.current_url.split("?", 1)[0].split("#", 1)[0],
        "title": driver.title,
    }

    try:
        diagnostic.update(
            driver.execute_script(
                """
                const visible = (element) => {
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 &&
                           style.display !== "none" && style.visibility !== "hidden";
                };
                const safePath = (value) => {
                    try {
                        const url = new URL(value, window.location.href);
                        return url.origin + url.pathname;
                    } catch (_) {
                        return "";
                    }
                };
                return {
                    readyState: document.readyState,
                    bodyText: (document.body ? document.body.innerText : "").slice(0, 1200),
                    inputs: Array.from(document.querySelectorAll("input")).slice(0, 30).map((e) => ({
                        type: e.type || "",
                        id: e.id || "",
                        name: e.name || "",
                        placeholder: e.getAttribute("placeholder") || "",
                        ariaLabel: e.getAttribute("aria-label") || "",
                        autocomplete: e.getAttribute("autocomplete") || "",
                        visible: visible(e)
                    })),
                    controls: Array.from(document.querySelectorAll(
                        "button, [role='button'], [onclick], .btn, input[type='submit']"
                    )).slice(0, 30).map((e) => ({
                        tag: e.tagName.toLowerCase(),
                        id: e.id || "",
                        type: e.getAttribute("type") || "",
                        role: e.getAttribute("role") || "",
                        text: (e.innerText || e.value || e.getAttribute("aria-label") || "").trim().slice(0, 100),
                        className: (typeof e.className === "string" ? e.className : "").slice(0, 120),
                        hasOnclick: e.hasAttribute("onclick"),
                        visible: visible(e)
                    })),
                    iframes: Array.from(document.querySelectorAll("iframe")).slice(0, 15).map((e) => ({
                        title: e.title || "",
                        src: safePath(e.getAttribute("src") || ""),
                        visible: visible(e)
                    }))
                };
                """
            )
        )
    except Exception as exc:
        diagnostic["inspection_error"] = "{}: {}".format(type(exc).__name__, str(exc)[:300])

    # This diagnostic is collected before the bot types credentials.
    with open("obs-debug.txt", "w", encoding="utf-8") as debug_file:
        json.dump(diagnostic, debug_file, ensure_ascii=False, indent=2)

    try:
        driver.save_screenshot("obs-debug.png")
        print("OBS sayfa teşhis ekran görüntüsü kaydedildi.")
    except Exception as exc:
        print("OBS ekran görüntüsü alınamadı: {}".format(type(exc).__name__))

    print("OBS SAYFA TEŞHİSİ: {}".format(json.dumps(diagnostic, ensure_ascii=False)))


def wait_for_obs_ready(driver, timeout_seconds: int = 150) -> str:
    """Wait for OBS grades or the real login form, allowing Cloudflare's own
    automatic browser check to finish before looking for credential fields.

    This deliberately does not click or manipulate Cloudflare challenge controls.
    """
    last_status_log = 0.0
    challenge_markers = (
        "quick security check",
        "verify you are human",
        "checking your browser",
        "just a moment",
        "güvenlik kontrolü",
        "doğrulanıyor",
        "insan olduğunuzu doğrulayın",
    )

    def ready(current_driver):
        nonlocal last_status_log

        if visible_elements(current_driver, COURSE_CARD_SELECTOR):
            return "courses"

        if find_password_input(current_driver):
            return "login"

        try:
            body_text = current_driver.find_element(By.TAG_NAME, "body").text.lower()
        except Exception:
            body_text = ""

        now = time.monotonic()
        if now - last_status_log >= 15:
            if any(marker in body_text for marker in challenge_markers):
                print(
                    "Cloudflare güvenlik kontrolü henüz tamamlanmadı; "
                    "tarayıcının otomatik doğrulamasını bekliyorum."
                )
            else:
                print(
                    "OBS yönlendirmesi/formu bekleniyor. Mevcut sayfa: {} | {}"
                    .format(
                        current_driver.current_url.split("?", 1)[0],
                        current_driver.title[:100],
                    )
                )
            last_status_log = now

        return False

    try:
        result = WebDriverWait(
            driver,
            timeout_seconds,
            poll_frequency=3,
        ).until(ready)
        print(
            "OBS giriş aşaması hazır: {}".format(
                "ders listesi" if result == "courses" else "kullanıcı giriş formu"
            )
        )
        return result
    except TimeoutException as exc:
        write_page_diagnostics(driver, "OBS/Cloudflare doğrulama zaman aşımı")
        raise RuntimeError(
            "OBS giriş ekranı {} saniye içinde hazır olmadı. "
            "Cloudflare kontrolü otomatik tamamlanmamış veya sayfa "
            "beklenmeyen bir ara ekranda kalmış olabilir."
            .format(timeout_seconds)
        ) from exc


def open_page_and_wait(
    driver,
    url: str,
    ready_condition,
    page_name: str,
    attempts: int = 2,
) -> None:
    """Navigate without waiting for every asset; retry if the expected page is not ready."""
    last_error: Optional[Exception] = None

    for attempt in range(1, attempts + 1):
        try:
            print("{} yükleniyor (deneme {}/{}).".format(page_name, attempt, attempts))
            driver.get(url)
        except TimeoutException as exc:
            # With eager loading, a slow third-party asset should not block the
            # workflow. Continue only if the expected page element becomes ready.
            last_error = exc
            print("{} için sayfa yükleme zaman aşımı; içerik kontrol ediliyor.".format(page_name))

        try:
            WebDriverWait(driver, 25).until(ready_condition)
            print("{} hazır.".format(page_name))
            return
        except TimeoutException as exc:
            last_error = exc
            print("{} beklenen sürede hazır olmadı.".format(page_name))

        if attempt < attempts:
            print("{} yeniden deneniyor.".format(page_name))
            time.sleep(3)

    write_page_diagnostics(driver, page_name)
    raise RuntimeError(
        "{} {} denemeden sonra yüklenemedi.".format(page_name, attempts)
    ) from last_error


def main() -> None:
    chrome_options = Options()
    # Do not wait for every image/script/third-party resource before interacting.
    chrome_options.page_load_strategy = "eager"
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--window-size=1920,1080")

    driver = webdriver.Chrome(options=chrome_options)

    try:
        driver.set_page_load_timeout(40)

        print("Doğrudan OBS not sayfası açılıyor...")
        try:
            driver.get(OBS_URL)
        except TimeoutException:
            # A slow interstitial or third-party resource must not prevent us
            # from checking whether the browser reached the login form.
            print("OBS ilk sayfa yüklemesi zaman aşımına uğradı; mevcut durum kontrol ediliyor.")

        entry_state = wait_for_obs_ready(driver, timeout_seconds=150)

        # OBS redirects to the current SABİS identity provider when the session
        # is not authenticated. Wait for Cloudflare's own check before entering
        # credentials; never click or try to solve the challenge automatically.
        if entry_state == "login":
            print("Merkezi SABİS giriş ekranı algılandı; oturum açılıyor...")
            username_input, password_input, login_form = find_login_fields(driver)

            username_input.clear()
            username_input.send_keys(KULLANICI_ADI)
            password_input.clear()
            password_input.send_keys(SIFRE)
            submit_login_form(driver, login_form)

            print("OBS oturumu bekleniyor...")
            WebDriverWait(driver, 60).until(
                lambda current_driver: bool(
                    current_driver.find_elements(
                        By.CSS_SELECTOR, COURSE_CARD_SELECTOR
                    )
                )
            )
            print("OBS oturumu açıldı; ders listesi hazır.")

        # Wait for OBS to finish rendering its course cards before parsing.
        WebDriverWait(driver, 30).until(
            lambda current_driver: current_driver.find_elements(
                By.CSS_SELECTOR, COURSE_CARD_SELECTOR
            )
        )

        new_courses = find_grade_table_rows(driver)
        old_snapshot = load_old_snapshot()
        messages = find_changes(old_snapshot, new_courses)

        # Send first. If Telegram fails, do not update the stored snapshot;
        # the next scheduled run can retry the notification.
        send_messages_in_chunks(messages)
        save_snapshot(new_courses)

        if messages:
            print("{} ders için değişiklik bildirimi gönderildi.".format(len(messages)))
        else:
            print("Not değişikliği yok veya ilk kayıt oluşturuldu.")

    except Exception as exc:
        print("Hata oluştu: {}".format(exc))
        raise
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
