"""TeraBox API client module.

This module handles all interactions with the TeraBox API,
including fetching file information, download links, and formatting responses.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional, Union
from urllib.parse import parse_qs, urlparse

import aiohttp

from .config import headers, load_cookies
from .utils import find_between, extract_thumbnail_dimensions, get_formatted_size, request_with_retry


class FileList(list):
    """Subclass of list to carry additional metadata like fallback_no_cookie."""
    fallback_no_cookie: bool = False
    used_cookies: bool = False
    share_metadata: Dict[str, Any] = {}
    js_token: str = ""
    share_url: str = ""


TERABOX_HOME_HOSTS = (
    "https://dm.1024terabox.com",
    "https://www.1024terabox.com",
    "https://www.terabox.app",
    "https://www.1024tera.com",
    "https://www.terabox.com",
)
TERABOX_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _cookie_header(cookie_map: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookie_map.items() if v)


async def _authenticated_share_list(url: str, cookie_map: Dict[str, str], password: str = ""):
    """Use the cookie-bound account host and its own jsToken to obtain dlinks."""
    import json
    import re
    from urllib.parse import urlparse
    from curl_cffi.requests import AsyncSession

    parsed = urlparse(url)
    match = re.search(r"/s/([^/?#]+)", parsed.path)
    surl = match.group(1) if match else parse_qs(parsed.query).get("surl", [""])[0]
    if surl.startswith("1") and "/s/" in parsed.path:
        surl = surl[1:]
    if not surl:
        return {"error": "Could not extract TeraBox short share ID", "errno": -1}

    cookie = _cookie_header(cookie_map)
    common = {"app_id": "250528", "web": "1", "channel": "dubox", "clienttype": "0"}
    async with AsyncSession(
        impersonate="chrome124", timeout=20,
        headers={"User-Agent": TERABOX_CHROME_UA, "Cookie": cookie,
                 "Accept": "application/json, text/plain, */*",
                 "Accept-Language": "en-US,en;q=0.9"},
    ) as session:
        home = ""
        last_error = ""
        for candidate in TERABOX_HOME_HOSTS:
            try:
                response = await session.get(
                    candidate + "/api/check/login", params=common,
                    headers={"Referer": candidate + "/main"}, timeout=5,
                )
                payload = json.loads(response.text)
                if str(payload.get("errno", -1)) == "0" and str(payload.get("uk") or "0") != "0":
                    home = candidate
                    break
                last_error = f"{candidate}: errno={payload.get('errno')}"
            except Exception as exc:
                last_error = f"{candidate}: {type(exc).__name__}"
        if not home:
            return {"error": "COOKIE_JSON tidak dikenali sebagai sesi login TeraBox. Pastikan cookie ndus masih aktif.",
                    "errno": -6, "diagnostic": last_error or "No account host accepted cookie"}

        page = await session.get(home + "/main", allow_redirects=True,
                                 headers={"Accept": "text/html,application/xhtml+xml,*/*"})
        html = page.text or ""
        token_match = (
            re.search(r'fn%28%22([0-9A-Fa-f]{60,})%22%29', html)
            or re.search(r'"jsToken"\s*:\s*"([0-9A-Fa-f]{60,})"', html)
        )
        if not token_match:
            return {"error": "Gagal mengambil jsToken dari halaman akun TeraBox", "errno": 4000020}
        params = {
            **common, "jsToken": token_match.group(1), "shorturl": surl,
            "root": "1", "page": "1", "num": "100",
        }
        bd = re.search(r'"bdstoken"\s*:\s*"([0-9a-fA-F]{32})"', html, re.I)
        if bd:
            params["bdstoken"] = bd.group(1)
        if password:
            params["pwd"] = password
        response = await session.get(
            home + "/share/list", params=params,
            headers={"Referer": home + "/s/1" + surl,
                     "X-Requested-With": "XMLHttpRequest"},
        )
        try:
            data = json.loads(response.text)
        except Exception:
            return {"error": f"TeraBox share/list returned HTTP {response.status_code} with non-JSON body", "errno": -1}
        if isinstance(data.get("data"), dict):
            data = {**data, **data["data"]}
        if str(data.get("errno", -1)) != "0" or not isinstance(data.get("list"), list):
            return {"error": data.get("errmsg") or data.get("show_msg") or "TeraBox menolak share/list",
                    "errno": data.get("errno", -1), "diagnostic": "authenticated_share_list"}
        # Shared links can point to a folder. The first response then contains
        # only that directory; enumerate its children using the documented
        # root/dir pair before attempting to resolve individual file dlinks.
        collected = []
        queue = [(item, 0) for item in data["list"] if isinstance(item, dict)]
        seen_dirs = set()
        while queue:
            item, depth = queue.pop(0)
            is_dir = str(item.get("isdir", item.get("is_dir", "0"))) in ("1", "true", "True")
            if not is_dir:
                collected.append(item)
                continue
            folder_path = item.get("path") or ""
            if not folder_path or folder_path in seen_dirs or depth >= 6:
                continue
            seen_dirs.add(folder_path)
            child_params = {
                **common, "jsToken": token_match.group(1), "shorturl": surl,
                "root": "0", "dir": folder_path, "page": "1", "num": "100",
            }
            if password:
                child_params["pwd"] = password
            child_response = await session.get(
                home + "/share/list", params=child_params,
                headers={"Referer": home + "/s/1" + surl,
                         "X-Requested-With": "XMLHttpRequest"},
            )
            try:
                child_data = json.loads(child_response.text)
            except Exception:
                continue
            if isinstance(child_data.get("data"), dict):
                child_data = {**child_data, **child_data["data"]}
            if str(child_data.get("errno", -1)) == "0" and isinstance(child_data.get("list"), list):
                for child in child_data["list"]:
                    if isinstance(child, dict):
                        queue.append((child, depth + 1))

        # Listing metadata alone is not a downloadable URL. Ask TeraBox for
        # signed dlinks using the authenticated share/download endpoint.
        share_id = data.get("shareid") or data.get("share_id")
        uk, sign, timestamp = data.get("uk"), data.get("sign"), data.get("timestamp")
        # Never trust a dlink embedded in share/list as the final download
        # URL: it can be stale or scoped to a different account identity. Ask
        # the official share/download endpoint for fresh links for every file.
        file_ids = [
            str(row.get("fs_id")) for row in collected
            if row.get("fs_id") and str(row.get("isdir", row.get("is_dir", "0"))) not in ("1", "true", "True")
        ]
        if file_ids and all((share_id, uk, sign, timestamp)):
            download_params = {
                **common, "jsToken": token_match.group(1),
                "shareid": str(share_id), "sign": str(sign),
                "timestamp": str(timestamp),
            }
            for offset in range(0, len(file_ids), 20):
                batch = file_ids[offset:offset + 20]
                form = {
                    "product": "share", "nozip": "0",
                    "fid_list": json.dumps(batch, separators=(",", ":")),
                    "uk": str(uk), "primaryid": str(share_id),
                }
                try:
                    dl_response = await session.post(
                        home + "/share/download", params=download_params, data=form,
                        headers={"Referer": home + "/s/1" + surl,
                                 "X-Requested-With": "XMLHttpRequest",
                                 "Content-Type": "application/x-www-form-urlencoded"},
                    )
                    dl_data = json.loads(dl_response.text)
                    if isinstance(dl_data.get("data"), dict):
                        dl_data = {**dl_data, **dl_data["data"]}
                    if str(dl_data.get("errno", -1)) == "0":
                        rows = dl_data.get("list") or []
                        by_id = {
                            str(row.get("fs_id")): row.get("dlink")
                            for row in rows if isinstance(row, dict) and row.get("dlink")
                        }
                        common_dlink = dl_data.get("dlink") or ""
                        for row in collected:
                            fid = str(row.get("fs_id", ""))
                            if fid in by_id:
                                row["dlink"] = by_id[fid]
                            elif len(batch) == 1 and fid == batch[0] and common_dlink:
                                row["dlink"] = common_dlink
                    else:
                        logging.warning("Authenticated share/download errno=%s", dl_data.get("errno"))
                except Exception as exc:
                    logging.warning("Authenticated share/download failed: %s", type(exc).__name__)

        result = FileList(collected)
        result.used_cookies = True
        result.share_metadata = {
            "shareid": share_id, "uk": uk, "sign": sign,
            "timestamp": timestamp, "home_origin": home,
            "_response_keys": list(data.keys()),
            "_errno": data.get("errno"), "folder_entries": len(data["list"]),
            "recursive_files": len(collected),
            "files_with_dlink": sum(1 for row in collected if row.get("dlink")),
        }
        result.js_token = token_match.group(1)
        result.share_url = home + "/s/1" + surl
        return result


async def fetch_download_link(
    url: str, password: str = ""
) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
    """Resolve a public TeraBox share directly; no third-party proxy required.

    The resolver loads the share page, extracts its short URL and jsToken,
    then calls TeraBox's share/list endpoint. Cookies are optional and are
    read from the server environment by load_cookies().
    """
    import re
    from urllib.parse import urljoin, urlparse

    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return {"error": "Invalid share URL", "errno": -1}

        allowed = (
            "terabox.com", "terabox.app", "1024terabox.com",
            "1024tera.com", "teraboxshare.com", "teraboxlink.com",
            "terafileshare.com", "terasharefile.com", "terasharelink.com",
        )
        host = parsed.hostname.lower()
        if not any(host == d or host.endswith("." + d) for d in allowed):
            return {"error": "Unsupported TeraBox domain", "errno": -1}

        session_cookies = load_cookies()
        auth_fallback = False
        if session_cookies:
            authenticated = await _authenticated_share_list(url, session_cookies, password)
            if not (isinstance(authenticated, dict) and authenticated.get("error")):
                return authenticated
            # A stale/revoked ndus cookie must not disable public share links.
            # Retry anonymously, but expose the fallback state to API clients.
            logging.warning(
                "Authenticated TeraBox resolver failed; trying public share flow (errno=%s)",
                authenticated.get("errno"),
            )
            logging.warning(
                "Authenticated resolver detail: error=%s diagnostic=%s",
                authenticated.get("error", "unknown"),
                authenticated.get("diagnostic", "none"),
            )
            auth_fallback = True
        timeout = aiohttp.ClientTimeout(total=25, connect=10, sock_read=20)
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        request_headers = {
            **headers,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Referer": url,
        }

        async with aiohttp.ClientSession(
            connector=connector,
            cookies=session_cookies,
            headers=request_headers,
            timeout=timeout,
        ) as session:
            async with request_with_retry(
                session, "GET", url, allow_redirects=True,
                max_retries=1, retry_statuses=(429, 502, 503, 504)
            ) as page_response:
                if page_response.status != 200:
                    return {
                        "error": f"TeraBox share page returned HTTP {page_response.status}",
                        "errno": -1,
                    }
                html = await page_response.text(errors="ignore")
                final_url = str(page_response.url)

            # TeraBox's current page embeds both jsToken and dp-logid.
            # Single-escaped raw regexes are required; double escaping made the
            # resolver search for literal backslash sequences instead of jsToken.
            token_patterns = (
                r"""(?:window\.)?jsToken\s*[:=]\s*["']([^"'\s]+)["']""",
                r"""["']jsToken["']\s*:\s*["']([^"'\s]+)["']""",
                r"""jsToken\s*[,=]\s*["']([^"'\s]+)["']""",
                r"""fn%28%22([^%]+)%22%29""",
            )
            js_token = next((m.group(1) for p in token_patterns if (m := re.search(p, html, re.I))), None)
            if not js_token:
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
                title = re.sub(r"\\s+", " ", title_match.group(1)).strip()[:120] if title_match else ""
                challenge_markers = {
                    marker: marker.lower() in html.lower()
                    for marker in ("captcha", "verify", "安全验证", "访问异常", "passport", "wappass")
                }
                token_hints = {
                    "jsToken_text": "jstoken" in html.lower(),
                    "fn_token_text": "fn%28" in html.lower() or "fn(" in html.lower(),
                    "html_length": len(html),
                    "page_title": title,
                    "final_host": urlparse(final_url).hostname or "",
                    "final_path": urlparse(final_url).path[:160],
                    "challenge_markers": challenge_markers,
                    "cookie_names_sent": sorted(session_cookies.keys()),
                }
                logging.warning("TeraBox public share page has no parseable jsToken: %s", token_hints)
                return {"error": "TeraBox did not expose a jsToken for this share", "errno": -1,
                        "message": "Share page did not contain a recognizable token. See sanitized gateway diagnostics."}

            # dp-logid is intentionally not forwarded: current TeraBox
            # share endpoints can reject it with code 460020 (need verify).
            dp_logid = ""

            final_parsed = urlparse(final_url)
            query_surl = parse_qs(final_parsed.query).get("surl", [])
            if query_surl:
                surl = query_surl[0]
            else:
                match = re.search(r"/s/([^/?#]+)", final_parsed.path) or re.search(r"/s/([^/?#]+)", parsed.path)
                surl = match.group(1) if match else ""
            if surl.startswith("1"):
                surl = surl[1:]
            if not surl:
                return {"error": "Could not extract TeraBox short share ID", "errno": -1}

            api_headers = {
                **headers,
                "Accept": "application/json, text/plain, */*",
                "Referer": final_url,
                "Origin": f"{final_parsed.scheme}://{final_parsed.netloc}",
                "X-Requested-With": "XMLHttpRequest",
            }
            origin = f"{final_parsed.scheme}://{final_parsed.netloc}"
            info_url = urljoin(origin + "/", "api/shorturlinfo")
            info_params = {"shorturl": surl, "jsToken": js_token}
            if password:
                info_params["pwd"] = password
            async with session.get(info_url, params=info_params, headers=api_headers) as info_response:
                info_body = await info_response.text(errors="ignore")
                try:
                    data = await info_response.json(content_type=None)
                except Exception:
                    import json
                    try:
                        data = json.loads(info_body)
                    except Exception:
                        data = {}

            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                data = {**data, **data["data"]}

            # shorturlinfo on some TeraBox domains returns only share_id/uk.
            # The legacy share/list endpoint is the source of sign/timestamp
            # required by /share/download, so call it whenever those are absent.
            if not isinstance(data, dict) or not isinstance(data.get("list"), list) or str(data.get("errno", 0)) != "0":
                data = {}
            if not all(data.get(k) for k in ("shareid", "sign", "timestamp")):
                api_url = urljoin(origin + "/", "share/list")
                params = {
                    "app_id": "250528", "web": "1", "channel": "dubox",
                    "clienttype": "0", "jsToken": js_token, "shorturl": surl,
                    "root": "1", "page": "1", "num": "100",
                }
                if password:
                    params["pwd"] = password
                async with session.get(api_url, params=params, headers=api_headers) as api_response:
                    body = await api_response.text(errors="ignore")
                    try:
                        legacy_data = await api_response.json(content_type=None)
                    except Exception:
                        import json
                        try:
                            legacy_data = json.loads(body)
                        except Exception:
                            legacy_data = {}
                if isinstance(legacy_data, dict) and isinstance(legacy_data.get("data"), dict):
                    legacy_data = {**legacy_data, **legacy_data["data"]}
                if isinstance(legacy_data, dict) and str(legacy_data.get("errno", -1)) == "0":
                    # Prefer the richer legacy response, retaining any file list
                    # from shorturlinfo only if the legacy response omitted it.
                    if not isinstance(legacy_data.get("list"), list) and isinstance(data.get("list"), list):
                        legacy_data["list"] = data["list"]
                    data = legacy_data
                elif not isinstance(data, dict) or not isinstance(data.get("list"), list):
                    return {"error": "TeraBox did not return usable share metadata",
                            "errno": legacy_data.get("errno", -1) if isinstance(legacy_data, dict) else -1,
                            "message": (legacy_data.get("errmsg") or legacy_data.get("show_msg") or "Share metadata unavailable")
                            if isinstance(legacy_data, dict) else "Share metadata unavailable"}

            # Normalize naming differences across TeraBox frontends.
            if not data.get("shareid") and data.get("share_id"):
                data["shareid"] = data["share_id"]
            data["_dp_logid"] = dp_logid

            logging.warning(
                "TeraBox share metadata: keys=%s errno=%s shareid=%s uk=%s sign=%s timestamp=%s",
                list(data.keys()) if isinstance(data, dict) else [],
                data.get("errno") if isinstance(data, dict) else None,
                bool(data.get("shareid")) if isinstance(data, dict) else False,
                bool(data.get("uk")) if isinstance(data, dict) else False,
                bool(data.get("sign")) if isinstance(data, dict) else False,
                bool(data.get("timestamp")) if isinstance(data, dict) else False,
            )
            # Some TeraBox deployments wrap share metadata in a nested data object.
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                nested = data["data"]
                if isinstance(nested.get("list"), list):
                    data = {**data, **nested}
                else:
                    data = {**data, **{k: v for k, v in nested.items() if k not in data}}

            errno = data.get("errno", -1)
            if str(errno) not in ("0", "None"):
                message = data.get("errmsg") or data.get("show_msg") or "TeraBox rejected the share request"
                return {
                    "error": str(message),
                    "errno": errno,
                    "message": str(message),
                    "requires_password": "pass" in str(message).lower() or errno in (12, -12, 4000020, 400141),
                }

            files = data.get("list")
            if not isinstance(files, list):
                return {"error": "TeraBox response did not contain a file list", "errno": -1}
            result = FileList(files)
            result.used_cookies = bool(session_cookies) and not auth_fallback
            result.fallback_no_cookie = auth_fallback
            result.share_metadata = {
                "shareid": data.get("shareid"),
                "uk": data.get("uk"),
                "sign": data.get("sign"),
                "timestamp": data.get("timestamp"),
                "dp_logid": data.get("_dp_logid", ""),
                "_response_keys": list(data.keys()),
                "_errno": data.get("errno"),
                "_errmsg": data.get("errmsg") or data.get("show_msg"),
            }
            result.js_token = js_token
            result.share_url = final_url
            return result

    except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError) as exc:
        logging.exception("Direct TeraBox resolver network error")
        return {"error": f"TeraBox connection failed: {exc.__class__.__name__}", "errno": -1}
    except Exception as exc:
        logging.exception("Unexpected direct TeraBox resolver error")
        return {"error": str(exc), "errno": -1}


async def format_file_info(file_data: Dict[str, Any]) -> Dict[str, Any]:
    """Format file information for API response.
    
    Args:
        file_data: Raw file data from TeraBox API
        
    Returns:
        Dict[str, Any]: Formatted file information
    """
    thumbnails = {}
    if "thumbs" in file_data:
        for key, url in file_data["thumbs"].items():
            if url:
                dimensions = extract_thumbnail_dimensions(url)
                thumbnails[dimensions] = url

    return {
        "filename": file_data.get("server_filename", "Unknown"),
        "size": get_formatted_size(file_data.get("size", 0)),
        "size_bytes": file_data.get("size", 0),
        "download_link": file_data.get("dlink", ""),
        "is_directory": file_data.get("isdir") == "1",
        "thumbnails": thumbnails,
        "path": file_data.get("path", ""),
        "fs_id": file_data.get("fs_id", ""),
    }


async def fetch_direct_links(
    url: str, password: str = "", files: Optional[List[Dict[str, Any]]] = None
) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch files with direct download links (alternative method).
    
    Args:
        url: TeraBox share URL
        password: Optional password for protected links
        files: Optional list of files already fetched from cache or API
        
    Returns:
        Union[List[Dict[str, Any]], Dict[str, Any]]: List of files with direct links or error dict
    """

    try:
        if files is None:
            files = await fetch_download_link(url, password)

        if isinstance(files, dict) and "error" in files:
            return files

        # TeraBox signed dlinks are the download URLs. Do not probe them here:
        # CDN edges can stall server-side requests (especially from serverless
        # regions), while the browser/client can still consume the signed URL.
        # Return the signed URL immediately and label its verification honestly.
        session_cookies = load_cookies()
        metadata = getattr(files, "share_metadata", {}) or {}
        if session_cookies and metadata.get("home_origin"):
            origin = metadata["home_origin"]
            results = FileList()
            results.used_cookies = True
            for item in files or []:
                if not isinstance(item, dict):
                    continue
                dlink = item.get("dlink") or ""
                results.append({
                    "filename": item.get("server_filename", "Unknown"),
                    "size": get_formatted_size(item.get("size", 0)),
                    "size_bytes": item.get("size", 0),
                    "link": dlink,
                    "direct_link": dlink or None,
                    "thumbnail": (item.get("thumbs") or {}).get("url3", ""),
                    "fs_id": item.get("fs_id", ""),
                    "path": item.get("path", ""),
                    "is_directory": str(item.get("isdir", item.get("is_directory", "0"))).lower() in ("1", "true"),
                    "_resolver_debug": {
                        "authenticated_home": origin,
                        "has_dlink": bool(dlink),
                        "cdn_status": None,
                        "cdn_verified": False,
                        "has_direct_link": bool(dlink),
                        "used_cookie": True,
                        "link_type": "terabox_signed_dlink",
                    },
                })
            return results

        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        async with aiohttp.ClientSession(
            connector=connector,
            cookies=session_cookies,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=30, connect=10),
        ) as session:
            results = FileList()
            if hasattr(files, "fallback_no_cookie"):
                results.fallback_no_cookie = files.fallback_no_cookie
            if hasattr(files, "used_cookies"):
                results.used_cookies = files.used_cookies
            # The share/list endpoint often returns metadata without dlink.
            # Request the official share/download endpoint using the metadata
            # returned by the share page, then match download links by fs_id.
            metadata = getattr(files, "share_metadata", {}) or {}
            missing_dlinks = [
                str(item.get("fs_id"))
                for item in (files or [])
                if isinstance(item, dict) and not item.get("dlink") and item.get("fs_id")
            ]
            if missing_dlinks and all(metadata.get(k) for k in ("shareid", "uk", "sign", "timestamp")):
                try:
                    from urllib.parse import urlparse
                    share_host = urlparse(getattr(files, "share_url", "")).hostname or "www.terabox.com"
                    download_api = f"https://{share_host}/share/download"
                    params = {
                        "app_id": "250528",
                        "web": "1",
                        "channel": "dubox",
                        "clienttype": "0",
                        "jsToken": getattr(files, "js_token", ""),
                        "shareid": str(metadata["shareid"]),
                        "sign": str(metadata["sign"]),
                        "timestamp": str(metadata["timestamp"]),
                    }
                    form = {
                        "product": "share",
                        "nozip": "0",
                        "fid_list": "[" + ",".join(missing_dlinks) + "]",
                        "uk": str(metadata["uk"]),
                        "primaryid": str(metadata["shareid"]),
                    }
                    async with session.post(
                        download_api, params=params, data=form,
                        headers={"Referer": getattr(files, "share_url", ""), "Content-Type": "application/x-www-form-urlencoded"}
                    ) as dl_response:
                        dl_data = await dl_response.json(content_type=None)
                    if str(dl_data.get("errno", -1)) == "0":
                        returned = dl_data.get("list") or []
                        by_id = {str(row.get("fs_id")): row.get("dlink") for row in returned if isinstance(row, dict)}
                        common_dlink = dl_data.get("dlink")
                        for row in files:
                            if isinstance(row, dict):
                                row["dlink"] = by_id.get(str(row.get("fs_id"))) or common_dlink or row.get("dlink", "")
                    else:
                        logging.warning("TeraBox share/download returned errno %s", dl_data.get("errno"))
                except Exception as exc:
                    logging.warning("Could not obtain TeraBox download links: %s", exc)

            for item in files or []:
                # Ensure each item is a dict; skip otherwise

                if not isinstance(item, dict):
                    logging.warning(f"Skipping non-dict item in files: {type(item)}")

                    continue

                # Get direct link by following redirect

                dlink = item.get("dlink") or ""
                logging.info(f"Direct link: {dlink}")

                direct_link = None

                if dlink:
                    try:
                        async with request_with_retry(
                            session, "HEAD", dlink, allow_redirects=False
                        ) as response:
                            direct_link = response.headers.get("Location")

                    except Exception as e:
                        logging.error(f"Error getting direct link: {e}")

                results.append(
                    {
                        "filename": item.get("server_filename", "Unknown"),
                        "size": get_formatted_size(item.get("size", 0)),
                        "size_bytes": item.get("size", 0),
                        "link": dlink,
                        "direct_link": direct_link,
                        "thumbnail": (item.get("thumbs") or {}).get("url3", ""),
                        "fs_id": item.get("fs_id", ""),
                        "path": item.get("path", ""),
                        "is_directory": str(item.get("isdir", item.get("is_directory", "0"))).lower() in ("1", "true"),
                        "_resolver_debug": {
                            "share_metadata_fields": [k for k in ("shareid", "uk", "sign", "timestamp") if metadata.get(k)],
                            "metadata_response_keys": metadata.get("_response_keys", []),
                            "metadata_errno": metadata.get("_errno"),
                            "metadata_error": metadata.get("_errmsg"),
                            "missing_dlinks": len(missing_dlinks),
                            "has_dlink": bool(dlink),
                            "has_redirect": bool(direct_link),
                        },
                    }
                )

            return results

    except Exception as e:
        logging.error(f"Error in fetch_direct_links: {e}")

        return {"error": str(e), "errno": -1}


async def _gather_format_file_info(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Helper to run format_file_info concurrently for a list of file dicts.
    
    Args:
        files: List of file data dictionaries
        
    Returns:
        List[Dict[str, Any]]: List of formatted file information
    """
    tasks = [format_file_info(item) for item in files if isinstance(item, dict)]
    if not tasks:
        return []
    results = await asyncio.gather(*tasks)
    return results


async def _normalize_api2_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize items returned by fetch_direct_links to the /api response shape.
    
    Args:
        items: List of items from fetch_direct_links
        
    Returns:
        List[Dict[str, Any]]: Normalized list of file information
    """
    out = FileList()
    if hasattr(items, "fallback_no_cookie"):
        out.fallback_no_cookie = items.fallback_no_cookie
    if hasattr(items, "used_cookies"):
        out.used_cookies = items.used_cookies
    for item in items or []:
        try:
            if not isinstance(item, dict):
                continue
            filenamestr = item.get("filename") or item.get("server_filename", "Unknown")
            size_h = (
                item.get("size")
                if isinstance(item.get("size"), str)
                else get_formatted_size(item.get("size", 0))
            )
            size_b = item.get("size_bytes", item.get("size", 0))
            download = (
                item.get("direct_link")
                or item.get("download_link")
                or item.get("link")
                or item.get("dlink")
                or ""
            )
            thumbs: Dict[str, str] = {}
            thumb_single = item.get("thumbnail") or (item.get("thumbs") or {}).get("url3")
            if thumb_single:
                thumbs["original"] = thumb_single
            formatted = {
                "filename": filenamestr,
                "size": size_h,
                "size_bytes": size_b,
                "download_link": download,
                "is_directory": item.get("is_directory", False),
                "thumbnails": thumbs,
                "path": item.get("path", ""),
                "fs_id": item.get("fs_id", ""),
            }
            if item.get("direct_link"):
                formatted["direct_link"] = item["direct_link"]
            if item.get("_resolver_debug"):
                formatted["_resolver_debug"] = item["_resolver_debug"]
            out.append(formatted)
        except Exception:
            continue
    return out
