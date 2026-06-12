import asyncio
import sys
import logging
import os

# ── Windows event loop fix ─────────────────────────────────────────────────────
# On Windows, asyncio defaults to SelectorEventLoop which cannot spawn
# subprocesses (Playwright needs this to launch Chromium).
# Force ProactorEventLoop before uvicorn touches the loop.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, HttpUrl

from scraper import (
    DownloadTimeoutError,
    DownloadButtonNotFoundError,
    DownloadFailedError,
    download_pdf_from_url,
    inspect_page,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(
    title="PDF Downloader Service",
    version="2.0",
    description=(
        "Headless-Chromium microservice that opens a document-viewer URL, "
        "captures the PDF (via network interception or download button), "
        "and streams it back to the caller."
    ),
)


# ── Request / response models ──────────────────────────────────────────────────

class DownloadRequest(BaseModel):
    url: HttpUrl


class InspectRequest(BaseModel):
    url: HttpUrl


# ── Endpoints ──────────────────────────────────────────────────────────────────

@app.get("/health", summary="Liveness probe")
async def health():
    return {"status": "ok"}


@app.post("/download-pdf", summary="Download a PDF from a viewer URL")
async def download_pdf(request: DownloadRequest, background_tasks: BackgroundTasks):
    url = str(request.url)
    logger.info("POST /download-pdf  url=%s", url)

    try:
        pdf_path = await download_pdf_from_url(url)
    except DownloadTimeoutError as e:
        logger.error("Timeout for %s: %s", url, e)
        raise HTTPException(status_code=504, detail=f"Timed out: {e}")
    except DownloadButtonNotFoundError as e:
        logger.error("Button not found for %s: %s", url, e)
        raise HTTPException(
            status_code=422,
            detail=(
                f"No download control found on the page. {e}  "
                "Try POST /inspect to see what Playwright can see."
            ),
        )
    except DownloadFailedError as e:
        logger.error("Download failed for %s: %s", url, e)
        raise HTTPException(status_code=502, detail=f"Download failed: {e}")
    except Exception as e:
        logger.exception("Unexpected error for %s", url)
        raise HTTPException(status_code=500, detail=f"Internal error: {e}")

    # Clean up temp file after the stream is fully sent
    background_tasks.add_task(_remove_file, pdf_path)

    return StreamingResponse(
        _iter_file(pdf_path),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=downloaded.pdf"},
    )


@app.post("/inspect", summary="Diagnostic: show what Playwright sees at a URL")
async def inspect(request: InspectRequest):
    """
    Opens the URL in headless Chromium and returns:
    - page title
    - all frames (name + URL)
    - buttons found in each frame
    - which download selectors matched
    - any PDF URLs seen in network traffic

    Use this when /download-pdf fails to understand what the page looks like
    and which selectors you need to add.
    """
    url = str(request.url)
    logger.info("POST /inspect  url=%s", url)
    try:
        return await inspect_page(url)
    except Exception as e:
        logger.exception("Inspect failed for %s", url)
        raise HTTPException(status_code=500, detail=f"Inspect error: {e}")


# ── Helpers ────────────────────────────────────────────────────────────────────

def _iter_file(path: str):
    """Sync generator that yields the file in 64 KB chunks."""
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            yield chunk


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
        # Also try to remove the containing temp dir if empty
        parent = os.path.dirname(path)
        if not os.listdir(parent):
            os.rmdir(parent)
        logger.info("Cleaned up temp file %s", path)
    except Exception as e:
        logger.warning("Could not clean up %s: %s", path, e)
