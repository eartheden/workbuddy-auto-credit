"""运行计划：把「下次该什么时候动」算成确定的时间点，并落盘。

确定性来源（实测 2026-12，客户端 5.12.3）：
  · 签到与旅行次数均在本地时间 00:00 重置
  · 旅行时长 1-4 小时随机，但 depart 响应给出精确 arrive_at
  · 奖励在到达后领取；客户端在到达时写消息中心通知（claim_status=unclaimed）

因此每天只有两个确定的动作点：
  1. reset 后（00:00 之后）：签到 + 派出猫猫
  2. arrive_at + 缓冲：领取奖励

本模块把第 2 点持久化到状态文件，让调度方可以在到点前零成本判断，
而不是固定间隔盲跑。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime

STATE_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wbauto",
                          "state.json")

# 到达后延迟领取的缓冲（秒）。避开整点、降低被判脚本特征的概率
CLAIM_BUFFER_MIN = 90
CLAIM_BUFFER_MAX = 420


def load_state(path: str | None = None) -> dict:
    p = path or STATE_PATH
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: str | None = None) -> None:
    p = path or STATE_PATH
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.chmod(p, 0o600)
    except OSError:
        pass


def record_travel(state: dict, depart_at: int, arrive_at: int,
                  record_id: int = 0, credit: int = 0,
                  buffer: int | None = None) -> dict:
    """派出后记录计划。buffer 为 None 时按固定策略生成（确定性，非随机）。"""
    if buffer is None:
        buffer = CLAIM_BUFFER_MIN
    travel = {
        "record_id": record_id,
        "depart_at": depart_at,
        "arrive_at": arrive_at,
        "claim_at": arrive_at + buffer,
        "reward_credit": credit,
        "claimed": False,
        "claimed_at": 0,
    }
    state["travel"] = travel
    return state


def mark_claimed(state: dict, credit: int = 0, ts: int | None = None) -> dict:
    travel = state.setdefault("travel", {})
    travel["claimed"] = True
    travel["claimed_at"] = ts or int(time.time())
    if credit:
        travel["reward_credit"] = credit
    return state


def record_checkin(state: dict, day: str, streak: int = 0,
                   credits: int | None = None) -> dict:
    state["checkin"] = {"day": day, "streak_days": streak,
                        "total_credits": credits}
    return state


def next_action(state: dict, now: int | None = None) -> dict:
    """根据状态算出下一个确定的动作点。

    返回 {action, at, reason, wait_seconds}。
    action: checkin（签到+派出）| claim（领取奖励）| none（今日无事）
    """
    now = now or int(time.time())
    travel = state.get("travel") or {}
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    ck = state.get("checkin") or {}

    # 有在途旅行且未领取 → 到点领取优先
    if travel and not travel.get("claimed") and travel.get("arrive_at"):
        claim_at = int(travel.get("claim_at") or travel["arrive_at"])
        if now >= claim_at:
            return {"action": "claim", "at": claim_at, "wait_seconds": 0,
                    "reason": "猫猫已到达，可领取 +%s 积分"
                              % travel.get("reward_credit", "?")}
        return {"action": "claim", "at": claim_at,
                "wait_seconds": claim_at - now,
                "reason": "猫猫旅行中，%s 后可领取"
                          % datetime.fromtimestamp(claim_at).strftime("%H:%M")}

    # 今天还没签到 → 签到 + 派出
    if ck.get("day") != today:
        return {"action": "checkin", "at": now, "wait_seconds": 0,
                "reason": "今日（%s）尚未签到" % today}

    # 今天已签且无在途旅行 → 今日任务完成
    return {"action": "none", "at": 0, "wait_seconds": 0,
            "reason": "今日签到与旅行均已完成"}
