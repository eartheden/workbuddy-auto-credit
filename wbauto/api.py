"""WorkBuddy 积分接口封装：每日签到 + 派猫猫旅行。

两条通道，上层逻辑完全一致：

  · wbipc（默认，本机）：请求由运行中的 WorkBuddy 桌面端代发，脚本零凭据。
  · token（云端 / 客户端未运行）：用环境变量里的令牌直连。

接口（实测 2026-12，客户端 5.12.3）：
  签到状态   POST /v2/billing/meter/checkin-activity-status
  签到领取   POST /v2/billing/meter/daily-checkin
  旅行状态   GET  /activity/growth/buddy/travel/status
  旅行地点   GET  /activity/growth/buddy/travel/config
  派出旅行   POST /activity/growth/buddy/travel/depart   {"location_id": N}
  领取奖励   POST /activity/growth/buddy/travel/claim    {}

幂等性：签到与领取接口重复调用不会重复加分。已签到时签到接口返回
HTTP 400 + code 10001，这是正常态而非错误。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from .wbipc import WbipcError, open_client

CHECKIN_STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CHECKIN_PATH = "/v2/billing/meter/daily-checkin"
TRAVEL_STATUS_PATH = "/activity/growth/buddy/travel/status"
TRAVEL_CONFIG_PATH = "/activity/growth/buddy/travel/config"
TRAVEL_DEPART_PATH = "/activity/growth/buddy/travel/depart"
TRAVEL_CLAIM_PATH = "/activity/growth/buddy/travel/claim"

DEFAULT_DOMAIN = "www.codebuddy.cn"
TRAVEL_DOMAIN = "www.workbuddy.cn"
USER_AGENT = "wbauto/1.0 (+https://github.com/)"
HTTP_TIMEOUT = 15

# 已签到的业务码（幂等正常态）
CODE_ALREADY_CHECKED_IN = 10001


class ApiError(RuntimeError):
    """接口层错误。auth=True 表示凭据失效，需要用户介入。"""

    def __init__(self, message: str, auth: bool = False):
        super().__init__(message)
        self.auth = auth


# ---------------------------------------------------------------- 传输层

class WbipcTransport:
    """经桌面端代发。零凭据。"""

    name = "wbipc"

    def request(self, method: str, path: str, body: dict | None = None) -> tuple:
        client = getattr(self, "_client", None)
        if client is None:
            client = open_client(client_version="1.0.0")
            self._client = client
        try:
            return client.http(method, path, body)
        except WbipcError as exc:
            # 客户端重启后 ticket 变化，重连一次再判定失败
            if exc.code in ("E_HELLO_REJECTED", "E_EOF", "E_CONNECT", "E_TIMEOUT"):
                self.close()
                client = open_client(client_version="1.0.0")
                self._client = client
                return client.http(method, path, body)
            raise ApiError("wbipc 通道异常：%s" % exc) from exc

    def close(self) -> None:
        client = getattr(self, "_client", None)
        if client is not None:
            client.close()
            self._client = None


class TokenTransport:
    """令牌直连。用于云端 / 客户端未运行场景。

    令牌来源（按优先级）：
      WB_REFRESH_TOKEN  长效令牌，约 60 天有效，每次先换取新的接口令牌
      WB_ACCESS_TOKEN   短效接口令牌，直接鉴权
    """

    name = "token"

    REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"

    def __init__(self, access_token: str = "", refresh_token: str = "",
                 domain: str = ""):
        self.domain = (domain or os.environ.get("WB_DOMAIN") or DEFAULT_DOMAIN)
        self.domain = self.domain.replace("https://", "").replace("http://", "").strip("/")
        self._refresh_token = refresh_token or os.environ.get("WB_REFRESH_TOKEN", "").strip()
        self._access_token = access_token or os.environ.get("WB_ACCESS_TOKEN", "").strip()
        if not self._refresh_token and not self._access_token:
            raise ApiError(
                "未提供令牌：请设置 WB_REFRESH_TOKEN（推荐）或 WB_ACCESS_TOKEN",
                auth=True,
            )

    def _refresh(self) -> str:
        req = urllib.request.Request(self.REFRESH_URL, data=b"{}", method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Refresh-Token", self._refresh_token)
        req.add_header("X-Auth-Refresh-Source", "plugin")
        req.add_header("X-Domain", "copilot.tencent.com")
        req.add_header("User-Agent", USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise ApiError("长效令牌刷新失败：HTTP %s（令牌可能已过期，"
                           "需重新导出）" % exc.code, auth=True) from exc
        except (urllib.error.URLError, ValueError, OSError) as exc:
            raise ApiError("长效令牌刷新失败：%s" % exc) from exc
        data = body.get("data") if isinstance(body, dict) else None
        token = (data or {}).get("accessToken") or ""
        if not token:
            raise ApiError("长效令牌刷新失败：%s" % (body.get("msg") or "无 accessToken"),
                           auth=True)
        # 令牌轮换：旧值不立即失效，但保存新值可延长可用窗口
        new_rt = (data or {}).get("refreshToken") or ""
        if new_rt and new_rt != self._refresh_token:
            self._refresh_token = new_rt
        return token

    def _token(self) -> str:
        if self._refresh_token:
            if not self._access_token:
                self._access_token = self._refresh()
            return self._access_token
        return self._access_token

    def _base(self, path: str) -> str:
        host = TRAVEL_DOMAIN if path.startswith("/activity/") else self.domain
        return "https://%s%s" % (host, path)

    def request(self, method: str, path: str, body: dict | None = None) -> tuple:
        data = json.dumps(body if body is not None else {}).encode("utf-8")
        last_err = None
        for attempt in range(2):
            req = urllib.request.Request(self._base(path), data=data, method=method)
            req.add_header("Authorization", "Bearer %s" % self._token())
            req.add_header("Content-Type", "application/json")
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", USER_AGENT)
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                    return resp.status, resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace") if exc.fp else ""
                if exc.code == 401:
                    if self._refresh_token and attempt == 0:
                        self._access_token = ""  # 强制下次重新换取
                        continue
                    raise ApiError("令牌被拒绝（HTTP 401），需重新导出", auth=True) from exc
                return exc.code, text
            except (urllib.error.URLError, OSError) as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(2)
        raise ApiError("网络错误：%s" % last_err)

    def close(self) -> None:
        pass


def make_transport(mode: str = "auto"):
    """按模式构造传输层。auto：优先 wbipc，客户端不可用时回落到令牌。"""
    if mode == "wbipc":
        return WbipcTransport()
    if mode == "token":
        return TokenTransport()
    try:
        t = WbipcTransport()
        t.request("POST", CHECKIN_STATUS_PATH, {})
        return t
    except (WbipcError, ApiError, OSError):
        return TokenTransport()


# ---------------------------------------------------------------- 解析

def _parse(status: int, text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        raise ApiError("接口返回非 JSON（HTTP %s）：%s" % (status, text[:120]))
    if not isinstance(data, dict):
        raise ApiError("接口返回非对象（HTTP %s）" % status)
    if status == 401:
        raise ApiError("凭据被拒绝（HTTP 401）", auth=True)
    return data


def _data(resp: dict) -> dict:
    return resp.get("data") if isinstance(resp.get("data"), dict) else {}


def _msg(resp: dict) -> str:
    return str(resp.get("msg") or resp.get("message") or "")


def _ok(resp: dict) -> bool:
    return resp.get("code") in (0, 200, None)


# ---------------------------------------------------------------- 签到

def checkin_status(transport) -> dict:
    """查询签到状态。返回规范化字段。"""
    resp = _parse(*transport.request("POST", CHECKIN_STATUS_PATH, {}))
    d = _data(resp)
    return {
        "active": bool(d.get("active")),
        "checked_in": bool(d.get("today_checked_in")),
        "streak_days": d.get("streak_days"),
        "daily_credit": d.get("daily_credit"),
        "total_credits": d.get("total_credits"),
        "end_time": d.get("end_time"),
        "raw": d,
    }


def do_checkin(transport) -> dict:
    """执行签到。返回 {action, credit, streak_days, total_credits, msg}。

    action: checked_in（本次新签）| already（今日已签，幂等）| inactive
    """
    st = checkin_status(transport)
    if not st["active"]:
        return {"action": "inactive", "msg": "签到活动未开启或已结束",
                "total_credits": st["total_credits"]}
    if st["checked_in"]:
        return {"action": "already", "msg": "今日已签到",
                "streak_days": st["streak_days"],
                "total_credits": st["total_credits"]}

    status, text = transport.request("POST", CHECKIN_PATH, {})
    resp = _parse(status, text)
    code = resp.get("code")
    msg = _msg(resp)
    if code == CODE_ALREADY_CHECKED_IN or "已签到" in msg:
        return {"action": "already", "msg": msg or "今日已签到",
                "streak_days": st["streak_days"],
                "total_credits": st["total_credits"]}
    if not _ok(resp):
        raise ApiError("签到失败：%s（code=%s）" % (msg or "未知原因", code))
    d = _data(resp)
    after = checkin_status(transport)
    return {
        "action": "checked_in",
        "credit": d.get("credit") or d.get("daily_credit") or st["daily_credit"],
        "streak_days": after["streak_days"] or d.get("streak_days"),
        "total_credits": after["total_credits"],
        "msg": msg or "签到成功",
    }


# ---------------------------------------------------------------- 旅行

def travel_status(transport) -> dict:
    resp = _parse(*transport.request("GET", TRAVEL_STATUS_PATH))
    d = _data(resp)
    if not _ok(resp):
        raise ApiError("旅行状态查询失败：%s" % _msg(resp))
    loc = d.get("location") if isinstance(d.get("location"), dict) else {}
    return {
        "state": d.get("state") or "unknown",
        "arrive_at": int(d.get("arrive_at") or 0),
        "server_now": int(d.get("server_now") or 0),
        "duration_hours": d.get("duration_hours") or loc.get("duration_hours") or 0,
        # 奖励在派出时即确定（稀有度决定），到点后领取
        "reward_credit": d.get("reward_credit") or 0,
        "daily_limit_reached": bool(d.get("daily_limit_reached")),
        "location": loc.get("name"),
        "raw": d,
    }


def travel_locations(transport) -> list:
    resp = _parse(*transport.request("GET", TRAVEL_CONFIG_PATH))
    if not _ok(resp):
        return []
    locs = _data(resp).get("locations")
    return locs if isinstance(locs, list) else []


def travel_depart(transport, location_id: int) -> dict:
    status, text = transport.request("POST", TRAVEL_DEPART_PATH,
                                     {"location_id": int(location_id)})
    resp = _parse(status, text)
    msg = _msg(resp)
    if not _ok(resp):
        low = msg.lower()
        if "no active buddy" in low:
            raise ApiError("没有可旅行的猫猫（需先在成长计划里获得 Buddy）")
        if "limit" in low:
            return {"action": "limit", "msg": msg}
        raise ApiError("派出失败：%s" % (msg or "未知原因"))
    d = _data(resp)
    loc = d.get("location") if isinstance(d.get("location"), dict) else {}
    # depart 响应里 duration_hours 可能缺省或为 0，location 内同名字段更可靠
    hours = d.get("duration_hours") or loc.get("duration_hours") or 0
    return {
        "action": "departed",
        "location": loc.get("name") or "",
        "duration_hours": hours,
        "arrive_at": int(d.get("arrive_at") or 0),
        "msg": msg or "已派出",
    }


def travel_claim(transport) -> dict:
    status, text = transport.request("POST", TRAVEL_CLAIM_PATH, {})
    resp = _parse(status, text)
    msg = _msg(resp)
    if not _ok(resp):
        raise ApiError("领取旅行奖励失败：%s" % (msg or "未知原因"))
    d = _data(resp)
    return {
        "action": "claimed",
        "credit": d.get("reward_credit") or d.get("credit") or 0,
        "msg": msg or "领取成功",
    }
