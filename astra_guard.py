"""Layer 4d: proves Astra is talking to the right Bybit DEMO account before it places orders."""
import json
import logging
import time

from astra_db import get_state, set_state
from astra_exchange import BybitAPIError, ExchangeError

log = logging.getLogger("astra")
MAX_AGE = 600          # an order needs a successful verification from the last 10 minutes


class AccountGuard:
    """States: unverified | verified | unreachable | bad_key | mismatch."""

    def __init__(self, conn, client):
        self.conn, self.client = conn, client
        self.state, self.detail = "unverified", "not checked yet"
        self.verified_at = None
        self.user_id = None
        self.pending_uid = None

    def verify(self):
        try:
            info = self.client.api_key_info()
        except BybitAPIError as exc:
            self.state, self.detail = "bad_key", "Bybit rejected the key on the demo server (%s)" % exc
            return False
        except ExchangeError as exc:
            self.state, self.detail = "unreachable", "could not reach the Bybit demo server (%s)" % exc
            return False
        problems = []
        if info.get("readOnly") != 0:
            problems.append("the key is read-only")
        perms = info.get("permissions") or {}
        if "SpotTrade" not in (perms.get("Spot") or []):
            problems.append("the key has no Spot trade permission")
        if info.get("uta") != 1:
            problems.append("the account is not a Unified Trading account")
        if "withdraw" in json.dumps(perms).lower():
            problems.append("the key allows withdrawals - create a key without that permission")
        if problems:
            self.state, self.detail = "bad_key", "; ".join(problems)
            return False
        uid = str(info.get("userID"))
        self.user_id = uid
        known = get_state(self.conn, "demo_account_uid")
        if known is None:
            set_state(self.conn, "demo_account_uid", uid)
        elif known != uid:
            self.pending_uid = uid
            self.state = "mismatch"
            self.detail = "the account behind this key changed (was ...%s, now ...%s)" % (known[-4:], uid[-4:])
            return False
        self.state, self.detail, self.verified_at = "verified", "demo account ...%s" % uid[-4:], time.time()
        return True

    def can_open(self):
        if self.state != "verified" or time.time() - (self.verified_at or 0) > MAX_AGE:
            self.verify()
        if self.state == "verified":
            return True, ""
        return False, "account not verified: " + self.detail

    def can_close(self):
        if self.state in ("mismatch", "bad_key"):
            return False, "account check failed: " + self.detail
        return True, ""

    def accept_new_account(self):
        if not self.pending_uid:
            return False
        set_state(self.conn, "demo_account_uid", self.pending_uid)
        self.pending_uid = None
        return self.verify()
