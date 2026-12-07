"""结果推送。所有通道均为可选，未配置则静默跳过。

配置来源（按优先级）：
  1. 环境变量：WECOM_WEBHOOK / PUSHPLUS_TOKEN / BARK_URL / SERVERCHAN_SENDKEY
  2. 配置文件：~/.workbuddy/wbauto/notify.json

默认只在「失败」时推送；成功播报需显式开启（success_notify=true 或
环境变量 WB_SUCCESS_NOTIFY=1），避免定时任务每天打扰。
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".workbuddy", "wbauto",
                           "notify.json")
TIMEOUT = 10
CHANNELS = ("wecom_webhook", "pushplus_token", "bark_url", "serverchan_sendkey")
ENV_MAP = {
    "wecom_webhook": "WECOM_WEBHOOK",
    "pushplus_token": "PUSHPLUS_TOKEN",
    "bark_url": "BARK_URL",
    "serverchan_sendkey": "SERVERCHAN_SENDKEY",
}


def load_config() -> dict:
    cfg = {}
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = {}
    for key, env in ENV_MAP.items():
        val = (os.environ.get(env) or "").strip()
        if val:
            cfg[key] = val
    if (os.environ.get("WB_SUCCESS_NOTIFY") or "").strip() in ("1", "true", "yes"):
        cfg["success_notify"] = True
    return cfg


def _post_json(url: str, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        resp.read()


def _send_wecom(webhook: str, title: str, body: str) -> None:
    _post_json(webhook, {"msgtype": "markdown",
                         "markdown": {"content": "### %s\n%s" % (title, body)}})


def _send_pushplus(token: str, title: str, body: str) -> None:
    _post_json("https://www.pushplus.plus/send",
               {"token": token, "title": title, "content": body,
                "template": "markdown"})


def _send_bark(url: str, title: str, body: str) -> None:
    base = url.rstrip("/")
    full = "%s/%s/%s" % (base, urllib.parse.quote(title),
                         urllib.parse.quote(body))
    req = urllib.request.Request(full, method="GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        resp.read()


def _send_serverchan(sendkey: str, title: str, body: str) -> None:
    if sendkey.startswith("SCU"):
        url = "https://sc.ftqq.com/%s.send" % sendkey
        fields = {"text": title, "desp": body}
    else:
        url = "https://sctapi.ftqq.com/%s.send" % sendkey
        fields = {"title": title, "desp": body}
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        resp.read()


_SENDERS = {
    "wecom_webhook": _send_wecom,
    "pushplus_token": _send_pushplus,
    "bark_url": _send_bark,
    "serverchan_sendkey": _send_serverchan,
}


def push(title: str, body: str, cfg: dict | None = None) -> list:
    """向所有已配置通道推送。返回 [(通道, 成功/错误摘要)]，不含任何密钥。"""
    cfg = cfg if cfg is not None else load_config()
    results = []
    if cfg.get("enabled") is False:
        return results
    for key in CHANNELS:
        target = (cfg.get(key) or "").strip()
        if not target:
            continue
        try:
            _SENDERS[key](target, title, body)
            results.append((key, "ok"))
        except Exception as exc:  # 推送失败绝不影响主流程
            results.append((key, "failed: %s" % str(exc)[:80]))
    return results
