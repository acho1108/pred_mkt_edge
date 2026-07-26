"""Shared HTTP session with retries and a browser user-agent.

Polymarket's Cloudflare rejects the default python-requests UA with 403.
"""
import time

import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

_session = requests.Session()
_session.headers.update({"User-Agent": UA, "Accept": "application/json"})


def get_json(url: str, params: dict | None = None, timeout: int = 20, retries: int = 3):
    last_err = None
    for attempt in range(retries):
        try:
            r = _session.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last_err = e
            time.sleep(1 + attempt)
    raise RuntimeError(f"GET {url} failed after {retries} attempts: {last_err}")


def post_json(url: str, body, timeout: int = 20, retries: int = 3):
    last_err = None
    for attempt in range(retries):
        try:
            r = _session.post(url, json=body, timeout=timeout)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last_err = e
            time.sleep(1 + attempt)
    raise RuntimeError(f"POST {url} failed after {retries} attempts: {last_err}")
