import asyncio
import logging
import os
import shutil
import tempfile
from typing import Optional

from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Download,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


# ── Custom exceptions ──────────────────────────────────────────────────────────

class DownloadTimeoutError(Exception):
    """Page or download took too long."""

class DownloadButtonNotFoundError(Exception):
    """No clickable download control was located."""

class DownloadFailedError(Exception):
    """A download was triggered but produced no usable file."""


# ── Tunables ───────────────────────────────────────────────────────────────────

# How long to wait for the initial page navigation (ms)
PAGE_NAV_TIMEOUT_MS      = 120_000
# After navigation, how long to wait for network to go quiet (ms)
NETWORK_IDLE_TIMEOUT_MS  = 60_000
# Extra settle time after network idle so lazy frames finish rendering (ms)
SETTLE_WAIT_MS           = 6_000
# Per-selector search timeout — kept short so we fail fast and try the next one (ms)
SELECTOR_TIMEOUT_MS      = 4_000
# Total budget for a download event once a button is clicked (ms)
DOWNLOAD_TRIGGER_TIMEOUT = 90_000

# Chromium launch args that work both locally and inside Docker/containers
CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",   # prevents /dev/shm OOM in Docker
    "--disable-gpu",
    "--disable-extensions",
]

# Ordered from most-specific (Docufree) to generic fallback
DOWNLOAD_BUTTON_SELECTORS = [
    # ── Docufree / DocuWare / SharePoint viewer toolbar ──
    "[data-action='download']",
    "[data-cmd='download']",
    "[data-command='download']",
    "button[id*='download' i]",
    "a[id*='download' i]",
    "span[id*='download' i]",
    "li[id*='download' i]",
    "div[id*='download' i]",
    "[class*='download-btn' i]",
    "[class*='downloadBtn' i]",
    "[class*='toolbar-download' i]",
    # ── ARIA / semantic ──
    "button[aria-label*='download' i]",
    "a[aria-label*='download' i]",
    "[role='button'][aria-label*='download' i]",
    "button[title*='download' i]",
    "a[title*='download' i]",
    # ── save / export synonyms ──
    "button[aria-label*='save' i]",
    "a[aria-label*='save' i]",
    "button[title*='save' i]",
    "button[aria-label*='export' i]",
    # ── data-test / data-qa attributes ──
    "[data-test*='download' i]",
    "[data-testid*='download' i]",
    "[data-qa*='download' i]",
    # ── generic anchor with download attr ──
    "a[download]",
    # ── text-based (Playwright extended selectors) ──
    "button:has-text('Download')",
    "a:has-text('Download')",
    "button:has-text('Save')",
    "button:has-text('Export')",
]


# ── Public entry point ─────────────────────────────────────────────────────────

async def download_pdf_from_url(url: str) -> str:
    """
    Open *url* in headless Chromium, capture the PDF, and return its local path.

    Strategy (in order):
      1. Intercept the PDF directly from a network response while the viewer loads
         — no button click needed; most reliable for embedded viewers.
      2. Search every frame for a recognised download button and click it.
      3. Raise DownloadButtonNotFoundError if nothing worked.
    """
    logger.info("Starting download from: %s", url)
    tmp_dir = tempfile.mkdtemp(prefix="pdf_dl_")

    try:
        async with async_playwright() as pw:
            browser: Browser = await pw.chromium.launch(
                headless=True,
                args=CHROMIUM_ARGS,
            )
            context: BrowserContext = await browser.new_context(
                accept_downloads=True,
                # Pretend to be a real desktop browser so servers don't block headless UA
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            page: Page = await context.new_page()
            page.set_default_navigation_timeout(PAGE_NAV_TIMEOUT_MS)
            page.set_default_timeout(PAGE_NAV_TIMEOUT_MS)

            # ── Strategy 1: intercept PDF from network response ────────────────
            intercepted_path = os.path.join(tmp_dir, "intercepted.pdf")
            pdf_intercepted = asyncio.Event()

            async def _on_response(response: Response) -> None:
                if pdf_intercepted.is_set():
                    return
                ct = response.headers.get("content-type", "")
                url_lower = response.url.lower()
                is_pdf = "application/pdf" in ct or url_lower.endswith(".pdf")
                if is_pdf and response.status == 200:
                    try:
                        body = await response.body()
                        if body[:4] == b"%PDF":
                            with open(intercepted_path, "wb") as fh:
                                fh.write(body)
                            logger.info(
                                "PDF intercepted from network (%d bytes): %s",
                                len(body), response.url,
                            )
                            pdf_intercepted.set()
                    except Exception as e:
                        logger.debug("Could not read intercepted response body: %s", e)

            page.on("response", lambda r: asyncio.ensure_future(_on_response(r)))

            # ── Navigate ───────────────────────────────────────────────────────
            logger.info("Navigating to %s", url)
            try:
                await page.goto(url, wait_until="domcontentloaded")
            except PlaywrightTimeoutError:
                logger.warning("domcontentloaded timed out — continuing anyway")

            # Wait for network quiet (viewer may stream pages progressively)
            try:
                await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
                logger.info("Network idle reached")
            except PlaywrightTimeoutError:
                logger.warning(
                    "Network idle not reached within %dms — viewer may still be loading pages",
                    NETWORK_IDLE_TIMEOUT_MS,
                )

            # Extra settle so lazy-loaded frames / page-by-page renderers finish
            await page.wait_for_timeout(SETTLE_WAIT_MS)

            # Check if interception already captured the PDF
            if pdf_intercepted.is_set():
                logger.info("Using network-intercepted PDF")
                return intercepted_path

            # ── Strategy 2: click a download button ───────────────────────────
            logger.info("No PDF intercepted — searching for download button")
            download: Optional[Download] = await _click_download_button(page)
            if download:
                dest = os.path.join(tmp_dir, "downloaded.pdf")
                await download.save_as(dest)
                if os.path.getsize(dest) == 0:
                    raise DownloadFailedError("Download produced an empty file")
                logger.info("PDF saved via download event: %s (%d bytes)", dest, os.path.getsize(dest))
                return dest

            raise DownloadButtonNotFoundError(
                "Could not locate a download button and no PDF was intercepted from the network"
            )

    except (DownloadTimeoutError, DownloadButtonNotFoundError, DownloadFailedError):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except PlaywrightTimeoutError as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.error("Playwright timeout: %s", e)
        raise DownloadTimeoutError(str(e)) from e
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.exception("Unexpected error during download")
        raise


# ── Internal helpers ───────────────────────────────────────────────────────────

async def _all_frames(page: Page):
    """Return main frame first, then all child frames (recursive)."""
    frames = [page.main_frame]
    for f in page.frames:
        if f is not page.main_frame:
            frames.append(f)
    return frames


async def _find_download_element(page: Page):
    """
    Search every frame for the first matching download control.
    Uses a short per-selector timeout so the scan doesn't stall for minutes.
    """
    frames = await _all_frames(page)
    for selector in DOWNLOAD_BUTTON_SELECTORS:
        for frame in frames:
            try:
                el = await frame.query_selector(selector)   # non-blocking instant check
                if el and await el.is_visible():
                    logger.info(
                        "Found download element via selector '%s' in frame '%s'",
                        selector, frame.name or "main",
                    )
                    return el
            except Exception as e:
                logger.debug("query_selector error [%s] in frame '%s': %s", selector, frame.name, e)

    # Second pass: wait briefly for selectors that may appear after JS renders
    logger.info("Instant scan found nothing — doing short-wait scan")
    for selector in DOWNLOAD_BUTTON_SELECTORS[:16]:   # only the high-confidence ones
        for frame in frames:
            try:
                el = await frame.wait_for_selector(
                    selector, timeout=SELECTOR_TIMEOUT_MS, state="visible"
                )
                if el:
                    logger.info(
                        "Found (delayed) download element via selector '%s' in frame '%s'",
                        selector, frame.name or "main",
                    )
                    return el
            except PlaywrightTimeoutError:
                pass
            except Exception as e:
                logger.debug("wait_for_selector error [%s]: %s", selector, e)
    return None


async def _click_download_button(page: Page) -> Optional[Download]:
    button = await _find_download_element(page)
    if not button:
        return None

    try:
        async with page.expect_download(timeout=DOWNLOAD_TRIGGER_TIMEOUT) as dl_info:
            await button.click()
        download = await dl_info.value
        logger.info("Download event captured")
        return download
    except PlaywrightTimeoutError:
        raise DownloadTimeoutError("Clicked download button but no download event arrived")
    except Exception as e:
        raise DownloadFailedError(f"Click on download button raised: {e}") from e


# ── Diagnostic helper (used by /inspect endpoint) ─────────────────────────────

async def inspect_page(url: str) -> dict:
    """
    Open *url* and return a snapshot of what Playwright can see:
    frame list, all button texts, matching selectors, and page title.
    Useful for diagnosing why a URL fails.
    """
    result: dict = {
        "url": url,
        "title": None,
        "frames": [],
        "matched_selectors": [],
        "all_buttons": [],
        "network_pdf_urls": [],
    }
    captured_pdfs: list[str] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        context = await browser.new_context(
            accept_downloads=False,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        page.set_default_navigation_timeout(PAGE_NAV_TIMEOUT_MS)

        async def _sniff(response: Response) -> None:
            ct = response.headers.get("content-type", "")
            if "pdf" in ct or response.url.lower().endswith(".pdf"):
                captured_pdfs.append(response.url)

        page.on("response", lambda r: asyncio.ensure_future(_sniff(r)))

        try:
            await page.goto(url, wait_until="domcontentloaded")
            await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        await page.wait_for_timeout(SETTLE_WAIT_MS)

        result["title"] = await page.title()
        result["network_pdf_urls"] = captured_pdfs

        frames = await _all_frames(page)
        for frame in frames:
            frame_info = {"name": frame.name or "main", "url": frame.url, "buttons": []}
            try:
                buttons = await frame.query_selector_all("button, a, [role='button']")
                for btn in buttons[:40]:    # cap at 40 to avoid huge payloads
                    try:
                        text = (await btn.inner_text()).strip()
                        title = await btn.get_attribute("title") or ""
                        aria = await btn.get_attribute("aria-label") or ""
                        frame_info["buttons"].append({
                            "text": text[:80], "title": title[:80], "aria-label": aria[:80]
                        })
                    except Exception:
                        pass
            except Exception:
                pass
            result["frames"].append(frame_info)

        # Report which selectors matched
        for sel in DOWNLOAD_BUTTON_SELECTORS:
            for frame in frames:
                try:
                    el = await frame.query_selector(sel)
                    if el:
                        result["matched_selectors"].append(
                            {"selector": sel, "frame": frame.name or "main"}
                        )
                except Exception:
                    pass

        await browser.close()

    return result
