"""TeraBox API Gateway - Main Flask Application.

This module defines the Flask application and all API route handlers.
Flask 3.x is used for native async route support.
Business logic has been separated into dedicated modules:
- config.py: Configuration and constants
- utils.py: Utility functions
- terabox_client.py: TeraBox API client logic
"""

from flask import Flask, request, jsonify, Response, send_from_directory, redirect
from datetime import datetime, timezone
import logging
import asyncio
import time

# Import from our modules
from .config import (
    headers,
    load_cookies,
    PROXY_BASE_URL,
    PROXY_MODE_RESOLVE,
    PROXY_MODE_PAGE,
    PROXY_MODE_API,
    PROXY_MODE_STREAM,
    PROXY_MODE_SEGMENT,
    PROXY_MODE_THUMBNAIL,
    PROXY_MODE_LOOKUP,
    PROXY_MODE_HEALTH,
)
from .utils import is_valid_share_url, _proxy_request
from .terabox_client import (
    fetch_download_link,
    fetch_direct_links,
    _normalize_api2_items,
)
from .rate_limiter import rate_limit
from . import cache



def format_response_time(seconds: float) -> str:
    """Format response time with appropriate unit (s or m).
    
    Args:
        seconds: Time in seconds
        
    Returns:
        Formatted string with 's' or 'm' suffix
    """
    if seconds >= 60:
        minutes = round(seconds / 60, 2)
        return f"{minutes}m"
    else:
        return f"{round(seconds, 3)}s"


def create_app() -> Flask:
    """Create and configure the Flask application.

    This factory keeps a top-level `app` available for Vercel (module import)
    while allowing local development with `python api.py`.
    """

    app = Flask(__name__, static_folder="swagger", static_url_path="/swagger")
    return app


# Create module-level `app` so Vercel/Gunicorn can import it: `from api import app`
app = create_app()


# Basic CORS for browser clients (no extra dependency)
@app.after_request
def add_cors_headers(resp: Response) -> Response:
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp




# =============== API ROUTES ===============





@app.route("/health")
def health():
    """Health check endpoint"""
    return jsonify({"status": "healthy", "timestamp": datetime.now(timezone.utc).isoformat()})







@app.route("/")
def index():
    """Serve the user-facing downloader application."""
    return redirect("/player", code=302)


@app.route("/api", methods=["GET"])
@rate_limit
async def api():
    """Unified API endpoint - handles file information and proxy modes."""
    try:
        start_time = time.time()
        mode = request.args.get("mode")
        url = request.args.get("url")
        
        # ===== PROXY MODE LOGIC =====
        if mode:
            # Validate mode parameter
            valid_modes = [
                PROXY_MODE_RESOLVE,
                PROXY_MODE_PAGE,
                PROXY_MODE_API,
                PROXY_MODE_STREAM,
                PROXY_MODE_SEGMENT,
                PROXY_MODE_THUMBNAIL,
                PROXY_MODE_LOOKUP,
                PROXY_MODE_HEALTH,
            ]
            
            if mode not in valid_modes:
                return jsonify({
                    "error": "Invalid mode",
                    "allowed": valid_modes,
                    "provided": mode
                }), 400
            
            # Resolve and health are handled locally on Vercel. These routes
            # must not depend on the retired Cloudflare Worker.
            if mode == PROXY_MODE_HEALTH:
                return jsonify({
                    "status": "healthy",
                    "resolver": "vercel-direct",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

            if mode == PROXY_MODE_RESOLVE:
                surl = request.args.get("surl", "").strip()
                if not surl:
                    return jsonify({"error": "Missing required parameter: surl"}), 400
                share_url = f"https://www.terabox.com/s/{surl}"
                password = request.args.get("pwd", "")
                files = await fetch_download_link(share_url, password)
                if isinstance(files, dict) and "error" in files:
                    code = 400 if files.get("requires_password") else 502
                    return jsonify(files), code
                return jsonify({
                    "source": "live",
                    "upstream": {"errno": 0, "list": files},
                    "total_files": len(files),
                    "resolver": "vercel-direct",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

            # Remaining legacy proxy modes are not available in the Vercel-only
            # deployment. Return an explicit response instead of calling a dead Worker.
            return jsonify({
                "error": "This proxy mode is not implemented on Vercel",
                "mode": mode,
                "supported_modes": ["resolve", "health"],
            }), 501
            
            # Add all query parameters except 'mode' to the proxy request
            for key, value in request.args.items():
                if key != "mode":
                    params[key] = value
            
            # Validate required parameters based on mode
            if mode == PROXY_MODE_RESOLVE:
                if "surl" not in params:
                    return jsonify({"error": "Missing required parameter: surl"}), 400
            elif mode == PROXY_MODE_LOOKUP:
                if "surl" not in params and "fid" not in params:
                    return jsonify({"error": "Missing required parameter: surl or fid"}), 400
            elif mode == PROXY_MODE_PAGE:
                if "surl" not in params:
                    return jsonify({"error": "Missing required parameter: surl"}), 400
            elif mode == PROXY_MODE_API:
                if "jsToken" not in params or "shorturl" not in params:
                    return jsonify({"error": "Missing required parameters: jsToken and shorturl"}), 400
            elif mode == PROXY_MODE_STREAM:
                if "surl" not in params:
                    return jsonify({"error": "Missing required parameter: surl"}), 400
            elif mode == PROXY_MODE_SEGMENT:
                if "url" not in params:
                    return jsonify({"error": "Missing required parameter: url"}), 400
            elif mode == PROXY_MODE_THUMBNAIL:
                if "fid" not in params:
                    return jsonify({"error": "Missing required parameter: fid"}), 400
            elif mode == PROXY_MODE_HEALTH:
                pass
            
            # Forward cookies from client request if present
            cookies = {}
            if "Cookie" in request.headers:
                # Parse cookie header
                cookie_header = request.headers.get("Cookie")
                for cookie in cookie_header.split(";"):
                    cookie = cookie.strip()
                    if "=" in cookie:
                        key, value = cookie.split("=", 1)
                        cookies[key.strip()] = value.strip()
            
            # If no cookies from client, try loading from config
            if not cookies:
                cookies = load_cookies()
            
            # Extract client headers to forward
            req_headers = {}
            for k, v in request.headers.items():
                if k.lower() in ["x-admin-key", "authorization"]:
                    req_headers[k] = v
            
            # Make proxy request
            result = await _proxy_request(PROXY_BASE_URL, params, cookies, req_headers=req_headers)
            
            if "error" in result:
                return jsonify(result), result.get("status_code", 500)
            
            # Return response with appropriate content type, filtering out transport/encoding headers
            excluded_headers = {
                "transfer-encoding",
                "content-encoding",
                "content-length",
                "connection",
                "keep-alive",
                "host",
            }
            response_headers = {
                k: v for k, v in result["headers"].items()
                if k.lower() not in excluded_headers
            }
            return Response(
                result["content"],
                status=result["status"],
                headers=response_headers,
                content_type=result["content_type"]
            )
        
        # ===== LEGACY FILE LISTING MODE =====
        if not url:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Missing required parameter: url or mode",
                        "examples": {
                            "file_listing": "/api?url=https://teraboxshare.com/s/...",
                            "proxy_resolve": "/api?mode=resolve&surl=abc123",
                            "proxy_stream": "/api?mode=stream&surl=abc123"
                        }
                    }
                ),
                400,
            )
        
        if not is_valid_share_url(url):
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Invalid TeraBox share URL",
                        "example": "/api?url=https://teraboxshare.com/s/XXXXXXXX",
                    }
                ),
                400,
            )

        password = request.args.get("pwd", "")
        logging.info(f"API request for URL: {url}")

        resolve = request.args.get("resolve", "0") in ("1", "true", "True")

        # Check cache first
        refresh = request.args.get("refresh", "").lower() in ("1", "true")
        cached = None if refresh else cache.get(url, password)
        if cached is not None:
            if resolve:
                resolved_data = await fetch_direct_links(url, password, files=cached)
                if isinstance(resolved_data, dict) and "error" in resolved_data:
                    status_code = 400 if resolved_data.get("requires_password") else 500
                    return (
                        jsonify(
                            {
                                "status": "error",
                                "url": url,
                                "error": resolved_data["error"],
                                "errno": resolved_data.get("errno"),
                                "message": resolved_data.get("message", ""),
                                "requires_password": resolved_data.get("requires_password", False),
                            }
                        ),
                        status_code,
                    )
                formatted_files = await _normalize_api2_items(resolved_data)
            else:
                formatted_files = await _normalize_api2_items(cached)
            
            response_time = format_response_time(time.time() - start_time)
            resp_dict = {
                "status": "success",
                "url": url,
                "files": formatted_files,
                "total_files": len(formatted_files),
                "response_time": response_time,
                "cached": True,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "used_cookies": getattr(formatted_files, "used_cookies", False),
            }
            if getattr(formatted_files, "fallback_no_cookie", False):
                resp_dict["fallback_no_cookie"] = True
                resp_dict["warning"] = "Cookies were rate-limited or invalid. Resolved anonymously without cookies. Download links may be missing."
            return jsonify(resp_dict)

        link_data = await fetch_download_link(url, password)

        # Check if error occurred
        if isinstance(link_data, dict) and "error" in link_data:
            status_code = 400 if link_data.get("requires_password") else 500
            return (
                jsonify(
                    {
                        "status": "error",
                        "url": url,
                        "error": link_data["error"],
                        "errno": link_data.get("errno"),
                        "message": link_data.get("message", ""),
                        "requires_password": link_data.get("requires_password", False),
                    }
                ),
                status_code,
            )

        # Format file information
        if link_data:
            cache.put(url, link_data, password)
            if resolve:
                resolved_data = await fetch_direct_links(url, password, files=link_data)
                if isinstance(resolved_data, dict) and "error" in resolved_data:
                    status_code = 400 if resolved_data.get("requires_password") else 500
                    return (
                        jsonify(
                            {
                                "status": "error",
                                "url": url,
                                "error": resolved_data["error"],
                                "errno": resolved_data.get("errno"),
                                "message": resolved_data.get("message", ""),
                                "requires_password": resolved_data.get("requires_password", False),
                            }
                        ),
                        status_code,
                    )
                formatted_files = await _normalize_api2_items(resolved_data)
            else:
                formatted_files = await _normalize_api2_items(link_data)
            response_time = format_response_time(time.time() - start_time)

            resp_dict = {
                "status": "success",
                "url": url,
                "files": formatted_files,
                "total_files": len(formatted_files),
                "response_time": response_time,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "used_cookies": getattr(formatted_files, "used_cookies", False),
            }
            if getattr(formatted_files, "fallback_no_cookie", False):
                resp_dict["fallback_no_cookie"] = True
                resp_dict["warning"] = "Cookies were rate-limited or invalid. Resolved anonymously without cookies. Download links may be missing."

            return jsonify(resp_dict)
        else:
            return (
                jsonify({"status": "error", "message": "No files found", "url": url}),
                404,
            )

    except Exception as e:
        logging.error(f"API error: {e}", exc_info=True)
        return (
            jsonify(
                {"status": "error", "message": str(e), "params": dict(request.args)} 
            ),
            500,
        )


@app.route("/admin/<path:subpath>", methods=["GET"])
@rate_limit
async def admin_proxy(subpath):
    """Proxy admin requests to the upstream worker."""
    try:
        base_url = PROXY_BASE_URL.rstrip("/")
        upstream_url = f"{base_url}/admin/{subpath}"
        
        # Forward query parameters
        params = dict(request.args)
        
        # Forward cookies
        cookies = {}
        if "Cookie" in request.headers:
            cookie_header = request.headers.get("Cookie")
            for cookie in cookie_header.split(";"):
                cookie = cookie.strip()
                if "=" in cookie:
                    key, value = cookie.split("=", 1)
                    cookies[key.strip()] = value.strip()
        if not cookies:
            cookies = load_cookies()
            
        # Extract forwardable headers
        req_headers = {}
        for k, v in request.headers.items():
            if k.lower() in ["x-admin-key", "authorization"]:
                req_headers[k] = v
                
        # Make proxy request
        result = await _proxy_request(upstream_url, params, cookies, req_headers=req_headers)
        
        if "error" in result:
            return jsonify(result), result.get("status_code", 500)
            
        excluded_headers = {
            "transfer-encoding",
            "content-encoding",
            "content-length",
            "connection",
            "keep-alive",
            "host",
        }
        response_headers = {
            k: v for k, v in result["headers"].items()
            if k.lower() not in excluded_headers
        }
        return Response(
            result["content"],
            status=result["status"],
            headers=response_headers,
            content_type=result["content_type"]
        )
    except Exception as e:
        logging.error(f"Admin proxy error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500




@app.route("/player", methods=["GET"])
def player_page():
    return Response("<!doctype html><html lang=\"id\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><meta name=\"theme-color\" content=\"#0b1017\"><title>Ryuzee TeraBox Player</title><style>\n*{box-sizing:border-box}body{margin:0;background:#0b1017;color:#edf3fa;font:15px system-ui,sans-serif}.wrap{max-width:900px;margin:auto;padding:20px}.brand{font-size:23px;font-weight:800}.sub{color:#9eafc2}.card{background:#131d29;border:1px solid #26384b;border-radius:16px;padding:16px;margin:15px 0}input,button,select{font:inherit;border-radius:10px;padding:12px;border:1px solid #354b63;background:#0c1520;color:#fff}input{width:100%;margin:6px 0}button{cursor:pointer;background:#1769d2;border:0;font-weight:700}.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1;min-width:120px}video{width:100%;max-height:65vh;background:#000;border-radius:12px}.item{width:100%;display:flex;justify-content:space-between;text-align:left;gap:12px;margin:7px 0;background:#1a2939;border:1px solid #30465e}.item.active{border-color:#5aa7ff}.muted{color:#9eafc2}.hidden{display:none}.badge{color:#9ccaff;font-size:12px}.error{color:#ff9b9b}</style></head><body><main class=\"wrap\"><div class=\"brand\">Ryuzee <span class=\"badge\">TERABOX</span></div><p class=\"sub\">Downloader dan pemutar video langsung.</p>\n<section class=\"card\"><label for=\"share\">Tautan berbagi TeraBox atau SURL</label><input id=\"share\" placeholder=\"Tempel link TeraBox di sini\"><div class=\"row\"><input id=\"pwd\" placeholder=\"Password link (jika ada)\"><button id=\"load\">Muat video</button></div><p id=\"status\" class=\"muted\">Masukkan link untuk melihat isi folder.</p></section>\n<section id=\"playerPanel\" class=\"card hidden\"><video id=\"video\" controls playsinline preload=\"metadata\"></video><h3 id=\"title\">Pilih video</h3><div class=\"row\"><select id=\"quality\" aria-label=\"Kualitas video\"><option value=\"\">Sumber asli</option></select><button id=\"download\">Unduh video</button></div><p class=\"muted\">Streaming memakai sumber asli. Pilihan HD/SD hanya tersedia jika folder menyediakan varian kualitas terpisah.</p></section>\n<section class=\"card\"><h3>Daftar video <span id=\"count\" class=\"badge\"></span></h3><div id=\"list\" class=\"muted\">Belum ada daftar video.</div></section></main>\n<script>\nconst el=id=>document.getElementById(id);let surl=\"\",password=\"\",files=[],selected=null;\nfunction parseSurl(value){value=value.trim();try{if(value.includes(\"://\")){const u=new URL(value);const q=u.searchParams.get(\"surl\");if(q)return q;const parts=u.pathname.split(\"/\").filter(Boolean);const k=parts.indexOf(\"s\");if(k>=0&&parts[k+1])return parts[k+1];} }catch(e){}return value.replace(/[^A-Za-z0-9_-]/g,\"\");}\nfunction ext(name){const p=name.toLowerCase().split(\".\");return p.length>1?p.pop():\"\";}\nfunction isVideo(f){return [\"mp4\",\"m4v\",\"mov\",\"webm\",\"mkv\",\"avi\",\"3gp\",\"ts\"].includes(ext(f.filename||\"\"));}\nfunction quality(name){const n=name.toLowerCase();for(const q of [\"2160p\",\"1440p\",\"1080p\",\"720p\",\"480p\",\"360p\",\"hd\",\"sd\"])if(n.includes(q))return q.toUpperCase();return \"\";}\nfunction baseName(name){let n=name.toLowerCase();for(const q of [\"2160p\",\"1440p\",\"1080p\",\"720p\",\"480p\",\"360p\",\"hd\",\"sd\"])n=n.split(q).join(\"\");return n.substring(0,n.lastIndexOf(\".\"));}\nfunction endpoint(file,inline){return \"/download?surl=\"+encodeURIComponent(surl)+\"&fs_id=\"+encodeURIComponent(file.fs_id)+(password?\"&pwd=\"+encodeURIComponent(password):\"\")+(inline?\"&inline=1\":\"\");}\nfunction choose(file){selected=file;el(\"title\").textContent=file.filename;el(\"video\").src=endpoint(file,true);el(\"download\").onclick=()=>{location.href=endpoint(file,false)};document.querySelectorAll(\".item\").forEach(b=>b.classList.toggle(\"active\",b.dataset.id===String(file.fs_id)));const variants=files.filter(x=>baseName(x.filename)===baseName(file.filename)&&quality(x.filename));const q=el(\"quality\");q.innerHTML=\"\";if(variants.length>1&&new Set(variants.map(x=>quality(x.filename))).size>1){variants.sort((x,y)=>quality(y.filename).localeCompare(quality(x.filename)));variants.forEach(x=>{const o=document.createElement(\"option\");o.value=x.fs_id;o.textContent=quality(x.filename);o.selected=String(x.fs_id)===String(file.fs_id);q.append(o)});q.onchange=()=>choose(variants.find(x=>String(x.fs_id)===q.value));}else{const o=document.createElement(\"option\");o.value=file.fs_id;o.textContent=\"Sumber asli\";q.append(o);q.onchange=null;}}\nel(\"load\").onclick=async()=>{surl=parseSurl(el(\"share\").value);password=el(\"pwd\").value.trim();if(!surl){el(\"status\").textContent=\"Link atau SURL tidak valid.\";return;}el(\"status\").textContent=\"Mengambil daftar file…\";el(\"list\").textContent=\"Memuat…\";el(\"playerPanel\").classList.add(\"hidden\");try{const url=\"/api?url=\"+encodeURIComponent(\"https://www.terabox.com/s/\"+surl)+(password?\"&pwd=\"+encodeURIComponent(password):\"\");const response=await fetch(url);const data=await response.json();if(!response.ok||data.status!==\"success\")throw new Error(data.message||data.error||\"Gagal membaca link\");files=(data.files||[]).filter(isVideo);el(\"count\").textContent=files.length+\" video\";el(\"list\").innerHTML=\"\";if(!files.length){el(\"list\").textContent=\"Tidak ditemukan file video.\";el(\"status\").textContent=\"Folder terbaca, tetapi tidak ada video.\";return;}files.forEach(file=>{const button=document.createElement(\"button\");button.className=\"item\";button.dataset.id=file.fs_id;const name=document.createElement(\"span\");name.textContent=file.filename;const size=document.createElement(\"span\");size.className=\"badge\";size.textContent=file.size||\"\";button.append(name,size);button.onclick=()=>choose(file);el(\"list\").append(button);});el(\"playerPanel\").classList.remove(\"hidden\");el(\"status\").textContent=\"Berhasil memuat \"+files.length+\" video.\";choose(files[0]);}catch(error){el(\"status\").textContent=error.message;el(\"list\").textContent=\"Gagal memuat daftar video.\";}}\nconst params=new URLSearchParams(location.search);if(params.get(\"surl\")){el(\"share\").value=params.get(\"surl\");el(\"pwd\").value=params.get(\"pwd\")||\"\";el(\"load\").click();}\n</script></body></html>", mimetype="text/html")


@app.route("/download", methods=["GET"])
@rate_limit
def download_file():
    """Proxy a TeraBox file using the server-side session; preserve byte ranges."""
    import json
    import re
    from urllib.parse import urlparse
    from curl_cffi import requests as curl_requests

    surl = (request.args.get("surl") or "").strip()
    fs_id = (request.args.get("fs_id") or "").strip()
    password = request.args.get("pwd", "")
    if not surl or not fs_id:
        return jsonify({"status": "error", "error": "Required parameters: surl and fs_id"}), 400
    if len(surl) > 160 or not surl.replace("-", "").replace("_", "").isalnum():
        return jsonify({"status": "error", "error": "Invalid share ID"}), 400
    if not fs_id.isdigit():
        return jsonify({"status": "error", "error": "Invalid fs_id"}), 400

    share_url = f"https://www.terabox.com/s/{surl}"
    try:
        files = asyncio.run(fetch_download_link(share_url, password))
        if isinstance(files, dict) and files.get("error"):
            return jsonify({"status": "error", "error": files.get("error"),
                            "errno": files.get("errno")}), 502
        selected = next((row for row in files if isinstance(row, dict)
                         and str(row.get("fs_id")) == fs_id), None)
        if not selected:
            return jsonify({"status": "error", "error": "File not found in shared folder"}), 404

        dlink = selected.get("dlink") or ""
        parsed = urlparse(dlink)
        host = (parsed.hostname or "").lower()
        allowed_hosts = ("terabox.com", "1024terabox.com", "1024tera.com")
        if parsed.scheme != "https" or not any(host == d or host.endswith("." + d) for d in allowed_hosts):
            return jsonify({"status": "error", "error": "Invalid TeraBox download host"}), 502

        cookies = load_cookies()
        upstream_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": share_url,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        client_range = request.headers.get("Range")
        if client_range:
            upstream_headers["Range"] = client_range

        session = curl_requests.Session(impersonate="chrome124", timeout=30)
        upstream = session.get(dlink, headers=upstream_headers, cookies=cookies,
                               allow_redirects=True, stream=True)
        final_host = (urlparse(str(upstream.url)).hostname or "").lower()
        if not any(final_host == d or final_host.endswith("." + d) for d in allowed_hosts):
            upstream.close()
            session.close()
            return jsonify({"status": "error", "error": "Unexpected upstream redirect host"}), 502

        status = upstream.status_code
        content_type = upstream.headers.get("Content-Type", "application/octet-stream")
        if status >= 400 or "application/json" in content_type.lower():
            sample = next(upstream.iter_content(chunk_size=2048), b"")
            upstream.close()
            session.close()
            try:
                payload = json.loads(sample.decode("utf-8", errors="ignore"))
                code = payload.get("error_code") or payload.get("errno")
                message = payload.get("error_msg") or payload.get("errmsg") or "TeraBox rejected the download request"
            except Exception:
                code, message = status, "TeraBox CDN returned an error response"
            logging.warning("TeraBox CDN rejected download: code=%s", code)
            return jsonify({"status": "error", "error": message, "upstream_code": code}), 502

        def stream_body():
            try:
                for chunk in upstream.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()
                session.close()

        response = Response(stream_body(), status=status, content_type=content_type,
                            direct_passthrough=True)
        for header in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            value = upstream.headers.get(header)
            if value:
                response.headers[header] = value
        response.headers["Accept-Ranges"] = "bytes"
        filename = selected.get("server_filename") or selected.get("filename") or f"{fs_id}.bin"
        disposition = "inline" if request.args.get("inline", "").lower() in ("1", "true", "yes") else "attachment"
        response.headers["Content-Disposition"] = disposition + "; filename*=UTF-8''" + __import__("urllib.parse", fromlist=["quote"]).quote(filename)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    except Exception as exc:
        logging.exception("TeraBox proxied download failed")
        return jsonify({"status": "error", "error": type(exc).__name__}), 502


@app.route("/swagger.json", methods=["GET"])
def swagger_spec():
    """Serve the OpenAPI 3.0.0 JSON specification."""
    import os
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return send_from_directory(os.path.join(base_dir, "swagger"), "swagger.json")



@app.route("/docs", methods=["GET"])
def swagger_ui():
    """Serve the Swagger UI documentation playground."""
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="utf-8" />
      <meta name="viewport" content="width=device-width, initial-scale=1" />
      <title>TeraBox Gateway API - Swagger UI</title>
      <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css" />
      <link rel="icon" type="image/png" href="https://unpkg.com/swagger-ui-dist@5/favicon-32x32.png" sizes="32x32" />
      <style>
        html { box-sizing: border-box; overflow: -margin-y; }
        *, *:before, *:after { box-sizing: inherit; }
        body { margin: 0; background: #fafafa; }
        .swagger-ui .topbar { display: none; }
      </style>
    </head>
    <body>
      <div id="swagger-ui"></div>
      <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js" charset="UTF-8"></script>
      <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-standalone-preset.js" charset="UTF-8"></script>
      <script>
        window.onload = () => {
          window.ui = SwaggerUIBundle({
            url: '/swagger.json',
            dom_id: '#swagger-ui',
            presets: [
              SwaggerUIBundle.presets.apis,
              SwaggerUIBundle.SwaggerUIStandalonePreset
            ],
            layout: "BaseLayout",
            deepLinking: true,
            showExtensions: true,
            showCommonExtensions: true
          });
        };
      </script>
    </body>
    </html>
    """



if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)