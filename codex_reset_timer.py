#!/usr/bin/env python3
"""Preview Codex reset credits or schedule them locally with macOS launchd."""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

LEAD = 30 * 60
STEP = 5 * 60
REFRESH = 60 * 60
PREFETCH = 10
LABEL = "io.github.codex-reset-timer"
ROOT = Path.home() / "Library/Application Support/codex-reset-timer"
SCRIPT = ROOT / "codex_reset_timer.py"
STATE = ROOT / "state.json"
LOG = ROOT / "events.log"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
SERVICE = DOMAIN + "/" + LABEL


class TimerError(Exception):
    """Only raise this with text safe to print to a local log."""


def stamp(ts):
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def timeout(*_):
    raise TimerError("Codex RPC timed out")


@contextlib.contextmanager
def connection(executable):
    """Use a short-lived stdio client. Never log server messages or credentials."""
    process = subprocess.Popen(
        [executable, "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    sequence = 0

    def request(method, params, notify=False):
        nonlocal sequence
        sequence += 1
        message = {"method": method, "params": params}
        if not notify:
            message["id"] = sequence
        signal.alarm(40)
        try:
            print(json.dumps(message), file=process.stdin, flush=True)
            if notify:
                return
            for line in process.stdout:
                reply = json.loads(line)
                if reply.get("id") != sequence or "method" in reply:
                    continue
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise TimerError(f"Codex rejected {method}")
                return reply["result"]
            raise TimerError("Codex disconnected")
        finally:
            signal.alarm(0)

    previous = signal.signal(signal.SIGALRM, timeout)
    try:
        request(
            "initialize",
            {
                "clientInfo": {"name": "codex_reset_timer", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        request("initialized", {}, notify=True)
        yield request
    finally:
        signal.signal(signal.SIGALRM, previous)
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


def snapshot(rpc, expected=None):
    data = rpc("account/rateLimits/read", {"excludeResetCreditDetails": False})
    account = data.get("accountId")
    if not isinstance(account, str) or not account.strip():
        raise TimerError("No account identifier. Check codex login status.")
    fingerprint = hashlib.sha256(account.encode()).hexdigest()
    if expected is not None and fingerprint != expected:
        raise TimerError("Account changed. Skipping redemption.")
    summary = data.get("rateLimitResetCredits") or {}
    count = summary.get("availableCount")
    rows = summary.get("credits")
    if type(count) is not int or count < 0:
        raise TimerError("Reset credit data unavailable. Check your Codex CLI version.")
    if (rows is None or rows == []) and count == 0:
        return fingerprint, [], False
    if not isinstance(rows, list) or not rows or count == 0:
        raise TimerError("Credit details missing or inconsistent. Skipping redemption.")
    credits = {}
    for row in rows:
        expiry, credit = row.get("expiresAt"), row.get("id")
        if (
            row.get("status") != "available"
            or row.get("resetType") != "codexRateLimits"
            or type(expiry) is not int
            or not isinstance(credit, str)
            or not credit.strip()
        ):
            continue
        if credit in credits and credits[credit] != expiry:
            raise TimerError("Conflicting expiry times. Skipping redemption.")
        credits[credit] = expiry
    return fingerprint, sorted((ts, key) for key, ts in credits.items()), count > len(rows)


def attempt_key(account, credit):
    # A retry, even after losing the response or reinstalling, uses the same key.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"codex-reset-timer/{account}/{credit}"))


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
    os.replace(handle.name, path)


def save(state):
    atomic_write(STATE, json.dumps(state, sort_keys=True).encode())


def read_state():
    if not STATE.is_file():
        raise TimerError("Timer is not installed.")
    state = json.loads(STATE.read_text())
    if not state.get("account"):
        raise TimerError("Missing account binding.")
    return state


def wait_until(target):
    delay = target - time.time()
    if delay > STEP + 30:
        raise TimerError("Clock changed. Rechecking on the next tick.")
    if delay > 0:
        time.sleep(delay)


def tick(state, executable):
    """A local wake every five minutes. Only contact Codex when needed."""
    now = time.time()
    horizon = (int(now) // STEP + 1) * STEP + 20
    wake = min((ts - LEAD for ts in state["expires"]), default=float("inf"))
    if now < state["refresh"] <= now + REFRESH:
        if wake > horizon:
            return
        wait_until(wake - PREFETCH)

    attempted = set()
    while True:
        with connection(executable) as rpc:
            account, rows, partial = snapshot(rpc, state["account"])
            now = time.time()
            done = {k: ts for k, ts in state["done"].items() if ts > now}
            pending = []
            for ts, credit in rows:
                key = attempt_key(account, credit)
                if ts > now and key not in done:
                    pending.append((ts, credit, key))
            state.update(
                expires=[ts for ts, _, _ in pending],
                done=done,
                checked=int(now),
                refresh=int(now) + (STEP if partial else REFRESH),
            )
            save(state)
            print(
                stamp(now),
                "checked",
                len(pending),
                "expiring",
                "partial" if partial else "",
                flush=True,
            )
            # A request or a short wait can overlap the next launchd tick.
            horizon = (int(now) // STEP + 1) * STEP + 20
            upcoming = [
                (ts, credit, key)
                for ts, credit, key in pending
                if ts - LEAD <= horizon and key not in attempted
            ]
            if not upcoming:
                return
            expiry, credit, key = upcoming[0]
            target = expiry - LEAD
            if target - now <= PREFETCH:
                wait_until(target)
                sent_at = time.time()
                if not target <= sent_at < expiry:
                    return
                if sent_at - now > PREFETCH + 2:
                    # The machine slept after the read. Validate again first.
                    continue
                attempted.add(key)
                result = rpc(
                    "account/rateLimitResetCredit/consume",
                    {"creditId": credit, "idempotencyKey": key},
                )
                outcome = result.get("outcome")
                if outcome in ("reset", "alreadyRedeemed"):
                    state["done"][key] = expiry
                    save(state)
                elif outcome not in ("noCredit", "nothingToReset"):
                    raise TimerError("Unknown redemption result. Will recheck.")
                print(stamp(time.time()), outcome, "expires", stamp(expiry), flush=True)
                # Re-read before considering any other credit, including on retries.
                continue
        # Do not keep a Codex process open for a long wait.
        wait_until(target - PREFETCH)


def preview(executable):
    with connection(executable) as rpc:
        account, rows, partial = snapshot(rpc)
    expires = [ts for ts, _ in rows if ts > time.time()]
    print("Expiring credits:", len(expires))
    for ts in expires:
        print("  Redeem", stamp(ts - LEAD), "  Expires", stamp(ts))
    if partial:
        print("Codex returned a partial list. The timer will check again.")
    return {"account": account, "expires": expires, "refresh": 0, "done": {}}


def launch(*args):
    return (
        subprocess.run(
            ["/bin/launchctl", *args],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        ).returncode
        == 0
    )


def plist(executable):
    paths = [
        str(Path(executable).parent),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    env = {"PATH": os.pathsep.join(paths)}
    if os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.path.abspath(os.environ["CODEX_HOME"])
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-I", "-B", str(SCRIPT), "_tick", executable],
        "StartCalendarInterval": [{"Minute": m} for m in range(0, 60, STEP // 60)],
        "EnvironmentVariables": env,
        "WorkingDirectory": str(ROOT),
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "Umask": 0o077,
    }


def install(executable):
    if PLIST.exists() or launch("print", SERVICE):
        raise TimerError("Already installed. Uninstall before replacing the timer.")
    state = preview(executable)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(SCRIPT, Path(__file__).read_bytes())
    save(state)
    atomic_write(PLIST, plistlib.dumps(plist(executable)))
    if not launch("bootstrap", DOMAIN, str(PLIST)):
        PLIST.unlink()
        raise TimerError("launchd registration failed. Check your macOS login session.")
    if not launch("kickstart", SERVICE):
        raise TimerError("Registered, but initial check could not start. Check status.")
    print("Automatic redemption enabled for this account. Log:", LOG)


def uninstall():
    if launch("print", SERVICE) and not launch("bootout", SERVICE):
        raise TimerError("Could not stop the timer. Check launchctl.")
    for path in (PLIST, SCRIPT, STATE):
        path.unlink(missing_ok=True)
    print("Timer removed. Local log retained at", LOG)


def main():
    os.umask(0o077)
    if len(sys.argv) == 3 and sys.argv[1] == "_tick":
        with (ROOT / "tick.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            tick(read_state(), sys.argv[2])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("plan", help="read-only preview (default)")
    schedule = commands.add_parser("install", help="enable automatic redemption on macOS")
    schedule.add_argument(
        "--auto-redeem",
        action="store_true",
        required=True,
        help="spend each eligible credit 30 minutes before it expires",
    )
    commands.add_parser("status", help="show the local schedule and last check")
    commands.add_parser("uninstall", help="stop and remove the macOS timer")
    args = parser.parse_args()
    if args.command in ("install", "uninstall", "status") and sys.platform != "darwin":
        raise TimerError("Scheduling requires macOS.")
    if args.command == "uninstall":
        uninstall()
    elif args.command == "status":
        print("Loaded:", launch("print", SERVICE))
        state = read_state()
        print("Last check:", stamp(state["checked"]) if state.get("checked") else "pending")
        for ts in state["expires"]:
            print("  Redeem", stamp(ts - LEAD), "  Expires", stamp(ts))
        print("Log:", LOG)
    else:
        executable = shutil.which("codex")
        if not executable:
            raise TimerError("Install Codex CLI and sign in first.")
        executable = os.path.abspath(executable)
        if args.command == "install":
            install(executable)
        else:
            preview(executable)


if __name__ == "__main__":
    try:
        main()
    except TimerError as error:
        print(stamp(time.time()), error, file=sys.stderr)
        sys.exit(1)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        subprocess.SubprocessError,
    ) as error:
        # Raw errors may include a server response or an account identifier.
        print(
            stamp(time.time()),
            type(error).__name__,
            "Check installation and login.",
            file=sys.stderr,
        )
        sys.exit(1)
