"""Firebase Auth + Realtime Database REST. Runs exclusively on the cloud worker.

The Web API key identifies the project. Each installation gets a distinct anonymous
Firebase account. Only the refresh token is persisted, outside the settings and bundle.
"""
import hashlib
import json
import os
import re
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import BUNDLE, DATA

HOST = re.compile(r"https://[a-z0-9][a-z0-9-]{1,61}(?:\.firebaseio\.com|\.[a-z0-9-]+\.firebasedatabase\.app)")
KEY = re.compile(r"AIza[A-Za-z0-9_-]{35}")
SLOT = re.compile(r"[A-Za-z0-9_-]{1,128}")


class CloudError(Exception):
    """Only these messages are safe for the UI. Never log request URLs or response bodies."""


def config(value):
    """Extract just the public Web app settings, even if pasted from a full SDK config."""
    if not isinstance(value, dict):
        value = {}
    url = str(value.get("databaseURL", "")).strip().rstrip("/").lower()
    key = str(value.get("apiKey", "")).strip()
    if not HOST.fullmatch(url):
        raise ValueError("Нужен HTTPS-адрес Realtime Database из консоли Firebase")
    if not KEY.fullmatch(key):
        raise ValueError("Проверьте поле apiKey веб-приложения Firebase")
    return {"databaseURL": url, "apiKey": key}


def project(settings):
    if settings.get("firebase"):
        return config(settings["firebase"])
    try:
        return config(json.loads((BUNDLE / "firebase-client.json").read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # never forward an ID token to a different host


class Client:
    _token_lock = threading.Lock()
    _sessions = {}  # all rooms of the same identity and project reuse one short-lived token

    def __init__(self, value, identity, *, folder=DATA, emulator=False):
        settings = config(value)
        self.url = settings["databaseURL"]
        self.key = settings["apiKey"]
        self.auth = "https://identitytoolkit.googleapis.com/v1/accounts:signUp"
        self.refresh = "https://securetoken.googleapis.com/v1/token"
        self.params = {}
        if emulator:  # explicit injection from integration tests, never a setting
            self.url = "http://127.0.0.1:19000"
            self.params["ns"] = "demo-marincall-default-rtdb"
            self.auth = self.auth.replace("https://", "http://127.0.0.1:19099/")
            self.refresh = self.refresh.replace("https://", "http://127.0.0.1:19099/")
        suffix = hashlib.sha256((self.url + identity).encode()).hexdigest()[:24]
        self.path = Path(folder) / f"firebase-{suffix}.token"
        self.opener = urllib.request.build_opener(_NoRedirect())
        self.slot = self.token = ""
        self.until = 0
        self.requests = self.sent = self.received = 0

    def _request(self, method, url, data=None, limit=400_000):
        headers = {"Content-Type": "application/json"}
        if isinstance(data, bytes):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif method != "GET":
            data = json.dumps(data, separators=(",", ":")).encode()
        self.requests += 1
        self.sent += len(data or b"")
        req = urllib.request.Request(url, data, headers, method=method)
        try:
            with self.opener.open(req, timeout=7) as res:
                raw = res.read(limit + 1)
                self.received += len(raw)
            if len(raw) > limit:
                raise CloudError("Слишком большой ответ Firebase")
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as ex:
            with ex:
                error = ex.read(4096)
            if ex.code == 400 and url.startswith(self.refresh) and any(
                code in error for code in (b"INVALID_REFRESH_TOKEN", b"TOKEN_EXPIRED", b"USER_NOT_FOUND")
            ):
                return None
            if ex.code in (401, 403):
                self.until = 0
                self._sessions.pop((self.path, self.key), None)
                raise CloudError("Доступ запрещён. Проверьте проект и правила базы") from None
            if ex.code == 429 or b"TOO_MANY_ATTEMPTS" in error:
                raise CloudError("Достигнут лимит запросов Firebase") from None
            if b"OPERATION_NOT_ALLOWED" in error or b"CONFIGURATION_NOT_FOUND" in error:
                raise CloudError("Включите анонимный вход в Firebase Authentication") from None
            raise CloudError(f"Ошибка Firebase (HTTP {ex.code}). Проверьте адрес базы и apiKey") from None

    def login(self):
        if self.token and time.monotonic() < self.until:
            return self.slot
        with self._token_lock:
            key = self.path, self.key
            cached = self._sessions.get(key)
            if cached and time.monotonic() < cached[2] and self.path.exists():
                self.slot, self.token, self.until = cached
            else:
                self._login()
                self._sessions[key] = self.slot, self.token, self.until
            return self.slot

    def _login(self):
        if self.token and time.monotonic() < self.until:
            return self.slot
        try:
            old = self.path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            old = ""
        response = None
        if old:
            form = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": old})
            response = self._request("POST", self.refresh + "?key=" + self.key, form.encode())
        if response is None:
            response = self._request("POST", self.auth + "?key=" + self.key, {"returnSecureToken": True})
        slot = response.get("localId") or response["user_id"]
        token = response.get("idToken") or response["id_token"]
        new = response.get("refreshToken") or response["refresh_token"]
        if not SLOT.fullmatch(slot) or not token or not new:
            raise CloudError("Не удалось войти в Firebase")
        if new != old:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w", encoding="ascii") as f:
                f.write(new)
            os.replace(tmp, self.path)
        self.token, self.slot = token, slot
        self.until = time.monotonic() + int(response.get("expiresIn") or response["expires_in"]) - 120
        return slot

    def request(self, method, path, body=None, **query):
        params = {**self.params, **query, "auth": self.token}
        if method != "GET":
            params["print"] = "silent"
        url = f"{self.url}/v1/{path}.json?" + urllib.parse.urlencode(params)
        return self._request(method, url, body, limit=560_000)
