import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js';
import { catalogHealth } from './catalog.mjs';
import { createServer as createServerWithTools } from './mcp-server.mjs';
import publicTools from './tool-list.generated.json' with {type:'json'};

export function createServer() {
  const server = createServerWithTools();
  server.server.setRequestHandler(ListToolsRequestSchema, () => ({tools: publicTools}));
  return server;
}

const headers = {'cache-control': 'no-store', 'x-content-type-options': 'nosniff'};
export default {
  async fetch(request, env = {}) {
    const url = new URL(request.url);
    // Public exposure remains disabled until the user explicitly approves it.
    if (env.ENABLE_MCP !== 'true') return new Response('MCP prototype is not enabled', {status: 503, headers});
    const origin = request.headers.get('origin');
    const allowed = new Set([url.origin, 'https://chatgpt.com', 'https://claude.ai']);
    if (origin && !allowed.has(origin)) return new Response('Origin rejected', {status: 403, headers});
    if (url.pathname === '/health' && request.method === 'GET') {
      const health = catalogHealth(Date.now(), url.searchParams.get('max_age_hours') === '12' ? 12 : 24);
      return Response.json(health, {status: health.status === 'ok' ? 200 : 503, headers});
    }
    if (url.pathname !== '/mcp') return new Response('Not found', {status: 404, headers});
    if (request.method === 'OPTIONS') return new Response(null, {status: 204, headers: {...headers,
      ...(origin ? {'access-control-allow-origin': origin} : {}),
      'access-control-allow-methods': 'POST, GET, OPTIONS',
      'access-control-allow-headers': 'Content-Type, Accept, MCP-Protocol-Version, MCP-Session-Id', vary: 'Origin'}});
    if (!['POST', 'GET'].includes(request.method)) return new Response('Method not allowed', {status: 405, headers});
    const server = createServer();
    const transport = new WebStandardStreamableHTTPServerTransport({sessionIdGenerator: undefined, enableJsonResponse: true, maxRequestBodySize: 16384});
    try {
      await server.connect(transport);
      const response = await transport.handleRequest(request);
      const result = new Response(response.body, response);
      for (const [k,v] of Object.entries(headers)) result.headers.set(k,v);
      if (origin) { result.headers.set('access-control-allow-origin', origin); result.headers.set('vary','Origin'); }
      return result;
    } catch {
      return Response.json({error: 'request_failed'}, {status: 500, headers});
    } finally { await server.close(); }
  }
};
