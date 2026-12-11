"""Subscription upkeep and catch-up stay within a pass budget; old queued rows never crowd out a fresh one. No network."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import upkeep_budget
from teams_assistant.graph import ApiError
from teams_assistant.answer_age import TOO_OLD, ignore_all_too_old, skip_too_old
import test_teams_assistant_engine as engine_tests
from test_teams_assistant_engine import message
import test_teams_assistant_webhooks as webhook_tests

HOUR = 3600
CHAT = "19:synthetic@thread.v2"  # ai-department-allow: email (synthetic Teams ID)


class SlowGraph(webhook_tests.FakeGraph):
    """Each subscription write takes `latency` seconds of the test's wall and monotonic clocks."""

    def __init__(self, test):
        super().__init__()
        self.test, self.latency, self.renewed = test, 0.5, []

    def create_subscription(self, *args):
        self.test.elapse(self.latency)
        return super().create_subscription(*args)

    def renew_subscription(self, identity, expires):
        self.renewed.append((identity, self.test.now))
        self.test.elapse(self.latency)
        return super().renew_subscription(identity, expires)


class StepBudgetTests(unittest.TestCase):
    setUp_webhooks = webhook_tests.WebhookTests.setUp
    runtime = webhook_tests.WebhookTests.runtime
    event = webhook_tests.WebhookTests.event
    post = webhook_tests.WebhookTests.post

    def setUp(self):
        self.setUp_webhooks()
        self.graph = SlowGraph(self)
        self.mono = 50.0
        patcher = patch.object(upkeep_budget, "monotonic", lambda: self.mono)
        patcher.start()
        self.addCleanup(patcher.stop)

    def elapse(self, seconds):
        self.now += seconds
        self.mono += seconds

    def subscriptions(self, runtime):
        with runtime._db() as db:
            return {row["resource"]: dict(row) for row in db.execute("SELECT * FROM subscriptions")}

    def timed_step(self, runtime):
        start = self.mono
        runtime.step()
        return self.mono - start

    def test_fresh_message_is_taken_within_three_seconds_while_twenty_subscriptions_wait(self):
        accepted = []
        original = self.assistant.accept_event
        self.assistant.accept_event = lambda *args: (accepted.append(self.mono), original(*args))
        with self.runtime() as runtime:
            runtime.step()   # The owner's chat and the chat-list watch exist.
            chat = next(row for resource, row in self.subscriptions(runtime).items() if resource.startswith("/chats/"))
            self.graph.chat_rows += [{"id": "new-" + str(index), "chatType": "oneOnOne"} for index in range(20)]
            with runtime._db() as db:   # Discovery is due and finds 20 more chats.
                db.execute("DELETE FROM metadata WHERE key='discovered'")
            self.assertEqual(self.post(runtime, self.event(chat))[0], 202)
            start = self.mono
            self.assertLessEqual(self.timed_step(runtime), upkeep_budget.STEP_BUDGET_SECONDS + self.graph.latency)
            self.assertEqual(len(accepted), 1)
            self.assertLessEqual(accepted[0] - start, 3)   # The fresh message reached intake in this pass.
            self.assertLess(sum(1 for call in self.graph.calls if call[0] == "create"), 22)   # Upkeep was cut short.
            passes = 1
            while any(row["state"] != "active" for row in self.subscriptions(runtime).values()) and passes < 40:
                self.elapse(1)
                self.assertLessEqual(self.timed_step(runtime), upkeep_budget.STEP_BUDGET_SECONDS + self.graph.latency)
                passes += 1
            subscriptions = self.subscriptions(runtime)
            self.assertEqual(len(subscriptions), 22)
            self.assertTrue(all(row["state"] == "active" for row in subscriptions.values()))
            self.assertEqual(sum(1 for call in self.graph.calls if call[0] == "create"), 22)   # Each made once.
            self.assertGreater(passes, 3)
            for _ in range(10):   # The new chats' missed-message catch-up follows, still within budget.
                self.elapse(10)
                self.timed_step(runtime)
            for index in range(20):
                self.assertIn(("resync_chat", "new-" + str(index)), self.assistant.calls)
            self.assertIsNone(runtime.status()["error"])

    def test_reconnect_catch_up_of_every_chat_is_spread_over_budgeted_passes(self):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(12)]
        self.graph.latency = 0.01
        with self.runtime() as runtime:
            runtime.step()
            self.assistant.calls.clear()
            original = self.assistant.resync_chat
            self.assistant.resync_chat = lambda chat_id: (self.elapse(3), original(chat_id))   # A slow history scan.
            runtime._initial_resync = True   # What a relay reconnect sets.
            passes = 0
            while len(self.assistant.calls) < 12 and passes < 30:
                self.assertLessEqual(self.timed_step(runtime), upkeep_budget.STEP_BUDGET_SECONDS + 3)
                self.assertIsNone(runtime.status()["error"])   # Queued catch-up is not a failure.
                self.elapse(1)
                passes += 1
            self.assertEqual(sorted(call[1] for call in self.assistant.calls), sorted("chat-" + str(i) for i in range(12)))
            self.assertEqual(passes, 12)

    def test_eighty_eight_renewals_due_at_once_all_finish_before_expiry(self):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(87)]
        self.graph.latency = 0.01
        with self.runtime() as runtime:
            for _ in range(10):
                runtime.step()
                self.elapse(1)
            before = self.subscriptions(runtime)
            self.assertEqual(len(before), 88)
            self.assertTrue(all(row["state"] == "active" for row in before.values()))
            expiry = {row["id"]: row["expires"] for row in before.values()}
            self.now = min(expiry.values()) - 3500   # Every subscription is now inside its renewal hour.
            self.graph.latency = 8   # A slow Graph: one renewal per pass.
            passes = 0
            while len(self.graph.renewed) < 88 and passes < 200:
                self.assertLessEqual(self.timed_step(runtime), upkeep_budget.STEP_BUDGET_SECONDS + self.graph.latency)
                self.elapse(1 + 5)   # The loop's wait plus an answering pass.
                passes += 1
            self.assertEqual(sorted(identity for identity, _ in self.graph.renewed), sorted(expiry))
            for identity, started in self.graph.renewed:
                self.assertLess(started + self.graph.latency, expiry[identity])
            self.assertTrue(all(row["state"] == "active" and row["expires"] > self.now + 86400
                                for row in self.subscriptions(runtime).values()))
            self.assertGreater(passes, 80)

    def test_renewals_near_expiry_ignore_the_budget_when_each_pass_answers_for_a_minute(self):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(87)]
        self.graph.latency = 0.01
        with self.runtime() as runtime:
            for _ in range(10):
                runtime.step()
                self.elapse(1)
            expiry = {row["id"]: row["expires"] for row in self.subscriptions(runtime).values()}
            self.now = min(expiry.values()) - 3500
            self.graph.latency = 8
            passes = 0
            while len(self.graph.renewed) < 88 and passes < 200:
                runtime.step()
                self.elapse(1 + 60)   # A long answering pass (main-thread classify of several rows).
                passes += 1
            self.assertEqual(sorted(identity for identity, _ in self.graph.renewed), sorted(expiry))
            for identity, started in self.graph.renewed:   # Budgeted alone, about a third would lapse first.
                self.assertLess(started + self.graph.latency, expiry[identity])
            self.assertLess(passes, 88)   # The urgent rest renewed together in one pass.

    def test_lifecycle_burst_waits_for_later_passes_while_a_fresh_message_is_taken_at_once(self):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(50)]
        self.graph.latency = 0.01
        with self.runtime() as runtime:
            for _ in range(5):
                runtime.step()
                self.elapse(1)
            subscriptions = self.subscriptions(runtime)
            for resource, row in subscriptions.items():
                if resource.startswith("/chats/"):
                    runtime.enqueue(self.event(row, lifecycleEvent="reauthorizationRequired", resource=None))
            self.elapse(1)
            fresh = subscriptions["/chats/chat-7/messages"]
            runtime.enqueue(self.event(fresh, resource="chats('chat-7')/messages('500')"))
            self.graph.latency = 1   # Each lifecycle renewal is a one-second Graph call.
            self.graph.renewed.clear()
            self.assistant.calls.clear()
            start = self.mono
            runtime.step()
            events = [call for call in self.assistant.calls if call[0] == "event"]
            self.assertEqual(len(events), 1)   # The fresh message was taken in the first pass.
            self.assertLessEqual(self.mono - start, upkeep_budget.STEP_BUDGET_SECONDS + self.graph.latency)
            self.assertLess(len(self.graph.renewed), 50)
            passes = 1
            while runtime.status()["pending_events"] and passes < 100:
                self.elapse(1)
                runtime.step()
                passes += 1
            self.assertEqual(sorted(identity for identity, _ in self.graph.renewed),
                             sorted(row["id"] for resource, row in subscriptions.items() if resource.startswith("/chats/")))
            self.assertEqual(len({call[1] for call in self.assistant.calls if call[0] == "resync_chat"}), 50)
            self.assertGreater(passes, 10)

    def test_a_live_message_waits_for_its_chats_deferred_catch_up_of_older_messages(self):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(12)]
        self.graph.latency = 0.01
        with self.runtime() as runtime:
            runtime.step()
            self.assistant.calls.clear()
            original = self.assistant.resync_chat
            self.assistant.resync_chat = lambda chat_id: (self.elapse(3), original(chat_id))
            runtime._initial_resync = True   # A reconnect queues every chat's catch-up.
            live = self.subscriptions(runtime)["/chats/chat-11/messages"]
            runtime.enqueue(self.event(live, resource="chats('chat-11')/messages('900')"))
            runtime.step()
            calls = [call[:2] if call[0] == "resync_chat" else call[0] for call in self.assistant.calls]
            self.assertIn("event", calls)   # Still answered in this pass.
            self.assertLess(calls.index(("resync_chat", "chat-11")), calls.index("event"))
            for _ in range(15):
                self.elapse(1)
                runtime.step()
            scanned = [call[1] for call in self.assistant.calls if call[0] == "resync_chat"]
            self.assertEqual(sorted(scanned), sorted("chat-" + str(index) for index in range(12)))   # Each once.


    def settled(self, runtime, chats):
        self.graph.chat_rows = [{"id": "chat-" + str(index), "chatType": "group"} for index in range(chats)]
        self.graph.latency = 0.01
        for _ in range(10):
            runtime.step()
            self.elapse(1)
        return {row["id"]: row["expires"] for row in self.subscriptions(runtime).values()}

    def test_a_graph_outage_keeps_every_pass_within_the_budget_plus_the_healthy_urgent_renewals(self):
        with self.runtime() as runtime:
            expiry = self.settled(runtime, 87)
            self.now = min(expiry.values()) - 1500   # Every watch is inside its urgent half hour.
            self.graph.latency = 8
            self.graph.renew_error = ApiError("Service unavailable", status=503)
            per_pass = []
            for _ in range(150):   # Two and a half hours of outage, past every expiry.
                before = len(self.graph.renewed)
                runtime.step()
                per_pass.append(len(self.graph.renewed) - before)
                self.elapse(1 + 60)
            self.assertGreater(self.now, max(expiry.values()) + HOUR)
            self.assertEqual(per_pass[0], 88)   # Healthy urgent watches all tried in the first pass.
            self.assertLessEqual(max(per_pass[1:]), 1)   # Failed or lapsed rows renew within the budget only.
            self.assertTrue(all(row["failures"] for row in self.subscriptions(runtime).values()))

    def test_a_wake_after_two_days_renews_the_lapsed_watches_within_budgeted_passes(self):
        with self.runtime() as runtime:
            expiry = self.settled(runtime, 87)
            self.elapse(48 * HOUR)   # The machine slept; every watch lapsed.
            self.assertGreater(self.now, max(expiry.values()))
            self.graph.latency = 8
            self.graph.renewed.clear()
            passes = 0
            while len(self.graph.renewed) < 88 and passes < 300:
                before = len(self.graph.renewed)
                self.assertLessEqual(self.timed_step(runtime), upkeep_budget.STEP_BUDGET_SECONDS + self.graph.latency)
                self.assertLessEqual(len(self.graph.renewed) - before, 1)
                self.elapse(1 + 5)
                passes += 1
            self.assertEqual(sorted(identity for identity, _ in self.graph.renewed), sorted(expiry))
            self.assertTrue(all(row["state"] == "active" and row["expires"] > self.now + 86400
                                for row in self.subscriptions(runtime).values()))

    def test_skipped_lifecycle_rows_never_hide_a_fresh_message_during_a_catch_up(self):
        with self.runtime() as runtime:
            self.settled(runtime, 120)
            chats = {resource: row for resource, row in self.subscriptions(runtime).items() if resource.startswith("/chats/")}
            self.assertEqual(len(chats), 120)
            for row in chats.values():
                runtime.enqueue(self.event(row, lifecycleEvent="reauthorizationRequired", resource=None))
            self.elapse(1)
            runtime.enqueue(self.event(chats["/chats/chat-7/messages"], resource="chats('chat-7')/messages('500')"))
            self.assertEqual(runtime.status()["pending_events"], 121)   # The message is newer than 100 lifecycle rows.
            self.graph.latency = 1
            self.graph.renewed.clear()
            self.assistant.calls.clear()
            original = self.assistant.resync_chat
            self.assistant.resync_chat = lambda chat_id: (self.elapse(3), original(chat_id))
            runtime._initial_resync = True   # A reconnect catch-up spends each pass's budget before intake.
            passes = 0
            while not any(call[0] == "event" for call in self.assistant.calls) and passes < 5:
                runtime.step()
                self.elapse(1)
                passes += 1
            self.assertLessEqual(passes, 2)   # Taken in pass 1 or 2, not after the lifecycle backlog.
            while runtime.status()["pending_events"] and passes < 1000:
                runtime.step()
                self.elapse(1)
                passes += 1
            self.assertEqual(runtime.status()["pending_events"], 0)   # Every lifecycle row was handled later.
            self.assertEqual(sorted({identity for identity, _ in self.graph.renewed}), sorted(row["id"] for row in chats.values()))
    def test_three_hundred_due_lifecycle_rows_never_hold_a_fresh_message_past_the_first_pass(self):
        with self.runtime() as runtime:
            self.settled(runtime, 1)
            chat = self.subscriptions(runtime)["/chats/chat-0/messages"]
            runtime.enqueue(self.event(chat, lifecycleEvent="reauthorizationRequired", resource=None))
            with runtime._db() as db:   # 300 due reauthorizationRequired rows, all older than the message.
                db.executemany("""INSERT INTO inbox(key,subscription,destination,message_id,lifecycle,created,recovery_resource)
                    SELECT key||?,subscription,destination,message_id,lifecycle,created,recovery_resource FROM inbox
                    WHERE lifecycle!='' AND key NOT LIKE '%-%'""", [("-" + str(index),) for index in range(299)])
            self.elapse(1)
            runtime.enqueue(self.event(chat, resource="chats('chat-0')/messages('500')"))
            self.assertEqual(runtime.status()["pending_events"], 301)
            self.graph.latency = 1
            self.assistant.calls.clear()
            runtime.step()
            self.assertEqual(sum(1 for call in self.assistant.calls if call[0] == "event"), 1)   # Taken in pass 1.

    def test_an_outage_that_ends_five_minutes_before_expiry_lapses_no_watch(self):
        started, original = {}, self.graph.renew_subscription
        def renew(identity, expires):   # Records when each watch's first successful renewal was sent.
            start = self.now
            result = original(identity, expires)
            started.setdefault(identity, start)
            return result
        self.graph.renew_subscription = renew
        with self.runtime() as runtime:
            expiry = self.settled(runtime, 87)
            self.now = min(expiry.values()) - 1500   # The outage starts inside the urgent half hour.
            self.graph.latency = 1
            self.graph.renew_error = ApiError("Service unavailable", status=503)
            while self.now < min(expiry.values()) - 300:
                runtime.step()
                self.elapse(1 + 60)
            self.assertFalse(started)   # Nothing renewed during the outage.
            self.graph.renew_error = None   # Graph recovers five minutes before expiry.
            while self.now < max(expiry.values()) + 600:
                runtime.step()
                self.elapse(1 + 60)
            lapsed = sorted(identity for identity in expiry if started.get(identity, float("inf")) >= expiry[identity])
            self.assertEqual(lapsed, [])


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class BulkIgnoreTests(unittest.TestCase):
    setUp = engine_tests.AssistantTests.setUp

    def polled(self, identity, when):
        self.graph.incoming = [message(identity, when=when)]
        self.worker.poll_chats()
        return next(row for row in self.store.pending(2000) if row["source_id"] == identity)

    def copies(self, template, count, conversation, first):
        with self.store.db:
            self.store.db.executemany("""INSERT INTO messages(key,conversation,source_id,destination,sender,question,created,
                state,updated) VALUES (?,?,?,?,?,?,?,'queued',?)""",
                [(conversation + "-old-" + str(index), conversation, "old-" + str(index), template["destination"],
                  template["sender"], template["question"], iso(first + index), self.now) for index in range(count)])

    def test_nine_hundred_old_rows_never_delay_a_fresh_one(self):
        self.now = 1010 + 30 * HOUR
        fresh = self.polled("fresh", self.now - 60)
        self.copies(fresh, 900, fresh["conversation"], 1010)   # Same chat, so they would also block it.
        self.worker.process()
        self.assertEqual(self.store.get(fresh["key"])["state"], "sent")
        self.assertEqual(self.ai.calls, 1)
        counts = self.store.counts()
        self.assertEqual((counts.get("ignored"), counts.get("sent")), (900, 1))
        errors = {row[0] for row in self.store.db.execute("SELECT last_error FROM messages WHERE state='ignored'")}
        self.assertEqual(errors, {TOO_OLD})

    def test_bulk_rule_matches_the_per_row_rule_and_spares_held_sends(self):
        self.now = 1010 + 30 * HOUR
        base = self.polled("base", self.now - 60)
        shapes = {"queued-old": ("queued", {}, None), "prepared-old": ("prepared", {"reply": "Retained."}, None),
                  "queued-sending-at": ("queued", {"sending_at": 1200}, None),
                  "prepared-sending-at": ("prepared", {"reply": "Maybe sent.", "sending_at": 1200}, None),
                  "progress-sending": ("prepared", {"reply": "Final."}, "sending"),
                  "progress-uncertain": ("prepared", {"reply": "Final."}, "uncertain"),
                  "progress-sent": ("prepared", {"reply": "Final."}, "sent"),
                  "uncertain-old": ("uncertain", {}, None), "unreadable-time": ("queued", {}, None),
                  "queued-fresh": ("queued", {}, None)}
        for index, (name, (state, values, progress)) in enumerate(shapes.items()):
            self.copies(base, 1, name, 1010 if name != "queued-fresh" else self.now - 30 - index)
            key = name + "-old-0"
            self.store.update(key, state, **values)
            if name == "unreadable-time":
                with self.store.db:
                    self.store.db.execute("UPDATE messages SET created='not-a-time' WHERE key=?", (key,))
            if progress:
                self.store.progress_prepare(self.store.get(key), "Checking now.")
                self.store.progress_update(key, progress, sending_at=1200)
        rows = {name: self.store.get(name + "-old-0") for name in shapes}
        expected = {name for name, row in rows.items() if skip_too_old(PerRowProbe(self), row)}
        self.assertEqual(expected, {"queued-old", "prepared-old", "progress-sent", "unreadable-time"})
        self.assertEqual(ignore_all_too_old(self.worker), 4)
        ignored = {name for name in shapes if self.store.get(name + "-old-0")["state"] == "ignored"}
        self.assertEqual(ignored, expected)
        for name in set(shapes) - expected:   # Held and fresh rows keep their state, error and timing.
            self.assertEqual(self.store.get(name + "-old-0"), rows[name])
        self.assertEqual(self.store.get(base["key"])["state"], "queued")


class PerRowProbe:
    """skip_too_old's decision without its write, so the bulk update can be compared on the same rows."""

    def __init__(self, test):
        self.clock, self.store, self._store = test.worker.clock, self, test.store

    def progress_get(self, key):
        return self._store.progress_get(key)

    def update(self, *args, **kwargs):
        pass


if __name__ == "__main__":
    unittest.main()
