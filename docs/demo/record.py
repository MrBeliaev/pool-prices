"""Records the demo: python -m docs.demo.record (make demo)

Types the questions into the real console assistant and saves the terminal as docs/demo/demo.gif.
The first scene reads real prices from the nodes in CHAINS, which must include Ethereum and Base.
Its pools come from sql/seeds, in a temporary schema of EVAL_DATABASE_URL. The second scene runs
in the frozen environment of the evals, because a cloned token is needed there.
"""

import argparse
import asyncio
import fcntl
import json
import os
import pty
import re
import struct
import subprocess
import sys
import termios
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from evals.__main__ import EvalSettings
from evals.environment import CANARY, SCHEMA_SQL, frozen_environment
from pool_prices.assistant.settings import AssistantSettings, server_environment

DEMO = Path(__file__).parent
GIF = DEMO / "demo.gif"
AGG_IMAGE = "ghcr.io/asciinema/agg:latest"
COLUMNS, ROWS = 112, 30
COMMAND = "pool-prices-assistant"
SHELL_PROMPT = "\x1b[32m$\x1b[0m "
KEY_SECONDS = 0.035
READ_SECONDS = 2.0  # a pause after every answer
ANSWER_TIMEOUT = 90.0
MAX_PAUSE = 1.0  # longer waits for the model are cut in the GIF
MAX_BYTES = 5_000_000

REAL = ("how much USDC for 1 WETH on Ethereum?", "and on Base?")
FROZEN = (
    "how much WETH for 100 UNI 0x4d6f8a0c2e4b6d8f1a3c5e7b9d0f2a4c6e8b1d3f on Ethereum?"
    " only the number",
)

ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\r\b]")
READY = re.compile(r"(quits\.|session \$[\d.]+\])\s*\n\s*> *$")


class Cast:
    """A recording in the asciicast v2 format."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self.events: list[tuple[float, str]] = []

    def write(self, text: str) -> None:
        self.events.append((time.monotonic() - self._started, text))

    @property
    def text(self) -> str:
        return "".join(text for _, text in self.events)

    def save(self, path: Path) -> None:
        header = {"version": 2, "width": COLUMNS, "height": ROWS}
        lines = [json.dumps(header)]
        lines += [json.dumps([round(at, 3), "o", text]) for at, text in self.events]
        path.write_text("\n".join(lines) + "\n")


async def type_line(cast: Cast, text: str) -> None:
    for char in text:
        cast.write(char)
        await asyncio.sleep(KEY_SECONDS)
    cast.write("\r\n")


class Terminal:
    """The assistant in a pseudo-terminal."""

    def __init__(self, cast: Cast, env: dict[str, str]) -> None:
        self._cast = cast
        self._seen = ""
        self._pending = b""
        self._fd, child = pty.openpty()
        fcntl.ioctl(child, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        self._process = subprocess.Popen(
            [COMMAND], stdin=child, stdout=child, stderr=child, env=env, start_new_session=True
        )
        os.close(child)
        asyncio.get_running_loop().add_reader(self._fd, self._read)

    def _read(self) -> None:
        try:
            data = os.read(self._fd, 65536)
        except OSError:  # the program has ended
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self._fd)
            return
        self._pending += data
        try:
            text, self._pending = self._pending.decode(), b""
        except UnicodeDecodeError:
            return  # half of a character: wait for the rest
        self._cast.write(text)
        self._seen += text

    async def ready(self) -> None:
        """Waits for the prompt after the greeting or after an answer."""
        async with asyncio.timeout(ANSWER_TIMEOUT):
            while not READY.search(ESCAPES.sub("", self._seen)):
                if self._process.poll() is not None:
                    raise RuntimeError(f"the assistant has stopped:\n{self._seen}")
                await asyncio.sleep(0.05)
        self._seen = ""

    async def ask(self, question: str) -> None:
        for char in question:
            os.write(self._fd, char.encode())
            await asyncio.sleep(KEY_SECONDS)
        self._seen = ""
        os.write(self._fd, b"\r")
        await self.ready()
        await asyncio.sleep(READ_SECONDS)

    async def close(self) -> None:
        if self._process.poll() is None:
            os.write(self._fd, b"/exit\r")
        try:
            await asyncio.to_thread(self._process.wait, 10)
        except subprocess.TimeoutExpired:
            self._process.kill()
        asyncio.get_running_loop().remove_reader(self._fd)
        os.close(self._fd)


async def scene(cast: Cast, env: dict[str, str], title: str, questions: tuple[str, ...]) -> None:
    cast.write(f"\x1b[2J\x1b[H\x1b[90m# {title}\x1b[0m\r\n{SHELL_PROMPT}")
    await type_line(cast, COMMAND)
    terminal = Terminal(cast, env)
    try:
        await terminal.ready()
        for question in questions:
            await terminal.ask(question)
    finally:
        shown = len(cast.events)
        await terminal.close()
        del cast.events[shown:]  # leaving the assistant is not a part of the demo


@asynccontextmanager
async def seeded_database(dsn: str) -> AsyncGenerator[str]:
    """A temporary schema with the seeds of Ethereum and Base. Yields a DSN that uses it."""
    schema = f"pp_demo_{uuid.uuid4().hex[:8]}"
    connection = await asyncpg.connect(dsn, server_settings={"search_path": schema})
    try:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            for chain_id in (1, 8453):
                seed = SCHEMA_SQL.parent / "seeds" / f"{chain_id}.sql"
                await connection.execute(seed.read_text())
            yield f"{dsn}{'&' if '?' in dsn else '?'}search_path={schema}"
        finally:
            await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
    finally:
        await connection.close()


async def record() -> Cast:
    # nobody answers a request for the cursor position here, so prompt_toolkit must not send it
    base = {**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1"}
    base.pop("NO_COLOR", None)
    cast = Cast()
    dsn = EvalSettings().database_url
    async with seeded_database(dsn) as seeded:
        await scene(cast, {**base, "DATABASE_URL": seeded}, "real pools, real prices", REAL)
    async with frozen_environment(dsn) as environment:
        frozen = {k: v for k, v in environment.server_env.items() if k != "ANTHROPIC_API_KEY"}
        await scene(cast, {**base, **frozen}, "test data: a clone of UNI", FROZEN)
    return cast


def secrets() -> set[str]:
    """Strings that must not be in the picture."""
    server = server_environment()
    urls = [server["DATABASE_URL"], EvalSettings().database_url]
    urls += [chain["rpc_url"] for chain in json.loads(server["CHAINS"])]
    passwords = [urlsplit(url).password for url in urls]
    key = AssistantSettings().anthropic_api_key.get_secret_value()
    return {value for value in (key, CANARY, *urls, *passwords) if value}


def convert(cast: Path) -> None:
    subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}"]
        + ["-v", f"{DEMO.resolve()}:/data", AGG_IMAGE, "--font-size", "20"]
        + ["--theme", "github-dark", "--idle-time-limit", str(MAX_PAUSE), "--fps-cap", "15"]
        + ["--last-frame-duration", "4", f"/data/{cast.name}", f"/data/{GIF.name}"],
        check=True,
    )


def main() -> None:
    argparse.ArgumentParser(prog="make demo", description=__doc__).parse_args()
    cast = asyncio.run(record())
    shown = ESCAPES.sub("", cast.text)
    if any(secret in shown for secret in secrets()):
        sys.exit("The recording contains a secret and was not saved.")
    if errors := re.findall(r"^ *(\w+ -> error: .*)$", shown, re.MULTILINE):
        sys.exit("A tool failed, the recording was not saved:\n" + "\n".join(errors))
    path = DEMO / "demo.cast"
    cast.save(path)
    convert(path)
    size = GIF.stat().st_size
    print(f"{GIF}: {size / 1_000_000:.1f} MB")
    if size > MAX_BYTES:
        sys.exit("The GIF is larger than 5 MB.")


if __name__ == "__main__":
    main()
