# Universal Website Screenshot Capture

A full-stack website screenshot capture application built with **FastAPI**, **Playwright (Chromium)**, **SQLite**, **Pillow**, and **React + TypeScript + Vite + Tailwind CSS**.

## Features

- **Universal URL Capture**: Paste any public `http://` or `https://` URL to capture viewport (`1440×900` default) and full-page screenshots.
- **SSRF Protection**: Validates schemes, hostnames, private/loopback/link-local/reserved IPs, cloud metadata endpoints, DNS resolutions, and outbound Playwright network requests/redirects.
- **Content Loading & Pagination**:
  - Configurable incremental long scrolling with stability detection and lazy-loaded image decoding.
  - Optional **Load More / Show More** button clicking.
  - Optional **Next-page / numbered pagination** capture (`page_002.png`, `page_003.png`, ...).
  - Tiled viewport capture and Pillow stitching for tall pages (>15,000 px), saving `scroll_NNN.png` tiles and `full_page.png`.
- **Privacy-First Overlay Handling**: Best-effort dismissal of cookie dialogs (preferring reject/necessary-only choices) and promotional drawers.
- **Organized Storage & Persistence**:
  - Captures stored under `backend/storage/<sanitized_domain>/<execution_id>/screenshots/` alongside `metadata.json`.
  - Execution metadata persisted in SQLite (`backend/storage/executions.db`) using portable relative POSIX paths.
- **Modern Frontend**:
  - Dashboard with URL submission, collapsible capture settings, progress/feedback banners, and capture/website counts.
  - **Saved URLs** list (`Add URL`) with custom names and one-click **Capture**.
  - **Capture History** & **By Website** grouped views, **Capture Details** with lightbox preview and download, individual **Delete**, and **Clear All** (preserving active `running` captures).

## Project Structure

```text
Scrapper/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py         # FastAPI app, lifespan, CORS, REST endpoints
│   │   ├── config.py       # Settings, SSRF URL validation, Pydantic schemas
│   │   ├── database.py     # SQLite persistence & aggregations
│   │   ├── browser.py      # Playwright Chromium lifecycle, SSRF route guard, Load More & pagination
│   │   └── capture.py      # Scrolling, tiled stitching, capture orchestration, metadata.json
│   ├── tests/
│   │   └── test_capture_api.py
│   ├── storage/            # Runtime screenshots and executions.db
│   ├── requirements.txt
│   └── .gitignore
├── frontend/
│   ├── src/
│   │   ├── App.tsx
│   │   ├── api.ts
│   │   ├── types.ts
│   │   ├── main.tsx
│   │   ├── index.css
│   │   └── vite-env.d.ts
│   ├── index.html
│   ├── package.json
│   ├── tsconfig.json
│   ├── vite.config.ts
│   ├── tailwind.config.js
│   ├── postcss.config.js
│   └── .gitignore
├── .gitignore
└── README.md
```

## Getting Started

### 1. Backend Setup & Run

From `backend/`:

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 2. Frontend Setup & Run

From `frontend/`:

```powershell
npm install
npm run dev
```

The Vite dev server runs at `http://localhost:5173` and proxies `/api` requests to `http://127.0.0.1:8000`.

## API Endpoints

- `GET /api/health` — Service and SQLite connectivity check (`200` healthy, `503` degraded).
- `POST /api/capture` — Validate URL(s) and capture screenshots with optional `options`.
- `GET /api/executions` — List capture execution records (`limit`, `offset`).
- `GET /api/executions/{execution_id}` — Get details for a single execution.
- `GET /api/executions/{execution_id}/screenshots` — List available PNG files and URLs for an execution.
- `GET /api/executions/{execution_id}/screenshots/{filename}` — Serve or download (`?download=true`) a screenshot.
- `GET /api/websites` — Website-wise grouped capture summary and counts.
- `DELETE /api/executions/{execution_id}` — Delete a completed/failed execution and its storage folder.
- `DELETE /api/executions` — Clear all non-active executions and their storage folders.

## Focused Tests & Build

Backend focused tests (from `backend/`):

```powershell
python -m pytest tests/test_capture_api.py -v
```

Frontend production build (from `frontend/`):

```powershell
npm run build
```
