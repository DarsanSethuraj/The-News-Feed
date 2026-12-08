import os
import time
import hashlib
import logging
from pathlib import Path
from typing import Optional
import httpx

logger = logging.getLogger(__name__)

UPLOAD_DIR = Path(os.getenv("ARTICLE_IMAGE_DIR", "uploads/articles"))
PUBLIC_IMAGE_BASE = os.getenv("PUBLIC_IMAGE_BASE", "")  # e.g. "https://api.thenewsfeeds.in" or "" for relative "/uploads/..."

MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "image/webp,image/apng,image/jpeg,image/png,image/gif,*/*;q=0.8",
}


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return f"https:{url}"
    return url


def _save_bytes(image_url: str, data: bytes, content_type: str) -> str:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    mime = content_type.split(";")[0].strip().lower()
    ext = MIME_TO_EXT.get(mime, ".jpg")

    # Deterministic filename prevents duplicate downloads of the same URL
    digest = hashlib.sha256(image_url.encode("utf-8")).hexdigest()[:24]
    filename = f"{digest}{ext}"
    filepath = UPLOAD_DIR / filename

    if not filepath.exists():
        filepath.write_bytes(data)

    rel_path = f"/uploads/articles/{filename}"
    return f"{PUBLIC_IMAGE_BASE.rstrip('/')}{rel_path}" if PUBLIC_IMAGE_BASE else rel_path


def _is_valid_image_response(status_code: int, headers: dict, body: bytes) -> bool:
    ctype = (headers.get("content-type") or "").split(";")[0].strip().lower()
    waf_action = (headers.get("x-amzn-waf-action") or "").lower()
    return (
        status_code == 200
        and waf_action != "challenge"
        and ctype.startswith("image/")
        and len(body) > 200
    )


def _fetch_via_playwright(image_url: str, referer: Optional[str] = None, existing_context=None) -> Optional[str]:
    """Solves AWS WAF JS challenge using Playwright and downloads the raw image bytes."""
    from playwright.sync_api import sync_playwright

    def _run_with_context(context) -> Optional[str]:
        req_headers = {"Referer": referer or "https://www.madhyamam.com/"}

        # 1. Try using cookies already present in the browser context
        resp = context.request.get(image_url, headers=req_headers, timeout=15_000)
        body = resp.body()
        if _is_valid_image_response(resp.status, resp.headers, body):
            return _save_bytes(image_url, body, resp.headers.get("content-type", ""))

        # 2. If AWS WAF returned 202/challenge, open a page to solve the JS challenge once
        page = context.new_page()
        try:
            page.goto(image_url, wait_until="domcontentloaded", timeout=20_000)

            # Wait up to 12s for AWS WAF JS challenge to set aws-waf-token cookie
            deadline = time.time() + 12.0
            while time.time() < deadline:
                cookies = {c["name"]: c["value"] for c in context.cookies()}
                if "aws-waf-token" in cookies:
                    break
                page.wait_for_timeout(400)

            # Retry API request with the solved WAF cookie
            resp2 = context.request.get(image_url, headers=req_headers, timeout=15_000)
            body2 = resp2.body()
            if _is_valid_image_response(resp2.status, resp2.headers, body2):
                return _save_bytes(image_url, body2, resp2.headers.get("content-type", ""))
        finally:
            page.close()

        return None

    if existing_context is not None:
        return _run_with_context(existing_context)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(user_agent=DEFAULT_HEADERS["User-Agent"])
            return _run_with_context(context)
        finally:
            browser.close()


def mirror_article_image(
    image_url: str,
    referer: Optional[str] = None,
    playwright_context=None,
) -> Optional[str]:
    """
    Downloads an external image and returns your local/hosted URL.
    Falls back to Playwright automatically if blocked by AWS WAF (202 challenge / 403).
    Returns original URL only if mirroring fails.
    """
    url = _normalize_url(image_url)
    if not url or url.startswith("/uploads/"):
        return url

    # Fast path (works for most portals without launching a browser)
    if playwright_context is None:
        try:
            headers = dict(DEFAULT_HEADERS)
            if referer:
                headers["Referer"] = referer

            with httpx.Client(follow_redirects=True, timeout=15.0) as client:
                r = client.get(url, headers=headers)
                if _is_valid_image_response(r.status_code, dict(r.headers), r.content):
                    return _save_bytes(url, r.content, r.headers.get("content-type", ""))

                logger.info(
                    f"Direct fetch blocked for {url} (status={r.status_code}, "
                    f"waf={r.headers.get('x-amzn-waf-action')}); trying Playwright."
                )
        except Exception as e:
            logger.warning(f"Direct image fetch error for {url}: {e}")

    # Playwright fallback (solves AWS WAF challenge)
    try:
        saved = _fetch_via_playwright(url, referer=referer, existing_context=playwright_context)
        if saved:
            return saved
    except Exception as e:
        logger.warning(f"Playwright image mirror failed for {url}: {e}")

    return image_url