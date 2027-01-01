"""The Xiaomi cloud client, against a local server that behaves like Xiaomi's."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import json
import logging
from typing import Any

from aiohttp import ClientSession, ClientTimeout, CookieJar, web
from aiohttp.test_utils import TestServer
import pytest
from yarl import URL

from custom_components.xiaomi_live_map.cloud import (
    AuthError,
    CloudError,
    Robot,
    Session,
    XiaomiCloud,
    _rc4,
    _signature,
    _signed_nonce,
    encrypt_request,
)

from .conftest import ROBOT, SESSION


class FakeXiaomi:
    """Checks what the client sends the way the real servers do. Paths start with the real host name."""

    def __init__(self) -> None:
        self.token = "SECRET-new"  # the only service token the API accepts
        self.pass_token = SESSION["pass_token"]
        self.expired_reply = "plain"  # how the API reports a dead token
        self.approve = True
        self.account_status = 200
        self.sts_status = 200
        self.renewals = 0
        self.stalls: dict[str, int] = {}  # how many requests with this end of the path get no answer
        self.seen: list[str] = []
        self.api_calls: list[tuple[str, str, dict]] = []
        self.app = web.Application()
        self.app.router.add_route("*", "/{host}/{path:.*}", self.handle)

    async def handle(self, request: web.Request) -> web.StreamResponse:  # noqa: PLR0911
        host, path = request.match_info["host"], request.match_info["path"]
        self.seen.append(path)
        for end in self.stalls:
            if path.endswith(end) and self.stalls[end]:
                self.stalls[end] -= 1
                await asyncio.sleep(1)
        if host.endswith("api.io.mi.com") and path.startswith("app/"):
            return self.api(request, host, path.removeprefix("app"))
        if path == "pass/serviceLogin":
            return self.service_login(request)
        if path == "longPolling/loginUrl":
            assert request.query["serviceParam"] == "param"
            return self.account(
                {
                    "code": 0,
                    "qr": "https://account.xiaomi.com/qr.png",
                    "loginUrl": "https://account.xiaomi.com/browser",
                    "lp": "https://lp.account.xiaomi.com/wait",
                }
            )
        if path == "qr.png":
            return web.Response(body=b"PNG")
        if path == "browser":
            raise web.HTTPFound("https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=xiaomiio")
        if path == "wait":
            return self.account({**self.login(), "code": 0} if self.approve else {"code": 70016})
        if path == "sts":
            response = web.Response(text="ok", status=self.sts_status)
            if self.sts_status == 200:
                response.set_cookie("serviceToken", self.token)
            return response
        if path == "map":
            assert request.raw_path.endswith("/map?Signature=a%2Fb%3D")
            assert "Content-Type" not in request.headers
            return web.Response(body=b"MAP")
        raise web.HTTPNotFound

    def account(self, data: dict[str, Any]) -> web.Response:
        return web.Response(text="&&&START&&&" + json.dumps(data), status=self.account_status)

    def login(self) -> dict[str, Any]:
        return {
            "userId": 1000,
            "cUserId": "c1000",
            "ssecurity": SESSION["ssecurity"],
            "passToken": self.pass_token,
            "location": "https://sts.api.io.mi.com/sts?secret=1",
        }

    def service_login(self, request: web.Request) -> web.Response:
        if "passToken" in request.cookies:
            self.renewals += 1
            if request.cookies["passToken"] == self.pass_token and request.cookies["userId"] == "1000":
                return self.account({**self.login(), "code": 0})
        url = "https://account.xiaomi.com/x?serviceParam=param"
        return self.account({"code": 70016, "qs": "qs", "callback": "cb", "_sign": "sign", "location": url})

    def api(self, request: web.Request, host: str, path: str) -> web.Response:  # noqa: PLR0911
        query = dict(request.query)
        key = _signed_nonce(SESSION["ssecurity"], query["_nonce"])
        signed = {k: query[k] for k in ("data", "rc4_hash__")}
        assert query["signature"] == _signature(path, key, signed)
        plain = {k: _rc4(key, base64.b64decode(v)).decode() for k, v in signed.items()}
        assert plain["rc4_hash__"] == _signature(path, key, {"data": plain["data"]})
        data = json.loads(plain["data"])

        def encrypted(answer: dict[str, Any]) -> web.Response:
            return web.Response(text=base64.b64encode(_rc4(key, json.dumps(answer).encode())).decode())

        if request.cookies["serviceToken"] != self.token:
            expired = {"code": 0, "message": "SERVICETOKEN_EXPIRED"}
            if self.expired_reply == "plain":
                return web.Response(text=json.dumps(expired))
            if self.expired_reply == "426":
                return web.Response(text=json.dumps(expired), status=426)
            if self.expired_reply == "other 426":
                return web.Response(text="<html>Upgrade Required</html>", status=426)
            return encrypted(expired) if self.expired_reply == "encrypted" else web.Response(status=401)
        self.api_calls.append((host, path, data))
        if path == "/v2/homeroom/gethome":
            if host == "ru.api.io.mi.com":
                return web.Response(status=502)
            homes = {"homelist": [{"id": "7", "uid": 1000}], "share_home_list": [{"id": "8", "uid": 2000}]}
            return encrypted({"code": 0, "result": homes if host == "api.io.mi.com" else {"homelist": None}})
        if path == "/v2/home/home_device_list":
            devices = {
                7: [{"did": "1", "name": "Lamp", "model": "yeelink.light.x"}],
                8: [{"did": ROBOT["device_id"], "name": "Robot", "model": ROBOT["model"]}],
            }
            return encrypted({"code": 0, "result": {"device_info": devices[data["home_id"]]}})
        assert path == "/v2/home/get_interim_file_url_pro"
        url = "https://files.example.com/map?Signature=a%2Fb%3D" if data["obj_name"].endswith("/0") else None
        return encrypted({"code": 0, "result": {"url": url}})


class LocalHttp:
    """Sends every request to the test server, with the real host as the first part of the path."""

    def __init__(self, session: ClientSession, base: URL) -> None:
        self.session = session
        self.base = base
        self.cookie_jar = session.cookie_jar

    def request(self, method: str, url: str | URL, **kwargs: Any) -> Any:
        url = URL(url)
        return self.session.request(method, URL(f"{self.base}{url.host}{url.raw_path_qs}", encoded=True), **kwargs)


@pytest.fixture
def xiaomi() -> FakeXiaomi:
    return FakeXiaomi()


@pytest.fixture
async def http(xiaomi: FakeXiaomi, socket_enabled: None) -> AsyncIterator[LocalHttp]:
    async with TestServer(xiaomi.app) as server, ClientSession(cookie_jar=CookieJar(unsafe=True)) as session:
        yield LocalHttp(session, server.make_url("/"))


def _client(http: LocalHttp, saved: list[Session] | None = None) -> XiaomiCloud:
    return XiaomiCloud(http, Session.from_dict(SESSION), saved.append if saved is not None else None)


def test_signature_matches_a_known_client() -> None:
    """Made with Xiaomi Cloud Map Extractor's own code, since the fake server shares this client's functions."""
    data = '{"obj_name":"2000/123456789/0"}'
    path = "/v2/home/get_interim_file_url_pro"
    assert encrypt_request(path, data, "U0VDUkVULXNzZWN1cml0eQ==", "AAECAwQFBgcBwqKd") == {
        "data": "f3NPHKeBb3Oew84Rhz3qnDZIL9TWZaa/2iFGWylU+A==",
        "rc4_hash__": "SDdsLpWUOUW70oli0XiK4E1ReqzdPtTxmCkQSQ==",
        "signature": "QnEDhowfRv5xG6Qgo5LbEjyg9A0=",
        "ssecurity": "U0VDUkVULXNzZWN1cml0eQ==",
        "_nonce": "AAECAwQFBgcBwqKd",
    }


async def test_qr_login_and_robots(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    cloud = XiaomiCloud(http)
    code = await cloud.start_qr_login()
    assert code.image == b"PNG"
    assert code.link == "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio"
    session = await cloud.finish_qr_login(code)
    assert (session.user_id, session.service_token, session.pass_token) == ("1000", xiaomi.token, xiaomi.pass_token)
    # The robot is in a shared home, so its map belongs to the owner of that home. One region being down is fine.
    assert await cloud.get_robots() == [Robot(**ROBOT)]


async def test_qr_login_refused(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    cloud = XiaomiCloud(http)
    code = await cloud.start_qr_login()
    xiaomi.approve = False
    with pytest.raises(AuthError):
        await cloud.finish_qr_login(code)


@pytest.mark.parametrize("reply", ["plain", "encrypted", "401", "426"])
async def test_dead_token_is_renewed_and_saved(http: LocalHttp, xiaomi: FakeXiaomi, reply: str) -> None:
    xiaomi.expired_reply = reply
    saved: list[Session] = []
    cloud = _client(http, saved)
    assert await cloud.get_map(Robot(**ROBOT), "0") == b"MAP"
    assert xiaomi.renewals == 1
    assert [s.service_token for s in saved] == [xiaomi.token]
    assert xiaomi.api_calls[-1][2] == {"obj_name": f"2000/{ROBOT['device_id']}/0"}
    # The next one needs no renewal.
    await cloud.get_map(Robot(**ROBOT), "0")
    assert xiaomi.renewals == 1


async def test_other_426_is_temporary(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    xiaomi.expired_reply = "other 426"
    with pytest.raises(CloudError, match="HTTP 426") as err:
        await _client(http).get_map(Robot(**ROBOT), "0")
    assert not isinstance(err.value, AuthError)
    assert xiaomi.renewals == 0


async def test_parallel_requests_renew_once(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    cloud = _client(http)
    await asyncio.gather(*(cloud.get_map(Robot(**ROBOT), "0") for _ in range(5)))
    assert xiaomi.renewals == 1


async def test_refused_renewal_needs_a_login(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    xiaomi.pass_token = "another"
    with pytest.raises(AuthError):
        await _client(http).get_map(Robot(**ROBOT), "0")


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("field", ["account_status", "sts_status"])
async def test_failed_renewal_is_temporary(http: LocalHttp, xiaomi: FakeXiaomi, field: str, status: int) -> None:
    setattr(xiaomi, field, status)
    cloud = _client(http)
    with pytest.raises(CloudError) as err:
        await cloud.get_map(Robot(**ROBOT), "0")
    assert not isinstance(err.value, AuthError)
    setattr(xiaomi, field, 200)
    assert await cloud.get_map(Robot(**ROBOT), "0") == b"MAP"


@pytest.fixture
def short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    short = ClientTimeout(total=0.1)
    monkeypatch.setattr("custom_components.xiaomi_live_map.cloud.MAP_TIMEOUTS", (short, short, short))
    monkeypatch.setattr("custom_components.xiaomi_live_map.cloud.REQUEST_TIMEOUT", short)


@pytest.mark.parametrize("end", ["get_interim_file_url_pro", "map"])
async def test_stalled_map_request_is_repeated(
    http: LocalHttp, xiaomi: FakeXiaomi, short_timeouts: None, end: str
) -> None:
    cloud = _client(http)
    xiaomi.stalls = {end: 2}
    assert await cloud.get_map(Robot(**ROBOT), "0") == b"MAP"
    xiaomi.stalls = {end: 3}
    with pytest.raises(CloudError, match="in time") as err:
        await cloud.get_map(Robot(**ROBOT), "0")
    assert not isinstance(err.value, AuthError)


async def test_stalled_login_request_is_not_repeated(http: LocalHttp, xiaomi: FakeXiaomi, short_timeouts: None) -> None:
    xiaomi.stalls = {"serviceLogin": 1}
    with pytest.raises(CloudError, match="in time"):
        await _client(http).get_map(Robot(**ROBOT), "0")
    assert xiaomi.seen.count("pass/serviceLogin") == 1


async def test_no_map_and_no_connection(http: LocalHttp, xiaomi: FakeXiaomi) -> None:
    cloud = _client(http)
    with pytest.raises(CloudError, match="no map"):
        await cloud.get_map(Robot(**ROBOT), "9")
    http.base = URL("http://127.0.0.1:1/")
    with pytest.raises(CloudError, match="Could not reach") as err:
        await cloud.get_map(Robot(**ROBOT), "0")
    assert not isinstance(err.value, AuthError)


async def test_nothing_secret_is_logged(http: LocalHttp, xiaomi: FakeXiaomi, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await _client(http).get_map(Robot(**ROBOT), "0")
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert "Renewed" in text
    assert "SECRET" not in text
    assert SESSION["ssecurity"] not in text
