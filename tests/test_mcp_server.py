"""The MCP server, driven over stdio by a real client, as an assistant would."""

import asyncio
import json
import os
import sys

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters          # noqa: E402
from mcp.client.stdio import stdio_client                      # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(tmp_path, steps):
    async def go():
        env = {**os.environ, "PYTHONPATH": ROOT, "MNEMOSYNE_STORAGE": str(tmp_path),
               "MNEMOSYNE_FAKE_EMBEDDINGS": "1"}
        params = StdioServerParameters(command=sys.executable, args=["-m", "layer4", "serve"],
                                       env=env, cwd=str(tmp_path))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
            await s.initialize()

            async def call(tool, **kw):
                res = await s.call_tool(tool, kw)
                return json.loads(res.content[0].text)
            return await steps(s, call)
    return asyncio.run(asyncio.wait_for(go(), 60))


def test_every_tool_takes_a_workspace(tmp_path):
    async def steps(s, call):
        return (await s.list_tools()).tools, (await s.list_prompts()).prompts
    tools, prompts = run(tmp_path, steps)
    schema = lambda t: getattr(t, "input_schema", None) or t.inputSchema      # noqa: E731
    assert len(tools) == 15 and [p.name for p in prompts] == ["research"]
    for t in tools:
        assert "workspace" in schema(t)["properties"], t.name
        assert ("workspace" in schema(t).get("required", [])) == (t.name != "workspace_status")
        assert t.description


def test_two_questions_at_once_stay_apart(tmp_path):
    body = "Sleep after study improves later recall of word pairs in adults. " * 10

    async def steps(s, call):
        assert "no workspace" in (await call("find_papers", workspace="x", query="q"))["error"]
        await asyncio.gather(*(call("open_question", workspace=w, question=w) for w in ("one", "two")))
        await asyncio.gather(*(call("add_source", workspace=w, url=f"https://example.org/{w}{n}",
                                    title=f"{w}{n}", text=body)
                               for w in ("one", "two") for n in range(3)))
        return [await call("workspace_status", workspace=w) for w in ("one", "two")]
    for name, st in zip(("one", "two"), run(tmp_path, steps)):
        assert st["question"] == name
        assert sorted(p["title"] for p in st["papers"]) == [f"{name}{n}" for n in range(3)]
