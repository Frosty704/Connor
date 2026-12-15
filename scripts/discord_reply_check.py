"""Dev check: real Discord replies through the running Connor's bridge job path.

Sends real messages, so it refuses to run unless all of this holds:
  * Persona is off in that Connor (a friend's reply must never share the client with this);
  * --friend is exactly the one test account whose name hashes to TEST_FRIEND_SHA256;
  * --send is given. Without it the checks run and nothing is sent.

Everything goes through the hub (discord_bridge.read / .send), so it runs as jobs on the bridge
worker. Never drive the client from a second process: it is shared with the persona.

    core\\.venv\\Scripts\\python scripts\\discord_reply_check.py --friend <name> [--send]

Sends three short messages: a reply to that DM's newest message from them, a reply to a made-up
message id (must fall back to a normal message), and a plain one (must not be a reply).
"""
import argparse
import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
# A hash, so the test account's name stays out of the repository.
TEST_FRIEND_SHA256 = "a3a3da67abe72a0c2e32b70540aae2d8c909ed3277a313734dd93d404c287e18"
MADE_UP_ID = "123456789012345678"


class Hub:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    async def request(self, type_, data=None, timeout=120.0):
        self.n += 1
        rid = f"reply-check-{self.n}"
        await self.ws.send_json({"id": rid, "type": type_, "data": data or {}})
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = await self.ws.receive(timeout=max(0.1, end - time.monotonic()))
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise RuntimeError("the hub connection closed")
            d = json.loads(msg.data)
            if d.get("type") == "reply" and d.get("id") == rid:
                if "error" in d:
                    raise RuntimeError(str(d["error"]))
                return d.get("data")
        raise TimeoutError(type_)


async def main(friend: str, send: bool) -> int:
    if hashlib.sha256(friend.encode("utf-8")).hexdigest() != TEST_FRIEND_SHA256:
        print("Refusing: that isn't the test account.")
        return 2
    rt = ROOT / "data" / "runtime.json"
    if not rt.exists():
        print("Connor isn't running.")
        return 2
    r = json.loads(rt.read_text(encoding="utf-8"))
    url = f"ws://127.0.0.1:{r['port']}/ws?token={r['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        hub = Hub(ws)
        st = await hub.request("persona.status")
        if st.get("enabled"):
            print("Refusing: Persona is on. Turn it off first.")
            return 2
        got = await hub.request("discord_bridge.read", {"friend": friend, "limit": 30, "media": False})
        msgs = got.get("messages") or []
        theirs = [m for m in msgs if m.get("author") == "them"]
        if not theirs:
            print(f"No message from them in the DM to reply to: {got.get('error') or 'send one first'}.")
            return 1
        print(f"DM read: {len(msgs)} messages.")
        if not send:
            print("Checks passed. Add --send to send the three test messages.")
            return 0
        target = theirs[-1]["id"]
        stamp = time.strftime("%H:%M:%S")
        cases = [("real reply", f"reply check {stamp} one", target, True),
                 ("made-up target", f"reply check {stamp} two", MADE_UP_ID, False),
                 ("plain", f"reply check {stamp} three", None, False)]
        ok = True
        for name, text, reply_to, want in cases:
            res = await hub.request("discord_bridge.send", {"friend": friend, "text": text, "reply_to": reply_to})
            reply = res.get("reply") or {}
            good = res.get("ok") and bool(reply.get("verified")) == want
            ok = ok and good
            print(f"{'ok  ' if good else 'FAIL'} {name}: status {res.get('status')}, reply {reply}, {res.get('error')}")
        return 0 if ok else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--friend", required=True)
    p.add_argument("--send", action="store_true")
    a = p.parse_args()
    sys.exit(asyncio.run(main(a.friend, a.send)))
