# Browser Automation Video Recorder, Zoom Service, Impressum Enrichment & Magento Cart Agent

## Setup & Configuration

1. Install Python dependencies and Playwright browser:
   ```bash
   pip install -r requirements.txt
   python -m playwright install chromium
   ```

2. Create a `.env` file in the project root (never commit it to git — see `.env.example`):
   ```env
   DEEPSEEK_API_KEY=your_deepseek_api_key_here
   DEEPSEEK_MODEL=deepseek-chat
   DB_HOST=localhost
   DB_PORT=5432
   DB_NAME=videos
   DB_USER=video_user
   DB_PASSWORD=video_pass
   ```

---

## Magento Add-to-Cart & Checkout AI Agent (Task 4)

Standalone script (`magento_cart_agent.py`) that launches Playwright Chromium over CDP, connects `browser-use==1.0.6` with DeepSeek to the same browser session, autonomously adds a product to cart, verifies `localStorage['mage-cache-storage']` via the custom `verify_magento_cart` tool, detects Cloudflare / non-Magento platforms, and captures a screenshot of the shipping address checkout form.

### Run

```bash
# Process all URLs from urls.txt
python magento_cart_agent.py --urls urls.txt

# Stop after the first verified Magento checkout
python magento_cart_agent.py --urls urls.txt --stop-on-success

# Use locally installed Chrome or Edge without Playwright Chromium
python magento_cart_agent.py --urls urls.txt --channel chrome
python magento_cart_agent.py --urls urls.txt --channel msedge

# Optional proxy, headless mode, custom limits
python magento_cart_agent.py --urls urls.txt --proxy http://user:pass@host:8080 --max-steps 40 --timeout 300
```

Outputs:
- Results JSON: `results.json` (configurable via `--output`)
- Checkout screenshots: `checkout_screenshots/<NN>_<domain>.png` (configurable via `--screenshot-dir`)

---

## Company CSV Import & Impressum Enrichment (Task 3)

Start the Docker stack (Apache + Node.js + ffmpeg + Python + PostgreSQL):
```bash
docker compose up --build
```

### Web Endpoints

- `GET /upload_companies` — HTML form for uploading `companies.csv`.
- `POST /upload_companies` — upserts CSV rows (`;` delimiter, `"` quotechar, UTF-8) by `company_name` without overwriting enrichment fields or `status`.
- `GET /companies` — lists all companies as JSON (optional `?status=N`).
- `GET /companies/<company_name>` — returns a single company record (`404` if unknown).

### Enrichment Script (`enrich_companies.py`)

```bash
python enrich_companies.py
python enrich_companies.py --company "nutrimmun GmbH"
python enrich_companies.py --limit 5 --status 4
```

Status codes: `NULL` (pending), `0` (`OK`), `1` (`NO_IMPRESSUM_LINK_FOUND`), `2` (`PARSING_FAILED`), `3` (`ADDRESS_INCOMPLETE`), `4` (`ERROR`), `5` (`NO_WEBSITE`).

---

## Video Recorder & Zoom Service (Tasks 1–2)

```bash
python capture_video.py --server http://127.0.0.1:8000 --view-seconds 3
python apply_zoom.py --video video/MagentoDev_Berlin.webm --dry-run
python apply_zoom.py --video video/MagentoDev_Berlin.webm
curl -X POST http://127.0.0.1:8000/jobs/1/process
```

---

## Tests & Shutdown

```bash
pytest -v
docker compose down
```