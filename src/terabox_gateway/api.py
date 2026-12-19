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
    """API information endpoint"""
    return jsonify(
        {
            "name": "TeraBox API",
            "version": "2.0",
            "status": "operational",
            "endpoints": {
                "/": "API information",
                "/docs": "Interactive Swagger UI documentation (API playground)",
                "/swagger.json": "OpenAPI 3.0.0 specification (JSON)",
                "/api": "Unified endpoint - file listing with direct download links, and proxy modes",
                "/health": "Health check",
            },
            "contact": "@Saahiyo",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )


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
    return Response("<!doctype html><html lang='id'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>TeraBox Player</title><style>body{background:#0b1017;color:#eee;font:16px system-ui;max-width:850px;margin:auto;padding:20px}input,button,select{padding:12px;margin:5px;border-radius:9px;background:#182433;color:white;border:1px solid #456}video{width:100%;background:#000}.item{display:block;width:100%;text-align:left;margin:8px 0;padding:14px}</style><h2>TeraBox Video Player</h2><input id='share' style='width:95%' placeholder='Tempel link TeraBox atau SURL'><input id='pwd' placeholder='Password jika ada'><button id='load'>Muat video</button><p id='status'></p><div id='box' hidden><video id='v' controls playsinline></video><h3 id='title'></h3><select id='quality'></select><button id='dl'>Unduh video</button></div><h3>Daftar video</h3><div id='list'></div><script>let s='',p='',files=[],cur=null;const $=x=>document.getElementById(x);function id(x){let m=x.match(/[?&]surl=([^&#]+)/)||x.match(/\\/s\\/([\\w-]+)/);return m?decodeURIComponent(m[1]):x.trim().replace(/[^\\w-]/g,'')}function url(f,inline){return '/download?surl='+encodeURIComponent(s)+'&fs_id='+f.fs_id+(p?'&pwd='+encodeURIComponent(p):'')+(inline?'&inline=1':'')}function pick(f){cur=f;$('title').textContent=f.filename;$('v').src=url(f,true);$('dl').onclick=()=>location.href=url(f,false);let q=$('quality');q.innerHTML='';let variants=files.filter(x=>x.filename.replace(/(2160p|1440p|1080p|720p|480p|360p|hd|sd)/ig,'').replace(/\\.[^.]+$/,'').toLowerCase()===f.filename.replace(/(2160p|1440p|1080p|720p|480p|360p|hd|sd)/ig,'').replace(/\\.[^.]+$/,'').toLowerCase());variants.forEach(x=>{let o=document.createElement('option');o.value=x.fs_id;o.textContent=(x.filename.match(/(2160p|1440p|1080p|720p|480p|360p|HD|SD)/i)||['Sumber asli'])[0];o.selected=x.fs_id===f.fs_id;q.append(o)});q.onchange=()=>pick(variants.find(x=>String(x.fs_id)===q.value))} $('load').onclick=async()=>{s=id($('share').value);p=$('pwd').value; $('status').textContent='Memuat…';try{let r=await fetch('/api?url='+encodeURIComponent('https://www.terabox.com/s/'+s)+(p?'&pwd='+encodeURIComponent(p):''));let d=await r.json();if(!r.ok||d.status!=='success')throw Error(d.message||d.error||'Gagal');files=d.files.filter(x=>!x.is_directory&&/\\.(mp4|m4v|mov|webm|mkv|avi|3gp|ts)$/i.test(x.filename));$('list').innerHTML='';files.forEach(f=>{let b=document.createElement('button');b.className='item';b.textContent=f.filename+' · '+(f.size||'');b.onclick=()=>pick(f);$('list').append(b)});$('box').hidden=!files.length;$('status').textContent=files.length+' video ditemukan';if(files.length)pick(files[0])}catch(e){$('status').textContent=e.message}};</script></html>", mimetype="text/html")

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