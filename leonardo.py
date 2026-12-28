"""One paid generation per image at most. Only fixed failure codes cross this boundary."""
import base64
import io
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ReadTimeoutError
from PIL import Image

ENDPOINT = "https://cloud.leonardo.ai/api/rest/v2/generationssync"
MAX_INPUT = 25_000_000
MAX_PIXELS = 10_000_000
MAX_RESULT = 48_000_000  # 10 MP, 8-bit RGBA + PNG overhead


class Failure(Exception):
    pass


class Cancelled(Exception):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _error(status, errors):
    # Hasura may return HTTP 200 with errors alongside a partial result.
    statuses = {str(status)}
    details = []
    for item in errors if isinstance(errors, list) else [errors]:
        if isinstance(item, dict):
            ext = item.get("extensions") or {}
            if isinstance(ext, dict):
                statuses.add(str(ext.get("statusCode")))
                details.append(str(ext.get("code", "")))
            details.append(str(item.get("message", "")))
        elif isinstance(item, str):
            details.append(item)
    msg = " ".join(details).lower().replace("_", " ").replace("-", " ")
    if "429" in statuses or any(s in msg for s in ("rate limit", "too many requests", "throttl")):
        return "rate"
    if "402" in statuses or any(s in msg for s in ("balance", "credit", "payment required", "insufficient funds", "not enough tokens", "insufficient tokens", "not enough api tokens", "insufficient api tokens")):
        return "funds"
    if statuses & {"401", "403"} or any(s in msg for s in ("api key", "unauthor", "forbidden", "authentication", "invalid token", "invalid jwt")):
        return "auth"
    if statuses & {"408", "504"} or "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "413" in statuses or "too large" in msg:
        return "limit"
    return "api"


def _result(response):
    try:
        doc = response.json()
    except ValueError:
        doc = None
    errors = doc.get("errors") if isinstance(doc, dict) else None
    if response.status_code != 200 or errors:
        raise Failure(_error(response.status_code, errors))
    gen = doc.get("generateSync") if isinstance(doc, dict) else None
    if not isinstance(gen, dict):
        raise Failure("invalid")
    if gen.get("errors"):
        raise Failure(_error(200, gen["errors"]))
    results = gen.get("results")
    if not results:
        raise Failure("empty")
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        raise Failure("invalid")
    item = results[0]
    if item.get("contentType") not in (None, "image/png"):
        raise Failure("image")
    return item


def _download(session, item, cancel):
    # Output via temporary URL avoids the ~7.45 MB inline output limit.
    url = item.get("url")
    if not isinstance(url, str) or not url:
        raise Failure("empty")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443)
            or "\\" in parts.netloc or not host.endswith((".leonardo.ai", ".amazonaws.com", ".cloudfront.net"))):
        raise Failure("invalid")
    check_cancel(cancel)
    # Never put the Bearer token in session headers or send it to the result host.
    with session.get(url, stream=True, timeout=(10, 35), allow_redirects=False) as response:
        if response.status_code != 200:
            raise Failure("download")
        buf = io.BytesIO()
        for chunk in response.iter_content(65536):
            check_cancel(cancel)
            if buf.tell() + len(chunk) > MAX_RESULT:
                raise Failure("limit")
            buf.write(chunk)
        return buf


def _decode(buf, size):
    try:
        # Pillow verify() stops at IEND without validating its CRC.
        buf.seek(-12, io.SEEK_END)
        if buf.read() != bytes.fromhex("0000000049454e44ae426082"):
            raise Failure("image")
        buf.seek(0)
        with Image.open(buf, formats=["PNG"]) as png:
            if png.size != size:
                raise Failure("size")
            if png.is_animated or not png.has_transparency_data:
                raise Failure("image")
            png.verify()
        buf.seek(0)
        with Image.open(buf, formats=["PNG"]) as png:
            result = png.convert("RGBA")
        lo, hi = result.getchannel("A").getextrema()
        if lo == hi or hi < 128 or lo >= 248:
            raise Failure("incomplete")
        result.info.clear()
        return result
    except Failure:
        raise
    except Exception:
        raise Failure("image") from None


def cutout(img, key, cancel):
    check_cancel(cancel)
    if not key:
        raise Failure("missing")
    if not key.isascii() or not key.isprintable() or " " in key:
        raise Failure("auth")
    if img.width * img.height > MAX_PIXELS:
        raise Failure("pixels")
    source = img.convert("RGBA")
    if source.getchannel("A").getextrema() == (255, 255):
        source = source.convert("RGB")
    source.info.clear()  # Do not upload EXIF, filenames or other metadata.
    buf = io.BytesIO()
    source.save(buf, "PNG")
    if buf.tell() > MAX_INPUT:
        raise Failure("bytes")
    ref = {"type": "BASE64", "data": base64.b64encode(buf.getbuffer()).decode("ascii")}
    payload = {"model": "remove-bg", "ephemeral": True, "public": False,
               "parameters": {"size": "full", "format": "png", "channels": "rgba",
                              "guidances": {"image_reference": [{"image": ref}]}}}
    try:
        with requests.Session() as session:
            session.trust_env = False  # no .netrc credentials
            headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
            # Prepare before the last cancellation check, including JSON serialization.
            request = session.prepare_request(requests.Request("POST", ENDPOINT, headers=headers, json=payload))
            check_cancel(cancel)
            with session.send(request, timeout=(10, 35), allow_redirects=False) as response:
                check_cancel(cancel)
                item = _result(response)
            return _decode(_download(session, item, cancel), img.size)
    except requests.Timeout:
        raise Failure("timeout") from None
    except requests.RequestException as exc:
        # During a body read requests wraps urllib3 read timeouts as ConnectionError.
        if isinstance(exc.__context__, ReadTimeoutError) or any(isinstance(a, ReadTimeoutError) for a in exc.args):
            raise Failure("timeout") from None
        raise Failure("network") from None

