"""主流程与命令行入口。

确定性调度（实测规则，见 plan.py）：
  · 签到与旅行次数均在本地时间 00:00 重置
  · 旅行时长 1-4 小时随机，但 depart 响应给出精确 arrive_at

因此每天只有两个确定的动作点：
  1. 重置后（00:00 之后）→ 签到 + 派出猫猫
  2. arrive_at + 缓冲    → 领取奖励

所有动作幂等：重复执行不会重复加分，也不会扣分。

推荐调度（不必固定间隔轮询）：
  00:10  python -m wbauto --wait   签到 + 派出 + 阻塞到点领取，一次闭环
  06:30  python -m wbauto          兜底：补签 / 补领（前面中断时生效）
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime

from . import __version__, api, notify, plan

LOG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wbauto",
                        "run.log")

# 到达后延迟领取的缓冲（秒），避开整点
CLAIM_BUFFER = 120
# --wait 最多阻塞时长（秒）。超过则退出并写计划，由兜底任务接手
WAIT_MAX_DEFAULT = 5 * 3600


def _fmt_ts(ts: int) -> str:
    if not ts:
        return "?"
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def _remain(arrive_at: int, now: int) -> str:
    left = max(0, arrive_at - now)
    return "%dh%02dm" % (left // 3600, (left % 3600) // 60)


def _today(ts: int | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 动作

def run_checkin(transport) -> dict:
    try:
        return api.do_checkin(transport)
    except api.ApiError as exc:
        return {"action": "failed", "msg": str(exc), "auth_error": exc.auth}


def run_travel(transport, location: int | None = None,
               redepart: bool = True, claim_only: bool = False) -> dict:
    """旅行状态机。以接口状态为准，不依赖本地缓存。

    claim_only=True 时只领取已到达的奖励，不派出（用于兜底任务）。
    """
    try:
        st = api.travel_status(transport)
    except api.ApiError as exc:
        return {"action": "failed", "msg": str(exc), "auth_error": exc.auth}

    state = st["state"]
    now = st["server_now"] or int(time.time())
    arrive_at = st["arrive_at"]
    out = {"state": state, "daily_limit_reached": st["daily_limit_reached"],
           "arrive_at": arrive_at, "reward_credit": st["reward_credit"],
           "location": st["location"], "server_now": now}

    if state == "idle":
        if st["daily_limit_reached"]:
            out.update(action="limit", msg="今日旅行次数已达上限")
            return out
        if claim_only:
            out.update(action="idle", msg="猫猫空闲，无奖励可领")
            return out
        return _depart(transport, location, out, now)

    if state in ("traveling", "arrived", "finished"):
        arrived = state in ("arrived", "finished") or (arrive_at and now >= arrive_at)
        if not arrived:
            out.update(action="waiting",
                       msg="旅行中（%s），%s 到达，剩余 %s，预计 +%s 积分"
                           % (st["location"] or "?", _fmt_ts(arrive_at),
                              _remain(arrive_at, now), st["reward_credit"]))
            return out
        try:
            claim = api.travel_claim(transport)
        except api.ApiError as exc:
            out.update(action="failed", msg=str(exc), auth_error=exc.auth)
            return out
        out.update(action="claimed", credit=claim["credit"],
                   msg="领取旅行奖励 +%s 积分" % claim["credit"])
        if redepart and not claim_only and not st["daily_limit_reached"]:
            again = _depart(transport, location, {}, now)
            if again.get("action") == "departed":
                out["redepart"] = again
                out["msg"] += "；已再次派出（%s，%s 到达）" % (
                    again.get("location") or "", _fmt_ts(again.get("arrive_at", 0)))
            elif again.get("action") == "limit":
                out["msg"] += "；今日已达上限，不再派出"
        return out

    out.update(action="unknown", msg="未知旅行状态：%s" % state)
    return out


def _depart(transport, location: int | None, out: dict, now: int) -> dict:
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


# ---------------------------------------------------------------- 计划

def sync_state(result: dict) -> dict:
    """把本次接口结果同步进本地计划文件。"""
    state = plan.load_state()
    ck = result.get("checkin") or {}
    if ck.get("action") in ("checked_in", "already"):
        plan.record_checkin(state, _today(), ck.get("streak_days") or 0,
                            ck.get("total_credits"))
    tv = result.get("travel") or {}
    if tv.get("action") == "departed":
        plan.record_travel(state, depart_at=tv.get("server_now") or int(time.time()),
                           arrive_at=tv.get("arrive_at") or 0,
                           credit=tv.get("reward_credit") or 0, buffer=CLAIM_BUFFER)
    elif tv.get("action") == "claimed":
        plan.mark_claimed(state, tv.get("credit") or 0)
    plan.save_state(state)
    return state


def compute_next(result: dict, state: dict | None = None) -> dict:
    """以接口结果为准算出下一个确定动作点。

    只读结果（action=status）同样适用，因此 --plan 也能给出权威答案。
    """
    now = int(time.time())
    tv = result.get("travel") or {}
    ck = result.get("checkin") or {}
    tv_action = tv.get("action")
    ck_action = ck.get("action")

    if result.get("status") == "error":
        return {"action": "retry", "at": now + 1800, "wait_seconds": 1800,
                "reason": "本次执行失败，建议 30 分钟后重试"}

    # 在途旅行 → 到达时刻 + 缓冲就是下一个动作点（唯一确定的时间）
    arrive_at = int(tv.get("arrive_at") or 0)
    arrived = (tv_action == "claimed" or
               (tv.get("state") in ("arrived", "finished")) or
               (arrive_at and now >= arrive_at))
    in_flight = tv_action in ("waiting", "departed") or (
        tv_action == "status" and tv.get("state") == "traveling")
    if in_flight and arrive_at and not arrived:
        at = arrive_at + CLAIM_BUFFER
        return {"action": "claim", "at": at, "wait_seconds": max(0, at - now),
                "reason": "%s 领取 +%s 积分（到达 %s）"
                          % (_fmt_ts(at), tv.get("reward_credit", "?"),
                             _fmt_ts(arrive_at))}
    if arrived and tv_action != "claimed" and tv.get("reward_credit"):
        return {"action": "claim", "at": now, "wait_seconds": 0,
                "reason": "猫猫已到达，可立即领取 +%s 积分" % tv["reward_credit"]}

    # 今日未签到 → 立即签
    checked = ck_action in ("checked_in", "already") or (
        ck_action == "status" and ck.get("checked_in"))
    if not checked and not ck.get("skipped"):
        return {"action": "checkin", "at": now, "wait_seconds": 0,
                "reason": "今日（%s）尚未签到" % _today()}

    # 已签但猫猫空闲且未达上限 → 立即派出
    idle_free = (tv.get("state") == "idle" or tv_action in ("idle",)) and \
        not tv.get("daily_limit_reached")
    if idle_free:
        return {"action": "depart", "at": now, "wait_seconds": 0,
                "reason": "猫猫空闲，今日次数未用，可派出"}

    return {"action": "none", "at": 0, "wait_seconds": 0,
            "reason": "今日签到与旅行均已完成"}


# ---------------------------------------------------------------- 辅助

def write_log(result: dict) -> None:
    """追加一行运行记录（不含任何凭据）。失败静默。"""
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        nxt = result.get("next") or {}
        parts = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "status=%s" % result.get("status"),
                 "checkin=%s" % (result.get("checkin") or {}).get("action"),
                 "travel=%s" % (result.get("travel") or {}).get("action"),
                 "next=%s@%s" % (nxt.get("action", "-"), _fmt_ts(nxt.get("at", 0)))]
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(" | ".join(parts) + "\n")
    except OSError:
        pass


def summarize(result: dict) -> str:
    lines = ["WorkBuddy 每日积分 · %s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
             "通道：%s" % (result.get("channel") or "-")]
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
    nxt = result.get("next")
    if nxt and nxt.get("action") != "none":
        lines.append("下次动作：%s（%s）" % (nxt["reason"],
                                        _fmt_ts(nxt["at"]) if nxt.get("at") else "立即"))
    elif nxt:
        lines.append("下次动作：无（%s）" % nxt["reason"])
    return "\n".join(lines)


def diagnose() -> dict:
    """环境自检：只读，不触发任何写操作。"""
    rep = {"version": __version__, "python": sys.version.split()[0],
           "wbipc": {}, "token": {}, "notify": {}, "state": {}}
    try:
        from .wbipc import open_client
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
    state = plan.load_state()
    rep["state"] = {"path": plan.STATE_PATH,
                    "next": plan.next_action(state)}
    return rep


# ---------------------------------------------------------------- 入口

def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="wbauto",
        description="WorkBuddy 每日积分：签到 + 派猫猫旅行（确定性调度，幂等）",
    )
    ap.add_argument("--channel", choices=["auto", "wbipc", "token"],
                    default="auto", help="通道：auto 优先本机客户端，失败回落令牌")
    ap.add_argument("--no-checkin", action="store_true", help="跳过签到")
    ap.add_argument("--no-travel", action="store_true", help="跳过猫猫旅行")
    ap.add_argument("--no-redepart", action="store_true",
                    help="领完奖励后不再自动派出")
    ap.add_argument("--claim-only", action="store_true",
                    help="只领取已到达的奖励，不派出（兜底任务用）")
    ap.add_argument("--location", type=int, metavar="ID",
                    help="指定旅行地点 id（默认随机）")
    ap.add_argument("--check-only", action="store_true",
                    help="只查询状态，不执行任何写操作")
    ap.add_argument("--plan", action="store_true",
                    help="只输出下一个确定动作点，不执行")
    ap.add_argument("--wait", action="store_true",
                    help="有在途旅行时阻塞到 arrive_at 再领取（一次闭环）")
    ap.add_argument("--wait-max", type=int, default=WAIT_MAX_DEFAULT,
                    metavar="SEC", help="--wait 最长阻塞秒数（默认 18000）")
    ap.add_argument("--no-notify", action="store_true", help="不推送")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--diagnose", action="store_true", help="环境自检")
    ap.add_argument("--version", action="version", version="wbauto " + __version__)
    args = ap.parse_args(argv)

    if args.diagnose:
        print(json.dumps(diagnose(), ensure_ascii=False, indent=2))
        return 0

    if args.plan:
        # 以接口为准算下一个动作点，不发任何写请求
        result = {"status": "ok", "channel": "", "checkin": None, "travel": None}
        try:
            transport = api.make_transport(args.channel)
            result["channel"] = transport.name
            _fill_status_only(transport, result)
            transport.close()
        except api.ApiError as exc:
            result.update(status="error", error=str(exc))
        nxt = compute_next(result)
        nxt["at_human"] = _fmt_ts(nxt["at"]) if nxt.get("at") else "立即"
        if args.json:
            print(json.dumps({"next": nxt, "status": result}, ensure_ascii=False,
                             indent=2))
        else:
            print("通道：%s" % (result.get("channel") or "-"))
            print("下次动作：%s（%s）" % (nxt["reason"], nxt["at_human"]))
            print("等待：%s" % (_remain(nxt["at"], int(time.time()))
                              if nxt.get("at") else "0"))
        return 0 if result["status"] == "ok" else 1

    result = {"status": "ok", "channel": "", "checkin": None, "travel": None}
    try:
        transport = api.make_transport(args.channel)
    except api.ApiError as exc:
        result.update(status="error", error=str(exc), auth_error=exc.auth)
        transport = None

    if transport is not None:
        result["channel"] = transport.name
        try:
            if args.check_only:
                _fill_status_only(transport, result)
            else:
                _run_actions(transport, result, args)
                # --wait：有在途旅行则阻塞到点再领，一次运行闭环
                if args.wait and _needs_wait(result):
                    _wait_and_claim(transport, result, args)
        except api.ApiError as exc:
            result.update(status="error", error=str(exc), auth_error=exc.auth)
        finally:
            transport.close()

    state = sync_state(result)
    # 只读查询不产生「下次动作」建议，避免误导
    result["next"] = ({} if args.check_only else compute_next(result, state))

    failed = [k for k in ("checkin", "travel")
              if isinstance(result.get(k), dict) and result[k].get("action") == "failed"]
    if failed or result["status"] == "error":
        result["status"] = "error"

    write_log(result)
    _notify(result, args)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(summarize(result))
        if result["status"] == "error":
            print("错误：%s" % (result.get("error") or
                              "；".join(str(result[k].get("msg")) for k in failed)),
                  file=sys.stderr)
    return 0 if result["status"] == "ok" else 1


def _run_actions(transport, result: dict, args) -> None:
    if not args.no_checkin:
        result["checkin"] = run_checkin(transport)
    if not args.no_travel:
        result["travel"] = run_travel(transport, args.location,
                                      redepart=not args.no_redepart,
                                      claim_only=args.claim_only)


def _needs_wait(result: dict) -> bool:
    tv = result.get("travel") or {}
    return tv.get("action") == "waiting" and bool(tv.get("arrive_at"))


def _wait_and_claim(transport, result: dict, args) -> None:
    """阻塞到 arrive_at + 缓冲后领取。上限 --wait-max，超时交兜底任务。"""
    tv = result["travel"]
    target = int(tv["arrive_at"]) + CLAIM_BUFFER
    now = int(time.time())
    delay = target - now
    if delay <= 0:
        return
    if delay > args.wait_max:
        tv["msg"] += "；等待时长 %s 超过上限，改由兜底任务领取" % _remain(target, now)
        return
    print("等待 %s 后领取（%s）…" % (_remain(target, now), _fmt_ts(target)),
          flush=True)
    try:
        time.sleep(delay)
    except KeyboardInterrupt:
        tv["msg"] += "；等待被中断"
        return
    result["travel"] = run_travel(transport, args.location,
                                  redepart=not args.no_redepart,
                                  claim_only=args.claim_only)


def _fill_status_only(transport, result: dict) -> None:
    st = api.checkin_status(transport)
    result["checkin"] = {"action": "status", "checked_in": st["checked_in"],
                         "streak_days": st["streak_days"],
                         "total_credits": st["total_credits"],
                         "msg": "今日已签" if st["checked_in"] else "今日未签"}
    tv = api.travel_status(transport)
    if tv["state"] == "idle":
        tmsg = "空闲，可派出" if not tv["daily_limit_reached"] else "空闲，今日已达上限"
    elif tv["arrive_at"] and tv["server_now"] < tv["arrive_at"]:
        tmsg = ("旅行中（%s），%s 到达，剩余 %s，预计 +%s 积分"
                % (tv["location"] or "?", _fmt_ts(tv["arrive_at"]),
                   _remain(tv["arrive_at"], tv["server_now"]), tv["reward_credit"]))
    else:
        tmsg = "已到达，可领取 +%s 积分" % tv["reward_credit"]
    result["travel"] = {"action": "status", "state": tv["state"],
                        "location": tv["location"], "arrive_at": tv["arrive_at"],
                        "reward_credit": tv["reward_credit"],
                        "daily_limit_reached": tv["daily_limit_reached"],
                        "msg": tmsg}


def _notify(result: dict, args) -> None:
    if args.no_notify:
        return
    cfg = notify.load_config()
    if result["status"] == "error" or cfg.get("success_notify"):
        title = ("WorkBuddy 积分 · 失败" if result["status"] == "error"
                 else "WorkBuddy 积分 · 完成")
        body = summarize(result)
        if result["status"] == "error":
            body += "\n原因：" + str(result.get("error") or "")
        result["notify"] = notify.push(title, body, cfg)


if __name__ == "__main__":
    sys.exit(main())
