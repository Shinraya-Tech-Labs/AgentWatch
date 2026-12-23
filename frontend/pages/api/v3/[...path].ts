/**
 * Runtime reverse proxy for /api/v3/* (PANOPTIS v3 API).
 *
 * Reads AGENTWATCH_API_URL at request time (not build time). Forwards only the caller's
 * own credentials upstream so the API decides authorization and tenant scope; the proxy
 * never attaches a server-side operator key.
 */
import type { NextApiRequest, NextApiResponse } from 'next';

const API_BASE = (process.env.AGENTWATCH_API_URL ?? 'http://localhost:8000').replace(/\/$/, '');

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  const rawSegments = Array.isArray(req.query.path) ? req.query.path : [req.query.path ?? ''];
  if (rawSegments.some((s) => String(s).includes('..') || String(s).startsWith('/'))) {
    return res
      .status(400)
      .json({ error: 'invalid_path', detail: 'Path traversal is not permitted' });
  }
  const path = rawSegments.map((s) => encodeURIComponent(String(s))).join('/');
  const { path: _drop, ...rest } = req.query;
  const qs = new URLSearchParams(
    Object.entries(rest).flatMap(([k, v]) =>
      Array.isArray(v) ? v.map((val) => [k, val]) : [[k, String(v)]],
    ),
  ).toString();
  const upstream = `${API_BASE}/api/v3/${path}${qs ? `?${qs}` : ''}`;
  const isRead = req.method === 'GET' || req.method === 'HEAD';
  const headers: Record<string, string> = {};
  if (!isRead) headers['content-type'] = 'application/json';
  // Forward only the caller's credentials; never inject a server-side key.
  for (const h of ['authorization', 'x-api-key', 'x-tenant-id']) {
    const v = req.headers[h];
    if (typeof v === 'string' && v) headers[h] = v;
  }
  try {
    const upstreamRes = await fetch(upstream, {
      method: req.method ?? 'GET',
      headers,
      body: isRead ? undefined : JSON.stringify(req.body ?? {}),
      // replay/branch requests re-execute programs and can take a while
      signal: AbortSignal.timeout(180_000),
    });
    res.status(upstreamRes.status);
    const ct = upstreamRes.headers.get('content-type');
    if (ct) res.setHeader('content-type', ct);
    res.send(await upstreamRes.text());
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    console.error(`[proxy-v3] ${req.method} ${req.url} →`, message);
    res
      .status(502)
      .json({ error: 'upstream_unavailable', detail: 'The PANOPTIS v3 API is unavailable' });
  }
}
