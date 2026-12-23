/**
 * @jest-environment node
 */
import type { NextApiRequest, NextApiResponse } from 'next';

import handler from '../pages/api/v3/[...path]';

function mockRes() {
  const res = {
    statusCode: 0,
    headers: {} as Record<string, string>,
    body: undefined as unknown,
    status(code: number) {
      res.statusCode = code;
      return res;
    },
    setHeader(key: string, value: string) {
      res.headers[key] = value;
      return res;
    },
    json(payload: unknown) {
      res.body = payload;
      return res;
    },
    send(payload: unknown) {
      res.body = payload;
      return res;
    },
  };
  return res as unknown as NextApiResponse & {
    statusCode: number;
    headers: Record<string, string>;
    body: unknown;
  };
}

describe('/api/v3/[...path] proxy auth forwarding', () => {
  const originalEnv = process.env.AGENTWATCH_API_KEY;
  const originalFetch = global.fetch;

  beforeEach(() => {
    process.env.AGENTWATCH_API_KEY = 'OPERATOR-KEY-CANARY';
    global.fetch = jest.fn().mockResolvedValue({
      status: 200,
      headers: { get: () => 'application/json' },
      text: async () => '{"ok":true}',
    }) as unknown as typeof fetch;
  });

  afterEach(() => {
    if (originalEnv === undefined) delete process.env.AGENTWATCH_API_KEY;
    else process.env.AGENTWATCH_API_KEY = originalEnv;
    global.fetch = originalFetch;
    jest.restoreAllMocks();
  });

  test('does not attach AGENTWATCH_API_KEY to unauthenticated requests', async () => {
    const req = {
      method: 'POST',
      query: { path: ['evidence', 'erase'] },
      headers: {},
      body: { subject: 'victim', reason: 'test' },
      url: '/api/v3/evidence/erase',
    } as unknown as NextApiRequest;
    const res = mockRes();

    await handler(req, res);

    expect(res.statusCode).toBe(200);
    const [, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect(init.headers['x-api-key']).toBeUndefined();
    expect(init.headers['authorization']).toBeUndefined();
    expect(init.headers['x-tenant-id']).toBeUndefined();
  });

  test('forwards caller credentials unchanged without overriding x-api-key', async () => {
    const req = {
      method: 'GET',
      query: { path: ['runs'] },
      headers: {
        'x-api-key': 'caller-key',
        authorization: 'Bearer caller-token',
        'x-tenant-id': 'tenant-a',
      },
      url: '/api/v3/runs',
    } as unknown as NextApiRequest;
    const res = mockRes();

    await handler(req, res);

    expect(res.statusCode).toBe(200);
    const [, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect(init.headers['x-api-key']).toBe('caller-key');
    expect(init.headers['authorization']).toBe('Bearer caller-token');
    expect(init.headers['x-tenant-id']).toBe('tenant-a');
  });

  test('rejects path traversal segments', async () => {
    const req = {
      method: 'GET',
      query: { path: ['..', 'admin'] },
      headers: {},
      url: '/api/v3/../admin',
    } as unknown as NextApiRequest;
    const res = mockRes();

    await handler(req, res);

    expect(res.statusCode).toBe(400);
    expect(global.fetch).not.toHaveBeenCalled();
  });
});
