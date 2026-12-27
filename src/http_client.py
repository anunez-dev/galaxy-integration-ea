import base64
import json
import logging
import time
import asyncio
import random

import aiohttp
from aiohttp import ClientSession, CookieJar, ClientTimeout
from galaxy.http import HttpClient
from yarl import URL
from galaxy.api.errors import AccessDenied, AuthenticationRequired, BackendError, NetworkError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DEFAULT_TIMEOUT   = 30
MAX_RETRIES       = 3
RETRY_BACKOFF     = 1.5

_USER_AGENTS = [
    "EAApp/PC/13.680.0.6193",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Origin/10.6.0.00000 EAApp/13.680.0.6193 Chrome/109.0.5414.120 Safari/537.36",
]
_ua_index = 0

_TOKEN_URL = "https://accounts.ea.com/connect/token"


class CustomCookieJar(CookieJar):
    def __init__(self):
        super().__init__()
        self._cookies_updated_callback = None

    def set_cookies_updated_callback(self, callback):
        self._cookies_updated_callback = callback

    def update_cookies(self, cookies, response_url=URL()):
        super().update_cookies(cookies, response_url)
        if cookies and self._cookies_updated_callback:
            self._cookies_updated_callback(list(self))


class AuthenticatedHttpClient(HttpClient):
    def __init__(self):
        self._client_id     = "JUNO_PC_CLIENT"
        self._client_secret = "4mRLtYMb6vq9qglomWEaT4ChxsXWcyqbQpuBNfMPOYOiDmYYQmjuaBsF2Zp0RyVeWkfqhE9TuGgAw7te"
        self._auth_lost_callback  = None
        self._save_lats_callback  = None
        self._save_tokens_callback = None

        self._cookie_jar = CustomCookieJar()
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._last_access_token_success: int | None = None
        self._access_token_expires_at: int | None = None
        self._token_lock = asyncio.Lock()

        self._static_headers = {
            "x-client-id": "EAX-JUNO-CLIENT",
            "referer":     "https://pc.ea.com/",
        }

        self._session = ClientSession(
            cookie_jar=self._cookie_jar,
            timeout=ClientTimeout(total=DEFAULT_TIMEOUT),
            connector=aiohttp.TCPConnector(
                limit=10, force_close=True,
                enable_cleanup_closed=True, ttl_dns_cache=300,
            ),
            headers=self._get_default_headers(),
        )


    def set_auth_lost_callback(self, cb):       self._auth_lost_callback   = cb
    def set_save_lats_callback(self, cb):       self._save_lats_callback   = cb
    def set_save_tokens_callback(self, cb):     self._save_tokens_callback = cb
    def set_cookies_updated_callback(self, cb): self._cookie_jar.set_cookies_updated_callback(cb)

    def load_lats_from_cache(self, value: str | None):
        try:
            self._last_access_token_success = int(value) if value else None
        except (TypeError, ValueError):
            self._last_access_token_success = None

    def is_authenticated(self) -> bool:
        return self._access_token is not None

    def is_access_token_valid(self) -> bool:
        if not self._access_token:
            return False
        if self._access_token_expires_at is None:
            exp = self._parse_jwt_exp(self._access_token)
            if exp:
                self._access_token_expires_at = exp
            else:
                return True
        return time.time() < self._access_token_expires_at

    def _parse_jwt_exp(self, token: str) -> int | None:
        try:
            parts = token.split('.')
            if len(parts) < 2:
                return None
            padded = parts[1] + '=' * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded))
            exp = payload.get('exp')
            return int(exp) if isinstance(exp, (int, float)) else None
        except Exception:
            return None

    def _save_lats(self):
        if not self._save_lats_callback:
            return
        new_lats = int(time.time())
        if self._last_access_token_success is None or abs(new_lats - self._last_access_token_success) > 1:
            self._last_access_token_success = new_lats
            self._save_lats_callback(new_lats)

    def _get_default_headers(self) -> dict:
        global _ua_index
        headers = self._static_headers.copy()
        headers["User-Agent"] = _USER_AGENTS[_ua_index % len(_USER_AGENTS)]
        _ua_index += 1
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def _exchange_auth_code_for_token(self, code: str):
        async with self._token_lock:
            params = {
                "token_format":  "JWS",
                "client_id":     self._client_id,
                "client_secret": self._client_secret,
                "code_verifier": base64.b64encode(
                    ''.join(random.choices(
                        'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789',
                        k=32,
                    )).encode()
                ).decode().strip('='),
                "grant_type":   "authorization_code",
                "redirect_uri": "qrc:///html/login_successful.html",
                "code":         code,
            }
            data = await self._request_token(params)
            if "refresh_token" not in data:
                raise BackendError("Token exchange: invalid response")

            self._store_token_data(data)
            if self._save_tokens_callback:
                self._save_tokens_callback(self._access_token, self._refresh_token)
            logger.info("Token exchange successful")
            return self._access_token, self._refresh_token

    async def _request_token(self, params: dict) -> dict:
        """AccessDenied means that EA rejected the grant; any other error says nothing about the session."""
        try:
            async with self._session.post(
                _TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=params,
            ) as resp:
                if resp.status in (400, 401):
                    raise AccessDenied(f"Token request rejected with status {resp.status}")
                if resp.status >= 400:
                    raise BackendError(f"Token request failed with status {resp.status}")
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise NetworkError(f"Token request network error: {type(e).__name__}")
        except ValueError:
            raise BackendError("Token request: response is not JSON")
        if not isinstance(data, dict) or not data.get("access_token"):
            raise BackendError("Token request: invalid response")
        return data

    async def _refresh_access_token(self, refresh_token: str | None = None, rejected_token: str | None = None):
        """rejected_token: the access token that failed. If another request already replaced it, there is nothing to do."""
        async with self._token_lock:
            if rejected_token is not None and self._access_token not in (None, rejected_token):
                return self._access_token, self._refresh_token
            # The token may have been rotated while waiting for the lock.
            refresh_token = self._refresh_token or refresh_token
            if not refresh_token:
                raise AuthenticationRequired("No refresh token")
            try:
                data = await self._request_token({
                    "client_id":     self._client_id,
                    "client_secret": self._client_secret,
                    "grant_type":    "refresh_token",
                    "refresh_token": refresh_token,
                    "token_format":  "JWS",
                })
            except AccessDenied:
                self._access_token = self._refresh_token = None
                self._access_token_expires_at = None
                if self._auth_lost_callback:
                    self._auth_lost_callback()
                raise
            self._store_token_data(data)
            if self._save_tokens_callback:
                self._save_tokens_callback(self._access_token, self._refresh_token)
            logger.info("Token refresh successful")
            return self._access_token, self._refresh_token

    def _store_token_data(self, data: dict):
        self._access_token  = data["access_token"]
        self._refresh_token = data.get("refresh_token") or self._refresh_token
        expires_in = data.get("expires_in")
        now = int(time.time())
        if isinstance(expires_in, (int, float)):
            self._access_token_expires_at = now + int(expires_in) - 60
        else:
            exp = self._parse_jwt_exp(self._access_token if self._access_token else "")
            self._access_token_expires_at = (exp - 60) if exp else None
        self._save_lats()

    async def _renew_rejected_token(self, token: str | None):
        try:
            await self._refresh_access_token(rejected_token=token)
        except AccessDenied as e:
            raise AuthenticationRequired(str(e))

    async def _request(self, method: str, url: str, *args, **kwargs) -> dict:
        # The query string is left out of the log: it is long and contains the persona id.
        label = f"{method} {url.split('?', 1)[0]}"
        base_headers = kwargs.pop("headers", None) or {}

        if self._refresh_token and not self.is_access_token_valid():
            await self._renew_rejected_token(self._access_token)

        renewed = False
        last_exc: Exception | None = None
        attempt = 0
        while attempt < MAX_RETRIES:
            attempt += 1
            token = self._access_token
            wait = RETRY_BACKOFF ** attempt
            try:
                async with self._session.request(
                    method, url, *args, headers={**base_headers, **self._get_default_headers()}, **kwargs
                ) as resp:
                    result = None
                    if resp.status < 400:
                        result = await resp.json(content_type=None)
                    if resp.status == 401 or self._is_unauthenticated(result):
                        if self._refresh_token and not renewed:
                            renewed = True
                            attempt -= 1
                            await self._renew_rejected_token(token)
                            continue
                        raise AuthenticationRequired("401 Unauthorized")
                    if resp.status == 403:
                        raise AccessDenied("403 Forbidden")
                    if resp.status == 429 or resp.status >= 500:
                        last_exc = BackendError(f"Server error {resp.status}")
                        retry_after = resp.headers.get("Retry-After", "")
                        if retry_after.isdigit():
                            wait = min(max(wait, int(retry_after)), 10)
                    elif resp.status >= 400:
                        raise BackendError(f"Request rejected with status {resp.status}")
                    else:
                        return result
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                last_exc = NetworkError(f"{type(e).__name__}: {e}")
            except ValueError:
                last_exc = BackendError("Response is not JSON")

            logger.warning("%s - %s, attempt %d/%d", label, last_exc, attempt, MAX_RETRIES)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(wait)

        raise last_exc or BackendError("Request failed")

    @staticmethod
    def _is_unauthenticated(result) -> bool:
        if not isinstance(result, dict):
            return False
        return any(
            isinstance(e, dict) and (e.get("extensions") or {}).get("code") == "UNAUTHENTICATED"
            for e in result.get("errors") or []
        )

    async def get(self, url, *args, **kwargs):
        return await self._request("GET", url, *args, **kwargs)

    async def post(self, url, *args, **kwargs):
        return await self._request("POST", url, *args, **kwargs)

    async def authenticate(self, cookies: dict | None = None):
        if cookies:
            try:
                self._cookie_jar.update_cookies(cookies)
            except Exception as e:
                logger.warning("Failed to apply cookies: %s", e)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def _log_session_details(self):
        try:
            utag = next(c for c in self._cookie_jar if c.key == 'utag_main')
            parts = {i.split(':')[0]: i.split(':')[1] for i in utag.value.split('$')}
            logger.info('now=%s st=%s ses_id=%s lats=%s',
                        int(time.time()), parts['_st'][:10],
                        parts['ses_id'][:10], self._last_access_token_success)
        except Exception as e:
            logger.warning("Failed to get session duration: %s", e)
