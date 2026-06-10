# Facebook Master's Degree Announcement Extractor

Extract master's degree programme announcements from a Facebook Page
using the official Graph API, and store them in a Google Sheet.

## Features

- Fetches recent posts via Facebook Graph API (v21.0) — **no scraping** of Facebook itself.
- Filters posts case‑insensitively against master‑related keywords.
- Extracts programme name snippet, registration URL, and deadline from each matching post.
- **Optionally scrapes** the registration URL pages (using `beautifulsoup4`) to discover additional programme titles — enabled by default.
- Writes results to a Google Sheet; creates the sheet if it does not exist.
- **Deduplication** — uses a hash of `(post_id, programme_name)` to skip already‑recorded rows.
- **Incremental mode** — saves the last‑run timestamp to `.last_run_state.json`, so subsequent runs only fetch new posts.
- Detailed logging to stdout.
- Ready‑to‑use **GitHub Actions** workflow for daily unattended execution.

## Project Structure

```
facebook-master-scraper/
├── facebook_master_scraper.py    # Main script
├── requirements.txt              # Python dependencies
├── README.md                     # This file
├── .gitignore
├── .env.example                  # Template for credentials
├── .github/workflows/
│   └── schedule.yml              # GitHub Actions cron job
└── credentials/
    ├── facebook_token.txt         # Your FB token (gitignored)
    └── google_sheets_creds.json   # Service-account key (gitignored)
```

## Prerequisites

1. **Python 3.10+**
2. A **Facebook App** with the `pages_read_engagement` permission granted
3. A **Google Cloud project** with the Sheets API enabled and a service‑account key

---

## Step‑by‑Step Setup

### 1. Facebook Access Token

1. Go to [developers.facebook.com/apps](https://developers.facebook.com/apps/) and create a new App (type: **Business** or **Other**).
2. In **App Dashboard → Products**, add the **Facebook Graph API** product.
3. Navigate to **Tools → Graph API Explorer**.
4. Select your App and choose **User Token** → tick the **`pages_read_engagement`** permission.
5. Click **Generate Access Token** and copy the token string.
6. (Recommended) Exchange it for a **long‑lived token** (60 days):
   - Call `GET /oauth/access_token?grant_type=fb_exchange_token&client_id={app_id}&client_secret={app_secret}&fb_exchange_token={short_lived_token}`
   - Use the returned token.
7. Save the token:

   ```bash
   echo "EAATestTokenHere..." > credentials/facebook_token.txt
   ```

### 2. Google Sheets API Credentials

1. Go to [console.cloud.google.com](https://console.cloud.google.com/).
2. Create a **new project** (or select an existing one).
3. Enable the **Google Sheets API**.
4. Go to **IAM & Admin → Service Accounts** → **Create Service Account**.
5. Name it (e.g. `master-scraper`) → click **Create and Continue**.
6. Role: **Basic → Editor** → **Continue** → **Done**.
7. Select the new service account → **Keys** → **Add Key → JSON**.
8. Download the JSON key and save it:

   ```bash
   cp ~/Downloads/your-key.json credentials/google_sheets_creds.json
   ```

9. Create a Google Sheet (or let the script create one) and **share it** with the service‑account email (found inside the JSON as `client_email`) — grant **Editor** role.

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

---

## Usage

### Basic run (last 30 days)

```bash
python facebook_master_scraper.py \
    --page UniExamplePage \
    --token-file credentials/facebook_token.txt \
    --google-sheet "Master Programs 2026"
```

### Specifying days and disabling link scraping

```bash
python facebook_master_scraper.py \
    --page UniExamplePage \
    --token "EAATokenHere" \
    --google-sheet "Master Programs 2026" \
    --google-creds credentials/google_sheets_creds.json \
    --days 7 \
    --no-scrape
```

### Incremental mode

```bash
python facebook_master_scraper.py \
    --page UniExamplePage \
    --token-file credentials/facebook_token.txt \
    --google-sheet "Master Programs 2026" \
    --incremental
```

The script stores the last‑run timestamp in `.last_run_state.json`. On subsequent runs with `--incremental`, it fetches posts newer than that timestamp.

### All options

| Argument | Default | Description |
|---|---|---|
| `--page` | **(required)** | Facebook Page ID or username |
| `--token` | — | FB User Access Token (inline) |
| `--token-file` | `credentials/facebook_token.txt` | Path to file containing the token |
| `--google-sheet` | **(required)** | Google Sheet name |
| `--google-creds` | `credentials/google_sheets_creds.json` | Google service‑account JSON (path or inline) |
| `--days` | `30` | Look‑back window in days (ignored with `--incremental`) |
| `--incremental` | `False` | Use last‑run timestamp as start date |
| `--no-scrape` | `False` | Skip scraping registration links for extra programmes |
| `--verbose` / `-v` | `False` | Debug logging |

---

## Scheduling (Unattended)

### Option A — GitHub Actions (recommended, free)

1. Push this repository to GitHub.
2. In your repo: **Settings → Secrets and variables → Actions** → add these **repository secrets**:

   | Secret Name | Value |
   |---|---|
   | `FB_PAGE_ID` | e.g. `UniExamplePage` |
   | `FB_ACCESS_TOKEN` | Your long‑lived Facebook token |
   | `GOOGLE_SHEETS_CREDENTIALS` | The **full content** of your service‑account JSON file (paste the entire JSON object) |
   | `GOOGLE_SHEET_NAME` | e.g. `Master Programs 2026` |

3. The included `.github/workflows/schedule.yml` runs the scraper daily at 09:00 UTC.
4. You can also trigger it manually from **Actions → Daily Master Program Check → Run workflow**.

### Option B — cron (Linux / macOS)

```bash
# Run daily at 8 AM
0 8 * * * cd /path/to/master && python facebook_master_scraper.py \
    --page UniExamplePage \
    --token-file credentials/facebook_token.txt \
    --google-sheet "Master Programs 2026" \
    --incremental >> log.txt 2>&1
```

### Option C — Windows Task Scheduler

1. Open **Task Scheduler** → **Create Basic Task**.
2. Trigger: **Daily**, set time.
3. Action: **Start a program** → Program: `python.exe` → Arguments:

   ```
   C:\Users\...\master\facebook_master_scraper.py --page UniExamplePage --token-file credentials\facebook_token.txt --google-sheet "Master Programs 2026" --incremental
   ```

4. Ensure your PC is awake at the scheduled time, or set **Wake the computer to run this task**.

---

## Google Sheet Structure

| Column | Header | Description |
|---|---|---|
| A | University Name | Facebook Page display name |
| B | Master Program | Snippet containing the matched keyword — or a title found on the registration page |
| C | Registration Link | URL pointing to an application / registration page (semicolon‑separated if multiple) |
| D | Deadline | Extracted deadline date (YYYY-MM-DD) |
| E | Post Link | Permalink to the Facebook post |
| F | Timestamp | When the row was inserted (ISO‑8601) |
| G | Dedup Key | MD5 hash of `post_id:program` — used to prevent duplicates (can be hidden) |

Rows are **never overwritten**; new matches are always appended.

---

## How the Scraping Works

When a matched Facebook post contains a registration link (any URL with
`apply`, `application`, `admission`, `register`, etc.), the script fetches
that page and searches for HTML elements matching these CSS selectors:

- `h2`, `h3`, `h4`
- `.program-title`, `.program-name`, `.programme-title`, `.programme-name`
- `.course-title`, `.course-name`, `.degree-title`, `.degree-name`
- `[class*='program-title']`, `[class*='program-name']`, etc.

Any element containing one of the master‑related keywords is added as an
additional row with the same university name and registration link.

**You can disable this behaviour** with the `--no-scrape` flag.

---

## Error Handling & Rate Limiting

- **Facebook rate limits** (HTTP 4xx / Graph error codes 4, 17, 613, 80000):
  automatic exponential back‑off (up to 300 seconds).
- **Missing data** (no message, no deadline, no URL): the script inserts
  empty strings and continues.
- **Dead registration links**: logged as warnings; processing continues.
- **Sheet write failures**: raised immediately (fail‑fast so you notice).

---

## Logging

All output goes to stdout with timestamps:

```
2026-06-10 09:15:01  [INFO]  ───────────────────────────────────────────────────────
2026-06-10 09:15:01  [INFO]  Starting extraction for page:  UniExamplePage
2026-06-10 09:15:02  [INFO]  Page display name:             University of Example
2026-06-10 09:15:02  [INFO]  Date range:                    2026-05-11T09:15:01  →  2026-06-10T09:15:01
2026-06-10 09:15:03  [INFO]    Fetched 50 post(s)  [total: 50]
2026-06-10 09:15:03  [INFO]  Total posts retrieved:         50
2026-06-10 09:15:03  [INFO]  Existing entries in sheet:     12 rows
2026-06-10 09:15:04  [INFO]  Appended 3 row(s) to 'Master Programs 2026'
2026-06-10 09:15:04  [INFO]  ───────────────────────────────────────────────────────
2026-06-10 09:15:04  [INFO]    SUMMARY
2026-06-10 09:15:04  [INFO]  ───────────────────────────────────────────────────────
2026-06-10 09:15:04  [INFO]    Page:                University of Example
2026-06-10 09:15:04  [INFO]    Posts fetched:       50
2026-06-10 09:15:04  [INFO]    Keyword matches:     5
2026-06-10 09:15:04  [INFO]    New rows:            3
2026-06-10 09:15:04  [INFO]    Duplicates skipped:  2
2026-06-10 09:15:04  [INFO]    Extra from scraping: 1
2026-06-10 09:15:04  [INFO]    Elapsed:             3.2 s
2026-06-10 09:15:04  [INFO]  ───────────────────────────────────────────────────────
```

Redirect to file if you need persistent logs:

```bash
python facebook_master_scraper.py ... >> run.log 2>&1
```

---

## Licence

MIT
