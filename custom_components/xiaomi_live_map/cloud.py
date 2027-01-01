"""Minimal Xiaomi cloud client: QR login, session renewal, robot list and map download. No Home Assistant imports.

The login and request signing are ported from Xiaomi Cloud Map Extractor by Piotr Machowski (MIT, see
LICENSE-xiaomi-cloud-map-extractor.txt), with fixes proposed there in pull requests 766, 777, 796 and 803.

Nothing in this module logs a response, a token or a login link."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
import random
import string
import time
from typing import Any, Self

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from Crypto.Cipher import ARC4
from yarl import URL

_LOGGER = logging.getLogger(__name__)

SERVERS = ("cn", "de", "us", "ru", "tw", "sg", "in", "i2")
SUPPORTED_PREFIX = "xiaomi.vacuum."

ACCOUNT = "https://account.xiaomi.com"
SERVICE_LOGIN = f"{ACCOUNT}/pass/serviceLogin?sid=xiaomiio&_json=true"
QR_LOGIN = f"{ACCOUNT}/longPolling/loginUrl"
REQUEST_TIMEOUT = ClientTimeout(total=15)
# The cloud normally answers within a second, but now and then a request stalls. Asking again is faster than waiting.
MAP_TIMEOUTS = (ClientTimeout(total=5), ClientTimeout(total=5), REQUEST_TIMEOUT)
QR_TIMEOUT = ClientTimeout(total=300)  # Xiaomi keeps a QR code valid for 300 s

# The API reports a dead session with HTTP 401/403, or with HTTP 200 or 426 and one of these messages.
AUTH_MESSAGES = ("servicetoken_expired", "auth err", "invalid signature")


class CloudError(Exception):
    """The Xiaomi cloud did not do what was asked. Usually temporary. The message is shown to the user."""


class CloudTimeoutError(CloudError):
    """No answer in time."""


class AuthError(CloudError):
    """Xiaomi rejected the login. Only a new login by the user helps."""


class _TokenRejectedError(CloudError):
    """The API no longer accepts the service token. The pass token may still renew it."""


@dataclass(slots=True, kw_only=True)
class Session:
    """What a login leaves behind. The service token can die within hours, the pass token gets a new one."""

    user_id: str
    c_user_id: str | None
    service_token: str
    ssecurity: str
    pass_token: str | None
    client_id: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        return cls(**data)


@dataclass(slots=True, frozen=True, kw_only=True)
class Robot:
    device_id: str
    owner_id: str  # the owner of the home the robot is in; not always the account that is logged in
    model: str
    name: str
    server: str


@dataclass(slots=True, frozen=True)
class QrCode:
    image: bytes
    link: str
    poll_url: str


async def _first_answer[T](timeouts: tuple[ClientTimeout, ...], ask: Callable[[ClientTimeout], Awaitable[T]]) -> T:
    """Ask again after each timeout but the last. Other errors are not retried."""
    for timeout in timeouts[:-1]:
        try:
            return await ask(timeout)
        except CloudTimeoutError:
            _LOGGER.debug("No answer within %s s, asking again", timeout.total)
    return await ask(timeouts[-1])


def _text(alphabet: str, length: int) -> str:
    return "".join(random.choices(alphabet, k=length))


def _account_json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text.replace("&&&START&&&", "", 1))
    except ValueError as err:
        raise CloudError("The Xiaomi login server sent an unexpected answer") from err
    if not isinstance(data, dict):
        raise CloudError("The Xiaomi login server sent an unexpected answer")
    return data


def _rc4(key: str, data: bytes) -> bytes:
    cipher = ARC4.new(base64.b64decode(key))
    cipher.encrypt(bytes(1024))
    return cipher.encrypt(data)


def _signed_nonce(ssecurity: str, nonce: str) -> str:
    return base64.b64encode(hashlib.sha256(base64.b64decode(ssecurity) + base64.b64decode(nonce)).digest()).decode()


def _signature(path: str, key: str, fields: dict[str, str]) -> str:
    text = "&".join(["POST", path, *(f"{k}={v}" for k, v in fields.items()), key])
    return base64.b64encode(hashlib.sha1(text.encode()).digest()).decode()


def encrypt_request(path: str, data: str, ssecurity: str, nonce: str) -> dict[str, str]:
    key = _signed_nonce(ssecurity, nonce)
    fields = {"data": data}
    fields["rc4_hash__"] = _signature(path, key, fields)
    fields = {k: base64.b64encode(_rc4(key, v.encode())).decode() for k, v in fields.items()}
    return {**fields, "signature": _signature(path, key, fields), "ssecurity": ssecurity, "_nonce": nonce}


def decode_response(text: str, ssecurity: str, nonce: str) -> dict[str, Any]:
    """Answers are encrypted, but errors can come as plain JSON."""
    try:
        if not text.lstrip().startswith("{"):
            text = _rc4(_signed_nonce(ssecurity, nonce), base64.b64decode(text)).decode()
        data = json.loads(text)
    except ValueError as err:
        raise CloudError("The Xiaomi cloud sent an unexpected answer") from err
    if not isinstance(data, dict):
        raise CloudError("The Xiaomi cloud sent an unexpected answer")
    return data


class XiaomiCloud:
    """One Xiaomi account. `http` must have its own cookie jar: the login relies on cookies.

    `on_session` is called with every renewed session, so it can be stored."""

    def __init__(
        self,
        http: ClientSession,
        session: Session | None = None,
        on_session: Callable[[Session], None] | None = None,
    ) -> None:
        self._http = http
        self.session = session
        self._on_session = on_session
        self._client_id = session.client_id if session else _text(string.ascii_lowercase, 6)
        agent = f"{_text(string.ascii_lowercase, 18)}-{_text('ABCDE', 13)}"
        self._headers = {
            "User-Agent": f"{agent} APP/com.xiaomi.mihome APPV/10.5.201",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        self._renew_lock = asyncio.Lock()

    # ---------- HTTP ----------

    async def _request(self, method: str, url: str | URL, **kwargs: Any) -> tuple[ClientResponse, bytes]:
        kwargs.setdefault("headers", self._headers)
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        try:
            async with self._http.request(method, url, **kwargs) as response:
                return response, await response.read()
        except TimeoutError as err:
            raise CloudTimeoutError("The Xiaomi cloud did not answer in time") from err
        except ClientError as err:
            # The text of a ClientError can hold the URL, and login URLs are secrets.
            raise CloudError(f"Could not reach the Xiaomi cloud ({type(err).__name__})") from None

    async def _account(self, url: str | URL, **kwargs: Any) -> tuple[ClientResponse, dict[str, Any]]:
        cookies = {"deviceId": self._client_id, **kwargs.pop("cookies", {})}
        response, body = await self._request("GET", url, cookies=cookies, **kwargs)
        if response.status != 200:
            raise CloudError(f"The Xiaomi login server answered with HTTP {response.status}")
        return response, _account_json(body.decode(errors="replace"))

    def _cookie(self, name: str) -> str | None:
        return next((c.value for c in self._http.cookie_jar if c.key == name and c.value), None)

    # ---------- login ----------

    async def start_qr_login(self) -> QrCode:
        _, login = await self._account(SERVICE_LOGIN)
        try:
            query = {
                "_qrsize": "480",
                "qs": login["qs"],
                "bizDeviceType": "",
                "callback": login["callback"],
                "_json": "true",
                "theme": "",
                "sid": "xiaomiio",
                "needTheme": "false",
                "showActiveX": "false",
                "serviceParam": URL(login["location"]).query["serviceParam"],
                "_local": "zh_CN",
                "_sign": login["_sign"],
                "_dc": str(int(time.time() * 1000)),
            }
            _, code = await self._account(URL(QR_LOGIN).with_query(query))
            image_url, link, poll_url = code["qr"], code["loginUrl"], code["lp"]
        except KeyError as err:
            raise CloudError("Xiaomi did not provide a QR code") from err
        response, image = await self._request("GET", image_url)
        if response.status != 200:
            raise CloudError("Xiaomi did not provide a QR code")
        return QrCode(image, await self._browser_link(link), poll_url)

    async def _browser_link(self, link: str) -> str:
        """The link redirects with _json=true, which shows a signed-out browser raw JSON. Drop that flag."""
        try:
            response, _ = await self._request("GET", link, allow_redirects=False)
        except CloudError:
            return link
        if not (location := response.headers.get("Location")):
            return link
        target = URL(link).join(URL(location))
        return str(target.without_query_params("_json"))

    async def finish_qr_login(self, code: QrCode) -> Session:
        """Wait until the user approves the login."""
        _, login = await self._account(code.poll_url, timeout=QR_TIMEOUT)
        if login.get("code") != 0:
            raise AuthError("Xiaomi did not accept the login")
        return await self._open_session(login)

    async def _open_session(self, login: dict[str, Any], old: Session | None = None) -> Session:
        """Trade the answer of a login for a service token."""
        if not login.get("ssecurity") or not login.get("location"):
            raise AuthError("Xiaomi asks for a new login")
        response, _ = await self._request("GET", login["location"], cookies={"deviceId": self._client_id})
        if response.status != 200:
            raise CloudError(f"The Xiaomi login server answered with HTTP {response.status}")
        tokens = [r.cookies["serviceToken"].value for r in (*response.history, response) if "serviceToken" in r.cookies]
        if not tokens or not tokens[-1]:
            raise AuthError("Xiaomi asks for a new login")
        user_id = login.get("userId") or (old.user_id if old else None)
        if not user_id:
            raise AuthError("Xiaomi asks for a new login")
        self.session = Session(
            user_id=str(user_id),
            c_user_id=login.get("cUserId") or self._cookie("cUserId") or (old.c_user_id if old else None),
            service_token=tokens[-1],
            ssecurity=login["ssecurity"],
            pass_token=login.get("passToken") or self._cookie("passToken") or (old.pass_token if old else None),
            client_id=self._client_id,
        )
        return self.session

    async def _renew(self, rejected: str) -> None:
        """Get a new service token with the pass token. AuthError means that Xiaomi refused, not that it failed."""
        async with self._renew_lock:
            old = self.session
            if old is None:
                raise AuthError("Not logged in to Xiaomi")
            if old.service_token != rejected:
                return  # another request renewed it while this one waited
            if not old.pass_token:
                raise AuthError("The Xiaomi login expired")
            _, login = await self._account(SERVICE_LOGIN, cookies={"userId": old.user_id, "passToken": old.pass_token})
            if login.get("code") != 0:
                raise AuthError(f"The Xiaomi login expired (code {login.get('code')})")
            session = await self._open_session(login, old)
            _LOGGER.debug("Renewed the Xiaomi session")
            if self._on_session:
                self._on_session(session)

    # ---------- API ----------

    async def _call(
        self,
        server: str,
        path: str,
        data: dict[str, Any],
        timeouts: tuple[ClientTimeout, ...] = (REQUEST_TIMEOUT,),
    ) -> dict[str, Any]:
        """Call the API. A rejected session is renewed once."""
        if self.session is None:
            raise AuthError("Not logged in to Xiaomi")
        used = self.session.service_token

        async def ask(limit: ClientTimeout) -> dict[str, Any]:
            return await self._call_once(server, path, data, limit)

        try:
            return await _first_answer(timeouts, ask)
        except _TokenRejectedError:
            await self._renew(used)
        try:
            return await _first_answer(timeouts, ask)
        except _TokenRejectedError as err:
            raise AuthError("Xiaomi rejects the renewed login") from err

    async def _call_once(self, server: str, path: str, data: dict[str, Any], limit: ClientTimeout) -> dict[str, Any]:
        session = self.session
        assert session is not None
        host = "api.io.mi.com" if server == "cn" else f"{server}.api.io.mi.com"
        nonce = base64.b64encode(os.urandom(8) + int(time.time() / 60).to_bytes(4, "big")).decode()
        cookies = {
            "userId": session.user_id,
            "yetAnotherServiceToken": session.service_token,
            "serviceToken": session.service_token,
            "deviceId": session.client_id,
            "locale": "en_GB",
            "channel": "MI_APP_STORE",
        }
        if session.c_user_id:
            cookies["cUserId"] = session.c_user_id
        response, body = await self._request(
            "POST",
            f"https://{host}/app{path}",
            params=encrypt_request(path, json.dumps(data, separators=(",", ":")), session.ssecurity, nonce),
            cookies=cookies,
            timeout=limit,
            headers={
                **self._headers,
                "Accept-Encoding": "identity",
                "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
                "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
            },
        )
        if response.status in (401, 403):
            raise _TokenRejectedError
        text = body.decode(errors="replace")
        if response.status == 426 and any(m in text.lower() for m in AUTH_MESSAGES):
            raise _TokenRejectedError  # this answer is plain JSON
        if response.status != 200:
            raise CloudError(f"The Xiaomi cloud answered with HTTP {response.status}")
        answer = decode_response(text, session.ssecurity, nonce)
        message = str(answer.get("message") or "")
        if any(m in message.lower() for m in AUTH_MESSAGES):
            raise _TokenRejectedError
        if answer.get("code") not in (0, None):
            raise CloudError(f"The Xiaomi cloud reported an error (code {answer.get('code')})")
        return answer

    async def get_robots(self) -> list[Robot]:
        """Robots of all regions. Fails only if no region answered."""
        results = await asyncio.gather(*(self._get_robots(s) for s in SERVERS), return_exceptions=True)
        robots: list[Robot] = []
        errors: list[Exception] = []
        for server, result in zip(SERVERS, results, strict=True):
            if isinstance(result, CloudError):
                _LOGGER.debug("Could not list the robots on server %s: %s", server, result)
                errors.append(result)
            elif isinstance(result, BaseException):
                raise result
            else:
                robots += result
        if not robots and errors:
            raise errors[0]
        return robots

    async def _get_robots(self, server: str) -> list[Robot]:
        request = {"fg": True, "fetch_share": True, "fetch_share_dev": True, "limit": 300, "app_ver": 7}
        result = (await self._call(server, "/v2/homeroom/gethome", request)).get("result") or {}
        robots: dict[str, Robot] = {}
        for home in [*(result.get("homelist") or []), *(result.get("share_home_list") or [])]:
            request = {
                "home_id": int(home["id"]),
                "home_owner": home["uid"],
                "limit": 200,
                "get_split_device": True,
                "support_smart_home": True,
            }
            answer = await self._call(server, "/v2/home/home_device_list", request)
            for device in (answer.get("result") or {}).get("device_info") or []:
                if str(device.get("model", "")).startswith(SUPPORTED_PREFIX):
                    robots[device["did"]] = Robot(
                        device_id=str(device["did"]),
                        owner_id=str(home["uid"]),
                        model=device["model"],
                        name=device.get("name") or device["model"],
                        server=server,
                    )
        return list(robots.values())

    async def get_map(self, robot: Robot, map_name: str) -> bytes:
        """Download the robot's map file. It is still encrypted."""
        request = {"obj_name": f"{robot.owner_id}/{robot.device_id}/{map_name}"}
        answer = await self._call(robot.server, "/v2/home/get_interim_file_url_pro", request, MAP_TIMEOUTS)
        if not (url := (answer.get("result") or {}).get("url")):
            raise CloudError("The Xiaomi cloud has no map for this robot")
        # The URL is signed as it is: do not encode it again, and send no headers the signature does not cover.
        file_url = URL(url, encoded=True)
        response, raw = await _first_answer(
            MAP_TIMEOUTS, lambda timeout: self._request("GET", file_url, headers={}, timeout=timeout)
        )
        if response.status != 200 or not raw:
            raise CloudError(f"Could not download the map from the Xiaomi cloud (HTTP {response.status})")
        return raw
