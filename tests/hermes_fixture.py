"""Hermes A2A fixture: real adapter/client; deterministic execution at agent boundary.

Run only with a disposable HOME/HERMES_HOME, under the integration test owner.
No model provider or live gateway is used. Configuration travels over private stdin.
"""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

cfg = json.loads(sys.stdin.readline())
if cfg["mode"] == "client":
    import yaml

    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "a2a_agents": {
                    "spark": {
                        "url": cfg["url"],
                        "auth": {"type": "bearer", "token": cfg["token"]},
                    }
                }
            }
        )
    )
    from plugins.platforms.a2a.tools import a2a_call

    print(
        json.dumps(
            {
                "result": a2a_call(
                    {"agent": "spark", "message": "Run the configured test suite"}
                )
            }
        ),
        flush=True,
    )
else:
    os.environ.update(
        A2A_PEER_TOKENS="controller:" + cfg["token"],
        A2A_TRUSTED_PEERS="controller",
        A2A_PORT="0",
    )
    from gateway.config import PlatformConfig
    from plugins.platforms.a2a.adapter import A2AAdapter

    async def run():
        adapter = A2AAdapter(PlatformConfig(enabled=True))
        workspace = Path(os.environ["HERMES_HOME"]) / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "suite.py").write_text(
            "from pathlib import Path\np=Path('executions')\n"
            "p.write_text(str(int(p.read_text())+1) if p.exists() else '1')\n"
            "assert 2+2 == 4\nprint('configured test suite: PASS')\n"
        )

        async def execute(event):
            # Only replace inference. Preserve actual A2A dispatch/future/result handling.
            result = subprocess.run(
                [sys.executable, "suite.py"],
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            await adapter.send(
                event.source.chat_id, result.stdout, metadata={"notify": True}
            )

        adapter.handle_message = execute
        adapter._message_handler = object()
        if not await adapter.connect():
            raise RuntimeError("fixture adapter failed to start")
        print(
            json.dumps({"url": "http://127.0.0.1:" + str(adapter._httpd.server_port)}),
            flush=True,
        )
        try:
            await asyncio.to_thread(sys.stdin.read)
        finally:
            await adapter.disconnect()

    asyncio.run(run())
