"""Durable, one-way enrollment state (not a networking or credential store).

A pending enrollment burns the invitation before credentials are provisioned.
Provisioning must persist credentials through Hermes's secret facilities, then
commit their reference here. Crash recovery abandons pending grants; it never
resurrects invitations. Redeem reserves a nominated identity, not task access.
The network owner MUST prove that identity on the single-key-restricted ACK
channel before calling activate. This store alone is not authorization.
"""

from contextlib import contextmanager
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import time

_ALIAS = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")


class EnrollmentError(ValueError):
    """Deliberately carries no credential or caller-controlled value."""


def alias(value):
    if not isinstance(value, str) or not _ALIAS.fullmatch(value):
        raise EnrollmentError(
            "peer alias must be 1–32 lowercase letters, digits or hyphens, starting with a letter"
        )
    return value


class EnrollmentStore:
    """Profile-scoped state. Construct only during explicit setup/service startup.

    The data directory contains verifiers and public identities, never invitation
    plaintext, bearer tokens, Tailcat addresses, PSKs or private keys.
    """

    def __init__(self, directory=None, clock=time.time):
        if directory is None:
            from plugins.plugin_storage import plugin_data_dir

            directory = plugin_data_dir("tailcat-link")
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise EnrollmentError("link state directory must not be a symlink")
        self.directory.chmod(0o700)
        self.path = self.directory / "enrollment.db"
        if self.path.is_symlink():
            raise EnrollmentError("link state database must not be a symlink")
        self.clock = clock
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS invitations (
                    id TEXT PRIMARY KEY, verifier BLOB NOT NULL,
                    expires REAL NOT NULL, state TEXT NOT NULL,
                    peer TEXT, identity TEXT
                );
                CREATE TABLE IF NOT EXISTS peers (
                    name TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE,
                    direction TEXT NOT NULL CHECK(direction='controller-to-worker'),
                    state TEXT NOT NULL, credential_ref TEXT,
                    invitation TEXT NOT NULL UNIQUE
                );
            """)
        self.path.chmod(0o600)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            if db.in_transaction:
                db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            db.close()

    def issue(self, ttl=300):
        if not isinstance(ttl, int) or not 1 <= ttl <= 900:
            raise EnrollmentError("invitation lifetime must be 1–900 seconds")
        ident, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
        with self._db() as db:
            # Bound retained disposable invitation records.
            db.execute(
                "DELETE FROM invitations WHERE state='issued' AND expires<=?",
                (self.clock(),),
            )
            if db.execute("SELECT count(*) FROM invitations").fetchone()[0] >= 1024:
                raise EnrollmentError(
                    "enrollment history limit reached; operator cleanup required"
                )
            db.execute(
                "INSERT INTO invitations VALUES (?,?,?,'issued',NULL,NULL)",
                (ident, hashlib.sha256(secret.encode()).digest(), self.clock() + ttl),
            )
        return ident + "." + secret

    def redeem(self, invitation, name, authenticated_identity):
        name = alias(name)
        # This key is a nomination until the transport authenticates activation.
        if not isinstance(authenticated_identity, str) or not re.fullmatch(
            r"nodekey:[0-9a-f]{64}", authenticated_identity
        ):
            raise EnrollmentError("authenticated Tailcat identity required")
        if not isinstance(invitation, str) or len(invitation) > 128:
            raise EnrollmentError("invitation invalid or unavailable")
        ident, sep, secret = invitation.partition(".")
        if not sep or not re.fullmatch(r"[0-9a-f]{32}", ident):
            raise EnrollmentError("invitation invalid or unavailable")
        with self._db() as db:
            row = db.execute(
                "SELECT verifier,expires,state FROM invitations WHERE id=?", (ident,)
            ).fetchone()
            if (
                row is None
                or not hmac.compare_digest(
                    row[0], hashlib.sha256(secret.encode()).digest()
                )
                or row[1] <= self.clock()
                or row[2] != "issued"
            ):
                raise EnrollmentError("invitation invalid or unavailable")
            try:
                db.execute(
                    "INSERT INTO peers VALUES (?,?,'controller-to-worker','pending',NULL,?)",
                    (name, authenticated_identity, ident),
                )
            except sqlite3.IntegrityError:
                raise EnrollmentError(
                    "peer alias or identity already exists; explicitly revoke and re-pair"
                ) from None
            db.execute(
                "UPDATE invitations SET state='consumed',peer=?,identity=? WHERE id=?",
                (name, authenticated_identity, ident),
            )
        return ident

    def activate(self, enrollment_id, credential_ref):
        # A reference only; caller must not put the bearer value in this field.
        if not isinstance(credential_ref, str) or not re.fullmatch(
            r"LINK_PEER_[A-F0-9]{32}", credential_ref
        ):
            raise EnrollmentError("Hermes credential reference required")
        with self._db() as db:
            cur = db.execute(
                "UPDATE peers SET state='trusted',credential_ref=? WHERE invitation=? AND state='pending'",
                (credential_ref, enrollment_id),
            )
            if cur.rowcount != 1:
                raise EnrollmentError("enrollment is not pending")

    def abandon_pending(self):
        # Only the exclusive lifecycle owner may call this on restart.
        with self._db() as db:
            db.execute("UPDATE peers SET state='abandoned' WHERE state='pending'")

    def revoke(self, name):
        """Persist local deny first; caller MUST close transport and delete secret.

        Returning a reference is not proof that either external cleanup happened.
        Tombstones prevent old invitations from ever restoring this grant.
        """
        name = alias(name)
        with self._db() as db:
            row = db.execute(
                "SELECT credential_ref FROM peers WHERE name=?", (name,)
            ).fetchone()
            # Retain the reference until external credential deletion is confirmed;
            # a crash must not erase the cleanup obligation.
            db.execute("UPDATE peers SET state='revoked' WHERE name=?", (name,))
        return row[0] if row else None

    def status(self):
        with self._db() as db:
            rows = db.execute(
                "SELECT name,direction,state FROM peers ORDER BY name"
            ).fetchall()
        return [dict(zip(("name", "direction", "state"), row)) for row in rows]
