"""Channel watches retire only after a complete channel discovery pass. No network."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import channels
from teams_assistant.channels import ChannelDiscovery
from teams_assistant.graph import ApiError
import test_teams_assistant_webhooks as webhook_tests

CHANNELS = ["channel-" + str(index) for index in range(23)]


class AllowEveryone:
    def allows(self, member):
        return True


class DiscoveryGraph(webhook_tests.FakeGraph):
    """Serves the channel metadata pages ChannelDiscovery reads; every channel lists the owner."""

    def __init__(self):
        super().__init__()
        self.channel_ids, self.teams_error, self.member_errors = list(CHANNELS), None, set()

    def channel_access_status(self):
        return {"state": "ready", "revision": "one"}

    def owner_identity(self):
        return webhook_tests.USER

    def channel_metadata_page(self, kind, team, channel, continuation=None, deadline=None):
        if kind == "teams":
            if self.teams_error:
                raise self.teams_error
            return {"rows": [{"id": "team"}], "next": None}
        if kind == "channels":
            return {"rows": [{"id": identity} for identity in self.channel_ids], "next": None}
        if channel in self.member_errors:
            raise ApiError("Channel members unavailable", status=503)
        return {"rows": [{"userId": webhook_tests.USER}], "next": None}


class DiscoveringAssistant(webhook_tests.FakeAssistant):
    behavior = {"discover_channels": True}

    def __init__(self, graph, clock):
        super().__init__()
        self.graph, self.clock = graph, clock
        self.restart()

    def restart(self):   # A worker restart starts channel discovery empty.
        self.discovery = ChannelDiscovery({}, self.graph, AllowEveryone(), clock=self.clock)

    def approved_channels(self):
        return self.discovery.refresh(enabled=True)

    def channel_status(self):
        return self.discovery.status()


class ChannelRetireTests(unittest.TestCase):
    setUp_webhooks = webhook_tests.WebhookTests.setUp
    runtime = webhook_tests.WebhookTests.runtime

    def setUp(self):
        self.setUp_webhooks()
        self.graph = DiscoveryGraph()
        self.assistant = DiscoveringAssistant(self.graph, lambda: self.now)

    def discover(self, runtime):
        """One discovery pass as step() runs it: refresh the channel catalogue, then record it."""
        runtime._record_discovery(runtime._desired())
        self.now += 6   # Past the discovery's own five-second wait between partial passes.
        return self.assistant.channel_status()

    def discover_fully(self, runtime):
        for _ in range(20):
            if not self.discover(runtime).get("pending"):
                return
        self.fail("Channel discovery never completed")

    def channel_states(self, runtime):
        with runtime._db() as db:
            return {row[0].split("/")[4]: row[1]
                    for row in db.execute("SELECT resource,state FROM subscriptions WHERE resource LIKE '/teams/%'")}

    def seeded(self, runtime):
        self.discover_fully(runtime)
        states = self.channel_states(runtime)
        self.assertEqual(states, {identity: "new" for identity in CHANNELS})
        return states

    def test_a_restart_with_a_pending_first_pass_retires_no_channel_watch(self):
        with self.runtime() as runtime:
            before = self.seeded(runtime)
            self.assistant.restart()
            with patch.object(channels, "MAX_DISCOVERY_CALLS", 3):   # Teams, channels, one members check.
                coverage = self.discover(runtime)
                self.assertTrue(coverage["pending"])
                self.assertEqual(coverage["eligible_channels"], 1)
                self.assertEqual(self.channel_states(runtime), before)
                while self.discover(runtime).get("pending"):
                    self.assertEqual(self.channel_states(runtime), before)
            with runtime._db() as db:   # Held watches keep their place in the reconnect catch-up.
                recovery = db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()[0]
            self.assertTrue(all(identity in recovery for identity in CHANNELS))

    def test_a_complete_pass_without_one_channel_retires_only_that_channel(self):
        with self.runtime() as runtime:
            before = self.seeded(runtime)
            self.graph.channel_ids.remove("channel-5")
            self.now += channels.REFRESH_SECONDS
            self.discover_fully(runtime)
            self.assertEqual(self.channel_states(runtime), {**before, "channel-5": "retired"})

    def test_a_failed_team_listing_retires_no_channel_watch(self):
        with self.runtime() as runtime:
            before = self.seeded(runtime)
            self.graph.teams_error = ApiError("Joined teams unavailable", status=503)
            self.assistant.restart()
            self.assertEqual(self.discover(runtime)["state"], "unavailable")
            self.assertEqual(self.channel_states(runtime), before)

    def test_a_failed_members_check_keeps_that_channel_watched(self):
        with self.runtime() as runtime:
            before = self.seeded(runtime)
            self.graph.member_errors.add("channel-9")
            self.now += channels.REFRESH_SECONDS
            self.discover_fully(runtime)
            self.assertEqual(self.assistant.channel_status()["state"], "partial")
            self.assertEqual(self.channel_states(runtime), before)

    def test_limited_coverage_with_a_failed_members_check_keeps_that_channel_watched(self):
        with self.runtime() as runtime:
            before = self.seeded(runtime)
            self.graph.member_errors.add("channel-9")
            self.graph.channel_ids.append("channel-23")   # Past the channel cap: coverage is limited, which outranks partial.
            self.now += channels.REFRESH_SECONDS
            with patch.object(channels, "MAX_CHANNELS", len(CHANNELS)):
                self.discover_fully(runtime)
            coverage = self.assistant.channel_status()
            self.assertEqual((coverage["state"], coverage["unavailable_channels"]), ("limited", 1))
            self.assertEqual(self.channel_states(runtime), before)


if __name__ == "__main__":
    unittest.main()
