"""Forwarders on the mail panel, through its CMD_API interface (HTTP Basic auth)."""
import httpx

from .config import Config


class Panel:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.auth = (cfg.panel_user, cfg.panel_password)

    def add_forwarder(self, name: str) -> None:
        r = httpx.post(self.cfg.panel_url + "/CMD_EMAIL_FORWARDER", params={"json": "yes"}, auth=self.auth, timeout=30,
                       json={"user": name, "email": self.cfg.imap_user, "domain": self.cfg.domain,
                             "json": "yes", "action": "create"})
        if r.status_code != 200 or not r.json().get("success"):
            raise RuntimeError("panel did not create forwarder %s: %s %s" % (name, r.status_code, r.text[:200]))

    def remove_forwarder(self, name: str) -> None:
        r = httpx.post(self.cfg.panel_url + "/CMD_API_EMAIL_FORWARDERS", auth=self.auth, timeout=30,
                       data={"domain": self.cfg.domain, "action": "delete", "select0": name})
        if r.status_code != 200 or "error=0" not in r.text:
            raise RuntimeError("panel did not delete forwarder %s: %s %s" % (name, r.status_code, r.text[:200]))
