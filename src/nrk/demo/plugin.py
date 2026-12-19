"""Let an AI-tool plugin (nrk-mcp) ask for repairs on the demo's disposable nodes.

The plugin reads with the shop's read-only credentials and asks through the executor's
agent socket. It can never decide: decisions stay on the owner page.
"""
import json
import os

from nrk.executor import AgentServer

DONE = ("resolved", "paid")


class Plugin:
    def __init__(self, demo, config=None):
        self.demo = demo
        self.server = None
        self.fixed = config
        self.config = None

    def start(self):
        demo = self.demo
        # A fixed path survives lab resets, so an AI tool keeps one NRK_CONFIG.
        self.config = self.fixed or demo.root / "agent.json"
        socket = demo.root / "agent.sock"
        self.config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fresh = self.config.with_name(self.config.name + ".new")
        fresh.unlink(missing_ok=True)
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(json.dumps({
                "lnd": {"url": demo.shop.url, "cert": str(demo.shop.cert),
                        "read_mac": str(demo.shop.read_mac)},
                "core": {"url": demo.core.url, "credential": str(demo.core.credential)},
                "self_repair_peer": demo.address,
                "agent_socket": str(socket),
            }, indent=2))
        fresh.replace(self.config)
        # One OS user owns this whole disposable lab, so the socket accepts that user.
        # An installed executor accepts only the separate agent account (--agent-uid).
        self.server = AgentServer(demo.executor, socket, os.geteuid()).__enter__()

    def stop(self):
        if self.server is not None:
            self.server.__exit__(None, None, None)
            self.server = None

    def state(self):
        if self.server is None:
            return None
        return {"config_path": str(self.config), "cases": self.demo.executor.overview()}

    def decide(self, case_id, approve, round=None):
        """Owner page decision for a plugin case. Returns the finished plugin case, if any."""
        if type(approve) is not bool or not isinstance(case_id, str):
            raise ValueError
        self.demo.executor.decide(case_id, approve, round=round)
        return next((row for row in self.demo.executor.overview()
                     if row["id"] == case_id and row["step"] in DONE), None)
