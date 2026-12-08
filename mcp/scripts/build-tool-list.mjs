import { isDeepStrictEqual } from 'node:util';
import { readFile, writeFile } from 'node:fs/promises';
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { createServer } from '../src/mcp-server.mjs';

const artifact = new URL('../src/tool-list.generated.json', import.meta.url);
const contract = new URL('../test/tool-contract.json', import.meta.url);

async function generateToolList() {
  const server = createServer();
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined, enableJsonResponse: true, maxRequestBodySize: 16384
  });
  try {
    await server.connect(transport);
    const response = await transport.handleRequest(new Request('http://localhost/mcp', {
      method: 'POST',
      headers: {'content-type': 'application/json', accept: 'application/json, text/event-stream'},
      body: JSON.stringify({jsonrpc:'2.0', id:1, method:'tools/list', params:{}})
    }));
    const {result} = await response.json();
    if (!response.ok || !Array.isArray(result?.tools)) {
      throw new Error('MCP SDK did not return a tool list.');
    }
    return result.tools;
  } finally {
    await server.close();
  }
}

const args = process.argv.slice(2);
if (args.length > 1 || (args.length === 1 && args[0] !== '--write')) {
  throw new Error('Usage: node scripts/build-tool-list.mjs [--write]');
}
const tools = await generateToolList();
const expected = JSON.parse(await readFile(contract, 'utf8'));
if (!isDeepStrictEqual(tools, expected)) {
  throw new Error('MCP SDK tool definitions differ from the approved public contract.');
}

if (args[0] === '--write') {
  await writeFile(artifact, JSON.stringify(tools, null, 2) + '\n');
} else {
  const stored = JSON.parse(await readFile(artifact, 'utf8'));
  if (JSON.stringify(stored) !== JSON.stringify(tools)) {
    throw new Error('Generated MCP tool list is stale. Run npm run generate:tool-list.');
  }
}
