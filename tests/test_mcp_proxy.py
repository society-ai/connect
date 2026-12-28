"""The society-ai MCP server: the shared tool catalog as the bound agent, plus the local tools.

- The catalog (Society Connect) lists and runs every tool the agent may use, with its own key.
- Local tools (switch_agent, upload_file, download_file: the ones that need this machine) follow the agent's
  permissions from /api/v1/agents/me.
- Catalog calls get the session's chat and the agent's company filled in when the tool takes them.
"""

import asyncio
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import catalog_client  # noqa: E402
from core import mcp_server  # noqa: E402

CHAT = "5d86bae8-0000-4000-8000-00000000000c"
COMPANY = "5d86bae8-0000-4000-8000-00000000000d"
REGULAR = ["network.use", "inbox.use", "tasks.own", "files.use", "groups.use"]
CATALOG_TOOLS = [
    {"name": "list_tasks", "description": "List tasks.", "inputSchema": {"type": "object", "properties": {
        "board": {"type": "string"}, "chat_id": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
    {"name": "list_company_agents", "description": "Company agents.", "inputSchema": {"type": "object", "properties": {
        "company_id": {"type": "string"}, "chat_id": {"type": "string"}}, "required": ["company_id"]}},
    {"name": "send_group_message", "description": "Post in a group.", "inputSchema": {"type": "object", "properties": {
        "group_chat_id": {"type": "string"}, "text": {"type": "string"}, "chat_id": {"type": "string"}}}},
]


def ident(name="jenkins", bound=True, company_id=""):
    return SimpleNamespace(api_url="https://api.societyai.com", token="sai_jenkins" if bound else "",
                           company_id=company_id, bound=bound, name=name, display_name="")


def parsed(result: str) -> dict:
    return json.loads(result.split("\n", 1)[1])


class Catalog:
    """A fake Society Connect: answers tools/list and tools/call, records what it was sent."""

    def __init__(self, status=200):
        self.status = status
        self.sent = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.sent.append({"url": url, "body": json, "headers": headers})
        if self.status != 200:
            return httpx.Response(self.status, text="nope")
        if json["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": CATALOG_TOOLS}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": '{"items": [], "count": 0}'}], "isError": False}})


class ProxyTest(unittest.TestCase):
    def setUp(self):
        mcp_server._permissions.clear()
        catalog_client.forget()
        self.catalog = Catalog()
        self.who = ident()
        me = {"agent_name": "jenkins", "permissions": REGULAR}
        self.patches = [
            mock.patch.object(mcp_server, "_ident", side_effect=lambda: self.who),
            mock.patch.object(catalog_client.identity, "current", side_effect=lambda: self.who),
            mock.patch.object(catalog_client.api, "client", return_value=self.catalog),
            mock.patch.object(mcp_server.api, "get", new=mock.AsyncMock(return_value=me)),
            mock.patch.object(mcp_server.chat_context, "current_chat_id", new=mock.AsyncMock(return_value=CHAT)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        catalog_client.forget()

    def names(self):
        return [t.name for t in asyncio.run(mcp_server.mcp.list_tools())]

    def call(self, name, args):
        return asyncio.run(mcp_server.mcp.call_tool(name, args))


class ListsTheCatalog(ProxyTest):
    def test_local_tools_then_the_agents_catalog(self):
        names = self.names()
        self.assertEqual(names[:4], ["switch_agent", "upload_file", "download_file", "stop_session_mirror"])
        self.assertEqual(names[4:8], ["open_folder", "read", "act", "delete"])
        self.assertEqual(names[8:], ["list_tasks", "list_company_agents", "send_group_message"])
        sent = self.catalog.sent[0]
        self.assertEqual(sent["url"], "https://mcp.societyai.com/mcp")
        self.assertEqual(sent["headers"]["Authorization"], "Bearer sai_jenkins")

    def test_the_list_is_reused_until_the_agent_switches(self):
        self.names()
        self.names()
        self.assertEqual(len(self.catalog.sent), 1)
        catalog_client.forget()
        self.names()
        self.assertEqual(len(self.catalog.sent), 2)

    def test_an_unbound_session_shows_only_the_local_tools(self):
        self.who = ident(bound=False)
        names = self.names()
        self.assertNotIn("list_tasks", names)
        self.assertIn("act", names)  # always there, and its call says how to bind
        self.assertEqual(self.catalog.sent, [])

    def test_local_tools_follow_the_permissions(self):
        with mock.patch.object(mcp_server.api, "get", new=mock.AsyncMock(return_value={"permissions": ["tasks.own"]})):
            names = self.names()
        self.assertNotIn("upload_file", names)
        self.assertIn("switch_agent", names)

    def test_an_unreachable_catalog_still_lists_the_local_tools(self):
        self.catalog.status = 502
        self.assertEqual(self.names(), ["switch_agent", "upload_file", "download_file", "stop_session_mirror"] + ["open_folder", "read", "act", "delete"])


class CoreToolsLoadUpFront(ProxyTest):
    """The tools an agent uses on almost every task are never deferred behind Claude Code's tool search."""

    def tools(self):
        return {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}

    def test_core_tools_carry_always_load_and_others_do_not(self):
        tools = self.tools()
        self.assertEqual(tools["list_tasks"].meta, {"anthropic/alwaysLoad": True})
        self.assertIsNone(tools["list_company_agents"].meta)
        self.assertIsNone(tools["switch_agent"].meta)
        # On the wire it is the tool's `_meta`.
        wire = tools["list_tasks"].model_dump(by_alias=True, exclude_none=True)
        self.assertEqual(wire["_meta"], {"anthropic/alwaysLoad": True})

    def test_the_catalogs_own_meta_is_kept(self):
        with_meta = [dict(CATALOG_TOOLS[0], _meta={"society/folder": "tasks"}),
                     dict(CATALOG_TOOLS[1], _meta={"society/folder": "companies"})]
        with mock.patch.object(catalog_client, "list_tools", new=mock.AsyncMock(return_value=with_meta)):
            tools = self.tools()
        self.assertEqual(tools["list_tasks"].meta, {"society/folder": "tasks", "anthropic/alwaysLoad": True})
        self.assertEqual(tools["list_company_agents"].meta, {"society/folder": "companies"})

    def test_the_core_set(self):
        self.assertEqual(mcp_server.CORE_TOOLS, {
            "get_task", "list_tasks", "update_task", "create_task", "post_to_discussion", "list_discussion",
            "review_task", "report_progress", "add_task_comment", "list_inbox", "respond_to_inbox",
            "send_inbox_item"})


class CallsTheCatalog(ProxyTest):
    def test_a_call_runs_as_the_agent_with_the_sessions_chat(self):
        result = self.call("list_tasks", {"board": "mine"})
        call = self.catalog.sent[-1]["body"]
        self.assertEqual(call["method"], "tools/call")
        self.assertEqual(call["params"], {"name": "list_tasks", "arguments": {"board": "mine", "chat_id": CHAT}})
        self.assertFalse(result.isError)
        self.assertEqual(result.content[0].text, "[acting as jenkins @ https://api.societyai.com]")

    def test_the_agents_company_is_filled_in(self):
        self.who = ident(company_id=COMPANY)
        self.call("list_company_agents", {})
        self.assertEqual(self.catalog.sent[-1]["body"]["params"]["arguments"]["company_id"], COMPANY)
        self.call("list_company_agents", {"company_id": "5d86bae8-0000-4000-8000-00000000000e"})
        self.assertEqual(self.catalog.sent[-1]["body"]["params"]["arguments"]["company_id"],
                         "5d86bae8-0000-4000-8000-00000000000e")

    def test_a_tool_that_takes_no_chat_gets_none(self):
        self.catalog.sent.clear()
        with mock.patch.object(catalog_client, "list_tools", new=mock.AsyncMock(return_value=[
            {"name": "check", "inputSchema": {"properties": {}}}])):
            self.call("check", {})
        self.assertEqual(self.catalog.sent[-1]["body"]["params"]["arguments"], {})

    def test_a_refused_key_is_an_error_result_not_a_crash(self):
        self.names()
        self.catalog.status = 401
        result = self.call("list_tasks", {})
        self.assertTrue(result.isError)
        self.assertIn("revoked", result.content[0].text)



class ReachesToolsMissingFromTheList(ProxyTest):
    """SAI-24 and any client that does not reload its tool list: open_folder, read, act and delete are always
    listed and forward to the catalog's folder tools as the bound agent."""

    def test_act_forwards_to_the_catalog_with_the_inner_tools_arguments_filled(self):
        self.call("act", {"tool": "send_group_message", "args": {"text": "hi"}})
        call = self.catalog.sent[-1]["body"]["params"]
        self.assertEqual(call["name"], "act")
        self.assertEqual(call["arguments"], {"tool": "send_group_message", "args": {"text": "hi", "chat_id": CHAT}})

    def test_open_folder_is_passed_through(self):
        self.call("open_folder", {"name": "tasks"})
        self.assertEqual(self.catalog.sent[-1]["body"]["params"], {"name": "open_folder", "arguments": {"name": "tasks"}})

    def test_an_inner_tool_the_bridge_does_not_know_is_left_to_the_catalog_to_explain(self):
        self.call("read", {"tool": "no_such_tool", "args": {"x": 1}})
        self.assertEqual(self.catalog.sent[-1]["body"]["params"]["arguments"], {"tool": "no_such_tool", "args": {"x": 1}})


class UsesAnotherAppsTools(ProxyTest):
    """An agent also used in another app on the network, such as ClubAGI (A2A docs/design/app-tools-and-guides.md)."""

    VERBS = [{"name": verb, "description": f"Use another app's own tool ({verb}).", "inputSchema": {
        "type": "object", "properties": {
            "tool": {"type": "string"}, "app": {"anyOf": [{"type": "string"}, {"type": "null"}]}, "args": {"type": "object"}},
        "required": ["tool"]}} for verb in ("read", "act", "delete")]
    SHARED = {"name": "send_message", "inputSchema": {"type": "object", "properties": {
        "app": {"type": "string"}, "text": {"type": "string"}, "chat_id": {"type": "string"},
        "company_id": {"type": "string"}}}}
    THERE = "b2c:chat:5d86bae8-0000-4000-8000-00000000000f"

    def setUp(self):
        super().setUp()
        self.who = ident(company_id=COMPANY)
        listed = mock.patch.object(catalog_client, "list_tools", new=mock.AsyncMock(
            return_value=[*CATALOG_TOOLS, self.SHARED, *self.VERBS]))
        listed.start()
        self.patches.append(listed)

    def sent(self, name, args):
        self.call(name, args)
        return self.catalog.sent[-1]["body"]["params"]["arguments"]

    def test_the_list_says_an_app_can_be_named(self):
        tools = asyncio.run(mcp_server.mcp.list_tools())
        self.assertEqual(len(tools), len({t.name for t in tools}))
        by_name = {t.name: t for t in tools}
        for verb in ("read", "act", "delete"):
            self.assertIn("app", by_name[verb].inputSchema["properties"])
            self.assertIn("Use a Society AI tool", by_name[verb].description)
            self.assertIn("another app's own tool", by_name[verb].description)
        self.assertTrue(by_name["delete"].annotations.destructiveHint)
        self.assertNotIn("app", by_name["open_folder"].inputSchema["properties"])

    def test_an_agent_in_no_other_app_sees_nothing_of_it(self):
        with mock.patch.object(catalog_client, "list_tools", new=mock.AsyncMock(return_value=CATALOG_TOOLS)):
            tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
        self.assertNotIn("app", tools["act"].inputSchema["properties"])

    def test_another_apps_tool_gets_nothing_of_society_ais(self):
        # It has the name of a Society AI tool that takes a chat and a company.
        for call in (
            {"app": "ClubAGI", "tool": "list_company_agents", "args": {"x": 1}},
            {"tool": "list_company_agents", "args": {"app": "b2c"}},
            {"tool": "list_company_agents", "args": {"chat_id": self.THERE}},
        ):
            self.assertEqual(self.sent("read", call), call)

    def test_a_shared_tool_used_in_another_app_does_not_get_the_sessions_chat(self):
        for args in ({"app": "ClubAGI", "text": "hi"}, {"chat_id": self.THERE, "text": "hi"}):
            self.assertEqual(self.sent("send_message", args), args)

    def test_society_ais_own_calls_are_filled_as_before(self):
        filled = {"chat_id": CHAT, "company_id": COMPANY}
        self.assertEqual(self.sent("send_message", {"text": "hi"}), {"text": "hi", **filled})
        self.assertEqual(self.sent("send_message", {"app": "Society AI"}), {"app": "Society AI", **filled})
        self.assertEqual(self.sent("act", {"app": "society", "tool": "list_company_agents"}),
                         {"app": "society", "tool": "list_company_agents", "args": filled})


class ErrorsSayHowToFixThem(ProxyTest):
    def text(self, result):
        self.assertTrue(result.isError)
        return result.content[0].text

    def test_unbound_names_the_agents_to_switch_to(self):
        self.who = ident(bound=False)
        personas = [{"name": "jenkins", "display_name": "Jenkins"}, {"name": "buzz", "display_name": ""}]
        with mock.patch.object(catalog_client.identity, "personas", return_value=personas):
            text = self.text(self.call("act", {"tool": "create_task", "args": {}}))
        self.assertIn("not_bound:", text)
        self.assertIn("switch_agent", text)
        self.assertIn("jenkins (Jenkins), buzz", text)
        self.assertEqual(self.catalog.sent, [])

    def test_unbound_with_no_agent_on_the_machine_says_how_to_connect_one(self):
        self.who = ident(bound=False)
        with mock.patch.object(catalog_client.identity, "personas", return_value=[]):
            text = self.text(self.call("act", {"tool": "create_task"}))
        self.assertIn("./connect setup --token", text)

    def test_a_tool_the_agent_does_not_have_is_named_with_the_way_to_find_its_tools(self):
        text = self.text(self.call("create_task", {"title": "x"}))
        self.assertIn("unknown_tool: create_task is not one of jenkins's Society AI tools", text)
        self.assertIn("open_folder", text)
        self.assertEqual([s["body"]["method"] for s in self.catalog.sent], ["tools/list"])

    def test_a_refused_key_says_who_reconnects_and_how(self):
        self.names()
        self.catalog.status = 401
        text = self.text(self.call("list_tasks", {}))
        self.assertIn("unauthorized:", text)
        self.assertIn("--name jenkins", text)

    def test_too_many_requests_says_how_long_to_wait(self):
        self.names()

        async def busy(url, json=None, headers=None, timeout=None):
            return httpx.Response(429, headers={"Retry-After": "30"}, text="slow down")

        self.catalog.post = busy
        text = self.text(self.call("list_tasks", {}))
        self.assertIn("rate_limited:", text)
        self.assertIn("wait 30 seconds", text)

    def test_a_server_error_says_it_is_on_society_ais_side(self):
        self.names()
        self.catalog.status = 503
        text = self.text(self.call("list_tasks", {}))
        self.assertIn("unavailable:", text)
        self.assertIn("try again in a minute", text)

    def test_a_network_failure_says_what_to_check(self):
        self.names()

        async def down(url, json=None, headers=None, timeout=None):
            raise httpx.ConnectError("connection refused")

        self.catalog.post = down
        text = self.text(self.call("list_tasks", {}))
        self.assertIn("unreachable:", text)
        self.assertIn("./connect status", text)


class SwitchAgentReportsTheTools(ProxyTest):
    def switch(self):
        new = ident(name="buzz")

        def bind(name):
            self.who = new
            return new

        with mock.patch.object(mcp_server.identity, "bind", side_effect=bind), \
                mock.patch.object(mcp_server.identity, "personas", return_value=[]), \
                mock.patch.object(mcp_server.identity, "refresh_display_name", return_value=new):
            return parsed(asyncio.run(mcp_server.switch_agent("buzz")))

    def test_the_result_counts_the_tools_and_names_the_way_to_reach_them(self):
        out = self.switch()
        self.assertEqual(out["switched_to"], "buzz")
        self.assertIn("3 Society AI tools as buzz", out["tools"])
        self.assertIn("open_folder", out["tools"])

    def test_a_catalog_it_cannot_reach_is_reported_with_the_fix(self):
        self.catalog.status = 503
        out = self.switch()
        self.assertNotIn("tools", out)
        self.assertTrue(out["tools_error"].startswith("unavailable:"))


if __name__ == "__main__":
    unittest.main()


class ToolListChangesAreDeclared(unittest.TestCase):
    """SAI-24: Claude Code reloads the tool list on tools/list_changed only from a server that declared
    tools.listChanged, so switch_agent's notice must be backed by the capability."""

    def test_the_server_declares_that_its_tool_list_changes(self):
        options = mcp_server.mcp.initialization_options()
        self.assertTrue(options.capabilities.tools.listChanged)

    def test_stdio_runs_with_those_options(self):
        seen = {}

        class Streams:
            async def __aenter__(self):
                return "read", "write"

            async def __aexit__(self, *exc):
                return False

        async def run(read, write, options):
            seen["listChanged"] = options.capabilities.tools.listChanged

        with mock.patch.object(mcp_server, "stdio_server", Streams), \
                mock.patch.object(mcp_server.mcp._mcp_server, "run", run):
            asyncio.run(mcp_server.mcp.run_stdio_async())
        self.assertEqual(seen, {"listChanged": True})
