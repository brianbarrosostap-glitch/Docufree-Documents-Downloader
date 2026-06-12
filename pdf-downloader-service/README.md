# PDF Downloader Service v2

A FastAPI + async-Playwright microservice that opens a Docufree (or any document-viewer) URL in headless Chromium, captures the PDF, and streams it back.

## How it works

1. **Network interception (primary)** — Playwright intercepts any `application/pdf` network response the viewer loads. No button click needed.
2. **Download button click (fallback)** — If no PDF appeared on the wire, every frame is searched for a recognised download control (30+ selectors) and clicked.
3. **Stream back** — The captured file is streamed as `application/pdf`, then cleaned up automatically.

---

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET`  | `/health` | Liveness probe |
| `POST` | `/download-pdf` | Download PDF from a viewer URL |
| `POST` | `/inspect` | **Diagnostic** — see what Playwright sees at a URL |

---

## Running locally (Windows)

```powershell
cd pdf-downloader-service
.venv\Scripts\python.exe run.py
```

> **Note:** Always use `run.py` instead of `uvicorn` directly on Windows.  
> `run.py` sets the correct event loop policy so Playwright can launch Chromium.

---

## Deploy on Ubuntu with Docker

### Prerequisites

```bash
# 1. Update packages
sudo apt-get update && sudo apt-get upgrade -y

# 2. Install Docker Engine
sudo apt-get install -y ca-certificates curl gnupg lsb-release

sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
  | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
  https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin

# 3. Allow running Docker without sudo (optional, log out & back in after)
sudo usermod -aG docker $USER
```

### Copy the project to your Ubuntu server

**Option A — from your Windows machine via SCP:**
```bash
scp -r "C:\Users\Admin\Desktop\Docufree Documents Downloader" user@your-server-ip:~/docufree-downloader
```

**Option B — clone from Git (if you push it there):**
```bash
git clone https://github.com/your-org/docufree-downloader.git
cd docufree-downloader
```

### Build and run

```bash
# Navigate to the project root (where docker-compose.yml lives)
cd ~/docufree-downloader

# Build the image and start the container in the background
docker compose up --build -d
```

The service will be available at `http://your-server-ip:8000`.

### Verify it's running

```bash
# Check container status
docker compose ps

# Watch live logs
docker compose logs -f

# Quick health check
curl http://localhost:8000/health
```

Expected response: `{"status":"ok"}`

### Stop / restart

```bash
# Stop
docker compose down

# Restart after a code change (rebuild image)
docker compose up --build -d
```

---

## Usage examples

### Download a PDF

```bash
curl -X POST http://localhost:8000/download-pdf \
  -H "Content-Type: application/json" \
  -d '{"url": "https://saas.docufree.com/docuview/view/<id>/<token>"}' \
  --output document.pdf
```

### Diagnose a failing URL

If `/download-pdf` returns `422 button not found`, run `/inspect` first:

```bash
curl -X POST http://localhost:8000/inspect \
  -H "Content-Type: application/json" \
  -d '{"url": "https://saas.docufree.com/docuview/view/<id>/<token>"}' \
  | python3 -m json.tool
```

The response shows:
- `frames` — every iframe name + URL
- `frames[].buttons` — text / title / aria-label of every button in that frame
- `matched_selectors` — which built-in selectors already matched
- `network_pdf_urls` — any PDF URLs seen in network traffic (best diagnostic signal)

Use that output to add a precise selector or identify the correct iframe.

### Interactive API docs

Open **http://localhost:8000/docs** in a browser for the full Swagger UI.

---

## Error codes

| HTTP | Meaning |
|------|---------|
| 200  | PDF streamed successfully |
| 422  | No download control found — run `/inspect` to diagnose |
| 502  | Download triggered but failed to produce a file |
| 504  | Page load or download timed out |
| 500  | Unexpected internal error |

---

## Docker notes

- The `Dockerfile` uses `python:3.12-slim` and installs all Chromium system dependencies.
- `--no-sandbox` is passed to Chromium automatically (required inside Docker).
- No display server (Xvfb) is needed — Chromium runs in headless mode.
- The container exposes **port 8000**; map it to any host port in `docker-compose.yml`.

### Exposing on a custom port (e.g. 9000)

Edit `docker-compose.yml`:
```yaml
ports:
  - "9000:8000"
```

Then access via `http://your-server-ip:9000`.
