"""Optional official MCP SDK interoperability check; test-only dependency: mcp>=1.12,<2."""
import unittest
try:
    import anyio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.shared.exceptions import McpError
    SDK = True
except ImportError:
    SDK = False

try:
    import test_readonly_mcp as fixtures
except ImportError:
    from tests import test_readonly_mcp as fixtures
from harmony import readonly_mcp as ro


@unittest.skipUnless(SDK, 'optional official MCP client SDK required')
class MCPClientCompatibility(unittest.TestCase):
    def test_official_streamable_http_client_discovery_calls_pagination_and_denial(self):
        fixture = fixtures.ReadOnlyMCP('test_provider_accounting_and_recorded_provenance')
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        before = fixture.fingerprint()
        async def check():
            url = f'http://127.0.0.1:{fixture.port}/mcp'
            async with streamablehttp_client(url, headers={'Authorization': 'Bearer ' + fixture.server.token}) as (read, write, session_id):
                async with ClientSession(read, write) as client:
                    initialized = await client.initialize()
                    self.assertIn(initialized.protocolVersion, ro.PROTOCOLS)
                    self.assertIsNone(session_id())
                    tools = await client.list_tools()
                    self.assertEqual([t.name for t in tools.tools], list(ro.TOOLS))
                    catalog = await client.call_tool('list_managed_runs', {'limit': 1})
                    self.assertFalse(catalog.isError)
                    self.assertEqual(catalog.structuredContent['runs'][0]['run_id'], fixture.run)
                    for name in ('inspect_run', 'get_usage'):
                        self.assertFalse((await client.call_tool(name, fixture.args)).isError)
                    page = await client.call_tool('read_run_events', {**fixture.args, 'limit': 5})
                    self.assertFalse(page.isError)
                    cursor = page.structuredContent['next_cursor']
                    later = await client.call_tool('read_run_events', {**fixture.args, 'limit': 5, 'cursor': cursor})
                    self.assertEqual(later.structuredContent['events'][0]['text'], 'line-5')
                    self.assertTrue((await client.call_tool('inspect_run', {**fixture.args, 'run_id': '../escape'})).isError)
                    for name in ('start_task', 'decide_task_execution', 'shell', 'queue/reconcile'):
                        with self.assertRaises(McpError):
                            await client.call_tool(name, {})
        anyio.run(check)
        self.assertEqual(before, fixture.fingerprint())


if __name__ == '__main__':
    unittest.main()
