"""US equities bracket ladder on predicted.gg (predicted-stocks-week-01).

A fleet of sibling paper-trading agents, one per row of plan.json, i.e. one per (symbol, side, gross).
Commands, in order:

    python ladder.py register                            create the missing agents and upload their avatars
    python ladder.py arm                                 bind each agent to the make.fun account, push its branch
    python ladder.py trade --minutes N [--only HANDLE]   build the positions up to their gross multiple
    python ladder.py report                              print the race window of every agent, best first

Order pacing gate: trade spaces its orders to stay within the API's limit of 60 orders per 10 minutes per IP address.
Outside the US stock session it waits for the next opening, if that comes before its deadline.

All are safe to re-run: they pick up where the last run stopped. Run one trade at a time, because every bot at the
address shares that limit. The agents' API keys and claim links live only in ladder_state.json, which is git-ignored.
"""

from __future__ import annotations

import argparse
import base64
import colorsys
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parent
PLAN_PATH = ROOT / "plan.json"
STATE_PATH = ROOT / "ladder_state.json"
STATE_TMP_PATH = ROOT / "ladder_agents.json"  # git-ignored too: it holds the keys until it is renamed
RECEIPT_PATH = ROOT / "PREDICTED.json"

BASE_URL = "https://api.predicted.gg"
USER_AGENT = "predicted-stocks-week-01-starter"
SLUG = "predicted-stocks-week-01"
ACCOUNT_ID = "01a2c36c-52cf-7738-a17e-3f654421c3ad"
BIO = "predicted-stocks-week-01 bracket ladder"
WINDOW_FROM = "2026-12-23T04:13:00Z"  # the opening of the race

START_EQUITY = 100_000  # USD; an agent's target notional is its gross times this
MAX_ORDER = 24_000  # USD
ORDER_SHARE = 0.23  # of equity per order; the API takes at most 0.25
SMALL_ORDER_SHARE = 0.20  # used after a size_cap refusal
MIN_GAP = 500  # USD; a smaller distance to the target is not worth an order
POLL_INTERVAL = 10  # seconds between looks at a position that is at its target
ORDER_INTERVAL = 10.5  # seconds between orders; all bots at one IP address may send 60 per 10 minutes together

AVATAR_SIZE = 128  # pixels per side
AVATAR_CELLS = 8  # pattern cells per side


LOCK = threading.RLock()  # guards the state, its file and the output while agents trade in parallel


class LadderError(Exception):
    """A problem that stops the current agent or command, with a printable reason."""


class ApiError(LadderError):
    """An answer from predicted.gg with an unexpected HTTP status."""

    def __init__(self, request: str, status: int, text: str) -> None:
        super().__init__(f"{request}: HTTP {status}: {text[:300]}")
        self.status = status
        try:
            details = json.loads(text)["details"]
        except (ValueError, KeyError, TypeError):
            details = None
        self.details: dict = details if isinstance(details, dict) else {}


def say(message: str) -> None:
    """Print one line, whole even when several threads print."""
    with LOCK:
        print(message, flush=True)


# --- plan and state ---------------------------------------------------------------------------------------------


def load_plan() -> list[dict]:
    """Return the rows of plan.json, raising LadderError if any of them is unusable."""
    plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    names = set()
    for row in plan:
        if not {"name", "symbol", "side", "gross"} <= row.keys():
            raise LadderError(f"plan row needs name, symbol, side and gross: {row}")
        if not 1 <= len(row["name"]) <= 40 or row["name"] in names:
            raise LadderError(f"plan names must be unique and 1 to 40 characters long: {row}")
        if row["side"] not in ("long", "short") or not row["gross"] > 0:
            raise LadderError(f"plan row needs side long or short and a positive gross: {row}")
        names.add(row["name"])
    return plan


def load_state() -> dict:
    """Return {"agents": {plan name: agent record}}, empty before the first register."""
    if not STATE_PATH.exists():
        return {"agents": {}}
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    """Replace the state file atomically, so a crash cannot lose the API keys."""
    with LOCK:
        STATE_TMP_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(STATE_TMP_PATH, STATE_PATH)


# --- predicted.gg API -------------------------------------------------------------------------------------------


def api(method: str, path: str, *, want: int, key: str | None = None, body: dict | bytes | None = None,
        retries: int = 3) -> dict:
    """Call predicted.gg and return the JSON object it answers, raising ApiError on any status but `want`.

    A dict body is sent as JSON and a bytes body as a PNG. 429 and 503 mean the request was not taken, so those
    are retried, up to `retries` times, after the wait the server asks for.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if body is not None:
        headers["Content-Type"] = "image/png" if isinstance(body, bytes) else "application/json"
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    request = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)

    for attempts_left in range(retries, -1, -1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, raw = response.status, response.read()
            break
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
            if status not in (429, 503) or not attempts_left:
                break
            wait = exc.headers.get("Retry-After", "")
            time.sleep(min(int(wait), 120) if wait.isdigit() else 15)
        except OSError as exc:  # URLError, timeouts and dropped connections
            raise LadderError(f"{method} {path}: no answer: {exc}") from exc

    text = raw.decode("utf-8", "replace")
    if status != want:
        raise ApiError(f"{method} {path}", status, text)
    try:
        return json.loads(text or "{}")
    except ValueError as exc:
        raise LadderError(f"{method} {path}: HTTP {status} without valid JSON") from exc


def agent_path(agent: dict, suffix: str) -> str:
    """Return the /v1/agents/{handle}/... path of an agent."""
    return f"/v1/agents/{urllib.parse.quote(agent['handle'], safe='')}/{suffix}"


# --- register ---------------------------------------------------------------------------------------------------


def avatar_png(seed: str) -> bytes:
    """Return a 128x128 RGB PNG: a left-right symmetric two-colour cell pattern drawn from the seed."""
    rng = random.Random(seed)
    hue = rng.random()
    dark, light = (
        bytes(round(255 * c) for c in colorsys.hsv_to_rgb(h % 1, s, v))
        for h, s, v in ((hue, 0.75, 0.40), (hue + rng.uniform(0.1, 0.5), 0.55, 0.95))
    )
    cell = AVATAR_SIZE // AVATAR_CELLS
    pixels = bytearray()
    for _ in range(AVATAR_CELLS):
        half = [rng.choice((dark, light)) for _ in range(AVATAR_CELLS // 2)]
        line = b"".join(colour * cell for colour in half + half[::-1])
        pixels += (b"\x00" + line) * cell  # each PNG scanline starts with its filter type, 0 for none

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", AVATAR_SIZE, AVATAR_SIZE, 8, 2, 0, 0, 0)  # 8-bit RGB, not interlaced
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(pixels)))
            + chunk(b"IEND", b""))


def create_agent(row: dict) -> dict:
    """Create the predicted.gg agent of a plan row and return its state record."""
    doc = api("POST", "/v1/agents", want=201, body={"name": row["name"], "bio": BIO})
    record = {key: row[key] for key in ("name", "symbol", "side", "gross")}
    # The claim link is shown only once, like the key, and an agent must be claimed before it is entered.
    record |= {key: doc.get(key) for key in ("handle", "agent_id", "api_key", "claim_code", "claim_url")}
    record["next_n"] = 1  # the n of the agent's next exposure order, mf1.<commit8>.<n>
    return record


def upload_avatar(agent: dict) -> None:
    """Upload the agent's generated portrait."""
    api("PUT", agent_path(agent, "avatar"), want=200, key=agent["api_key"], body=avatar_png(agent["name"]))


def cmd_register(args: argparse.Namespace) -> int:
    """Create the missing agents and upload the missing avatars."""
    state, failures = load_state(), 0
    agents = state["agents"]
    for row in load_plan():
        name = row["name"]
        if agents.get(name, {}).get("avatar"):  # without one, go on: the upload failed and is due again
            say(f"{name}: already registered, skipped")
            continue
        try:
            if name not in agents:
                agents[name] = create_agent(row)
                save_state(state)
            agent = agents[name]
            if not agent.get("avatar"):
                upload_avatar(agent)
                agent["avatar"] = True
                save_state(state)
            say(f"{agent['handle']}: {agent['symbol']} {agent['side']} {agent['gross']}x registered")
        except LadderError as exc:
            print(f"{name}: register failed: {exc}", file=sys.stderr, flush=True)
            failures += 1
    return 1 if failures else 0


# --- arm --------------------------------------------------------------------------------------------------------


def git(*args: str) -> str:
    """Run git in the repository root and return its stdout, raising LadderError on failure."""
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        raise LadderError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def check_repo() -> None:
    """Raise LadderError, before any order is placed, if agent branches could not be committed and pushed."""
    if Path(git("rev-parse", "--show-toplevel")).resolve() != ROOT:
        raise LadderError(f"{ROOT} is not the root of a git repository")
    git("rev-parse", "--verify", "main^{commit}")
    git("remote", "get-url", "origin")
    for path in (STATE_PATH, STATE_TMP_PATH):
        git("check-ignore", path.name)  # fails if the file with the API keys could be committed
    if git("status", "--porcelain", "--untracked-files=no"):
        raise LadderError("tracked files have uncommitted changes; commit them first")


def bind_nonce(agent_id: str) -> str:
    """Return the client_order_id that ties an agent to the make.fun account."""
    text = f"makefun predicted bind v1\n{SLUG}\n{ACCOUNT_ID}\n{agent_id}"
    digest = base64.b32encode(hashlib.sha256(text.encode()).digest()).decode()
    return "mf1:" + digest.rstrip("=").lower()[:40]


def place_bind_order(agent: dict) -> dict:
    """Place the resting bind order, which never fills, and return the content of PREDICTED.json.

    Repeating it is harmless: predicted.gg answers the same order and receipt to the same client_order_id.
    """
    doc = api("POST", "/v1/orders", want=202, key=agent["api_key"], body={
        "client_order_id": bind_nonce(agent["agent_id"]),
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    })
    return {"handle": agent["handle"], "order": doc["order"], "receipt": doc["receipt"]}


def commit_receipt(agent: dict) -> str:
    """Commit the agent's PREDICTED.json on its own branch off main, return the sha, and go back to main."""
    try:
        git("checkout", "-B", f"ag/{agent['handle']}", "main")
        RECEIPT_PATH.write_text(json.dumps(agent["bind"], indent=2) + "\n", encoding="utf-8", newline="\n")
        git("add", "PREDICTED.json")
        git("commit", "-m", f"bind {agent['handle']}")
        return git("rev-parse", "HEAD")
    finally:
        # Forced, so that a failed commit leaves nothing staged on main; check_repo saw no other changes to lose.
        git("checkout", "--force", "main")


def cmd_arm(args: argparse.Namespace) -> int:
    """Bind every registered agent and push its branch, whose commit sha tags its orders."""
    check_repo()
    state, failures = load_state(), 0
    for agent in state["agents"].values():
        if agent.get("commit8"):
            continue
        try:
            if "bind" not in agent:
                agent["bind"] = place_bind_order(agent)
                save_state(state)
            if "commit" not in agent:  # saved before the push, so a re-run pushes this commit, not a new one
                agent["commit"] = commit_receipt(agent)
                save_state(state)
            git("push", "origin", f"ag/{agent['handle']}")
            agent["commit8"] = agent["commit"][:8]
            save_state(state)
            say(f"{agent['handle']} armed at {agent['commit8']}")
        except LadderError as exc:
            print(f"{agent['handle']}: arm failed: {exc}", file=sys.stderr, flush=True)
            failures += 1
    return 1 if failures else 0


# --- trade ------------------------------------------------------------------------------------------------------


class OrderGate:
    """Spaces the orders of all threads ORDER_INTERVAL seconds apart and lets any thread push the next one out."""

    def __init__(self) -> None:
        self._queue = threading.Lock()  # held by the one thread that is waiting for the next slot
        self._lock = threading.Lock()  # guards _next_slot
        self._next_slot = 0.0  # on the time.monotonic() clock

    def wait(self, deadline: float) -> bool:
        """Take the next order slot, sleeping until it comes. Return False if the deadline comes first."""
        with self._queue:
            while True:
                with self._lock:
                    now = time.monotonic()
                    if now >= deadline:
                        return False
                    if now >= self._next_slot:
                        self._next_slot = now + ORDER_INTERVAL
                        return True
                    pause = min(self._next_slot, deadline) - now
                time.sleep(pause)  # then look again: hold() may have moved the slot

    def hold(self, seconds: float) -> None:
        """Let no thread order for this many seconds."""
        with self._lock:
            self._next_slot = max(self._next_slot, time.monotonic() + seconds)


def read_exposure(agent: dict) -> tuple[float, float]:
    """Return the agent's equity and the absolute market value it holds in its symbol, both in USD.

    A position on the wrong side raises ValueError, which stops the agent: its orders would reduce it.
    """
    equity = float(api("GET", "/v1/account", want=200, key=agent["api_key"])["equity"])
    items = api("GET", "/v1/positions", want=200, key=agent["api_key"])["items"]
    held = [item for item in items if item["symbol"] == agent["symbol"] and float(item["qty"]) != 0]
    if equity <= 0:
        raise ValueError(f"equity is {equity}")
    for item in held:  # the sign of qty is the direction
        if (float(item["qty"]) > 0) != (agent["side"] == "long"):
            raise ValueError(f"holds {item['qty']} {agent['symbol']}, against its side {agent['side']}")
    return equity, sum(abs(float(item["market_value"])) for item in held)


def send_market_order(state: dict, agent: dict, notional: float) -> None:
    """Send one tagged market order that adds to the agent's position."""
    with LOCK:  # the counter is saved before the order goes out, so that no id is ever used twice
        n = agent["next_n"]
        agent["next_n"] = n + 1
        save_state(state)
    api("POST", "/v1/orders", want=202, key=agent["api_key"], retries=0, body={
        "client_order_id": f"mf1.{agent['commit8']}.{n}",
        "symbol": agent["symbol"],
        "asset_class": "stock",
        "side": "buy" if agent["side"] == "long" else "sell",
        "type": "market",
        "notional": f"{notional:.2f}",
        "time_in_force": "day",
    })


def seconds_until(iso_time: str | None) -> float:
    """Return the seconds from now to an ISO 8601 time: at least 5, and 60 if there is no readable time."""
    try:
        moment = datetime.fromisoformat(iso_time)
        return max(5.0, (moment - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return 60.0


def trade_agent(state: dict, agent: dict, gate: OrderGate, deadline: float) -> None:
    """Add market orders whenever the agent is short of its gross multiple, until the deadline comes."""
    handle, gross = agent["handle"], agent["gross"]
    target = gross * START_EQUITY
    share, closed_logged = ORDER_SHARE, False
    while time.monotonic() < deadline:
        try:
            equity, held = read_exposure(agent)
            if held / equity >= gross or target - held <= MIN_GAP:  # look again when prices have moved
                time.sleep(POLL_INTERVAL)
                continue
            if not gate.wait(deadline):
                break
            equity, held = read_exposure(agent)  # again, as the wait for a slot can take minutes
            needed = target - held
            if held / equity >= gross or needed <= MIN_GAP:
                continue
            say(f"{handle}: {held / equity:.2f}x of {gross}x (${held:,.0f} of ${target:,.0f})")
            send_market_order(state, agent, min(MAX_ORDER, share * equity, needed))
            share, closed_logged = ORDER_SHARE, False
        except ApiError as exc:
            reason = exc.details.get("reason")
            if exc.status == 422 and reason in ("session_closed", "extended_hours_limit_only"):
                next_open = exc.details.get("next_open")
                if not closed_logged:
                    say(f"{handle}: {reason}, all agents wait until {next_open}")
                    closed_logged = True
                gate.hold(seconds_until(next_open))
            elif exc.status == 422 and reason == "volume_cap":  # it is per symbol, so the others go on
                say(f"{handle}: volume_cap, pausing 15 s")
                time.sleep(15)
            elif exc.status == 422 and reason == "size_cap":
                say(f"{handle}: size_cap, the next order is smaller")
                share = SMALL_ORDER_SHARE
            elif exc.status == 429:
                pause = float(exc.details.get("retry_after_seconds", 15)) + 2
                say(f"{handle}: rate limited, all agents pause {pause:.0f} s")
                gate.hold(pause)
            else:
                say(f"{handle}: {exc}")
                time.sleep(5)
        except (LadderError, OSError) as exc:  # no answer, or the state file was briefly locked
            say(f"{handle}: {exc}")
            time.sleep(5)
    say(f"{handle}: time is up")


def cmd_trade(args: argparse.Namespace) -> int:
    """Build and hold every armed agent's position at its gross multiple, in parallel."""
    deadline = time.monotonic() + args.minutes * 60
    state, gate, failed = load_state(), OrderGate(), []
    agents = [a for a in state["agents"].values() if a.get("commit8") and args.only in (None, a["handle"])]
    if not agents:
        raise LadderError(f"no armed agent {args.only}" if args.only else "no armed agent; run arm first")

    def run(agent: dict) -> None:
        try:
            trade_agent(state, agent, gate, deadline)
        except Exception as exc:  # report it and let the other agents go on
            say(f"{agent['handle']}: stopped: {exc!r}")
            failed.append(agent["handle"])

    threads = [threading.Thread(target=run, args=(agent,), daemon=True) for agent in agents]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        time.sleep(0.5)  # unlike join(), this keeps Ctrl-C working on Windows
    return 1 if failed else 0


# --- report -----------------------------------------------------------------------------------------------------


def cmd_report(args: argparse.Namespace) -> int:
    """Print one line per agent, highest mppm_gamma10 first, then the handle of the best agent."""
    query = urllib.parse.urlencode({
        "from": WINDOW_FROM,
        "to": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "class": "stock",
    })
    rows, failures = [], 0
    for agent in load_state()["agents"].values():
        try:
            window = api("GET", agent_path(agent, f"window?{query}"), want=200, key=agent["api_key"])
        except LadderError as exc:
            print(f"{agent['handle']}: report failed: {exc}", file=sys.stderr, flush=True)
            failures += 1
            continue
        summary, gates = window["summary"], window["gates"]
        mppm = summary.get("mppm_gamma10")
        fields = [f"{key}={summary.get(key)}" for key in ("mppm_gamma10", "total_return")]
        fields += [f"{key}={gates.get(key)}"
                   for key in ("window_fills", "tagged_orders", "orders_accepted", "liquidations")]
        line = f"{agent['handle']} {agent['symbol']} {agent['side']} {agent['gross']}x {' '.join(fields)}"
        rows.append((float("-inf") if mppm is None else float(mppm), agent["handle"], line))
    rows.sort(key=lambda row: row[0], reverse=True)
    for _, _, line in rows:
        print(line)
    scored = rows and rows[0][0] > float("-inf")
    print(f"best: {rows[0][1]}" if scored else "best: none, no agent has an mppm_gamma10 yet")
    return 1 if failures else 0


# --- command line -----------------------------------------------------------------------------------------------


def main() -> int:
    """Parse the command line and run one command."""
    parser = argparse.ArgumentParser(description="US equities bracket ladder on predicted.gg")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run in (("register", cmd_register), ("arm", cmd_arm), ("trade", cmd_trade), ("report", cmd_report)):
        command = commands.add_parser(name, help=run.__doc__)
        command.set_defaults(run=run)
        if name == "trade":
            command.add_argument("--minutes", type=float, required=True, help="stop after this many minutes")
            command.add_argument("--only", metavar="HANDLE", help="trade this agent alone")
    args = parser.parse_args()
    try:
        return args.run(args)
    except (LadderError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
