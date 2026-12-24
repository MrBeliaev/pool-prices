"""The assistant as a user runs it: a real terminal, the real MCP server and a PostgreSQL.

Only the Anthropic API and the RPC node are fakes.
"""

import asyncio
import json
import os
import pty
import signal
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tests.assistant_fakes import KEY, call, reply, sse, text
from tests.fakechain import USDC, WETH, FakeChain, reserves_data

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(DSN is None, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.skipif(not Path("/proc/self/task").exists(), reason="needs Linux /proc"),
]
SCHEMA_SQL = (Path(__file__).parent.parent / "sql" / "schema.sql").read_text()
PAIR = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"


class FakeApi:
    """Plays the model: finds both tokens in parallel, asks for a route, then answers."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.asked = asyncio.Event()
        self.gate = asyncio.Event()  # cleared: the model keeps thinking
        self.gate.set()

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        self.asked.set()
        await self.gate.wait()
        if len(self.requests) == 1:
            content = [
                call("t1", "find_tokens", chain_id=1, query="weth"),
                call("t2", "find_tokens", chain_id=1, query="usdc"),
            ]
        elif len(self.requests) == 2:
            found = [json.loads(r["content"]) for r in body["messages"][-1]["content"]]
            token_in, token_out = (f["tokens"][0]["address"] for f in found)
            content = [
                call(
                    "t3",
                    "get_route",
                    chain_id=1,
                    token_in=token_in,
                    token_out=token_out,
                    amount_in_decimals="1",
                )
            ]
        else:
            content = [text("FINAL ANSWER")]
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for part in sse(reply(*content, tokens=(100, 10), cache=(20, 30))):
            await response.write(part)
        return response


# login_tty makes the pseudo-terminal the controlling one, so that \x03 becomes SIGINT.
LAUNCH = "import os; os.login_tty(0); from pool_prices.assistant.cli import main; main()"


LINE_EDITOR_READY = "\x1b[?2004h"  # prompt_toolkit turns on bracketed paste


class Terminal:
    """The assistant running in a pseudo-terminal."""

    def __init__(self, env: dict[str, str], cwd: Path) -> None:
        self.output = ""
        self._seen = 0
        self._fd, inner = pty.openpty()
        self._process = subprocess.Popen(
            [sys.executable, "-c", LAUNCH],
            stdin=inner,
            stdout=inner,
            stderr=inner,
            env=env,
            cwd=cwd,
        )
        os.close(inner)

    async def wait_for_prompt(self) -> None:
        """Waits until the line editor owns the terminal: a key sent earlier would be lost."""
        await self.wait_for("> ")
        await self.wait_for(LINE_EDITOR_READY)

    def send(self, data: bytes) -> None:
        os.write(self._fd, data)

    async def wait_for(self, expected: str) -> None:
        """Waits for a text after the one found by the previous call."""
        async with asyncio.timeout(30):
            while (found := self.output.find(expected, self._seen)) < 0:
                chunk = await asyncio.to_thread(self._read)
                assert chunk, f"the assistant ended: {self.output}"
                self.output += chunk
        self._seen = found + len(expected)

    def _read(self) -> str:
        try:
            return os.read(self._fd, 4096).decode(errors="replace")
        except OSError:  # the other end is closed
            return ""

    async def wait_exit(self) -> int:
        async with asyncio.timeout(15):
            while chunk := await asyncio.to_thread(self._read):
                self.output += chunk
        return await asyncio.to_thread(self._process.wait, 15)

    def children(self) -> list[int]:
        pid = self._process.pid
        return [int(p) for p in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]

    def close(self) -> None:
        self._process.kill()
        self._process.wait()
        os.close(self._fd)


@pytest.fixture
async def api() -> AsyncIterator[tuple[FakeApi, str]]:
    fake = FakeApi()
    app = web.Application(client_max_size=10 * 2**20)
    app.router.add_post("/v1/messages", fake.handle)
    async with TestServer(app) as server:
        yield fake, str(server.make_url("/"))


@pytest.fixture
async def terminal(
    chain: FakeChain, api: tuple[FakeApi, str], tmp_path: Path
) -> AsyncIterator[Terminal]:
    assert DSN is not None
    schema = f"pp_assistant_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    conn = await asyncpg.connect(DSN, server_settings={"search_path": schema})
    running: Terminal | None = None
    try:
        await conn.execute(SCHEMA_SQL)
        await conn.execute(
            "INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee)"
            " VALUES (1, 'Uniswap V2', 'uniswap_v2', 1, $1, 3000)",
            "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f",
        )
        await conn.execute(
            "INSERT INTO tokens (id, chain_id, address, symbol, decimals)"
            " VALUES (1, 1, $1, 'WETH', 18), (2, 1, $2, 'USDC', 6)",
            WETH.lower(),
            USDC.lower(),
        )
        await conn.execute("INSERT INTO pools (id, dex_id, address) VALUES (1, 1, $1)", PAIR)
        await conn.execute("INSERT INTO pool_tokens VALUES (1, 1, 0), (1, 2, 1)")
        chain.contracts[PAIR] = reserves_data(4_000_000 * 10**6, 2_000 * 10**18)

        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join(sys.path),
            "NO_COLOR": "1",
            "ANTHROPIC_API_KEY": KEY,
            "ASSISTANT_MODEL": "claude-sonnet-5-5",
            "ANTHROPIC_BASE_URL": api[1],
            "DATABASE_URL": f"{DSN}?search_path={schema}",
            "CHAINS": json.dumps([{"chain_id": 1, "rpc_url": chain.url}]),
        }
        running = Terminal(env, cwd=tmp_path)  # no dotenv file in this directory
        yield running
    finally:
        if running is not None:
            running.close()
        await conn.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("key", [b"\x03", b"\x04"], ids=["ctrl-c", "ctrl-d"])
async def test_question_answer_and_exit_without_orphans(
    terminal: Terminal, api: tuple[FakeApi, str], key: bytes
) -> None:
    await terminal.wait_for_prompt()
    [server] = terminal.children()

    terminal.send(b"price of 1 WETH in USDC?\n")
    await terminal.wait_for("FINAL ANSWER")
    await terminal.wait_for_prompt()
    terminal.send(key)

    assert await terminal.wait_exit() == 0
    assert not is_running(server)
    output = terminal.output
    assert output.count("1 token, 0 hidden") == 2
    assert "1 WETH = 1993." in output and "USDC, 2 warnings" in output
    assert (
        "tokens: 300 in, 60 cache write, 90 cache read, 30 out | $0.0011, session $0.0011]"
        in output
    )
    assert "Traceback" not in output and "INFO" not in output and KEY not in output
    requests = api[0].requests
    assert "Never invent or recall token addresses" in requests[0]["system"][0]["text"]
    assert "warnings" in requests[2]["messages"][-1]["content"][0]["content"]


async def test_ctrl_c_interrupts_the_answer_and_the_chat_goes_on(
    terminal: Terminal, api: tuple[FakeApi, str]
) -> None:
    fake = api[0]
    fake.gate.clear()
    await terminal.wait_for_prompt()
    [server] = terminal.children()

    terminal.send(b"price?\n")
    async with asyncio.timeout(15):
        await fake.asked.wait()
    terminal.send(b"\x03")
    await terminal.wait_for("[interrupted]")
    await terminal.wait_for_prompt()
    assert is_running(server)

    fake.requests.clear()
    fake.gate.set()
    terminal.send(b"price of 1 WETH in USDC?\n")
    await terminal.wait_for("FINAL ANSWER")
    await terminal.wait_for_prompt()
    terminal.send(b"\x03")

    assert await terminal.wait_exit() == 0
    assert not is_running(server)
    assert "Traceback" not in terminal.output


async def test_killed_server_is_replaced_during_the_chat(
    terminal: Terminal, api: tuple[FakeApi, str]
) -> None:
    await terminal.wait_for_prompt()
    [server] = terminal.children()
    os.kill(server, signal.SIGKILL)

    terminal.send(b"price of 1 WETH in USDC?\n")
    await terminal.wait_for("FINAL ANSWER")
    await terminal.wait_for_prompt()
    [new_server] = [pid for pid in terminal.children() if pid != server]
    terminal.send(b"\x04")

    assert await terminal.wait_exit() == 0
    assert "1 WETH = 1993." in terminal.output
    assert not is_running(new_server)


LEFT, UP, BACKSPACE = b"\x1b[D", b"\x1b[A", b"\x7f"


async def test_arrows_edit_the_line_and_recall_the_last_question(
    terminal: Terminal, api: tuple[FakeApi, str]
) -> None:
    fake = api[0]
    await terminal.wait_for_prompt()

    terminal.send(b"price of 1 WETH in USDX?" + LEFT + BACKSPACE + b"C\r")
    await terminal.wait_for("FINAL ANSWER")
    await terminal.wait_for_prompt()
    terminal.send(UP + b"\r")
    await terminal.wait_for("FINAL ANSWER")
    await terminal.wait_for_prompt()
    terminal.send(b"\x04")

    assert await terminal.wait_exit() == 0
    questions = [fake.requests[i]["messages"][-1]["content"][0]["text"] for i in (0, 3)]
    assert questions == ["price of 1 WETH in USDC?"] * 2
