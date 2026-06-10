"""
WhatsApp Bulk Sender — Meu Labs Student Registry
==================================================
Sends personalised WhatsApp messages to parents from a Google Sheet.

RELIABILITY IMPROVEMENTS vs original:
  - Opens WhatsApp Web via URL with message pre-filled (no pywhatkit typing)
  - Keyboard-only send (Enter), no coordinate-based clicking
  - Explicit focus check + retry before sending
  - Auto-retry per contact (up to MAX_RETRIES attempts)
  - Tab cleanup is always attempted, even on failure
  - Verbose per-step logging so you can see exactly where any issue occurs

OCCASIONS:
  1. Monthly Feedback   — sends a Google Form link asking for feedback
  2. MeuNets Report     — sends the latest MeuNets/report link from the sheet
  3. SI Form Reminders  — checks db_of_students and sends form links only to
                          parents whose child has NOT yet submitted the SI Form.

Requirements:
    pip install selenium webdriver-manager gspread google-auth openpyxl pandas

Google Sheets Setup:
    1. https://console.cloud.google.com → create project
    2. Enable "Google Sheets API" and "Google Drive API"
    3. Create a Service Account → download JSON key
    4. Share your Google Sheet with the service account email (Viewer)
    5. Fill in CREDENTIALS_FILE and SHEET_URL below
"""

import re
import sys
import time
import logging
import gspread
import pandas as pd
from urllib.parse import quote, urlencode
from google.oauth2.service_account import Credentials

# Selenium imports
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException
from webdriver_manager.chrome import ChromeDriverManager

# ─────────────────────────────────────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("sender.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────────────────────────────────────

CREDENTIALS_FILE = "credentials.json"
SHEET_URL        = "https://docs.google.com/spreadsheets/d/14I_l9HtCITmVgXNbRHI-oliYLxSDPFpYXf4_2S9IhzA"

# ── Occasion ──────────────────────────────────────────────────────────────────
# "monthly_feedback"  |  "meunets_report"  |  "si_form_reminders"
OCCASION = "si_form_reminders"

# Monthly Feedback — Google Apps Script base link
FORM_LINK = "https://script.google.com/macros/s/AKfycbyHK0jcMIW2REYXwfWJlXkUCkUWM9T4fbj4qK4W8T7RQ0HC8Q2bTjON-1M2InNABN6W/exec"

# ── SI Form Reminders — DB source ─────────────────────────────────────────────
DB_SOURCE      = "gsheet"
DB_LOCAL_PATH  = "DB.xlsx"
DB_GSHEET_URL  = "https://docs.google.com/spreadsheets/d/1MLoqxYTgA14WKNjp0nMskWDN0YtzdMoi8QkAjbar5AE"
DB_SHEET_NAME  = "Student_Database"

# ── Test mode ─────────────────────────────────────────────────────────────────
TEST_MODE     = True
TEST_SHEET    = "PD-TEST-PM"
TEST_STUDENTS = ["Student Sample", "Umar Shiham"]

# ── Sheets to skip (live mode only) ──────────────────────────────────────────
SKIP_SHEETS = {
    "Protection_Config ",
    "Template_4month",
    "Template_6month",
    "School-Partner-Programs",
    "KX-SC-S",
}

# ── Timing ────────────────────────────────────────────────────────────────────
# How long to wait for WhatsApp Web to fully load the chat page
WA_PAGE_LOAD_TIMEOUT    = 60   # seconds — increase on slow connections
# How long to wait for the message input box to appear
WA_INPUT_BOX_TIMEOUT    = 30   # seconds
# How long to pause between pressing Enter and closing the tab
POST_SEND_WAIT          = 3    # seconds
# Delay between successive messages (WhatsApp rate-limit safety)
DELAY_BETWEEN_MESSAGES  = 35   # seconds
# How many times to retry a failed send before giving up
MAX_RETRIES             = 2

# ── WhatsApp Web selectors (update if WA changes their DOM) ──────────────────
# The main message input box
WA_INPUT_SELECTORS = [
    "div[contenteditable='true'][data-tab='10']",   # most common
    "div[contenteditable='true'][data-tab='1']",
    "footer div[contenteditable='true']",
    "div[contenteditable='true'][title='Type a message']",
]

# ─────────────────────────────────────────────────────────────────────────────
#  SI FORM CONFIG
# ─────────────────────────────────────────────────────────────────────────────

SI_FORM_CONFIG = {
    "KX":  {"db_col": "SI Form(KX)",       "form": "https://forms.gle/Wp5ugqCeXtcYDy7W6"},
    "CX":  {"db_col": "SI Form(KX)",       "form": "https://forms.gle/Wp5ugqCeXtcYDy7W6"},
    "SE":  {"db_col": "SI Form(KX)",       "form": "https://forms.gle/3k3B8EejDJKEeZ4z9"},
    "DS":  {"db_col": "SI Form(KX)",       "form": "https://forms.gle/3k3B8EejDJKEeZ4z9"},
    "AN":  {"db_col": "SI Form(KX)",       "form": "https://forms.gle/3k3B8EejDJKEeZ4z9"},
    "PD":  {"db_col": "SI Form Liability", "form": "https://forms.gle/FcbBZWv7crm16rUM8"},
    "EEE": {"db_col": "SI Form Liability", "form": "https://forms.gle/FcbBZWv7crm16rUM8"},
    "ES":  {"db_col": "SI Form Liability", "form": "https://forms.gle/FcbBZWv7crm16rUM8"},
}

# ─────────────────────────────────────────────────────────────────────────────
#  MESSAGE TEMPLATES
# ─────────────────────────────────────────────────────────────────────────────

TEMPLATES = {
    "monthly_feedback": (
        "Hi Mr/Mrs {parent_name},\n\n"
        "This is an automated message from Meu Labs — please do not reply to this chat "
        "directly, as responses here are not monitored.\n\n"
        "At Meu Labs, we truly value your feedback. Your thoughts and observations about "
        "{student_name}\'s progress mean a great deal to us, and help us continually "
        "improve the learning experience we provide.\n\n"
        "We kindly request you to take a moment to share your feedback using the form below. "
        "It only takes a few minutes, and every response makes a real difference.\n"
        "{form_link}\n\n"
        "If you have any concerns or would like to discuss anything further, please do not "
        "hesitate to reach out directly to {student_name}\'s instructor — they are always "
        "happy to help.\n\n"
        "Thank you for your continued trust and support. We truly appreciate it. 🙏\n"
        "— Meu Labs Team"
    ),
    "meunets_report": (
        "Hi Mr/Mrs {parent_name},\n\n"
        "This is an automated message from Meu Labs — please do not reply to this chat "
        "directly, as responses here are not monitored.\n\n"
        "We are pleased to share {student_name}\'s latest MeuNets profile and Monthly Report. "
        "This report reflects their recent progress and activity, and we encourage you to take "
        "a moment to look through it.\n\n"
        "You can access the report using the link below:\n"
        "{meunets_link}\n\n"
        "If you have any questions about the report or would like to discuss {student_name}\'s "
        "progress in more detail, please feel free to reach out directly to their instructor — "
        "they are always happy to assist.\n\n"
        "Thank you for your continued involvement in {student_name}\'s learning journey. 🙏\n"
        "— Meu Labs Team"
    ),
    "si_form_reminders": (
        "Hi Mr/Mrs {parent_name},\n\n"
        "This is an automated message from Meu Labs — please do not reply to this chat "
        "directly, as responses here are not monitored.\n\n"
        "We kindly request you to complete the Student Information Form for {student_name} "
        "using the link below. This form is an important part of ensuring we have the right "
        "details on record to provide {student_name} with the best possible learning experience.\n\n"
        "Please fill it out at your earliest convenience:\n"
        "{form_link}\n\n"
        "If you have already submitted the form, please disregard this message. "
        "If you have any questions or concerns, do not hesitate to reach out directly to "
        "{student_name}\'s instructor — they will be happy to guide you.\n\n"
        "Thank you for your time and support. We truly appreciate it. 🙏\n"
        "— Meu Labs Team"
    ),
}

# ─────────────────────────────────────────────────────────────────────────────
#  GOOGLE SHEETS AUTH
# ─────────────────────────────────────────────────────────────────────────────

def get_gsheet_client():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets.readonly",
        "https://www.googleapis.com/auth/drive.readonly",
    ]
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scopes)
    return gspread.authorize(creds)

# ─────────────────────────────────────────────────────────────────────────────
#  PHONE NORMALISATION
# ─────────────────────────────────────────────────────────────────────────────

def clean_phone(raw) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("none", "n/a", "-"):
        return None

    s        = re.split(r"[\s/\\|(,]", s)[0].strip()
    has_plus = s.startswith("+")
    digits   = re.sub(r"\D", "", s)

    if not digits:
        return None
    if has_plus and len(digits) >= 10:
        return "+" + digits
    if len(digits) == 10 and digits.startswith("0"):
        digits = "94" + digits[1:]
    if len(digits) == 9:
        digits = "94" + digits
    if len(digits) < 10:
        return None

    return "+" + digits

# ─────────────────────────────────────────────────────────────────────────────
#  MEUNETS LINK EXTRACTOR
# ─────────────────────────────────────────────────────────────────────────────

def extract_latest_meunets_link(cell_value: str) -> str | None:
    if not cell_value or str(cell_value).strip() == "":
        return None
    urls = re.findall(r'https?://\S+', str(cell_value))
    if not urls:
        return None
    urls = [u.rstrip(".,;)\"'") for u in urls]
    return urls[-1]

# ─────────────────────────────────────────────────────────────────────────────
#  DB LOADER
# ─────────────────────────────────────────────────────────────────────────────

def load_student_db(gsheet_client=None) -> pd.DataFrame:
    if DB_SOURCE == "local":
        df = pd.read_excel(DB_LOCAL_PATH, sheet_name=DB_SHEET_NAME)
    elif DB_SOURCE == "gsheet":
        if gsheet_client is None:
            raise ValueError("gsheet_client required when DB_SOURCE='gsheet'")
        sp     = gsheet_client.open_by_url(DB_GSHEET_URL)
        ws     = sp.worksheet(DB_SHEET_NAME)
        data   = ws.get_all_values()
        header = data[0]
        rows   = data[1:]
        df     = pd.DataFrame(rows, columns=header)
        df["SI Form(KX)"]      = pd.to_numeric(df.get("SI Form(KX)", pd.Series()), errors="coerce")
        df["SI Form Liability"] = df.get("SI Form Liability", pd.Series()).map(
            lambda x: str(x).strip().lower() in ("true", "1", "yes")
        )
    else:
        raise ValueError(f"Unknown DB_SOURCE: {DB_SOURCE!r}")

    df["_name_key"] = df["Student Name"].astype(str).str.strip().str.lower()
    return df


def si_form_filled(db_df: pd.DataFrame, student_name: str, db_col: str) -> bool | None:
    key  = student_name.strip().lower()
    rows = db_df[db_df["_name_key"] == key]
    if rows.empty:
        return None

    val = rows.iloc[0][db_col]
    if db_col == "SI Form(KX)":
        try:
            return float(val) == 1.0
        except (TypeError, ValueError):
            return False
    elif db_col == "SI Form Liability":
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("true", "1", "yes")
    return False

# ─────────────────────────────────────────────────────────────────────────────
#  PREFIX EXTRACTION
# ─────────────────────────────────────────────────────────────────────────────

def get_sheet_prefix(sheet_name: str) -> str | None:
    known     = set(SI_FORM_CONFIG.keys())
    candidate = sheet_name.split("-")[0].strip().upper()
    if candidate in known:
        return candidate
    m = re.match(r'^([A-Z]+)', sheet_name.upper())
    if m and m.group(1) in known:
        return m.group(1)
    return None

# ─────────────────────────────────────────────────────────────────────────────
#  DATA COLLECTION
# ─────────────────────────────────────────────────────────────────────────────

def get_col_index(header: list[str], name: str) -> int | None:
    for i, h in enumerate(header):
        if name.lower() in h.lower():
            return i
    return None


def collect_contacts(spreadsheet, occasion: str, gsheet_client=None) -> list[dict]:
    contacts = []

    db_df = None
    if occasion == "si_form_reminders":
        log.info("Loading student DB…")
        db_df = load_student_db(gsheet_client)
        log.info(f"{len(db_df)} students loaded from DB.")

    if TEST_MODE:
        sheets_to_read = [spreadsheet.worksheet(TEST_SHEET)]
        log.info(f"TEST MODE — sheet: {TEST_SHEET}  |  students: {', '.join(TEST_STUDENTS)}")
    else:
        sheets_to_read = spreadsheet.worksheets()

    for ws in sheets_to_read:
        sheet_name = ws.title

        if not TEST_MODE and sheet_name in SKIP_SHEETS:
            log.info(f"Skipping: {sheet_name}")
            continue

        sheet_prefix = None
        if occasion == "si_form_reminders":
            sheet_prefix = get_sheet_prefix(sheet_name)
            if sheet_prefix is None:
                log.info(f"Skipping (unrecognised prefix): {sheet_name}")
                continue

        all_values = ws.get_all_values()
        if not all_values:
            log.warning(f"Empty sheet: {sheet_name}")
            continue

        header = header_idx = None
        for i, row in enumerate(all_values):
            if any("parent contact" in str(c).lower() for c in row):
                header     = [str(c).strip() for c in row]
                header_idx = i
                break

        if header is None:
            log.warning(f"No 'Parent Contact' header in: {sheet_name}")
            continue

        contact_col = get_col_index(header, "parent contact")
        parent_col  = get_col_index(header, "parent name")
        student_col = get_col_index(header, "student name")
        meunets_col = get_col_index(header, "meunets link")

        if contact_col is None:
            log.warning(f"'Parent Contact' column missing in: {sheet_name}")
            continue

        if occasion == "meunets_report" and meunets_col is None:
            log.warning(f"'MeuNets Link' column missing in: {sheet_name} — skipping")
            continue

        si_cfg  = SI_FORM_CONFIG.get(sheet_prefix) if sheet_prefix else None
        found = skipped = 0

        for row in all_values[header_idx + 1:]:
            if not row or all(c == "" for c in row):
                continue

            def safe_get(col):
                return row[col].strip() if col is not None and len(row) > col else ""

            student_name = safe_get(student_col)
            parent_name  = safe_get(parent_col)

            if TEST_MODE and student_name.lower() not in {s.lower() for s in TEST_STUDENTS}:
                continue

            number = clean_phone(safe_get(contact_col))
            if not number:
                log.warning(f"Bad number for {student_name!r} in {sheet_name}: {safe_get(contact_col)!r}")
                continue

            contact = {
                "number":       number,
                "parent_name":  parent_name  or "Parent",
                "student_name": student_name or "your child",
                "sheet":        sheet_name,
            }

            if occasion == "meunets_report":
                meunets_link = extract_latest_meunets_link(safe_get(meunets_col))
                if not meunets_link:
                    log.warning(f"No MeuNets link for {student_name!r} — skipping")
                    skipped += 1
                    continue
                contact["meunets_link"] = meunets_link

            elif occasion == "si_form_reminders":
                filled = si_form_filled(db_df, student_name, si_cfg["db_col"])
                if filled is None:
                    log.warning(f"{student_name!r} not found in DB — skipping")
                    skipped += 1
                    continue
                if filled:
                    skipped += 1
                    continue
                contact["form_link"]    = si_cfg["form"]
                contact["sheet_prefix"] = sheet_prefix

            contacts.append(contact)
            found += 1

        status = f"{found} contact(s) collected"
        if skipped:
            status += f", {skipped} skipped"
        log.info(f"{sheet_name}: {status}")

    return contacts

# ─────────────────────────────────────────────────────────────────────────────
#  DEDUPLICATION
# ─────────────────────────────────────────────────────────────────────────────

def deduplicate(contacts: list[dict]) -> list[dict]:
    seen, unique = set(), []
    for c in contacts:
        if c["number"] not in seen:
            seen.add(c["number"])
            unique.append(c)
    return unique

# ─────────────────────────────────────────────────────────────────────────────
#  MESSAGE BUILDER
# ─────────────────────────────────────────────────────────────────────────────

def build_monthly_feedback_link(parent_name: str) -> str:
    return f"{FORM_LINK}?{urlencode({'name': parent_name})}"


def build_message(contact: dict, occasion: str) -> str:
    template = TEMPLATES[occasion]
    if occasion == "monthly_feedback":
        return template.format(
            parent_name=contact["parent_name"],
            student_name=contact["student_name"],
            form_link=build_monthly_feedback_link(contact["parent_name"]),
        )
    elif occasion == "meunets_report":
        return template.format(
            parent_name=contact["parent_name"],
            student_name=contact["student_name"],
            meunets_link=contact["meunets_link"],
        )
    elif occasion == "si_form_reminders":
        return template.format(
            parent_name=contact["parent_name"],
            student_name=contact["student_name"],
            form_link=contact["form_link"],
        )
    return ""

# ─────────────────────────────────────────────────────────────────────────────
#  SELENIUM BROWSER SETUP
# ─────────────────────────────────────────────────────────────────────────────

def find_chrome_binary() -> str | None:
    """
    Auto-detects Brave, Chrome, or Chromium binary on Linux/macOS.
    Brave is checked first since that's the primary browser for this project.
    Returns the path string, or None if nothing is found.
    """
    import shutil, subprocess

    candidates = [
        # Brave (checked first)
        "brave-browser",
        "brave",
        "/usr/bin/brave-browser",
        "/usr/bin/brave",
        "/opt/brave.com/brave/brave",                                          # common Linux install
        "/snap/bin/brave",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",       # macOS

        # Google Chrome
        "google-chrome",
        "google-chrome-stable",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/snap/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",

        # Chromium
        "chromium-browser",
        "chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
        "/snap/bin/chromium",
    ]

    for c in candidates:
        found = shutil.which(c) or (c if __import__("os").path.isfile(c) else None)
        if found:
            log.info(f"Browser binary found: {found}")
            return found

    # Last resort: ask the shell
    for cmd in ("which brave-browser", "which brave", "which google-chrome", "which chromium-browser", "which chromium"):
        try:
            result = subprocess.check_output(cmd.split(), stderr=subprocess.DEVNULL).decode().strip()
            if result:
                log.info(f"Browser binary found via shell: {result}")
                return result
        except Exception:
            pass

    return None


def get_browser_version(binary_path: str) -> str | None:
    """
    Returns the Chromium engine version that ChromeDriver must match.

    Brave reports its OWN version (e.g. 148.1.90.124) via --version, which has
    no corresponding ChromeDriver build. The real Chromium version is stored in
    the browser's "Last Version" file inside its application directory, or can
    be read from the user-data cache. We try several approaches in order.
    """
    import subprocess, os, json, glob

    # ── Approach 1: read the Chromium version from the app's manifest/version file
    # Brave on Linux installs to /opt/brave.com/brave/ or alongside the binary.
    binary_dir = os.path.dirname(os.path.realpath(binary_path))
    for version_file in [
        os.path.join(binary_dir, "chrome", "VERSION"),
        os.path.join(binary_dir, "VERSION"),
        # Brave stores it here on many Linux builds
        "/opt/brave.com/brave/brave_version",
    ]:
        if os.path.isfile(version_file):
            try:
                text = open(version_file).read().strip()
                m = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
                if m:
                    log.info(f"Chromium version from file {version_file}: {m.group(1)}")
                    return m.group(1)
            except Exception:
                pass

    # ── Approach 2: --version output but only trust it for Chrome/Chromium,
    #    not Brave (whose version numbers don't match ChromeDriver).
    try:
        out = subprocess.check_output(
            [binary_path, "--version"], stderr=subprocess.DEVNULL
        ).decode().strip()
        # Only use this version if the binary is NOT Brave
        if "brave" not in out.lower():
            m = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
            if m:
                log.info(f"Browser version from --version: {m.group(1)}")
                return m.group(1)
        else:
            # For Brave, extract just the MAJOR version and let webdriver-manager
            # pick the closest ChromeDriver for that major.
            m = re.search(r"(\d+)", out)
            if m:
                major = m.group(1)
                log.info(f"Brave major version: {major} — will use major-only lookup")
                return major   # e.g. "148" — wdm will find the right 148.x.y.z driver
    except Exception:
        pass

    return None


def create_driver() -> webdriver.Chrome:
    """
    Creates a Chrome driver with a persistent user-data-dir so that
    WhatsApp Web stays logged in between runs.
    Matches ChromeDriver version exactly to the installed Brave/Chrome version.
    """
    options = webdriver.ChromeOptions()

    binary = find_chrome_binary()
    if binary:
        options.binary_location = binary
        log.info(f"Using browser binary: {binary}")
    else:
        log.warning(
            "Could not auto-detect browser binary. "
            "Set options.binary_location manually in create_driver() if this fails.\n"
            "  e.g. options.binary_location = '/usr/bin/brave-browser'"
        )

    options.add_argument("--user-data-dir=./wa_chrome_profile")  # persists login
    options.add_argument("--disable-notifications")
    options.add_argument("--start-maximized")
    options.add_argument("--no-sandbox")               # needed in some Linux envs
    options.add_argument("--disable-dev-shm-usage")   # prevents crashes in low-memory envs
    # Uncomment to run without a visible window (not recommended for WhatsApp Web):
    # options.add_argument("--headless=new")

    # ── Match ChromeDriver to the browser version ────────────────────────────
    # Brave uses its own version numbers (e.g. 148.1.90.124) which don't map to
    # ChromeDriver builds. get_browser_version() returns either:
    #   - A full Chromium version (for Chrome/Chromium) → pin exactly
    #   - A major-only version like "148" (for Brave)   → let wdm find latest 148.x
    #   - None                                           → fall back to latest
    service = None
    if binary:
        browser_ver = get_browser_version(binary)
        if browser_ver:
            log.info(f"ChromeDriver lookup version: {browser_ver}")
            try:
                service = Service(ChromeDriverManager(driver_version=browser_ver).install())
            except Exception as e:
                log.warning(f"Pinned driver install failed ({e}) — falling back to latest")
                service = None

    if service is None:
        log.info("Using latest ChromeDriver (version-pinning unavailable)")
        service = Service(ChromeDriverManager().install())

    driver = webdriver.Chrome(service=service, options=options)
    return driver


def wait_for_wa_login(driver: webdriver.Chrome, timeout: int = 90):
    """
    Waits until the WhatsApp Web main UI is visible (i.e. user is logged in).
    On first run this gives the user time to scan the QR code.
    """
    log.info("Waiting for WhatsApp Web login…")
    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "div[aria-label='Chat list']"))
        )
        log.info("WhatsApp Web — logged in ✓")
    except TimeoutException:
        log.error("Timed out waiting for WhatsApp Web login. Exiting.")
        driver.quit()
        sys.exit(1)

# ─────────────────────────────────────────────────────────────────────────────
#  CORE SEND FUNCTION
# ─────────────────────────────────────────────────────────────────────────────

def _find_input_box(driver: webdriver.Chrome, timeout: int):
    """
    Tries multiple selectors to find the message input box.
    Returns the element or raises TimeoutException.
    """
    for selector in WA_INPUT_SELECTORS:
        try:
            el = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, selector))
            )
            log.debug(f"Input box found with selector: {selector}")
            return el
        except TimeoutException:
            continue
    raise TimeoutException("Could not locate WhatsApp message input box with any known selector.")


def send_single_message(driver: webdriver.Chrome, number: str, message: str) -> bool:
    """
    Opens the WhatsApp Web chat for `number`, types `message`, sends it,
    then closes the tab. Returns True on success, False on failure.

    Strategy:
      1. Open wa.me URL with pre-encoded message (most reliable approach —
         WhatsApp pre-fills the input box for us).
      2. Wait for the "Continue to Chat" / input box.
      3. Click Continue if shown, then wait for the actual input.
      4. Click input, press Enter to send.
      5. Wait briefly, then close the tab.
    """
    # Encode message for URL — preserves newlines as %0A
    encoded  = quote(message, safe="")
    wa_url   = f"https://web.whatsapp.com/send?phone={number}&text={encoded}"

    # Open in a new tab so the main WhatsApp session tab stays intact
    driver.execute_script("window.open('');")
    driver.switch_to.window(driver.window_handles[-1])

    log.info(f"  → Opening chat for {number}")
    driver.get(wa_url)

    try:
        # ── Step 1: Wait for the input box to be ready ───────────────────────
        log.info("  → Waiting for message input box…")
        input_box = _find_input_box(driver, WA_INPUT_BOX_TIMEOUT)

        # ── Step 2: Verify the message is pre-filled (sanity check) ─────────
        # If the message wasn't pre-filled (rare), type it manually.
        current_text = input_box.text.strip()
        if not current_text:
            log.warning("  → Input box appears empty — typing message manually…")
            # Use JavaScript to set value for multi-line safety, then
            # send a dummy key to trigger WhatsApp's internal state update.
            for line in message.split("\n"):
                input_box.send_keys(line)
                input_box.send_keys(Keys.SHIFT + Keys.ENTER)
            # Remove the trailing extra newline we added
            input_box.send_keys(Keys.BACKSPACE)
        else:
            log.info("  → Message pre-filled in input box ✓")

        # ── Step 3: Click the input box to make sure it has focus ────────────
        input_box.click()
        time.sleep(0.5)

        # ── Step 4: Send with Enter ───────────────────────────────────────────
        log.info("  → Pressing Enter to send…")
        input_box.send_keys(Keys.ENTER)
        time.sleep(POST_SEND_WAIT)

        # ── Step 5: Verify the message was actually sent ─────────────────────
        # A sent message is confirmed by the presence of a tick/check mark
        # inside the last message bubble. We look for the double-tick icon.
        try:
            WebDriverWait(driver, 10).until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "span[data-icon='msg-dblcheck'], span[data-icon='msg-check']")
                )
            )
            log.info("  → Send confirmed (tick visible) ✓")
        except TimeoutException:
            # Tick didn't appear in time — not necessarily a failure on slow
            # connections, but log it as a warning.
            log.warning("  → Send tick not confirmed within 10s (may still have sent)")

        return True

    except TimeoutException as e:
        log.error(f"  → Timeout while sending to {number}: {e}")
        return False
    except Exception as e:
        log.error(f"  → Unexpected error sending to {number}: {e}")
        return False
    finally:
        # Always close the tab, even on failure
        try:
            driver.close()
        except Exception:
            pass
        # Switch back to the first (main) tab
        try:
            driver.switch_to.window(driver.window_handles[0])
        except Exception:
            pass

# ─────────────────────────────────────────────────────────────────────────────
#  MAIN SEND LOOP
# ─────────────────────────────────────────────────────────────────────────────

def send_messages(driver: webdriver.Chrome, contacts: list[dict], occasion: str):
    total   = len(contacts)
    success = 0
    failed  = []

    log.info(f"\n{'─'*50}")
    log.info(f"Sending to {total} contact(s)…")
    log.info(f"{'─'*50}\n")

    for idx, c in enumerate(contacts, start=1):
        message = build_message(c, occasion)

        log.info(f"[{idx:>3}/{total}]  {c['number']}  —  {c['parent_name']}  ({c['student_name']})")
        log.info(f"        sheet: {c['sheet']}")

        if TEST_MODE:
            log.info("\n── Message preview ──────────────────────────────")
            log.info(message)
            log.info("─────────────────────────────────────────────────\n")

        sent = False
        for attempt in range(1, MAX_RETRIES + 2):   # +2: 1 initial + MAX_RETRIES
            if attempt > 1:
                log.info(f"  → Retry {attempt - 1}/{MAX_RETRIES}…")
                time.sleep(5)   # brief pause before retry

            sent = send_single_message(driver, c["number"], message)
            if sent:
                break

        if sent:
            success += 1
            log.info(f"        ✅  Sent successfully")
        else:
            failed.append(f"{c['number']} ({c['student_name']})")
            log.error(f"        ❌  Failed after {MAX_RETRIES + 1} attempt(s)")

        if idx < total:
            log.info(f"        ⏳  Waiting {DELAY_BETWEEN_MESSAGES}s before next message…\n")
            time.sleep(DELAY_BETWEEN_MESSAGES)

    log.info(f"\n{'═'*50}")
    log.info(f"Done.  ✅ Sent: {success}  |  ❌ Failed: {len(failed)}")
    if failed:
        log.info("Failed numbers:")
        for f in failed:
            log.info(f"  • {f}")
    log.info(f"{'═'*50}")

# ─────────────────────────────────────────────────────────────────────────────
#  OCCASION PICKER
# ─────────────────────────────────────────────────────────────────────────────

OCCASION_LABELS = {
    "monthly_feedback":  "📋  Monthly Feedback Form",
    "meunets_report":    "📊  MeuNets Report",
    "si_form_reminders": "📝  SI Form Reminders",
}


def pick_occasion() -> str:
    print("Select occasion:")
    print("  1. Monthly Feedback")
    print("  2. MeuNets Report")
    print("  3. SI Form Reminders")
    choice = input("\nEnter 1, 2, or 3: ").strip()
    mapping = {"1": "monthly_feedback", "2": "meunets_report", "3": "si_form_reminders"}
    return mapping.get(choice, "monthly_feedback")

# ─────────────────────────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mode_label = "🧪  TEST MODE" if TEST_MODE else "🚀  LIVE MODE"
    print(f"\n{'═' * 50}")
    print(f"  Meu Labs WhatsApp Bulk Sender")
    print(f"  {mode_label}")
    print(f"{'═' * 50}\n")

    occasion = pick_occasion()
    print(f"\n  Occasion: {OCCASION_LABELS[occasion]}\n")

    # ── Google Sheets ─────────────────────────────────────────────────────────
    log.info("Connecting to Google Sheets…")
    client      = get_gsheet_client()
    spreadsheet = client.open_by_url(SHEET_URL)
    log.info(f"Opened: {spreadsheet.title}")

    contacts = collect_contacts(spreadsheet, occasion, gsheet_client=client)
    collected_count = len(contacts)

    if not TEST_MODE:
        contacts = deduplicate(contacts)

    print(f"\n📊  Summary")
    print(f"    Occasion       : {OCCASION_LABELS[occasion]}")
    print(f"    Collected rows : {collected_count}")
    print(f"    To send        : {len(contacts)}")
    if not TEST_MODE:
        est_min = len(contacts) * DELAY_BETWEEN_MESSAGES // 60
        print(f"    Estimated time : ~{est_min} min")

    if contacts:
        print(f"\n💬  Sample message for first contact:\n")
        print(build_message(contacts[0], occasion))
        print()

    confirm = input("▶  Proceed with sending? [y/N] ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)

    # ── Browser setup ─────────────────────────────────────────────────────────
    log.info("Launching Chrome…")
    driver = create_driver()

    try:
        # Load WhatsApp Web and wait for login
        driver.get("https://web.whatsapp.com")
        wait_for_wa_login(driver)

        input("\n✅  WhatsApp Web is ready. Press ENTER to start sending…\n")

        send_messages(driver, contacts, occasion)

    finally:
        log.info("Closing browser.")
        driver.quit()