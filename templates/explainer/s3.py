# Adapted from sop_creater sop_pipeline/render_engine/s3.py
"""A small client for an S3-compatible bucket (Cloudflare R2), standard library only, for the render relay.

Every request goes through a pre-signed URL (AWS Signature V4, query-string form, only the Host header signed). The
same kind of link is handed to the far machine, which holds no keys: it can read or write exactly the objects it was
given links for, for a few hours.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class BucketError(RuntimeError):
    pass


def _quote(text, safe="-_.~"):
    return urllib.parse.quote(text, safe=safe)


def presign(method, host, path, access_key, secret_key, region, expires, *, now=None, scheme="https", service="s3"):
    """A pre-signed URL for `method` on `path` (already starting with '/') at `host`, valid `expires` seconds."""
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    query = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{access_key}/{scope}", "X-Amz-Date": stamp,
             "X-Amz-Expires": str(int(expires)), "X-Amz-SignedHeaders": "host"}
    canonical_query = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query.items()))
    canonical_path = _quote(path, safe="/-_.~")
    canonical = "\n".join([method, canonical_path, canonical_query, f"host:{host}", "", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret_key).encode()
    for part in (stamp[:8], region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{scheme}://{host}{canonical_path}?{canonical_query}&X-Amz-Signature={signature}"


def opener(proxy="system"):
    """urllib opener: "system" uses the *_proxy variables or the Windows proxy setting; "none" goes direct."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({})) if proxy == "none" else urllib.request.build_opener()


class Bucket:
    def __init__(self, endpoint, name, access_key_id, secret_access_key, region="auto", proxy="system", timeout=60):
        parts = urllib.parse.urlsplit(str(endpoint).rstrip("/"))
        self.scheme, self.host, self.name = parts.scheme or "https", parts.netloc, name
        self.access_key_id, self.secret_access_key, self.region = access_key_id, secret_access_key, region
        self.opener, self.timeout = opener(proxy), timeout

    def url(self, method, key, expires=900):
        return presign(method, self.host, f"/{self.name}/{key}", self.access_key_id, self.secret_access_key, self.region,
                       expires, scheme=self.scheme)

    def _open(self, method, key, data=None, length=None, timeout=None):
        request = urllib.request.Request(self.url(method, key), data=data, method=method)
        if length is not None:
            request.add_header("Content-Length", str(length))
        try:
            return self.opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            detail = error.read()[:300].decode("utf-8", "replace")
            raise BucketError(f"{method} {key}：HTTP {error.code} {detail}") from None
        except (urllib.error.URLError, OSError, ValueError) as error:   # ValueError: a malformed endpoint
            raise BucketError(f"{method} {key}：{getattr(error, 'reason', error)}") from None

    def head(self, key) -> bool:
        response = self._open("HEAD", key)
        if response is None:
            return False
        response.close()
        return True

    def get(self, key):
        """(bytes, headers with lower-case names) of the object, or None when it is not there."""
        response = self._open("GET", key)
        if response is None:
            return None
        with response:
            return response.read(), {k.lower(): v for k, v in response.headers.items()}

    def get_file(self, key, path, timeout=600):
        response = self._open("GET", key, timeout=timeout)
        if response is None:
            raise BucketError(f"桶里没有 {key}")
        with response, open(path, "wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)

    def put_bytes(self, key, data: bytes):
        self._open("PUT", key, data=data, length=len(data)).close()

    def put_file(self, key, path, timeout=1800):
        path = Path(path)
        with open(path, "rb") as data:
            self._open("PUT", key, data=data, length=path.stat().st_size, timeout=timeout).close()

    def delete(self, key):
        response = self._open("DELETE", key)
        if response is not None:
            response.close()
