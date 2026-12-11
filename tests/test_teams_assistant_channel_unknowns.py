"""A channel creation with an unknown outcome: discovery keeps its backoff, and a witnessed release frees it. No network."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import upkeep_budget, webhooks
from teams_assistant.graph import ApiError
import test_teams_assistant_webhooks as fixtures

PARKED = "/teams/team/channels/a/messages"
NEW = "https://next.example/teams/notifications"


def channel(name):
    return "/teams/team/channels/" + name + "/messages"


class ChannelGraph(fixtures.OptionalChannelGraph):
    """The channel client: owner-verified and listing its own subscriptions, as the release rule reads them."""

    def __init__(self, test):
        super().__init__()
        self.test, self.advance = test, True

    def me(self):
        self.calls.append(("me",))
        return {"id": fixtures.USER, "userType": "Member"}

    def subscriptions(self):
        rows = deepcopy(super().subscriptions())
        if self.advance:
            self.test.now += 0.01
        return rows


class Router(fixtures.ResourceRouter):
    def __init__(self, test):
        super().__init__()
        self.extra = ChannelGraph(test)


class Channels(fixtures.FakeAssistant):
    behavior = {"discover_channels": True}

    def __init__(self):
        super().__init__()
        self.ids, self.discovering = ["a"], False

    def approved_channels(self):
        return [{"team_id": "team", "channel_id": name, "allowed_users": [fixtures.USER]} for name in self.ids]

    def channel_status(self):   # While discovering, every pass runs a channel discovery (as on the live install).
        return {"state": "ready", "pending": True, "next_check": 0} if self.discovering else {"state": "ready"}


def budget_of(items):
    """A pass budget that lasts for `items` checks: the discovery gate, then one per due subscription."""
    class Counted:
        def __init__(self):
            self.remaining = items

        def left(self):
            self.remaining -= 1
            return self.remaining >= 0
    return Counted


class ChannelUnknownTests(unittest.TestCase):
    setUp_webhooks = fixtures.WebhookTests.setUp
    runtime = fixtures.WebhookTests.runtime

    def setUp(self):
        self.setUp_webhooks()
        self.graph, self.assistant = Router(self), Channels()

    def park(self):
        """A lost channel create, then a callback change: the live state (stored 'rotating', saved 'uncertain')."""
        self.graph.extra.create_errors[PARKED] = ApiError("Synthetic lost response", uncertain=True)
        with self.runtime() as runtime:
            runtime.step()
        self.attempted = self.row(runtime)["attempted"]
        self.graph.extra.create_errors.clear()
        self.config["webhook"]["public_url"] = NEW
        runtime = self.runtime()
        runtime.__enter__()
        self.addCleanup(runtime.__exit__)
        runtime.step()
        self.assertEqual(self.row(runtime)["state"], "rotating")
        self.assertEqual(runtime._pending_callbacks()[PARKED], {"url": fixtures.CALLBACK, "state": "uncertain"})
        return runtime

    def row(self, runtime, resource=PARKED):
        with runtime._db() as db:
            return dict(db.execute("SELECT * FROM subscriptions WHERE resource=?", (resource,)).fetchone())

    def creates(self, resource=PARKED):
        return [call for call in self.graph.extra.calls if call[0] == "create" and call[1] == resource]

    def witnesses(self, runtime):
        with runtime._db() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT value FROM metadata WHERE key LIKE 'subscription-recovery:%'")]

    def backed_off(self):
        """Channel 'a' failed to create in an outage and waits out its backoff; every pass runs a discovery."""
        self.graph.extra.create_errors[PARKED] = ApiError("Synthetic outage", status=503)
        runtime = self.runtime()
        runtime.__enter__()
        self.addCleanup(runtime.__exit__)
        runtime.step()
        self.graph.extra.create_errors.clear()
        row = self.row(runtime)
        self.assertGreater(row["next_attempt"], self.now)
        self.assistant.discovering = True
        return runtime, row

    def test_discovery_keeps_a_failing_rows_backoff_so_later_rows_are_created(self):
        # Vector A: the parked row sorts first and fails; a discovery runs every pass.
        runtime = self.park()
        parked = self.row(runtime)
        self.assertGreater(parked["next_attempt"], self.now)
        self.assistant.ids, self.assistant.discovering = ["a", "b", "c"], True
        with patch.object(upkeep_budget, "Budget", budget_of(2)):
            for expected in (["b"], ["b", "c"]):
                self.now += 10
                runtime.step()
                current = self.row(runtime)
                self.assertEqual((current["next_attempt"], current["failures"]), (parked["next_attempt"], parked["failures"]))
                self.assertEqual([name for name in "bc" if self.creates(channel(name))], expected)
        self.assertEqual(len(self.creates()), 1)   # The parked unknown was never re-posted.

    def test_witnessed_channel_unknown_is_released_once_and_created_once(self):
        # Vector B: two complete, owner-verified empty lists, at least MIN_UNKNOWN_SECONDS after the attempt.
        runtime = self.park()
        self.now = self.attempted + webhooks.MIN_UNKNOWN_SECONDS + 1
        self.assertTrue(runtime._maintain(PARKED))
        self.assertEqual(self.row(runtime)["state"], "active")
        self.assertNotIn(PARKED, runtime._pending_callbacks())
        self.assertEqual(len(self.creates()), 2)
        self.assertEqual(self.creates()[1][2], NEW)
        witness, = self.witnesses(runtime)
        self.assertEqual((witness["row"]["state"], witness["pending_callback"]["state"]), ("rotating", "uncertain"))
        self.assertEqual(witness["row"]["attempted"], self.attempted)
        runtime._maintain(PARKED)
        self.now += 400
        runtime.step()
        self.assertEqual(len(self.creates()), 2)

    def test_unparked_channel_unknown_releases_through_normal_reconcile(self):
        self.graph.extra.create_errors[PARKED] = ApiError("Synthetic lost response", uncertain=True)
        with self.runtime() as runtime:
            runtime.step()
            self.graph.extra.create_errors.clear()
            self.assertEqual(self.row(runtime)["state"], "uncertain")
            self.now += webhooks.MIN_UNKNOWN_SECONDS + 1
            self.assertTrue(runtime._maintain(PARKED))
            self.assertEqual(self.row(runtime)["state"], "active")
            self.assertEqual(len(self.creates()), 2)

    def test_channel_unknown_without_full_evidence_stays_withheld(self):
        # Vector C: too recent, a listed match, one distinct observation time, not approved (never, or only held
        # by a partial discovery), or no longer rotating.
        for defect in ("recent", "match", "same_time", "out_of_scope", "held", "retired"):
            with self.subTest(defect=defect):
                self.setUp()
                runtime = self.park()
                self.now = self.attempted + (300 if defect == "recent" else webhooks.MIN_UNKNOWN_SECONDS + 1)
                if defect == "match":
                    self.graph.extra.remote.append({
                        "id": "foreign", "resource": PARKED, "applicationId": "different-app", "creatorId": "other-owner",
                        "notificationUrl": NEW, "expirationDateTime": webhooks._utc(self.now + 86400)})
                elif defect == "same_time":
                    self.graph.extra.advance = False
                elif defect == "out_of_scope":
                    self.assistant.ids = []
                elif defect == "held":   # The owner lost the channel while a partial pass keeps it in recovery scope.
                    self.assistant.ids, self.assistant.discovering = [], True
                    runtime._record_discovery(runtime._desired())
                    with runtime._db() as db:
                        scope = db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()[0]
                    self.assertIn(PARKED, json.loads(scope))
                if defect == "retired":
                    with runtime._db() as db:
                        db.execute("UPDATE subscriptions SET state='retired' WHERE resource=?", (PARKED,))
                    self.assertFalse(runtime._release_unknown({**self.row(runtime), "state": "uncertain"}, fixtures.CALLBACK))
                else:
                    with runtime._db() as db:
                        db.execute("UPDATE subscriptions SET next_attempt=0 WHERE resource=?", (PARKED,))
                    self.assertFalse(runtime._maintain(PARKED))
                    self.assertEqual(self.row(runtime)["state"], "rotating")
                    self.assertEqual(self.row(runtime)["last_error"], "Subscription outcome unknown; automatic creation withheld")
                self.assertEqual(runtime._pending_callbacks()[PARKED]["state"], "uncertain")
                self.assertEqual(len(self.creates()), 1)
                self.assertEqual(self.witnesses(runtime), [])

    def test_token_refresh_keeps_a_failing_channels_backoff(self):
        # Vector D: only the token file's revision changes (an hourly refresh); the backoff stands.
        runtime, row = self.backed_off()
        self.graph.revision = "refreshed"
        self.now += 10
        runtime.step()
        current = self.row(runtime)
        self.assertEqual((current["next_attempt"], current["failures"]), (row["next_attempt"], row["failures"]))
        self.assertEqual(len(self.creates()), 1)

    def test_reapproval_after_a_denial_retries_a_failing_channel(self):
        # Vector E: permission_required -> ready (a re-login after a denial) clears the backoff at once.
        runtime, row = self.backed_off()
        self.graph.access, self.graph.revision = "permission_required", "denied"
        self.now += 10
        runtime.step()
        self.assertEqual((self.row(runtime)["failures"], len(self.creates())), (row["failures"], 1))
        self.graph.access, self.graph.revision = "ready", "re-login"
        self.now += 10
        runtime.step()
        current = self.row(runtime)
        self.assertEqual((current["state"], current["failures"], len(self.creates())), ("active", 0, 2))


if __name__ == "__main__":
    unittest.main()
