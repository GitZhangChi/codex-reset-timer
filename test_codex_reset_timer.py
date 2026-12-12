"""Offline tests. No Codex installation, login, or real credits required."""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_reset_timer as timer

NOW = 1_800_000_000  # An exact five-minute boundary
READ = "account/rateLimits/read"
SPEND = "account/rateLimitResetCredit/consume"


def card(key="test-card", due=0, **extra):
    return {
        "id": key,
        "status": "available",
        "resetType": "codexRateLimits",
        "expiresAt": NOW + timer.LEAD + due,
        **extra,
    }


class TimerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = NOW
        self.rows = [card()]
        self.account = "test-account"
        self.calls = []
        self.reads = 0
        self.outcome = "reset"
        self.before_read = lambda: None
        self.patch("STATE", Path(self.temp.name) / "state.json")
        self.patch("connection", lambda _: contextlib.nullcontext(self.rpc))
        clock = self.patch("time", mock.Mock())
        clock.time.side_effect = lambda: self.now
        clock.sleep.side_effect = self.sleep
        stdout = mock.patch("builtins.print")
        stdout.start()
        self.addCleanup(stdout.stop)
        self.state = timer.preview("fake")
        self.reads = 0
        self.state["refresh"] = NOW + timer.REFRESH

    def patch(self, name, value):
        patch = mock.patch.object(timer, name, value)
        self.addCleanup(patch.stop)
        return patch.start()

    def sleep(self, seconds):
        self.now += seconds

    def rpc(self, method, params):
        if method == READ:
            self.reads += 1
            self.before_read()
            self.assertIs(params["excludeResetCreditDetails"], False)
            return {
                "accountId": self.account,
                "rateLimitResetCredits": {"availableCount": len(self.rows), "credits": self.rows},
            }
        self.assertEqual(method, SPEND)
        self.assertEqual(set(params), {"creditId", "idempotencyKey"})
        self.calls.append((self.now, params["creditId"], params["idempotencyKey"]))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        # Keep the row visible, simulating a stale read immediately after success.
        return {"outcome": self.outcome}

    def run_tick(self):
        timer.tick(self.state, "fake")

    def test_preview_is_read_only_even_if_due(self):
        self.assertEqual(self.calls, [])
        self.assertFalse(timer.STATE.exists())

    def test_cache_avoids_polls_between_checks(self):
        self.state["expires"] = [NOW + timer.LEAD + 3600]
        self.run_tick()
        self.assertEqual(self.reads, 0)
        self.assertEqual(self.calls, [])

    def test_spends_at_exact_second_and_skips_later_card(self):
        self.rows = [card("later", 9000), card("first", 274)]
        self.state["expires"] = [c["expiresAt"] for c in self.rows]
        self.run_tick()
        self.assertEqual([(t, key) for t, key, _ in self.calls], [(NOW + 274, "first")])
        self.assertEqual(self.state["expires"], [self.rows[0]["expiresAt"]])
        saved = timer.STATE.read_text()
        for private in ("test-account", "first", "later"):
            self.assertNotIn(private, saved)
        self.assertEqual(json.loads(saved), self.state)

    def test_discovery_even_when_no_previous_credits(self):
        self.state.update(expires=[], refresh=NOW)
        self.rows = [card("new", 220)]
        self.run_tick()
        self.assertEqual(self.calls[0][:2], (NOW + 220, "new"))
        self.assertGreaterEqual(self.reads, 2)

    def test_several_due_cards_are_independent(self):
        self.rows = [card("second", 150), card("first", 110)]
        self.run_tick()
        self.assertEqual([key for _, key, _ in self.calls], ["first", "second"])
        self.assertNotEqual(self.calls[0][2], self.calls[1][2])

    def test_wait_spanning_next_wake_does_not_skip_second_credit(self):
        self.rows = [card("first", 308), card("second", 350)]
        self.run_tick()
        self.assertEqual(
            [(t, key) for t, key, _ in self.calls], [(NOW + 308, "first"), (NOW + 350, "second")]
        )

    def test_sleep_between_validation_and_target_triggers_fresh_read(self):
        self.rows = [card(due=5)]

        def oversleep(_):
            self.now += 100
            self.account = "different"

        timer.time.sleep.side_effect = oversleep
        with self.assertRaises(timer.TimerError):
            self.run_tick()
        self.assertEqual(self.calls, [])

    def test_disagreeing_details_never_redeem(self):
        self.rows = [card("same"), card("same", 1800)]
        with self.assertRaises(timer.TimerError):
            self.run_tick()
        self.assertEqual(self.calls, [])

    def test_manual_redemption_during_wait(self):
        self.rows = [card(due=230)]

        def hide():
            if self.reads >= 2:
                self.rows = []

        self.before_read = hide
        self.run_tick()
        self.assertEqual(self.calls, [])

    def test_changed_expiry_rechecked(self):
        self.rows = [card(due=150)]

        def extend():
            if self.reads >= 2:
                self.rows = [card(due=86400)]

        self.before_read = extend
        self.run_tick()
        self.assertEqual(self.calls, [])

    def test_no_blind_redemption(self):
        self.rows = [
            card("expired", -timer.LEAD),
            card("used", status="redeemed"),
            card("busy", status="redeeming"),
            card("unlimited", expiresAt=None),
            card("unsupported", resetType="unknown"),
            card(""),
            card("future", 321),
        ]
        self.run_tick()
        self.assertEqual(self.calls, [])

    def test_missing_detail_or_count(self):
        for summary in ({}, {"availableCount": 1}, {"availableCount": 2, "credits": []}):
            with self.assertRaises(timer.TimerError):
                timer.snapshot(
                    lambda *_, summary=summary: {
                        "accountId": "test",
                        "rateLimitResetCredits": summary,
                    }
                )
        self.assertEqual(self.calls, [])

    def test_different_or_missing_account_blocks(self):
        for self.account in ("different", None):
            with self.assertRaises(timer.TimerError):
                self.run_tick()
        self.assertEqual(self.calls, [])

    def test_network_loss_retry_reuses_key(self):
        self.outcome = timer.TimerError("timeout")
        with self.assertRaises(timer.TimerError):
            self.run_tick()
        self.state = timer.read_state()
        self.now += timer.STEP
        self.outcome = "alreadyRedeemed"
        self.run_tick()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][1:], self.calls[1][1:])
        self.assertIn(self.calls[0][2], self.state["done"])

    def test_stale_success_does_not_repeat(self):
        self.run_tick()
        self.state = timer.read_state()
        self.state["refresh"] = NOW
        self.run_tick()
        self.assertEqual(len(self.calls), 1)

    def test_ineligible_retries_at_next_tick_until_expiry(self):
        self.outcome = "nothingToReset"
        self.run_tick()
        self.assertFalse(self.state["done"])
        self.now += timer.STEP
        self.outcome = "noCredit"
        self.run_tick()
        self.now += timer.LEAD
        self.run_tick()
        self.assertEqual(len(self.calls), 2)

    def test_late_wake_can_catch_up_but_skips_expired(self):
        self.rows = [card("old", -timer.LEAD), card("soon", -1700)]
        self.run_tick()
        self.assertEqual([key for _, key, _ in self.calls], ["soon"])

    def test_plist_contains_no_auth_environment_or_keepalive(self):
        with mock.patch.dict("os.environ", {"PRIVATE_TEST": "unused"}):
            job = timer.plist("/example/bin/codex")
        self.assertNotIn("PRIVATE_TEST", job["EnvironmentVariables"])
        self.assertNotIn("KeepAlive", job)
        self.assertEqual(
            [item["Minute"] for item in job["StartCalendarInterval"]], list(range(0, 60, 5))
        )
        self.assertEqual(job["ProgramArguments"][-1], "/example/bin/codex")


if __name__ == "__main__":
    unittest.main()
