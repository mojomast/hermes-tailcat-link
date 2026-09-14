import concurrent.futures
import json
from pathlib import Path
import tempfile
import unittest

from enrollment import EnrollmentError, EnrollmentStore


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000
        self.store = EnrollmentStore(
            Path(self.tmp.name) / "state", clock=lambda: self.now
        )
        self.identity = "nodekey:" + "a" * 64
        self.ref = "LINK_PEER_" + "A" * 32

    def test_one_way_single_use_and_redacted_status(self):
        invitation = self.store.issue()
        enrollment = self.store.redeem(invitation, "controller", self.identity)
        self.assertEqual(self.store.status()[0]["state"], "pending")
        self.store.activate(enrollment, self.ref)
        self.assertEqual(
            self.store.status(),
            [
                {
                    "name": "controller",
                    "direction": "controller-to-worker",
                    "state": "trusted",
                }
            ],
        )
        with self.assertRaises(EnrollmentError):
            self.store.redeem(invitation, "other", "nodekey:" + "b" * 64)
        status = json.dumps(self.store.status())
        self.assertNotIn(self.ref, status)
        self.assertNotIn(self.identity, status)
        for p in self.store.directory.iterdir():
            self.assertNotIn(invitation.split(".")[1].encode(), p.read_bytes())
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)

    def test_invalid_and_expired(self):
        invitation = self.store.issue(ttl=1)
        for invalid in ["x", "", invitation + "x", "x" * 10000]:
            with self.assertRaises(EnrollmentError) as caught:
                self.store.redeem(invalid, "controller", self.identity)
            self.assertNotIn(invitation, str(caught.exception))
        self.now += 1
        with self.assertRaises(EnrollmentError):
            self.store.redeem(invitation, "controller", self.identity)
        self.assertEqual(self.store.status(), [])

    def test_concurrent_redeem_one_winner(self):
        invitation = self.store.issue()

        def redeem(i):
            store = EnrollmentStore(self.store.directory, clock=lambda: self.now)
            try:
                store.redeem(
                    invitation, "peer" + str(i), "nodekey:" + format(i, "064x")
                )
                return True
            except EnrollmentError:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(redeem, range(8))), 1)
        self.assertEqual(len(self.store.status()), 1)

    def test_crash_after_consumption_never_reuses(self):
        invitation = self.store.issue()
        enrollment = self.store.redeem(invitation, "controller", self.identity)
        restarted = EnrollmentStore(self.store.directory, clock=lambda: self.now)
        restarted.abandon_pending()
        self.assertEqual(restarted.status()[0]["state"], "abandoned")
        with self.assertRaises(EnrollmentError):
            restarted.activate(enrollment, self.ref)
        with self.assertRaises(EnrollmentError):
            restarted.redeem(invitation, "retry", "nodekey:" + "b" * 64)

    def test_revoke_survives_restart_and_preserves_other_peer(self):
        invitation = self.store.issue()
        enrollment = self.store.redeem(invitation, "first", self.identity)
        self.store.activate(enrollment, self.ref)
        second = self.store.redeem(self.store.issue(), "second", "nodekey:" + "b" * 64)
        self.store.activate(second, "LINK_PEER_" + "B" * 32)
        self.assertEqual(self.store.revoke("first"), self.ref)
        self.store.revoke("first")
        restarted = EnrollmentStore(self.store.directory, clock=lambda: self.now)
        self.assertEqual(
            [p["state"] for p in restarted.status()], ["revoked", "trusted"]
        )
        with self.assertRaises(EnrollmentError):
            restarted.redeem(invitation, "third", "nodekey:" + "c" * 64)

    def test_aliases_and_identity_collision(self):
        invitation = self.store.issue()
        for name in ["../x", "X", "", "a\nb", "a" * 33, "-peer"]:
            with self.assertRaises(EnrollmentError):
                self.store.redeem(invitation, name, self.identity)
        self.store.redeem(invitation, "peer", self.identity)
        with self.assertRaises(EnrollmentError):
            self.store.redeem(self.store.issue(), "peer", "nodekey:" + "b" * 64)
        with self.assertRaises(EnrollmentError):
            self.store.redeem(self.store.issue(), "other", self.identity)

    def test_independent_profiles(self):
        other = EnrollmentStore(Path(self.tmp.name) / "other", clock=lambda: self.now)
        invitation = self.store.issue()
        with self.assertRaises(EnrollmentError):
            other.redeem(invitation, "peer", self.identity)
        self.store.redeem(invitation, "peer", self.identity)
        self.assertEqual(other.status(), [])


if __name__ == "__main__":
    unittest.main()
