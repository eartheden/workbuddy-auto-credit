"""状态机单元测试：全部用假传输层，不发任何真实请求。

运行：python -m tests.test_flow
"""

from __future__ import annotations

import json
import sys

sys.path.insert(0, ".")

from wbauto import api, cli  # noqa: E402


class FakeTransport:
    """按 (method, path) 返回预置响应，并记录写操作。"""

    name = "fake"

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls = []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        handler = self.routes.get((method, path))
        if handler is None:
            return 404, json.dumps({"code": 404, "msg": "not found"})
        return handler(self) if callable(handler) else handler

    def close(self):
        pass

    def wrote(self, path):
        return any(p == path and m == "POST" for m, p, _ in self.calls)


def ok(data):
    return 200, json.dumps({"code": 0, "msg": "OK", "data": data})


def status_route(**over):
    base = {"state": "idle", "arrive_at": 0, "server_now": 1000,
            "duration_hours": 0, "reward_credit": 0,
            "daily_limit_reached": False, "location": None}
    base.update(over)
    return lambda t: ok(base)


CHECKIN_STATUS = lambda t: ok({"active": True, "today_checked_in": False,  # noqa: E731
                               "streak_days": 5, "daily_credit": 100,
                               "total_credits": 500})
CHECKIN_OK = lambda t: ok({"credit": 100, "streak_days": 6})  # noqa: E731
CONFIG = lambda t: ok({"locations": [{"id": 1, "name": "咖啡馆"},  # noqa: E731
                                     {"id": 2, "name": "古镇客栈"}]})

FAILURES = []


def check(name, cond, extra=""):
    if cond:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s %s" % (name, extra))
        FAILURES.append(name)


def test_checkin_new():
    print("签到：今日未签 → 领取")
    after = {"active": True, "today_checked_in": True, "streak_days": 6,
             "daily_credit": 100, "total_credits": 600}
    state = {"n": 0}

    def status(t):
        state["n"] += 1
        return ok(after if state["n"] > 1 else
                  {"active": True, "today_checked_in": False, "streak_days": 5,
                   "daily_credit": 100, "total_credits": 500})

    t = FakeTransport({("POST", api.CHECKIN_STATUS_PATH): status,
                       ("POST", api.CHECKIN_PATH): CHECKIN_OK})
    res = api.do_checkin(t)
    check("action=checked_in", res["action"] == "checked_in", res)
    check("credit=100", res["credit"] == 100, res)
    check("余额取领取后", res["total_credits"] == 600, res)
    check("发了领取请求", t.wrote(api.CHECKIN_PATH))


def test_checkin_already():
    print("签到：今日已签 → 幂等跳过，不发领取请求")
    t = FakeTransport({("POST", api.CHECKIN_STATUS_PATH):
                       lambda t: ok({"active": True, "today_checked_in": True,
                                     "streak_days": 29, "total_credits": 2900})})
    res = api.do_checkin(t)
    check("action=already", res["action"] == "already", res)
    check("未发领取请求", not t.wrote(api.CHECKIN_PATH))


def test_checkin_code_10001():
    print("签到：接口返回 code 10001 → 视为幂等正常态")
    t = FakeTransport({
        ("POST", api.CHECKIN_STATUS_PATH): CHECKIN_STATUS,
        ("POST", api.CHECKIN_PATH): lambda t: (
            400, json.dumps({"code": 10001, "msg": "今天已签到，请明天再来"})),
    })
    res = api.do_checkin(t)
    check("action=already", res["action"] == "already", res)
    check("不算失败", "失败" not in res["msg"], res)


def test_checkin_inactive():
    print("签到：活动未开启 → 不发请求")
    t = FakeTransport({("POST", api.CHECKIN_STATUS_PATH):
                       lambda t: ok({"active": False, "total_credits": 100})})
    res = api.do_checkin(t)
    check("action=inactive", res["action"] == "inactive", res)
    check("未发领取请求", not t.wrote(api.CHECKIN_PATH))


def test_travel_idle_depart():
    print("旅行：空闲 → 派出")
    t = FakeTransport({
        ("GET", api.TRAVEL_STATUS_PATH): status_route(),
        ("GET", api.TRAVEL_CONFIG_PATH): CONFIG,
        ("POST", api.TRAVEL_DEPART_PATH): lambda t: ok(
            {"location": {"name": "咖啡馆", "duration_hours": 2},
             "arrive_at": 8200, "duration_hours": 0}),
    })
    res = cli.run_travel(t, location=1)
    check("action=departed", res["action"] == "departed", res)
    check("时长取 location 兜底", res["duration_hours"] == 2, res)
    check("指定地点生效", t.wrote(api.TRAVEL_DEPART_PATH))


def test_travel_waiting():
    print("旅行：未到点 → 等待，不发写请求")
    t = FakeTransport({("GET", api.TRAVEL_STATUS_PATH): status_route(
        state="traveling", arrive_at=8200, server_now=1000,
        location={"name": "健身房"}, reward_credit=10)})
    res = cli.run_travel(t)
    check("action=waiting", res["action"] == "waiting", res)
    check("未领取", not t.wrote(api.TRAVEL_CLAIM_PATH))
    check("未派出", not t.wrote(api.TRAVEL_DEPART_PATH))


def test_travel_claim_and_redepart():
    print("旅行：已到点 → 领取 + 再次派出")
    t = FakeTransport({
        ("GET", api.TRAVEL_STATUS_PATH): status_route(
            state="traveling", arrive_at=8200, server_now=9000,
            location={"name": "健身房"}, reward_credit=10),
        ("POST", api.TRAVEL_CLAIM_PATH): lambda t: ok({"reward_credit": 10}),
        ("GET", api.TRAVEL_CONFIG_PATH): CONFIG,
        ("POST", api.TRAVEL_DEPART_PATH): lambda t: ok(
            {"location": {"name": "古镇客栈", "duration_hours": 3},
             "arrive_at": 20000}),
    })
    res = cli.run_travel(t, location=2)
    check("action=claimed", res["action"] == "claimed", res)
    check("credit=10", res["credit"] == 10, res)
    check("已再次派出", t.wrote(api.TRAVEL_DEPART_PATH))
    check("摘要含再派", "再次派出" in res["msg"], res)


def test_travel_claim_no_redepart():
    print("旅行：已到点 + 今日达上限 → 只领取不派出")
    t = FakeTransport({
        ("GET", api.TRAVEL_STATUS_PATH): status_route(
            state="arrived", arrive_at=8200, server_now=9000,
            daily_limit_reached=True, reward_credit=8),
        ("POST", api.TRAVEL_CLAIM_PATH): lambda t: ok({"reward_credit": 8}),
    })
    res = cli.run_travel(t)
    check("action=claimed", res["action"] == "claimed", res)
    check("未再派出", not t.wrote(api.TRAVEL_DEPART_PATH))


def test_travel_idle_limit():
    print("旅行：空闲但今日已达上限 → 不派出")
    t = FakeTransport({("GET", api.TRAVEL_STATUS_PATH):
                       status_route(daily_limit_reached=True)})
    res = cli.run_travel(t)
    check("action=limit", res["action"] == "limit", res)
    check("未派出", not t.wrote(api.TRAVEL_DEPART_PATH))


def test_travel_depart_limit_response():
    print("旅行：派出时接口报上限 → 归类为 limit 而非失败")
    t = FakeTransport({
        ("GET", api.TRAVEL_STATUS_PATH): status_route(),
        ("GET", api.TRAVEL_CONFIG_PATH): CONFIG,
        ("POST", api.TRAVEL_DEPART_PATH): lambda t: (
            400, json.dumps({"code": 40001, "msg": "daily limit reached"})),
    })
    res = cli.run_travel(t, location=1)
    check("action=limit", res["action"] == "limit", res)


def test_travel_no_buddy():
    print("旅行：没有可旅行的猫猫 → 明确提示")
    t = FakeTransport({
        ("GET", api.TRAVEL_STATUS_PATH): status_route(),
        ("GET", api.TRAVEL_CONFIG_PATH): CONFIG,
        ("POST", api.TRAVEL_DEPART_PATH): lambda t: (
            400, json.dumps({"code": 40002, "msg": "no active buddy"})),
    })
    res = cli.run_travel(t, location=1)
    check("action=failed", res["action"] == "failed", res)
    check("提示可读", "没有可旅行的猫猫" in res["msg"], res)


def test_travel_auth_error():
    print("旅行：HTTP 401 → 标记 auth_error")
    t = FakeTransport({("GET", api.TRAVEL_STATUS_PATH):
                       lambda t: (401, json.dumps({"code": 401, "msg": "unauthorized"}))})
    res = cli.run_travel(t)
    check("action=failed", res["action"] == "failed", res)
    check("auth_error=True", res.get("auth_error") is True, res)


def test_wbipc_proof_vector():
    print("wbipc：握手证明值自洽")
    from wbauto.wbipc import compute_proof, ticket_id
    p1 = compute_proof("tk", "client", "/e.sock", "cn", "sn")
    p2 = compute_proof("tk", "server", "/e.sock", "cn", "sn")
    check("两端标签不同", p1 != p2)
    check("确定性", p1 == compute_proof("tk", "client", "/e.sock", "cn", "sn"))
    check("ticket_id 16 位", len(ticket_id("tk")) == 16)
    check("换 nonce 结果变化",
          p1 != compute_proof("tk", "client", "/e.sock", "cn2", "sn"))


def test_next_action_determinism():
    """下一个动作点必须是确定的，不靠轮询猜。"""
    print("计划：按接口状态算出确定的下次动作")
    cases = [
        ("在途旅行 → 到点领取",
         {"status": "ok", "checkin": {"action": "already"},
          "travel": {"action": "waiting", "arrive_at": 1000,
                     "reward_credit": 10}}, "claim"),
        ("已到达未领 → 立即领取",
         {"status": "ok", "checkin": {"action": "already"},
          "travel": {"action": "status", "state": "arrived",
                     "reward_credit": 10}}, "claim"),
        ("今日未签 → 立即签到",
         {"status": "ok", "checkin": {"action": "status", "checked_in": False},
          "travel": {"action": "status", "state": "idle",
                     "daily_limit_reached": False}}, "checkin"),
        ("已签 + 空闲未达上限 → 立即派出",
         {"status": "ok", "checkin": {"action": "status", "checked_in": True},
          "travel": {"action": "status", "state": "idle",
                     "daily_limit_reached": False}}, "depart"),
        ("全部完成 → 无动作",
         {"status": "ok", "checkin": {"action": "already"},
          "travel": {"action": "limit", "state": "idle",
                     "daily_limit_reached": True}}, "none"),
        ("执行失败 → 定时重试",
         {"status": "error", "error": "boom"}, "retry"),
    ]
    for name, res, want in cases:
        got = cli.compute_next(res)["action"]
        check(name, got == want, "得到 %s" % got)
    # 在途旅行的动作点 = arrive_at + 固定缓冲，不是「下次轮询时」
    import time as _t
    future = int(_t.time()) + 3600
    nxt = cli.compute_next({"status": "ok", "checkin": {"action": "already"},
                            "travel": {"action": "waiting", "arrive_at": future,
                                       "reward_credit": 10}})
    check("动作点 = arrive_at + 缓冲",
          nxt["at"] == future + cli.CLAIM_BUFFER, nxt)
    check("等待秒数与动作点一致",
          abs(nxt["wait_seconds"] - (nxt["at"] - int(_t.time()))) <= 2, nxt)


def main():
    for fn in (test_checkin_new, test_checkin_already, test_checkin_code_10001,
               test_checkin_inactive, test_travel_idle_depart,
               test_travel_waiting, test_travel_claim_and_redepart,
               test_travel_claim_no_redepart, test_travel_idle_limit,
               test_travel_depart_limit_response, test_travel_no_buddy,
               test_travel_auth_error, test_wbipc_proof_vector,
               test_next_action_determinism):
        fn()
    print()
    if FAILURES:
        print("失败 %d 项：%s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
