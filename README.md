# WorkBuddy 每日积分自动化

自动完成 WorkBuddy「Buddy 加油站」每日签到，并全自动跑「派猫猫旅行」状态机（派出 → 到点领取 → 再派出）。

纯 Python 标准库，零第三方依赖。**默认通道不读取、不解密、不持有任何账号令牌**——请求由运行中的 WorkBuddy 桌面端代发。

## 能拿到什么

| 项目 | 收益 | 重置 | 说明 |
|---|---|---|---|
| 每日签到 | +100 / 天 | 00:00 | 断签清零，所以「不断」比「多领」重要 |
| 派猫猫旅行 | +5 ~ 10 / 天 | 00:00 | 每天 1 次；奖励由 Buddy 稀有度决定，UR 级实测满额 10 分 |

## 时间规则（实测）

确定性来自这两条规则，不需要轮询：

| 规则 | 值 |
|---|---|
| 签到 / 旅行次数重置 | 本地时间 **00:00** |
| 旅行时长 | 1 ~ 4 小时随机，但 `depart` 响应给出**精确 `arrive_at`** |
| 领取时机 | 到达后随时可领；客户端在到达时写消息中心通知（`claim_status=unclaimed`） |

所以每天只有**两个确定的动作点**：

1. 重置后（00:00 之后）→ 签到 + 派出猫猫
2. `arrive_at` + 缓冲 → 领取奖励

## 快速开始

```bash
git clone https://github.com/<you>/workbuddy-auto-credit.git
cd workbuddy-auto-credit

python3 -m wbauto --diagnose    # 环境自检（只读）
python3 -m wbauto --plan        # 下一个确定动作点（只读，不写）
python3 -m wbauto --check-only  # 当前状态（只读）
python3 -m wbauto               # 执行该执行的动作
python3 -m wbauto --wait        # 有在途旅行时阻塞到点再领，一次闭环
```

要求：Python 3.8+，WorkBuddy 桌面端已登录并在运行。

### `--plan` 输出示例

```
通道：wbipc
下次动作：12-08 01:36 领取 +10 积分（到达 12-08 01:34）（12-08 01:36）
等待：1h21m
```

## 两条通道

| 通道 | 触发方式 | 凭据 | 适用 |
|---|---|---|---|
| `wbipc`（默认） | 请求由桌面端本机 RPC 代发 | **零凭据** | 本机、客户端常开 |
| `token` | 环境变量令牌直连 | `WB_REFRESH_TOKEN` / `WB_ACCESS_TOKEN` | 云端、GitHub Actions、客户端未开 |

`--channel auto`（默认）先试 wbipc，客户端不可用时回落到 token。

### 为什么不直接读登录态文件

客户端 5.6.2 起把 `workbuddy-desktop.info` 里的 `accessToken` / `refreshToken` 换成了 AES-256-GCM 信封，解密密钥不落盘、只在运行中客户端的内存里。所以「读文件拿 token」在 macOS 上基本走不通，硬解又要读进程内存，既脆又危险。wbipc 让客户端自己鉴权，脚本完全不碰凭据。

## 定时执行

所有动作幂等：重复执行不会重复加分，也不会扣分。

**推荐：两个确定时间点，不轮询**

| 时间 | 命令 | 作用 |
|---|---|---|
| 00:10 | `python3 -m wbauto --wait` | 签到 + 派出 + 阻塞到 `arrive_at` 领取，一次闭环（最长 5h） |
| 05:30 | `python3 -m wbauto` | 兜底：补签 / 补领。00:10 派出的最晚 04:10 到达，05:30 必然已到点 |
| 09:30 | `python3 -m wbauto` | 末次兜底：覆盖 05:30 派出后的到达窗口 |

不要用固定小时间隔轮询——旅行到达时间由接口精确给出，盲跑只会增加请求量。

**macOS（launchd）**

```bash
bash scripts/install_macos.sh     # 00:10 / 05:30 / 09:30
bash scripts/uninstall_macos.sh
```

**Linux（crontab）**

```bash
bash scripts/install_cron.sh
```

**GitHub Actions（电脑关机也能领）**

1. 仓库 Settings → Secrets and variables → Actions
2. 添加 Secret `WB_REFRESH_TOKEN`（长效令牌，约 60 天有效）
3. `.github/workflows/daily.yml` 已内置 00:10 / 05:30 / 09:30 三个时间点

## 推送通知

默认只在**失败**时推送，成功播报需显式开启。配置 `~/.workbuddy/wbauto/notify.json`：

```json
{
  "enabled": true,
  "success_notify": false,
  "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx",
  "pushplus_token": "",
  "bark_url": "",
  "serverchan_sendkey": ""
}
```

同名环境变量（`WECOM_WEBHOOK` 等）优先级更高，GitHub Actions 里直接用 Secrets。

## 命令行

```
--channel auto|wbipc|token   通道选择
--no-checkin                 跳过签到
--no-travel                  跳过猫猫旅行
--no-redepart                领完奖励后不再自动派出
--claim-only                 只领取已到达的奖励，不派出
--location ID                指定旅行地点（默认随机）
--check-only                 只查询，不写
--plan                       输出下一个确定动作点（只读）
--wait                       有在途旅行时阻塞到 arrive_at 再领取
--wait-max SEC               --wait 最长阻塞秒数（默认 18000）
--no-notify                  不推送
--json                       输出 JSON
--diagnose                   环境自检
```

退出码：成功 0，失败 1。

## 运行测试

```bash
python3 -m tests.test_flow
```

全部用假传输层，不发任何真实请求。

## 状态机

```
签到：  查状态 → 未签则领 → 已签跳过（接口 code 10001 也算幂等正常态）

旅行：  idle                    → 随机选地点派出
        traveling 未到点         → 记录剩余时间，等下次运行
        traveling/arrived 到点   → 领取奖励 → 未达每日上限则再次派出
        idle 但 daily_limit     → 今日已达上限，跳过
```

## 安全约定

- 默认通道不接触任何凭据；token 通道的凭据只从环境变量读，永不写入仓库
- 日志（`~/.workbuddy/wbauto/run.log`）只记动作与状态，不含令牌
- 推送配置含密钥，只存本地或 GitHub Secrets
- 不修改客户端任何文件

## 免责声明

本项目是个人自用的第三方工具，与 WorkBuddy / CodeBuddy 官方无关联，未获授权或背书。仅限管理你自己名下的账号。使用第三方工具存在账号被限制、额度被调整等风险，后果自负。详见 [DISCLAIMER.md](DISCLAIMER.md)。

## 参考

接口与协议细节参考了以下开源项目，感谢先行者：

- [gaoren7716-lab/gaoren-workbuddy-checkin](https://github.com/gaoren7716-lab/gaoren-workbuddy-checkin) — wbipc 协议与接口字段笔记
- [hxroo6/wb-workbuddy-checkin](https://github.com/hxroo6/wb-workbuddy-checkin) — 猫猫旅行状态机
- [tslshuli/workbuddy-checkin-public](https://github.com/tslshuli/workbuddy-checkin-public) — 长效令牌刷新与日志脱敏
- [Coco-katarina/workbuddy-checkin](https://github.com/Coco-katarina/workbuddy-checkin) — 签到接口路径

本仓库代码为独立实现，未复制上述项目的代码。

## License

MIT
