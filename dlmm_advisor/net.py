from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from . import __version__

log = logging.getLogger(__name__)


class HostNotAllowed(RuntimeError):
    pass


class ApiError(RuntimeError):
    pass


class RateLimited(ApiError):
    """The host answered 429 (or is in our own penalty box). We never retry these."""


# Jupiter's chart feed sits behind a CDN that expects a browser-like agent (zenobot does the same)
BROWSER_UA = "Mozilla/5.0 (compatible; dlmm-advisor)"


class SourceAddressAdapter(HTTPAdapter):
    """Binds outgoing sockets to an IPv6 source address. Binding "::" makes every IPv4 attempt fail
    locally, so the connection can only go out over IPv6: the server's IPv6 address, not the IPv4
    address that zenobot's Docker container uses."""

    def __init__(self, source: str = "::", **kw):
        self._src = (source, 0)
        super().__init__(**kw)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["source_address"] = self._src
        super().init_poolmanager(*args, **kwargs)


class Http:
    """Outbound-only, deliberately polite HTTP client.

    * Only talks to an explicit allowlist of HTTPS hosts.
    * Per-host budget in requests per MINUTE (shared server IP: keep the alert bot's quota safe).
    * HTTP 429 is never retried: the host goes into a penalty box for `penalty_s[host]` seconds
      and callers fall back to another source.
    * Small TTL cache to avoid repeating calls.
    """

    def __init__(self, allowed_hosts: set[str], rpm: dict[str, float] | None = None, default_rpm: float = 30,
                 penalty_s: dict[str, float] | None = None, timeout: float = 20.0,
                 extra_headers: dict[str, dict[str, str]] | None = None,
                 ipv6_hosts: dict[str, str] | None = None):
        self.allowed = set(allowed_hosts)
        self.rpm = rpm or {}
        self.default_rpm = default_rpm
        self.penalty_s = penalty_s or {}
        self.timeout = timeout
        self.extra_headers = extra_headers or {}
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": f"dlmm-advisor/{__version__}", "Accept": "application/json"})
        self._next: dict[str, float] = {}
        self._blocked: dict[str, float] = {}
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        self.stats: dict[str, int] = {}
        # host -> True (working over IPv6) / False (fell back to IPv4) / None (not tried yet)
        self.ipv6: dict[str, bool | None] = {}
        for host, src in (ipv6_hosts or {}).items():
            self.s.mount(f"https://{host}/", SourceAddressAdapter(src or "::"))
            self.ipv6[host] = None

    def _ipv6_fallback(self, host: str, err: Exception) -> bool:
        """IPv6 did not work for this host: switch it to the normal (IPv4) path once."""
        if self.ipv6.get(host) is None:
            self.ipv6[host] = False
            self.s.mount(f"https://{host}/", HTTPAdapter())
            log.info("%s has no IPv6 route (%s): using IPv4, budget-limited to protect zenobot",
                     host, type(err).__name__)
            return True
        return False

    def _check(self, url: str) -> str:
        p = urlparse(url)
        if p.scheme != "https" or p.hostname not in self.allowed:
            raise HostNotAllowed(f"refusing to contact {p.scheme}://{p.hostname}")
        return p.hostname

    def blocked_for(self, host: str) -> float:
        return max(0.0, self._blocked.get(host, 0.0) - time.monotonic())

    def _penalize(self, host: str, retry_after: float | None) -> None:
        base = self.penalty_s.get(host, 120.0)
        secs = max(base, retry_after or 0.0)
        self._blocked[host] = time.monotonic() + secs
        log.warning("%s rate-limited us: pausing all calls to it for %.0f min", host, secs / 60)

    def _throttle(self, host: str) -> None:
        interval = 60.0 / max(self.rpm.get(host, self.default_rpm), 0.1)
        with self._lock:
            t = time.monotonic()
            start = max(t, self._next.get(host, 0.0))
            self._next[host] = start + interval
        if start > t:
            time.sleep(start - t)

    def request(self, method: str, url: str, *, params: dict | None = None, json_body: Any = None,
                ttl: float = 0, retries: int = 2, timeout: float | None = None) -> Any:
        host = self._check(url)
        key = ""
        if method == "GET" and ttl > 0:
            key = url + "?" + json.dumps(params or {}, sort_keys=True)
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        headers = dict(self.extra_headers.get(host, {}))
        delay = 3.0
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            if self.blocked_for(host) > 0:
                raise RateLimited(f"{host} paused for {self.blocked_for(host) / 60:.0f} more min after a 429")
            self._throttle(host)
            self.stats[host] = self.stats.get(host, 0) + 1
            try:
                r = self.s.request(method, url, params=params, json=json_body, headers=headers,
                                   timeout=timeout or self.timeout)
            except requests.ConnectionError as e:
                if self._ipv6_fallback(host, e):
                    continue
                last_err = e
                log.debug("network error on %s (attempt %d): %s", host, attempt + 1, e)
                time.sleep(delay)
                delay *= 2
                continue
            except requests.RequestException as e:
                last_err = e
                log.debug("network error on %s (attempt %d): %s", host, attempt + 1, e)
                time.sleep(delay)
                delay *= 2
                continue
            if host in self.ipv6 and self.ipv6[host] is None:   # only hosts we route over IPv6
                self.ipv6[host] = True
                log.info("%s reached over IPv6 (separate address from zenobot's IPv4)", host)
            if r.status_code == 429:
                ra = r.headers.get("Retry-After")
                self._penalize(host, float(ra) if ra and ra.replace(".", "").isdigit() else None)
                raise RateLimited(f"{host} HTTP 429")
            if r.status_code >= 500:
                last_err = ApiError(f"{host} HTTP {r.status_code}")
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code >= 400:
                where = host if host == "api.telegram.org" else f"{host}{urlparse(url).path}"  # never leak bot token
                raise ApiError(f"{where} HTTP {r.status_code}: {r.text[:200]}")
            try:
                data = r.json()
            except ValueError:
                raise ApiError(f"{host} returned non-JSON")
            if key:
                self._cache[key] = (time.time() + ttl, data)
                if len(self._cache) > 2000:
                    self._evict()
            return data
        raise ApiError(f"{host} failed after {retries + 1} attempts: {last_err}")

    def get(self, url: str, params: dict | None = None, ttl: float = 0, **kw) -> Any:
        return self.request("GET", url, params=params, ttl=ttl, **kw)

    def post(self, url: str, json_body: Any, **kw) -> Any:
        return self.request("POST", url, json_body=json_body, **kw)

    def _evict(self) -> None:
        t = time.time()
        for k in [k for k, (exp, _) in self._cache.items() if exp < t]:
            del self._cache[k]
