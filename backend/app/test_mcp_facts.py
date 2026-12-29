"""Self-check for what an agent sees of the MCP server. Run with: python -m app.test_mcp_facts

remember_fact must send one complete fact to /facts and say plainly when it was not stored, every
tool must explain that the project is not an argument, the
instructions must fit what clients show, they and the skills must name only tools that exist, and
every tool must say whether it reads, writes or deletes. Stubs httpx; needs no backend.
"""

import asyncio
import json
import os
import re
from pathlib import Path

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import httpx  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402
from fastmcp.skills import SkillsClientExtension  # noqa: E402

import mcp_server  # noqa: E402
from app.models.schemas import StoreFactsRequest  # noqa: E402

READS = {
    "get_context", "search_memory", "list_code_repos", "search_code", "inspect_code_symbol",
}
DELETES = {"delete_entity", "delete_fact"}

sent: list[dict] = []
status = 200


def _handler(request: httpx.Request) -> httpx.Response:
    assert request.method == "POST" and request.url.path == "/facts", request.url
    assert request.headers["authorization"] == "Bearer k"
    sent.append(json.loads(request.content))
    return httpx.Response(status, json={"facts": []})


async def check() -> None:
    global status
    async with Client(mcp_server.mcp, extensions=[SkillsClientExtension()]) as client:
        async def remember(**args) -> str:
            return (await client.call_tool("remember_fact", args)).content[0].text

        old = "6f1c9d52-3c52-4c0e-9a55-0d5f0a6d7e10"
        said = await remember(
            subject="payments", relation="must_start_before", object="orders",
            fact="payments must start before orders because orders reads its keys.", replaces=[old],
        )
        # The route's own model accepts it, so a field that is renamed there fails here.
        fact = StoreFactsRequest(**sent[-1]).facts[0]
        assert sent[-1]["project_id"] == "p" and fact.id in said and "found now" in said, said
        assert fact.fact.endswith("reads its keys.") and fact.supersedes == [old], fact

        await remember(subject="payments", relation="must_start_before", object="orders")
        assert sent[-1]["facts"][0]["fact"] == "payments must start before orders", sent[-1]
        assert sent[-1]["facts"][0]["id"] != fact.id

        for status in (503, 404):
            said = await remember(subject="a", relation="b", object="c")
            assert said.startswith("Not stored"), said

        tools = {t.name: t for t in await client.list_tools()}
        # An agent reads "the project" and passes one. Each tool then says where it comes from, and
        # "Invalid request parameters", which looks like a broken server, comes from none.
        for name, tool in tools.items():
            args = {a: "x" for a in tool.input_schema.get("required", [])}
            try:
                await client.call_tool(name, {**args, "project_id": "p1"})
                raise AssertionError(f"{name} went ahead for the project it was passed")
            except ToolError as e:
                assert "Do not pass project_id" in str(e), f"{name}: {e}"
        sent.clear()
        await remember(subject="a", relation="b", object="c", project_id=None)
        assert sent, "null is no project"
        for name, tool in tools.items():
            hints = tool.annotations
            assert hints is not None and hints.read_only_hint == (name in READS), name
            assert bool(hints.destructive_hint) == (name in DELETES), name

        shown = mcp_server.INSTRUCTIONS
        assert len(shown.encode()) <= 2048, len(shown.encode())
        skills = await client.list_skills()
        assert {s.frontmatter.name for s in skills} == {"save-session", "trace-code"}, skills
        texts = [p.read_text() for p in Path(mcp_server.__file__).parent.glob("skills/*/SKILL.md")]
        assert len(texts) == len(skills)
        for text in (shown, *texts):
            named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text)) - {"repo_key"}
            assert named <= set(tools), named - set(tools)


if __name__ == "__main__":
    mcp_server.ZEP_API_KEY, mcp_server.ZEP_PROJECT_ID = "k", "p"
    mcp_server.ZEP_API_URL = "http://backend"
    real = httpx.AsyncClient
    mcp_server.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(_handler), **kw)
    asyncio.run(check())
    print("ok")
