# Codex Reset Timer

**Use each Codex reset credit 30 minutes before it expires.** A local macOS timer for the reset credits shown in Codex `/usage`.

Preview the exact times first. Enable automatic redemption once and the timer also picks up future credits on the same account.

[中文说明](#中文说明) · [Safety](#safety) · [Tests](#tests)

## Quick start

You'll need macOS, Python 3.9+ and a signed-in Codex CLI that exposes reset credit details. The timer uses the Python standard library. The CLI interface was checked with Codex 0.177.3.

```sh
git clone https://github.com/GitZhangChi/codex-reset-timer.git
cd codex-reset-timer
python3 codex_reset_timer.py plan
```

Example preview, in your local time zone

```text
Expiring credits: 1
  Redeem 2027-01-15T08:30:12+01:00   Expires 2027-01-15T09:00:12+01:00
```

**Installing authorizes real redemptions.** If a credit already has less than 30 minutes left, the first check can use it immediately. With the Mac logged in and online, run once

```sh
python3 codex_reset_timer.py install --auto-redeem
```

| Command | Effect |
| --- | --- |
| `python3 codex_reset_timer.py` | Read the live schedule without spending credits |
| `python3 codex_reset_timer.py status` | Show the local timer, last check, scheduled times and log path |
| `python3 codex_reset_timer.py uninstall` | Stop the timer and remove the installed script and state. The local log remains. |

The installer takes a snapshot of the script and uses the current Python and Codex executables. Use a stable Python installation. To upgrade, change accounts or replace a missing executable, uninstall and install again.

## How it works

1. A user-level macOS LaunchAgent wakes every five minutes. Most runs only read a small local file. It normally asks the Codex CLI for new credits about once an hour.
2. When a redemption is approaching, the timer waits locally and reads fresh details shortly before the target second. It sends a request only inside the final 30 minutes of the credit's lifetime.
3. Codex decides whether a rate-limit window is eligible. Look for `reset` or `alreadyRedeemed` in the local log. An unavailable service or an ineligible window can be retried while the same credit remains available.

Keep the Mac awake, online and signed in. If the Mac wakes late, the next check can catch up while a credit is still valid. Scheduling is best effort. A short-lived credit issued between checks, incomplete details, a changed CLI protocol or an expired login can prevent redemption.

## Safety

- Only available `codexRateLimits` credits with an explicit ID and expiry are eligible. The timer skips credits without an expiry and refuses to redeem on a different account.
- Each request names a specific credit. Retries reuse its idempotency key. A local file lock prevents concurrent runs.
- The script uses `codex app-server --stdio` for `account/rateLimits/read` and `account/rateLimitResetCredit/consume`. Codex manages sign-in. The timer never asks you to paste a token.
- The local directory `~/Library/Application Support/codex-reset-timer/` holds the script, timestamps, account fingerprint, completion keys, lock and event log. The timer omits raw account and credit IDs from its state and logs.
- The schedule lives in `~/Library/LaunchAgents/io.github.codex-reset-timer.plist`. No open terminal or running chat is required.

This is an independent utility. The Codex app-server interface is experimental.

## Tests

```sh
python3 -m unittest -v
```

The tests use a simulated clock and fake credits. They run offline without a Codex account.

## 中文说明

自动在每张 Codex 重置卡到期前 30 分钟尝试使用。只处理当前账号下有明确到期时间的卡，后续新发的卡也会自动纳入。

按上方 Quick start 下载代码，先用 `python3 codex_reset_timer.py plan` 只读预览。确认时间后执行 `python3 codex_reset_timer.py install --auto-redeem`。如果有卡已经进入最后半小时，安装后可能立即使用。

- 查看任务和日志位置用 `python3 codex_reset_timer.py status`。日志中的 `reset` 表示重置成功，`alreadyRedeemed` 表示同一次兑换已成功处理。
- 关闭自动兑换用 `python3 codex_reset_timer.py uninstall`。更换账号或升级脚本时，先卸载再安装。
- 请保持 Mac 开机、联网并登录，Codex 登录也要有效。每 5 分钟检查本地时间表，通常每小时查询一次新卡。睡眠或断网后会在有效期内补试，实际能否重置由 Codex 决定。
