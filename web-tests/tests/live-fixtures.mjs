import { randomUUID } from 'node:crypto';

export function liveId(prefix) {
  return `${prefix}-${randomUUID().replaceAll('-', '').slice(0, 20)}`;
}

export function liveResourceRegistry() {
  const resources = [];
  return {
    track(resource) { resources.push(resource); return resource; },
    async cleanup() {
      for (const resource of [...resources].reverse()) await resource();
      resources.length = 0;
    },
  };
}

export function liveApi(request, { baseURL = process.env.RONIN_LIVE_API_URL, token = process.env.RONIN_LIVE_API_TOKEN } = {}) {
  const headers = { authorization: `Bearer ${token}`, accept: 'application/json', 'content-type': 'application/json' };
  async function call(method, path, body) {
    const requestHeaders = { ...headers };
    if (!['GET', 'HEAD'].includes(method)) requestHeaders['idempotency-key'] = liveId(`live-${method.toLowerCase()}`);
    if (typeof request.evaluate === 'function') {
      const result = await request.evaluate(async ({ url, method: requestMethod, requestHeaders: inputHeaders, body: inputBody }) => {
        const response = await fetch(url, {
          method: requestMethod,
          headers: inputHeaders,
          body: inputBody === undefined ? undefined : JSON.stringify(inputBody),
        });
        return { status: response.status, text: await response.text() };
      }, { url: `${baseURL}${path}`, method, requestHeaders, body });
      let payload = null;
      try { payload = result.text ? JSON.parse(result.text) : null; } catch { payload = result.text; }
      return { response: { status: () => result.status }, payload };
    }
    const response = await request.fetch(`${baseURL}${path}`, {
      method, headers: requestHeaders, data: body === undefined ? undefined : body,
    });
    const text = await response.text();
    let payload = null;
    try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
    return { response, payload };
  }
  return {
    get: path => call('GET', path),
    post: (path, body) => call('POST', path, body),
    put: (path, body) => call('PUT', path, body),
    delete: path => call('DELETE', path),
  };
}

export async function expectStatus(operation, expected) {
  const result = await operation;
  if (result.response.status() !== expected) {
    throw new Error(`Expected HTTP ${expected}, got ${result.response.status()}: ${JSON.stringify(result.payload)}`);
  }
  return result;
}

export async function waitForTerminal(read, { terminal = new Set(['succeeded', 'failed', 'cancelled']), timeoutMs = 30_000, intervalMs = 250 } = {}) {
  const deadline = Date.now() + timeoutMs;
  let last;
  while (Date.now() < deadline) {
    last = await read();
    const state = last?.status ?? last?.state ?? last?.run?.status;
    if (terminal.has(state)) return last;
    await new Promise(resolve => setTimeout(resolve, intervalMs));
  }
  throw new Error(`Timed out waiting for terminal state; last=${JSON.stringify(last)}`);
}

export function assertCorrelation(calls, predicate, label) {
  const matching = calls.filter(predicate);
  if (!matching.length) throw new Error(`No correlated live traffic for ${label}`);
  if (matching.some(call => !call.requestId)) throw new Error(`Missing requestId in ${label}`);
  return matching;
}
