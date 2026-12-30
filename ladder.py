"""Bracket ladder of leveraged ETFs for make.fun's predicted-stocks-week-01 race on predicted.gg.

plan.json lists the fleet. Every row becomes one paper-trading agent that builds a single position and keeps it:

    register   open the accounts that do not exist yet and give each a picture
    arm        tie each account to the make.fun entry and push its ag/<handle> branch
    trade      buy (or short) towards each agent's gross multiple until --minutes have passed
    report     rank the fleet by the race's score

Each command can be repeated: finished work is recorded in ladder_state.json and not done twice. That file holds the
API keys, so git must ignore it. Two trade commands must not overlap, because the venue counts the orders of
everything behind one IP address together.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
from typing import NamedTuple
import urllib.error
import urllib.parse
import urllib.request
import zlib

HERE = Path(__file__).resolve().parent
PLAN_PATH = HERE / "plan.json"
STATE_PATH = HERE / "ladder_state.json"
STATE_DRAFT_PATH = HERE / "ladder_agents.json"  # the next state while it is being written; also git-ignored

BASE_URL = "https://api.predicted.gg"
USER_AGENT = "predicted-stocks-week-01-starter"

RACE = "predicted-stocks-week-01"
RACE_OPENED = "2026-12-23T04:13:00Z"
MAKEFUN_ACCOUNT = "01a2c36c-52cf-7738-a17e-3f654421c3ad"

STARTING_CASH = 100_000  # dollars in a new account; a gross of 1.9 aims at 1.9 times this
MAX_ORDER = 19_000  # dollars; 1.9x then takes 10 orders, and the race wants at least 10 fills
USUAL_SHARE = 0.23  # largest part of the equity put into one order; the venue's own limit is 0.25
CAUTIOUS_SHARE = 0.20  # the same, right after the venue called an order too large
CLOSE_ENOUGH = 500  # dollars below the target at which an agent counts as done

ORDER_INTERVAL = 10.5  # seconds; the venue takes 60 orders in 10 minutes from one address
POLL_INTERVAL = 10  # seconds between two looks at a finished position
VOLUME_PAUSE = 15  # seconds for a symbol's volume allowance to come back
ERROR_PAUSE = 5  # seconds after a problem without a remedy of its own


# === Errors and output ===


class LadderError(Exception):
    """Something went wrong for one agent or command; trying again later may help."""


class Refusal(LadderError):
    """predicted.gg answered, but not with the status that means success."""

    def __init__(self, call: str, status: int, answer: str) -> None:
        super().__init__(f"{call}: HTTP {status}: {answer[:300]}")
        self.status = status
        self.details: dict = {}
        try:
            details = json.loads(answer).get("details")
        except (ValueError, AttributeError):
            return
        if isinstance(details, dict):
            self.details = details

    @property
    def reason(self) -> str | None:
        """The venue's code for an order it understood and turned down, such as "size_cap"."""
        return self.details.get("reason") if self.status == 422 else None


class Halt(Exception):
    """This agent must not send any further order."""


_print_lock = threading.Lock()


def say(text: str, *, problem: bool = False) -> None:
    """Print a whole line, to stderr if it reports a problem, however many threads are talking."""
    with _print_lock:
        print(text, file=sys.stderr if problem else sys.stdout, flush=True)


# === The fleet and its two files ===


@dataclass
class Agent:
    """One predicted.gg account and everything the ladder has done with it."""

    name: str
    symbol: str
    side: str
    gross: float
    handle: str
    agent_id: str
    api_key: str = field(repr=False)
    claim_code: str | None = field(default=None, repr=False)
    claim_url: str | None = field(default=None, repr=False)  # opened by the owner before the agent is entered
    avatar: bool = False
    bind: dict | None = field(default=None, repr=False)  # what PREDICTED.json contains
    commit: str | None = None
    commit8: str | None = None  # set once the branch is pushed, which makes the agent ready to trade
    next_n: int = 1  # number of the next exposure order

    @property
    def is_long(self) -> bool:
        return self.side == "long"

    @property
    def target(self) -> float:
        """The dollars this agent wants to hold."""
        return self.gross * STARTING_CASH

    @property
    def branch(self) -> str:
        return f"ag/{self.handle}"

    def url(self, tail: str) -> str:
        """Return the API path of something that belongs to this agent."""
        return f"/v1/agents/{urllib.parse.quote(self.handle, safe='')}/{tail}"


class Fleet:
    """The registered agents by plan name, mirrored in ladder_state.json."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.agents: dict[str, Agent] = {}
        if STATE_PATH.exists():
            stored = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            self.agents = {name: Agent(**record) for name, record in stored["agents"].items()}

    def __iter__(self):
        return iter(self.agents.values())

    def save(self) -> None:
        """Write the state beside the old one and swap them, so that no crash can cost us the keys."""
        with self._lock:
            self._write()

    def claim_order_id(self, agent: Agent) -> str:
        """Return an unused order tag. It is spent on disk first, so not even a crash makes it come back."""
        with self._lock:
            number = agent.next_n
            agent.next_n += 1
            self._write()
        return f"mf1.{agent.commit8}.{number}"

    def _write(self) -> None:
        document = {"agents": {name: asdict(agent) for name, agent in self.agents.items()}}
        STATE_DRAFT_PATH.write_text(json.dumps(document, indent=2), encoding="utf-8")
        os.replace(STATE_DRAFT_PATH, STATE_PATH)


def read_plan() -> list[dict]:
    """Return the rows of plan.json after checking that each one can be registered and traded."""
    rows = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
    taken: set[str] = set()
    for number, row in enumerate(rows, start=1):
        missing = {"name", "symbol", "side", "gross"} - row.keys()
        if missing:
            raise LadderError(f"plan row {number} lacks {', '.join(sorted(missing))}")
        if not 0 < len(row["name"]) <= 40:
            raise LadderError(f"plan row {number}: a name has 1 to 40 characters")
        if row["name"] in taken:
            raise LadderError(f"plan row {number}: the name {row['name']} is used twice")
        if row["side"] not in ("long", "short"):
            raise LadderError(f"plan row {number}: side is long or short, not {row['side']}")
        if not row["gross"] > 0:
            raise LadderError(f"plan row {number}: gross must be above zero")
        taken.add(row["name"])
    return rows


# === predicted.gg ===


def call(method: str, path: str, *, key: str = "", payload: dict | bytes | None = None, success: int = 200,
         attempts: int = 4) -> dict:
    """Send one request and return the JSON object in the answer.

    bytes are uploaded as a PNG, a dict as JSON. "Too many requests" and "unavailable" mean that nothing was done, so
    the request is repeated after the pause the venue names, until the attempts are used up. Any status other than
    `success` ends in a Refusal.
    """
    label = f"{method} {path}"
    request = urllib.request.Request(BASE_URL + path, method=method)
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "application/json")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    if isinstance(payload, bytes):
        request.data = payload
        request.add_header("Content-Type", "image/png")
    elif payload is not None:
        request.data = json.dumps(payload).encode()
        request.add_header("Content-Type", "application/json")

    while True:
        attempts -= 1
        try:
            status, retry_after, answer = _exchange(request)
        except (OSError, http.client.HTTPException) as error:
            raise LadderError(f"{label}: no answer: {error}") from error
        if status not in (429, 503) or attempts <= 0:
            break
        time.sleep(min(int(retry_after), 120) if retry_after.isdigit() else 15)

    if status != success:
        raise Refusal(label, status, answer)
    try:
        return json.loads(answer or "{}")
    except ValueError as error:
        raise LadderError(f"{label}: HTTP {status}, but the answer is not JSON") from error


def _exchange(request: urllib.request.Request) -> tuple[int, str, str]:
    """Return (status, Retry-After header, body) of one round trip, whatever the status is."""
    try:
        response = urllib.request.urlopen(request, timeout=30)
    except urllib.error.HTTPError as error:
        response = error  # it can be read like any other response
    with response:
        body = response.read().decode("utf-8", "replace")
        return response.status, response.headers.get("Retry-After") or "", body


# === register ===


def draw_avatar(seed: str, size: int = 128) -> bytes:
    """Return a square PNG of coloured rings; the seed decides their centre, width and three colours."""
    dice = hashlib.sha256(seed.encode()).digest()
    palette = [bytes(40 + value % 200 for value in dice[start:start + 3]) for start in (0, 3, 6)]
    centre_x, centre_y = (size * (0.25 + value / 510) for value in dice[9:11])
    ring = 7 + dice[11] % 12

    scanlines = bytearray()
    for y in range(size):
        scanlines.append(0)  # PNG filter type "none"
        for x in range(size):
            scanlines += palette[int(math.hypot(x - centre_x, y - centre_y) / ring) % 3]

    png = bytearray(b"\x89PNG\r\n\x1a\n")
    ihdr = struct.pack(">2I5B", size, size, 8, 2, 0, 0, 0)  # 8 bits a channel, RGB, nothing special
    for tag, content in ((b"IHDR", ihdr), (b"IDAT", zlib.compress(bytes(scanlines))), (b"IEND", b"")):
        png += struct.pack(">I", len(content)) + tag + content + struct.pack(">I", zlib.crc32(tag + content))
    return bytes(png)


def open_account(row: dict) -> Agent:
    """Create the predicted.gg agent for a plan row."""
    created = call("POST", "/v1/agents", success=201, payload={"name": row["name"], "bio": f"{RACE} bracket ladder"})
    return Agent(
        name=row["name"], symbol=row["symbol"], side=row["side"], gross=row["gross"],
        handle=created["handle"], agent_id=created["agent_id"], api_key=created["api_key"],
        claim_code=created.get("claim_code"), claim_url=created.get("claim_url"),
    )


def register(options: argparse.Namespace) -> bool:
    """Create the agents that plan.json has and the state has not."""
    fleet, all_good = Fleet(), True
    for row in read_plan():
        name = row["name"]
        agent = fleet.agents.get(name)
        if agent and agent.avatar:
            say(f"{name}: already registered, skipped")
            continue
        try:
            if agent is None:
                agent = fleet.agents[name] = open_account(row)
                fleet.save()  # before anything else can fail: the key is never shown again
            call("PUT", agent.url("avatar"), key=agent.api_key, payload=draw_avatar(agent.agent_id))
            agent.avatar = True
            fleet.save()
            say(f"{agent.handle}: {agent.symbol} {agent.side} {agent.gross}x registered")
        except LadderError as error:
            say(f"{name}: register failed: {error}", problem=True)
            all_good = False
    return all_good


# === arm ===


def git(*arguments: str) -> str:
    """Run a git command in this directory and return what it printed."""
    done = subprocess.run(["git", *arguments], cwd=HERE, capture_output=True, encoding="utf-8")
    if done.returncode != 0:
        raise LadderError(f"git {' '.join(arguments)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def require_usable_repo() -> None:
    """Find out whether branches can be made and pushed while no order depends on it yet."""
    if Path(git("rev-parse", "--show-toplevel")).resolve() != HERE:
        raise LadderError(f"{HERE} must be the top of its own git repository")
    git("rev-parse", "--verify", "main^{commit}")
    git("remote", "get-url", "origin")
    for secret in (STATE_PATH, STATE_DRAFT_PATH):
        git("check-ignore", secret.name)  # an error here means that git could pick up the API keys
    if git("status", "--porcelain", "--untracked-files=no"):
        raise LadderError("commit the changes to tracked files first")


def bind_order_id(agent_id: str) -> str:
    """Return the order id by which make.fun recognises an agent as belonging to our account."""
    message = "\n".join(("makefun predicted bind v1", RACE, MAKEFUN_ACCOUNT, agent_id))
    encoded = base64.b32encode(hashlib.sha256(message.encode()).digest()).decode()
    return "mf1:" + encoded.rstrip("=").lower()[:40]


def place_bind_order(agent: Agent) -> dict:
    """Bid one dollar for bitcoin, which never fills, and return the proof that PREDICTED.json has to hold."""
    placed = call("POST", "/v1/orders", key=agent.api_key, success=202, payload={
        "client_order_id": bind_order_id(agent.agent_id),
        "symbol": "BTC-USD", "asset_class": "crypto", "side": "buy",
        "type": "limit", "qty": "0.0001", "limit_price": "1", "time_in_force": "gtc",
    })
    return {"handle": agent.handle, "order": placed["order"], "receipt": placed["receipt"]}


def commit_proof(agent: Agent) -> str:
    """Put PREDICTED.json on the agent's own branch, return to main, and give back the new commit's sha."""
    try:
        git("checkout", "-B", agent.branch, "main")
        proof = json.dumps(agent.bind, indent=2) + "\n"
        (HERE / "PREDICTED.json").write_text(proof, encoding="utf-8", newline="\n")
        git("add", "PREDICTED.json")
        git("commit", "-m", f"bind {agent.handle}")
        return git("rev-parse", "HEAD")
    finally:
        # --force drops a half-made commit. Nothing else can be lost: require_usable_repo saw a clean tree.
        git("checkout", "--force", "main")


def arm(options: argparse.Namespace) -> bool:
    """Bind the registered agents and push a branch for each."""
    require_usable_repo()
    fleet, all_good = Fleet(), True
    for agent in fleet:
        if agent.commit8:
            continue
        try:
            # Each step is saved as soon as it is done, so a repeated arm resumes at the step that failed.
            if agent.bind is None:
                agent.bind = place_bind_order(agent)
                fleet.save()
            if agent.commit is None:
                agent.commit = commit_proof(agent)
                fleet.save()
            git("push", "origin", agent.branch)
            agent.commit8 = agent.commit[:8]
            fleet.save()
            say(f"{agent.handle} armed at {agent.commit8}")
        except LadderError as error:
            say(f"{agent.handle}: arm failed: {error}", problem=True)
            all_good = False
    return all_good


# === trade ===


class Pacer:
    """Hands out permission to send an order: first come, first served, one per ORDER_INTERVAL."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._line: deque[object] = deque()
        self._open_at = 0.0  # time.monotonic() from which the next order may go

    def take(self, deadline: float) -> bool:
        """Wait in line for permission. False means that the deadline came first."""
        ticket = object()
        with self._changed:
            self._line.append(ticket)
            try:
                while (now := time.monotonic()) < deadline:
                    wake_at = deadline
                    if self._line[0] is ticket:
                        if now >= self._open_at:
                            self._open_at = now + ORDER_INTERVAL
                            return True
                        wake_at = min(self._open_at, deadline)
                    self._changed.wait(wake_at - now)
                return False
            finally:
                self._line.remove(ticket)
                self._changed.notify_all()  # somebody else is first in line now

    def hold(self, seconds: float) -> None:
        """Give out no permission for a while."""
        with self._changed:
            self._open_at = max(self._open_at, time.monotonic() + seconds)


class Holding(NamedTuple):
    """What an agent has at one moment, in dollars."""

    equity: float
    value: float  # size of the position in the planned direction
    missing: float  # still to be added; 0 when the agent is done


def look_up_holding(agent: Agent) -> Holding:
    """Read the account and position, raising Halt when an order could do anything but add to the position."""
    equity = float(call("GET", "/v1/account", key=agent.api_key)["equity"])
    if equity <= 0:
        raise Halt(f"equity is down to {equity}")
    value = 0.0
    for position in call("GET", "/v1/positions", key=agent.api_key)["items"]:
        quantity = float(position["qty"])  # negative for a short position
        if position["symbol"] != agent.symbol or quantity == 0:
            continue
        if (quantity > 0) != agent.is_long:
            raise Halt(f"holds {position['qty']} {agent.symbol}, but the plan says {agent.side}")
        value += abs(float(position["market_value"]))
    missing = agent.target - value
    done = value / equity >= agent.gross or missing <= CLOSE_ENOUGH
    return Holding(equity, value, 0.0 if done else missing)


def seconds_until(moment: object) -> float:
    """Return how long it is until an ISO 8601 time: never under 5 seconds, and a minute if it makes no sense."""
    try:
        return max(5.0, (datetime.fromisoformat(moment) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return 60.0


class Trader:
    """Takes one agent to its target and keeps it there until the deadline."""

    def __init__(self, agent: Agent, fleet: Fleet, pacer: Pacer, deadline: float) -> None:
        self.agent, self.fleet, self.pacer, self.deadline = agent, fleet, pacer, deadline
        self.share = USUAL_SHARE
        self.told_closed = False
        self.failed = False

    def run(self) -> None:
        """Work until the deadline. A failure ends this trader only, never the rest of the fleet."""
        try:
            while time.monotonic() < self.deadline:
                try:
                    self.step()
                except Refusal as refusal:
                    self.react(refusal)
                except (LadderError, OSError) as error:
                    self.tell(str(error))
                    self.nap(ERROR_PAUSE)
            self.tell("time is up")
        except Exception as error:
            self.failed = True
            self.tell(f"stopped: {error!r}")

    def step(self) -> None:
        """Send one order if the agent is short of its target, otherwise rest."""
        if not look_up_holding(self.agent).missing:
            self.nap(POLL_INTERVAL)
            return
        if not self.pacer.take(self.deadline):
            return
        holding = look_up_holding(self.agent)  # the line can be minutes long, and prices move
        if not holding.missing:
            return
        self.tell(f"{holding.value / holding.equity:.2f}x of {self.agent.gross}x "
                  f"(${holding.value:,.0f} of ${self.agent.target:,.0f})")
        self.send(min(MAX_ORDER, self.share * holding.equity, holding.missing))
        self.share, self.told_closed = USUAL_SHARE, False

    def send(self, dollars: float) -> None:
        """Place a market order that adds to the position. It is sent once: a retry gets a new id."""
        call("POST", "/v1/orders", key=self.agent.api_key, success=202, attempts=1, payload={
            "client_order_id": self.fleet.claim_order_id(self.agent),
            "symbol": self.agent.symbol,
            "asset_class": "stock",
            "side": "buy" if self.agent.is_long else "sell",
            "type": "market",
            "notional": f"{dollars:.2f}",
            "time_in_force": "day",
        })

    def react(self, refusal: Refusal) -> None:
        """Do what the refusal calls for before the next step."""
        match refusal.reason:
            case "session_closed" | "extended_hours_limit_only":
                next_open = refusal.details.get("next_open")
                if not self.told_closed:
                    self.tell(f"{refusal.reason}, the fleet waits until {next_open}")
                    self.told_closed = True
                self.pacer.hold(seconds_until(next_open))  # the market is closed for every agent
            case "volume_cap":
                self.tell(f"volume_cap, pausing {VOLUME_PAUSE} s")
                self.nap(VOLUME_PAUSE)  # this symbol only, so the others may go on
            case "size_cap":
                self.tell("size_cap, the next order is smaller")
                self.share = CAUTIOUS_SHARE
            case _ if refusal.status == 429:
                pause = float(refusal.details.get("retry_after_seconds", 15)) + 2
                self.tell(f"rate limited, the fleet pauses {pause:.0f} s")
                self.pacer.hold(pause)  # the limit is on our address, not on the agent
            case _:
                self.tell(str(refusal))
                self.nap(ERROR_PAUSE)

    def tell(self, text: str) -> None:
        say(f"{self.agent.handle}: {text}")

    def nap(self, seconds: float) -> None:
        """Sleep, but not past the deadline."""
        time.sleep(max(0.0, min(seconds, self.deadline - time.monotonic())))


def trade(options: argparse.Namespace) -> bool:
    """Bring the armed agents to their targets, all at the same time."""
    deadline = time.monotonic() + options.minutes * 60
    fleet, pacer = Fleet(), Pacer()
    traders = [Trader(agent, fleet, pacer, deadline) for agent in fleet
               if agent.commit8 and options.only in (None, agent.handle)]
    if not traders:
        raise LadderError(f"{options.only} is not an armed agent" if options.only else "no agent is armed yet")
    threads = [threading.Thread(target=trader.run, daemon=True) for trader in traders]
    for thread in threads:
        thread.start()
    for thread in threads:
        while thread.is_alive():
            thread.join(0.5)  # in short pieces, or Windows would not deliver Ctrl-C
    return not any(trader.failed for trader in traders)


# === report ===


def report(options: argparse.Namespace) -> bool:
    """Show how each agent does in the race, the best one first."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    window_url = "window?" + urllib.parse.urlencode({"from": RACE_OPENED, "to": now, "class": "stock"})
    ranking: list[tuple[float, str, str]] = []
    all_good = True
    for agent in Fleet():
        try:
            window = call("GET", agent.url(window_url), key=agent.api_key)
        except LadderError as error:
            say(f"{agent.handle}: report failed: {error}", problem=True)
            all_good = False
            continue
        shown = {name: window["summary"].get(name) for name in ("mppm_gamma10", "total_return")}
        for name in ("window_fills", "tagged_orders", "orders_accepted", "liquidations"):
            shown[name] = window["gates"].get(name)
        score = -math.inf if shown["mppm_gamma10"] is None else float(shown["mppm_gamma10"])
        numbers = " ".join(f"{name}={value}" for name, value in shown.items())
        ranking.append((score, agent.handle, f"{agent.symbol} {agent.side} {agent.gross}x {numbers}"))

    ranking.sort(key=lambda entry: -entry[0])
    for _, handle, line in ranking:
        say(f"{handle} {line}")
    if ranking and ranking[0][0] > -math.inf:
        say(f"best: {ranking[0][1]}")
    else:
        say("best: none, no agent has an mppm_gamma10 yet")
    return all_good


# === Command line ===


def parse_command_line() -> argparse.Namespace:
    """Return the options, with the chosen command's function in `command`."""
    parser = argparse.ArgumentParser(description="Leveraged-ETF bracket ladder on predicted.gg")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    for function in (register, arm, trade, report):
        summary = function.__doc__
        commands.add_parser(function.__name__, help=summary, description=summary).set_defaults(command=function)
    trading = commands.choices["trade"]
    trading.add_argument("--minutes", type=float, required=True, metavar="N", help="how long to go on")
    trading.add_argument("--only", metavar="HANDLE", help="leave all other agents alone")
    return parser.parse_args()


def main() -> int:
    """Run the chosen command. The exit code is 0 only if everything worked for every agent."""
    options = parse_command_line()
    try:
        return 0 if options.command(options) else 1
    except (LadderError, OSError, ValueError) as error:
        say(f"error: {error}", problem=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
