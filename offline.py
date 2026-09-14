"""Offline metadata and deny-only operations. Never starts transport."""

import sqlite3
from .support import home, configuration, config_update, LinkError, secret_delete
from .enrollment import EnrollmentStore, alias


def status(name=None):
    path = home() / "plugin-data/tailcat-link/enrollment.db"
    peers = []
    if path.exists():
        if path.is_symlink():
            raise LinkError("Refusing symlinked link state")
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            for n, d, s, i in db.execute(
                "SELECT name,direction,state,identity FROM connections ORDER BY name"
            ):
                if name and n != name:
                    continue
                peers.append(
                    dict(
                        name=n,
                        direction=d,
                        state=s,
                        identity=i,
                        helper="unknown",
                        transport="unknown",
                        authentication="unknown",
                        a2a="unknown",
                    )
                )
    if name and not peers:
        raise LinkError("Unknown peer alias")
    return {
        "enabled": bool(configuration().get("enabled")),
        "owner": "unreachable; availability not verified",
        "peers": peers,
    }


def deny(op, name=None):
    from gateway.status import acquire_scoped_lock, release_scoped_lock

    acquired, _ = acquire_scoped_lock("tailcat-link", str(home()))
    if not acquired:
        raise LinkError(
            "Link owner is running but unreachable; cannot safely perform offline cleanup"
        )
    try:
        if op == "disable":

            def update(c):
                c.setdefault("tailcat_link", {})["enabled"] = False
                agents = c.setdefault("a2a_agents", {})
                for alias, value in list(agents.items()):
                    if isinstance(value, dict) and value.get("link_owned"):
                        agents.pop(alias)
                c.setdefault("gateway", {}).setdefault("platforms", {}).setdefault(
                    "link", {}
                )["enabled"] = False

            config_update(update)
            return {"enabled": False, "owner": "offline"}
        alias(name)
        store = EnrollmentStore()
        with store._db() as db:
            row = db.execute(
                "SELECT id,secret_ref,direction FROM connections WHERE name=?", (name,)
            ).fetchone()
            if not row:
                raise LinkError("Unknown peer alias")
            db.execute("UPDATE connections SET state='revoked' WHERE name=?", (name,))
            db.execute("UPDATE peers SET state='revoked' WHERE name=?", (name,))
        secret_delete(row[1])
        secret_delete("LINK_LOCAL_" + row[0].upper())

        def remove(c):
            peers = c.get("a2a_agents", {})
            if peers.get(name, {}).get("link_owned"):
                peers.pop(name)

        config_update(remove)
        return {
            "name": name,
            "state": "revoked",
            "remote_cleanup": "outstanding; remove the peer on the other device",
            "running_work": "may continue; execution cancellation not claimed",
        }
    finally:
        release_scoped_lock("tailcat-link", str(home()))
