"""主流程与命令行入口。

流程（先领后派，幂等）：
  1. 每日签到：查状态 → 未签则领；已签直接跳过
  2. 猫猫旅行：查状态 →
       idle                        → 随机选地点派出
       traveling/arrived 且已到点   → 领取奖励 → 未达上限则再次派出
       traveling 未到点             → 记录剩余时间，等下次运行

定时任务可任意重复执行：两个动作都幂等，不会重复加分。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime

from . import __version__, api, notify

LOG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wbauto",
                        "run.log")


def _fmt_ts(ts: int) -> str:
    if not ts:
        return "?"
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def _remain(arrive_at: int, now: int) -> str:
    left = max(0, arrive_at - now)
    return "%dh%02dm" % (left // 3600, (left % 3600) // 60)


def run_checkin(transport) -> dict:
    try:
        return api.do_checkin(transport)
    except api.ApiError as exc:
        return {"action": "failed", "msg": str(exc), "auth_error": exc.auth}


def run_travel(transport, location: int | None = None,
               redepart: bool = True) -> dict:
    """旅行状态机。返回 {action, msg, ...}。"""
    try:
        st = api.travel_status(transport)
    except api.ApiError as exc:
        return {"action": "failed", "msg": str(exc), "auth_error": exc.auth}

    state = st["state"]
    now, arrive_at = st["server_now"] or int(time.time()), st["arrive_at"]
    out = {"state": state, "daily_limit_reached": st["daily_limit_reached"]}

    if state == "idle":
        if st["daily_limit_reached"]:
            out.update(action="limit", msg="今日旅行次数已达上限")
            return out
        return _depart(transport, location, out)

    if state in ("traveling", "arrived", "finished"):
        arrived = state in ("arrived", "finished") or (arrive_at and now >= arrive_at)
        if not arrived:
            out.update(action="waiting",
                       msg="旅行中，剩余 %s（%s 到达）"
                           % (_remain(arrive_at, now), _fmt_ts(arrive_at)),
                       arrive_at=arrive_at)
            return out
        try:
            claim = api.travel_claim(transport)
        except api.ApiError as exc:
            out.update(action="failed", msg=str(exc), auth_error=exc.auth)
            return out
        out.update(action="claimed", credit=claim["credit"],
                   msg="领取旅行奖励 +%s 积分" % claim["credit"])
        if redepart and not st["daily_limit_reached"]:
            again = _depart(transport, location, {})
            if again.get("action") == "departed":
                out["msg"] += "；已再次派出（%s，%s 到达）" % (
                    again.get("location") or "", _fmt_ts(again.get("arrive_at", 0)))
            elif again.get("action") == "limit":
                out["msg"] += "；今日已达上限，不再派出"
        return out

    out.update(action="unknown", msg="未知旅行状态：%s" % state)
    return out


def _depart(transport, location: int | None, out: dict) -> dict:
    loc_id = location
    if loc_id is None:
        locs = api.travel_locations(transport)
        loc_id = random.choice(locs).get("id") if locs else 1
    try:
        res = api.travel_depart(transport, loc_id)
    except api.ApiError as exc:
        out.update(action="failed", msg=str(exc), auth_error=exc.auth)
        return out
    if res["action"] == "limit":
        out.update(action="limit", msg=res["msg"])
        return out
    out.update(action="departed", location=res["location"],
               duration_hours=res["duration_hours"],
               arrive_at=res["arrive_at"],
               msg="已派出：%s（%s 小时），%s 到达"
                   % (res["location"] or "未知地点", res["duration_hours"],
                      _fmt_ts(res["arrive_at"])))
    return out


def write_log(result: dict) -> None:
    """追加一行运行记录（不含任何凭据）。失败静默。"""
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        parts = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "status=%s" % result.get("status"),
                 "checkin=%s" % (result.get("checkin") or {}).get("action"),
                 "travel=%s" % (result.get("travel") or {}).get("action")]
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(" | ".join(parts) + "\n")
    except OSError:
        pass


def summarize(result: dict) -> str:
    lines = ["WorkBuddy 每日积分 · %s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
             "通道：%s" % result.get("channel", "?")]
    ck = result.get("checkin")
    if ck:
        detail = ck.get("msg") or ck.get("action")
        if ck.get("credit"):
            detail += "（+%s）" % ck["credit"]
        if ck.get("streak_days"):
            detail += "，连续 %s 天" % ck["streak_days"]
        if ck.get("total_credits") is not None:
            detail += "，余额 %s" % ck["total_credits"]
        lines.append("签到：%s" % detail)
    tv = result.get("travel")
    if tv:
        lines.append("旅行：%s" % (tv.get("msg") or tv.get("action")))
    return "\n".join(lines)


def diagnose() -> dict:
    """环境自检：只读，不触发任何写操作。"""
    rep = {"version": __version__, "python": sys.version.split()[0],
           "wbipc": {}, "token": {}, "notify": {}}
    try:
        from .wbipc import WbipcError, open_client
        client = open_client(timeout=8, client_version=__version__)
        rep["wbipc"] = {"available": True, "epoch": client.epoch}
        client.close()
    except Exception as exc:
        rep["wbipc"] = {"available": False, "reason": str(exc)[:200]}
    rep["token"] = {
        "refresh_token": bool(os.environ.get("WB_REFRESH_TOKEN")),
        "access_token": bool(os.environ.get("WB_ACCESS_TOKEN")),
    }
    cfg = notify.load_config()
    rep["notify"] = {
        "channels": [k for k in notify.CHANNELS if cfg.get(k)],
        "success_notify": bool(cfg.get("success_notify")),
    }
    return rep


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="wbauto",
        description="WorkBuddy 每日积分自动化：签到 + 派猫猫旅行（幂等，可重复执行）",
    )
    ap.add_argument("--channel", choices=["auto", "wbipc", "token"],
                    default="auto", help="通道：auto 优先本机客户端，失败回落令牌")
    ap.add_argument("--no-checkin", action="store_true", help="跳过签到")
    ap.add_argument("--no-travel", action="store_true", help="跳过猫猫旅行")
    ap.add_argument("--no-redepart", action="store_true",
                    help="领完奖励后不再自动派出")
    ap.add_argument("--location", type=int, metavar="ID",
                    help="指定旅行地点 id（默认随机）")
    ap.add_argument("--check-only", action="store_true",
                    help="只查询状态，不执行任何写操作")
    ap.add_argument("--no-notify", action="store_true", help="不推送")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--diagnose", action="store_true", help="环境自检")
    ap.add_argument("--version", action="version", version="wbauto " + __version__)
    args = ap.parse_args(argv)

    if args.diagnose:
        print(json.dumps(diagnose(), ensure_ascii=False, indent=2))
        return 0

    result = {"status": "ok", "channel": "", "checkin": None, "travel": None}
    try:
        transport = api.make_transport(args.channel)
    except api.ApiError as exc:
        result.update(status="error", error=str(exc), auth_error=exc.auth)
        transport = None

    if transport is not None:
        result["channel"] = transport.name
        if args.check_only:
            try:
                st = api.checkin_status(transport)
                result["checkin"] = {"action": "status", "checked_in": st["checked_in"],
                                     "streak_days": st["streak_days"],
                                     "total_credits": st["total_credits"],
                                     "msg": "今日已签" if st["checked_in"] else "今日未签"}
                tv = api.travel_status(transport)
                if tv["state"] == "idle":
                    tmsg = "空闲，可派出" if not tv["daily_limit_reached"] else "空闲，今日已达上限"
                elif tv["arrive_at"] and tv["server_now"] < tv["arrive_at"]:
                    tmsg = ("旅行中（%s），剩余 %s，%s 到达，预计 +%s 积分"
                            % (tv["location"] or "?", _remain(tv["arrive_at"], tv["server_now"]),
                               _fmt_ts(tv["arrive_at"]), tv["reward_credit"]))
                else:
                    tmsg = "已到达，可领取 +%s 积分" % tv["reward_credit"]
                result["travel"] = {"action": "status", "state": tv["state"],
                                    "location": tv["location"],
                                    "arrive_at": tv["arrive_at"],
                                    "reward_credit": tv["reward_credit"],
                                    "daily_limit_reached": tv["daily_limit_reached"],
                                    "msg": tmsg}
            except api.ApiError as exc:
                result.update(status="error", error=str(exc), auth_error=exc.auth)
        else:
            if not args.no_checkin:
                result["checkin"] = run_checkin(transport)
            if not args.no_travel:
                result["travel"] = run_travel(transport, args.location,
                                              redepart=not args.no_redepart)
        transport.close()

    failed = [k for k in ("checkin", "travel")
              if isinstance(result.get(k), dict) and result[k].get("action") == "failed"]
    if failed or result["status"] == "error":
        result["status"] = "error"

    write_log(result)

    if not args.no_notify:
        cfg = notify.load_config()
        should = result["status"] == "error" or cfg.get("success_notify")
        if should:
            title = ("WorkBuddy 积分 · 失败" if result["status"] == "error"
                     else "WorkBuddy 积分 · 完成")
            body = summarize(result) if result["status"] != "error" else (
                summarize(result) + "\n原因：" + str(result.get("error") or ""))
            result["notify"] = notify.push(title, body, cfg)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(summarize(result))
        if result["status"] == "error":
            print("错误：%s" % (result.get("error") or
                              "；".join(str(result[k].get("msg")) for k in failed)),
                  file=sys.stderr)
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
