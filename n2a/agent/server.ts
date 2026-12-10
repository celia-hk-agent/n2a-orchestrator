import { randomUUID } from 'node:crypto';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { Plugin, Connect } from 'vite';

type Session = { stream: ServerResponse; token: string };
type Pending = { session: string; finish: (result: unknown, status?: number) => void };
const json = (res: ServerResponse, status: number, body: unknown) => {
  if (res.writableEnded || res.destroyed) return;
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
};
const failure = (code: string, message: string) => ({ ok: false, error: { code, message } });
async function readBody(req: IncomingMessage) {
  if (!req.headers['content-type']?.startsWith('application/json')) throw new Error('Content-Type must be application/json');
  let body = '';
  for await (const chunk of req) {
    body += chunk.toString();
    if (Buffer.byteLength(body) > 128 * 1024) throw new Error('Body exceeds 128 KiB');
  }
  const result = JSON.parse(body);
  if (!result || typeof result !== 'object' || Array.isArray(result)) throw new Error('Body must be a JSON object');
  return result;
}

/** Local development/preview transport. The browser owns the app state. */
export function agentApiPlugin(): Plugin {
  const sessions = new Map<string, Session>();
  const pending = new Map<string, Pending>();
  const middleware: Connect.NextHandleFunction = async (req, res, next) => {
    const url = new URL(req.url ?? '/', 'http://localhost');
    if (!url.pathname.startsWith('/api/agent/')) return next();
    // This debug API mutates a live simulator; keep it loopback-only and same-origin.
    const remote = req.socket.remoteAddress;
    const host = req.headers.host ?? '';
    if (!['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(remote ?? '') || !/^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$/.test(host)) {
      return json(res, 403, failure('LOCAL_ONLY', 'The debug API is available on localhost only'));
    }
    if (req.headers.origin && req.headers.origin !== `http://${host}` && req.headers.origin !== `https://${host}`) {
      return json(res, 403, failure('ORIGIN_REJECTED', 'Cross-origin requests are not allowed'));
    }
    try {
      if (url.pathname === '/api/agent/sessions' && req.method === 'GET') return json(res, 200, { ok: true, data: [...sessions.keys()] });
      if (url.pathname === '/api/agent/events' && req.method === 'GET') {
        const session = url.searchParams.get('session') ?? '';
        if (!/^[a-zA-Z0-9_-]{1,100}$/.test(session)) return json(res, 400, failure('INVALID_SESSION', 'Invalid session ID'));
        if (sessions.has(session)) return json(res, 409, failure('SESSION_IN_USE', 'Another phone already owns this session'));
        const token = randomUUID();
        res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache, no-transform', Connection: 'keep-alive', 'X-Accel-Buffering': 'no' });
        res.write(`event: ready\ndata: ${JSON.stringify({ session, token })}\n\n`);
        sessions.set(session, { stream: res, token });
        const heartbeat = setInterval(() => res.write(': heartbeat\n\n'), 15000);
        res.on('close', () => {
          clearInterval(heartbeat);
          if (sessions.get(session)?.stream === res) sessions.delete(session);
          for (const call of pending.values()) if (call.session === session) call.finish(failure('PHONE_DISCONNECTED', 'Phone disconnected; inspect state before retrying a mutation'), 503);
        });
        return;
      }
      if (url.pathname === '/api/agent/call' && req.method === 'POST') {
        const body = await readBody(req);
        const { session, method, params = {} } = body;
        if (typeof session !== 'string' || typeof method !== 'string' || !params || typeof params !== 'object' || Array.isArray(params)) return json(res, 400, failure('INVALID_REQUEST', 'Provide session, method, and an object params'));
        const phone = sessions.get(session);
        if (!phone) return json(res, 503, failure('PHONE_OFFLINE', 'Open the debug page and wait for its phone to connect'));
        if (pending.size >= 100) return json(res, 429, failure('BUSY', 'Too many pending requests'));
        const id = randomUUID();
        const timer = setTimeout(() => pending.get(id)?.finish(failure('TIMEOUT', 'Phone did not respond; inspect state before retrying a mutation'), 504), 15000);
        const finish = (result: unknown, status = 200) => { clearTimeout(timer); pending.delete(id); json(res, status, result); };
        pending.set(id, { session, finish });
        res.on('close', () => { clearTimeout(timer); pending.delete(id); });
        phone.stream.write(`event: command\ndata: ${JSON.stringify({ id, method, params })}\n\n`);
        return;
      }
      if (url.pathname === '/api/agent/result' && req.method === 'POST') {
        const body = await readBody(req);
        const phone = sessions.get(body.session);
        if (!phone || phone.token !== body.token) return json(res, 403, failure('INVALID_PHONE', 'Invalid phone connection'));
        const call = pending.get(body.id);
        if (call && call.session === body.session) call.finish(body.result);
        return json(res, 200, { ok: true });
      }
      json(res, 404, failure('NOT_FOUND', 'Unknown API path or HTTP method'));
    } catch (error) {
      json(res, 400, failure('INVALID_REQUEST', error instanceof Error ? error.message : String(error)));
    }
  };
  return {
    name: 'agent-debug-api',
    configureServer(server) { server.middlewares.use(middleware); },
    configurePreviewServer(server) { server.middlewares.use(middleware); },
  };
}
