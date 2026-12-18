"""Configuration module for TeraBox API Gateway.

This module contains all configuration settings, constants,
headers, and cookie loading logic used throughout the application.
"""

import functools
import logging
import os
from typing import Dict


logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)


ALLOWED_HOSTS: set[str] = {
    "terabox.app",
    "www.terabox.app",
    "teraboxshare.com",
    "www.teraboxshare.com",
    "terabox.com",
    "www.terabox.com",
    "1024terabox.com",
    "www.1024terabox.com",
    "teraboxlink.com",
    "terasharefile.com",
    "terafileshare.com",
    "terasharelink.com",
    "teraboxshare.com",
    "www.teraboxshare.com",
}


# Configure the Cloudflare Worker that implements the TeraBox proxy API.
# Set TERABOX_PROXY_URL in the hosting environment. The legacy URL remains
# as a fallback for backward compatibility, but it may no longer be active.
PROXY_BASE_URL: str = os.getenv(
    "TERABOX_PROXY_URL",
    "https://tbx-proxy.shakir-ansarii075.workers.dev/",
).strip()
if PROXY_BASE_URL and not PROXY_BASE_URL.endswith("/"):
    PROXY_BASE_URL += "/"

PROXY_MODE_RESOLVE: str = "resolve"
PROXY_MODE_PAGE: str = "page"
PROXY_MODE_API: str = "api"
PROXY_MODE_STREAM: str = "stream"
PROXY_MODE_SEGMENT: str = "segment"
PROXY_MODE_THUMBNAIL: str = "thumbnail"
PROXY_MODE_LOOKUP: str = "lookup"
PROXY_MODE_HEALTH: str = "health"


headers: Dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}


HTTP_MAX_RETRIES: int = int(os.getenv("HTTP_MAX_RETRIES", "3"))
HTTP_INITIAL_DELAY: float = float(os.getenv("HTTP_INITIAL_DELAY", "0.5"))
HTTP_BACKOFF_FACTOR: float = float(os.getenv("HTTP_BACKOFF_FACTOR", "2.0"))


@functools.lru_cache(maxsize=1)
def load_cookies() -> dict[str, str]:
    """Load TeraBox cookies from environment variables or a local file.

    Priority: COOKIE_JSON, TERABOX_COOKIES_JSON, TERABOX_COOKIES_FILE.
    COOKIE_JSON accepts either a JSON object or a plain ndus token.
    """
    data = None
    cookie_json = os.getenv("COOKIE_JSON")
    if cookie_json:
        try:
            import json
            data = json.loads(cookie_json)
            logging.info("Loaded cookies from COOKIE_JSON environment variable")
        except json.JSONDecodeError:
            value = cookie_json.strip()
            if value:
                data = {"ndus": value}
        except Exception as exc:
            logging.warning("Failed to parse COOKIE_JSON: %s", exc)

    if not data:
        raw = os.getenv("TERABOX_COOKIES_JSON")
        if raw:
            try:
                import json
                data = json.loads(raw)
                logging.info("Loaded cookies from TERABOX_COOKIES_JSON")
            except Exception as exc:
                logging.warning("Failed to parse TERABOX_COOKIES_JSON: %s", exc)

    if not data:
        file_path = os.getenv("TERABOX_COOKIES_FILE")
        if file_path:
            try:
                import json
                with open(file_path, "r", encoding="utf-8") as file:
                    data = json.load(file)
                logging.info("Loaded cookies from %s", file_path)
            except FileNotFoundError:
                pass
            except Exception as exc:
                logging.warning("Failed to read cookie file %s: %s", file_path, exc)

    if isinstance(data, dict):
        return {str(key): str(value) for key, value in data.items()}

    logging.warning("TeraBox cookies not configured; authenticated requests may fail.")
    return {}
