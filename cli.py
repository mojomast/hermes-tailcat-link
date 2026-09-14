"""Native hermes link command group; no secrets accepted as argv options."""

import getpass
import hashlib
import json
from pathlib import Path
import secrets
import sys

from .support import (
    Helper,
    LinkError,
    compatible,
    configuration,
    config_update,
    home,
    secret_get,
    secret_set,
)


def setup_parser(parser):
    sub = parser.add_subparsers(dest="link_command", required=True)
    s = sub.add_parser("setup", help="Configure this optional profile-scoped transport")
    s.add_argument(
        "--helper", required=True, help="Path to explicitly built compatible helper"
    )
    s.add_argument(
        "--receive",
        action="store_true",
        help="Permit this profile to issue one-way task invitations",
    )
    s.add_argument(
        "--region-file", help="Fixed DERP region JSON, including self-hosted region"
    )
    s.add_argument(
        "--derp-map-url",
        default="",
        help="Explicit alternate map URL used only at setup",
    )
    s.add_argument(
        "--region", type=int, default=1, help="Pin region ID from map (default 1)"
    )
    s.add_argument("--json", action="store_true")
    p = sub.add_parser(
        "invite", help="Print a sensitive single-use controller-to-worker invitation"
    )
    p.add_argument("--ttl", type=int, default=300)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("join", help="Privately redeem an invitation")
    p.add_argument("--name", required=True)
    p.add_argument(
        "--stdin", action="store_true", help="Read invitation from stdin, not argv"
    )
    p.add_argument("--json", action="store_true")
    for cmd in ("list", "tasks", "disable"):
        p = sub.add_parser(cmd)
        p.add_argument("--json", action="store_true")
    for cmd in ("status", "revoke"):
        p = sub.add_parser(cmd)
        p.add_argument("name")
        p.add_argument("--json", action="store_true")
    p = sub.add_parser("task", help="Poll a known journal entry without resubmitting")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser(
        "acknowledge",
        help="Acknowledge an unknown outcome and permit future submissions; does not replay",
    )
    p.add_argument("id")
    p.add_argument("--json", action="store_true")


def configure(args):
    compatible()
    if sys.platform not in ("linux", "darwin"):
        raise LinkError(
            "This preview requires POSIX profile permissions; Windows runtime is not supported"
        )
    if secret_get("A2A_BEARER_TOKEN") or secret_get("A2A_PEER_TOKENS"):
        raise LinkError(
            "Use a dedicated profile without existing A2A receiver credentials"
        )
    from hermes_cli.config import load_config

    current = load_config()
    if current.get("gateway", {}).get("multiplex_profiles"):
        raise LinkError(
            "Link v1 requires a dedicated non-multiplexed receiving profile"
        )
    if current.get("gateway", {}).get("platforms", {}).get("a2a", {}).get("enabled"):
        raise LinkError("Use a separate profile from an existing native A2A receiver")
    path = Path(args.helper).expanduser().resolve(strict=True)
    helper = Helper(path)
    try:
        if args.region_file:
            raw = Path(args.region_file).read_bytes()
            if len(raw) > 65536:
                raise LinkError("Relay region file too large")
            region = json.loads(raw)
            if (
                not isinstance(region, dict)
                or not region.get("RegionID")
                or not region.get("Nodes")
            ):
                raise LinkError(
                    "Expected Tailcat DERPRegion JSON with RegionID and Nodes"
                )
        else:
            region = helper.call(
                "region", region_id=args.region, map_url=args.derp_map_url
            )
    finally:
        helper.close()
    if not secret_get("LINK_CONTROL_TOKEN"):
        secret_set("LINK_CONTROL_TOKEN", secrets.token_urlsafe(32))
    settings = {
        "enabled": True,
        "receive": args.receive,
        "helper": str(path),
        "helper_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "region": region,
    }
    previous = configuration()
    if previous and previous.get("region") != region:
        raise LinkError(
            "Relay change requires explicit revocation/re-pairing; existing saved relay was preserved"
        )

    def update(c):
        c["tailcat_link"] = settings
        c.setdefault("gateway", {}).setdefault("platforms", {}).setdefault("link", {})[
            "enabled"
        ] = True
        # Installing an external plugin creates an explicit plugin allowlist.
        # Enable the EXISTING A2A plugin; never clone/register its model tools.
        plugins = c.setdefault("plugins", {})
        enabled = plugins.setdefault("enabled", [])
        if "platforms/a2a" not in enabled:
            enabled.append("platforms/a2a")
        plugins["disabled"] = [
            p
            for p in plugins.get("disabled", [])
            if p not in ("a2a-platform", "platforms/a2a")
        ]

    config_update(update)
    return {
        "configured": True,
        "receiving_profile": str(home()),
        "receive": args.receive,
        "next": "Start hermes gateway run for this profile. Enable hermes tools enable a2a --platform cli for the next session.",
    }


def control(op, **data):
    from .runtime import http_request

    try:
        runtime = json.loads(
            (home() / "plugin-data/tailcat-link/runtime.json").read_text()
        )
    except (OSError, ValueError):
        raise LinkError(
            "Link owner is offline; run hermes gateway run for this profile"
        ) from None
    try:
        code, _, body = http_request(
            runtime["url"] + "/control",
            "POST",
            json.dumps(dict(op=op, **data)).encode(),
            headers={"X-Link-Control": secret_get("LINK_CONTROL_TOKEN")},
        )
        result = json.loads(body)
        if code != 200 or "error" in result:
            raise LinkError(result.get("error", "Link request refused"))
        return result
    except LinkError:
        raise
    except Exception:
        raise LinkError(
            "Link owner unavailable; start the configured gateway"
        ) from None


def dispatch(args):
    try:
        cmd = args.link_command
        if cmd == "setup":
            result = configure(args)
        elif cmd == "join":
            invitation = (
                sys.stdin.readline(16385).strip()
                if args.stdin
                else getpass.getpass("Private invitation: ")
            )
            if len(invitation) > 16384:
                raise LinkError("Invitation too large")
            result = control("join", name=args.name, invitation=invitation)
        elif cmd == "invite":
            result = control("invite", ttl=args.ttl)
        elif cmd == "disable":
            try:
                result = (
                    control("disable")
                    if configuration().get("enabled")
                    else {"enabled": False}
                )
            except LinkError:
                from .offline import deny

                result = deny("disable")

            def update(c):
                c.setdefault("tailcat_link", {})["enabled"] = False
                c.setdefault("gateway", {}).setdefault("platforms", {}).setdefault(
                    "link", {}
                )["enabled"] = False

            config_update(update)
        elif cmd in ("list", "status"):
            name = getattr(args, "name", None)
            try:
                result = control("status", name=name)
            except LinkError:
                from .offline import status

                result = status(name)
        elif cmd == "revoke":
            try:
                result = control("revoke", name=args.name)
            except LinkError:
                from .offline import deny

                result = deny("revoke", args.name)
        elif cmd == "tasks":
            result = control("tasks")
        elif cmd == "task":
            result = control("task", id=args.id)
        elif cmd == "acknowledge":
            result = control("acknowledge", id=args.id)
        else:
            raise LinkError("Unknown link command")
        if cmd == "invite" and not args.json:
            print(result["direction"])
            print(result["invitation"])
        else:
            print(json.dumps(result, indent=None if args.json else 2))
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, LinkError)
            else "Link operation failed; verify setup and receiving compatibility"
        )
        print(json.dumps({"error": message}), file=sys.stderr)
        raise SystemExit(2) from None
