import '@testing-library/jest-dom';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import { axe, toHaveNoViolations } from 'jest-axe';
import type { ReactNode } from 'react';

import { Chrome } from '../components/security/SecurityShell';
import { setKey } from '../lib/protect/client';
import {
  buildControlWsUrl,
  isControlStreamEvent,
  useControlStream,
} from '../lib/protect/useControlStream';

expect.extend(toHaveNoViolations);

jest.mock('next/router', () => ({
  useRouter: () => ({
    pathname: '/security/decisions',
    query: {},
    push: jest.fn(),
    replace: jest.fn(),
  }),
}));

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  url: string;
  closed = false;
  closeCode?: number;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  emitOpen() {
    this.onopen?.(new Event('open'));
  }

  emitMessage(data: unknown) {
    const raw = typeof data === 'string' ? data : JSON.stringify(data);
    this.onmessage?.({ data: raw } as MessageEvent);
  }

  emitClose(code: number) {
    this.closed = true;
    this.onclose?.({ code } as CloseEvent);
  }

  close(code?: number) {
    this.closed = true;
    this.closeCode = code;
  }
}

function StreamHarness() {
  useControlStream();
  return <div data-testid="harness">ok</div>;
}

const wrap = (
  ui: ReactNode,
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) => ({
  ...render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>),
  qc,
});

const originalWebSocket = globalThis.WebSocket;
const originalWsUrl = process.env.NEXT_PUBLIC_WS_URL;
const originalMaxAttempts = process.env.NEXT_PUBLIC_WS_MAX_ATTEMPTS;

beforeEach(() => {
  MockWebSocket.instances = [];
  (globalThis as unknown as { WebSocket: typeof MockWebSocket }).WebSocket = MockWebSocket;
  delete process.env.NEXT_PUBLIC_WS_URL;
  delete process.env.NEXT_PUBLIC_WS_MAX_ATTEMPTS;
  window.sessionStorage.clear();
});

afterEach(() => {
  jest.useRealTimers();
  (globalThis as unknown as { WebSocket: typeof WebSocket }).WebSocket = originalWebSocket;
  if (originalWsUrl === undefined) delete process.env.NEXT_PUBLIC_WS_URL;
  else process.env.NEXT_PUBLIC_WS_URL = originalWsUrl;
  if (originalMaxAttempts === undefined) delete process.env.NEXT_PUBLIC_WS_MAX_ATTEMPTS;
  else process.env.NEXT_PUBLIC_WS_MAX_ATTEMPTS = originalMaxAttempts;
});

// ── 1. URL construction ────────────────────────────────────────────────────────────

describe('buildControlWsUrl', () => {
  it('builds same-origin ws:// for http and wss:// for https', () => {
    expect(
      buildControlWsUrl('key-1', undefined, { protocol: 'http:', host: '127.0.0.1:8000' }),
    ).toBe('ws://127.0.0.1:8000/ws/events?api_key=key-1');
    expect(
      buildControlWsUrl('key-1', undefined, { protocol: 'https:', host: 'app.panoptis.dev' }),
    ).toBe('wss://app.panoptis.dev/ws/events?api_key=key-1');
  });

  it('respects explicit NEXT_PUBLIC_WS_URL path and converts http(s) schemes', () => {
    expect(buildControlWsUrl('key-1', 'wss://ws.example.com/custom/stream')).toBe(
      'wss://ws.example.com/custom/stream?api_key=key-1',
    );
    expect(buildControlWsUrl('key-1', 'https://ws.example.com/v2/events')).toBe(
      'wss://ws.example.com/v2/events?api_key=key-1',
    );
    expect(buildControlWsUrl('key-1', 'http://localhost:8000')).toBe(
      'ws://localhost:8000/ws/events?api_key=key-1',
    );
  });

  it('encodes special characters in api_key and rejects blank keys or bad schemes', () => {
    expect(
      buildControlWsUrl('k+a/b=c&d', undefined, { protocol: 'http:', host: 'localhost:8000' }),
    ).toBe('ws://localhost:8000/ws/events?api_key=k%2Ba%2Fb%3Dc%26d');
    expect(buildControlWsUrl('   ')).toBeNull();
    expect(buildControlWsUrl('key-1', 'ftp://example.com')).toBeNull();
  });
});

// ── 2. Event validation ────────────────────────────────────────────────────────────

describe('isControlStreamEvent', () => {
  it('accepts valid global and scoped control events', () => {
    expect(
      isControlStreamEvent({
        event_type: 'control.tripped',
        scope: 'global',
        action: 'trip',
        tenant_id: null,
      }),
    ).toBe(true);
    expect(
      isControlStreamEvent({
        event_type: 'control.reset',
        scope: 'global',
        action: 'reset',
        tenant_id: null,
      }),
    ).toBe(true);
    expect(
      isControlStreamEvent({
        event_type: 'control.sentinel_changed',
        scope: 'global',
        tenant_id: null,
      }),
    ).toBe(true);
    expect(
      isControlStreamEvent({
        event_type: 'control.suspended',
        scope: 'agent',
        action: 'suspend',
        tenant_id: 'acme',
        target: 'coder',
      }),
    ).toBe(true);
    expect(
      isControlStreamEvent({
        event_type: 'control.resumed',
        scope: 'session',
        action: 'resume',
        tenant_id: 'acme',
        target: 'sess-1',
      }),
    ).toBe(true);
  });

  it('rejects ordinary AgentEvents, malformed shapes, and invalid scope/action/tenant combos', () => {
    expect(isControlStreamEvent(null)).toBe(false);
    expect(isControlStreamEvent([])).toBe(false);
    expect(isControlStreamEvent('control.tripped')).toBe(false);
    expect(
      isControlStreamEvent({ event_type: 'session.start', session_id: 's1', agent_id: 'a1' }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.tripped',
        scope: 'agent',
        action: 'trip',
        tenant_id: 'acme',
        target: 'coder',
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.tripped',
        scope: 'global',
        action: 'reset',
        tenant_id: null,
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.tripped',
        scope: 'global',
        tenant_id: 'acme',
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.suspended',
        scope: 'agent',
        tenant_id: '',
        target: 'coder',
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.suspended',
        scope: 'session',
        action: 'suspend',
        tenant_id: 'acme',
        target: '   ',
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.suspended',
        scope: 'session',
        action: 'resume',
        tenant_id: 'acme',
        target: 'sess-1',
      }),
    ).toBe(false);
    // Missing action rejected for trip/reset/suspend/resume
    expect(
      isControlStreamEvent({
        event_type: 'control.tripped',
        scope: 'global',
        tenant_id: null,
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.reset',
        scope: 'global',
        tenant_id: null,
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.suspended',
        scope: 'agent',
        tenant_id: 'acme',
        target: 'coder',
      }),
    ).toBe(false);
    expect(
      isControlStreamEvent({
        event_type: 'control.resumed',
        scope: 'session',
        tenant_id: 'acme',
        target: 'sess-1',
      }),
    ).toBe(false);
  });
});

// ── 3 & 4. Lifecycle and Reconnection ──────────────────────────────────────────────

describe('useControlStream lifecycle and reconnection', () => {
  it('does not connect without an API key, connects when key is set, and cleans up on unmount', () => {
    const { unmount } = wrap(<StreamHarness />);
    expect(MockWebSocket.instances).toHaveLength(0);

    act(() => {
      setKey('key-acme');
    });
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(MockWebSocket.instances[0].url).toContain('/ws/events?api_key=key-acme');

    const first = MockWebSocket.instances[0];
    unmount();
    expect(first.closed).toBe(true);
    expect(first.closeCode).toBe(1000);
  });

  it('closes the old socket and opens one new connection when API key changes', () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    wrap(<StreamHarness />);
    expect(MockWebSocket.instances).toHaveLength(1);
    const oldSocket = MockWebSocket.instances[0];

    act(() => {
      setKey('key-globex');
    });
    expect(oldSocket.closed).toBe(true);
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(MockWebSocket.instances[1].url).toContain('api_key=key-globex');

    // Sign-out closes socket and does not open another
    act(() => {
      setKey(null);
    });
    expect(MockWebSocket.instances[1].closed).toBe(true);
    expect(MockWebSocket.instances).toHaveLength(2);
  });

  it('reconnects with exponential backoff up to max attempts and stops on cleanup', () => {
    jest.useFakeTimers();
    process.env.NEXT_PUBLIC_WS_MAX_ATTEMPTS = '2';
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');

    const { unmount } = wrap(<StreamHarness />);
    expect(MockWebSocket.instances).toHaveLength(1);

    // First transient close -> 1000ms backoff
    act(() => {
      MockWebSocket.instances[0].emitClose(1006);
    });
    act(() => {
      jest.advanceTimersByTime(999);
    });
    expect(MockWebSocket.instances).toHaveLength(1);
    act(() => {
      jest.advanceTimersByTime(1);
    });
    expect(MockWebSocket.instances).toHaveLength(2);

    // Second transient close -> 2000ms backoff
    act(() => {
      MockWebSocket.instances[1].emitClose(1006);
    });
    act(() => {
      jest.advanceTimersByTime(2000);
    });
    expect(MockWebSocket.instances).toHaveLength(3);

    // Third close hits maxAttempts=2 -> stops reconnecting
    act(() => {
      MockWebSocket.instances[2].emitClose(1006);
    });
    act(() => {
      jest.advanceTimersByTime(60_000);
    });
    expect(MockWebSocket.instances).toHaveLength(3);

    unmount();
  });

  it.each([4001, 4003, 4500])('stops reconnecting immediately on close code %i', (code) => {
    jest.useFakeTimers();
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');

    wrap(<StreamHarness />);
    expect(MockWebSocket.instances).toHaveLength(1);

    act(() => {
      MockWebSocket.instances[0].emitClose(code);
    });
    act(() => {
      jest.advanceTimersByTime(60_000);
    });
    expect(MockWebSocket.instances).toHaveLength(1);
  });
});

// ── 5. Cache Invalidation ──────────────────────────────────────────────────────────

describe('useControlStream query cache invalidation', () => {
  it('invalidates expected keys for global and scoped events without direct cache writes', () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = jest.spyOn(qc, 'invalidateQueries');
    const setDataSpy = jest.spyOn(qc, 'setQueryData');

    wrap(<StreamHarness />, qc);
    const ws = MockWebSocket.instances[0];
    ws.emitOpen();

    // Malformed JSON & ordinary AgentEvent are ignored
    ws.emitMessage('{not json');
    ws.emitMessage({ event_type: 'tool.call', session_id: 's1', agent_id: 'coder' });
    expect(invalidateSpy).not.toHaveBeenCalled();

    // Global event invalidates status, control, agents, decisions
    ws.emitMessage({
      event_type: 'control.tripped',
      scope: 'global',
      action: 'trip',
      tenant_id: null,
      reason: 'drill',
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'status'] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'control'] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'agents'] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'decisions'] });
    expect(setDataSpy).not.toHaveBeenCalled();

    invalidateSpy.mockClear();

    // Scoped event invalidates status, control, agents (not decisions)
    ws.emitMessage({
      event_type: 'control.suspended',
      scope: 'agent',
      action: 'suspend',
      tenant_id: 'acme',
      target: 'coder',
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'status'] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'control'] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['protect', 'agents'] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ['protect', 'decisions'] });
    expect(setDataSpy).not.toHaveBeenCalled();
  });
});

// ── 6. Shared Emergency Banner ─────────────────────────────────────────────────────

describe('Chrome global emergency banner', () => {
  function mockStatus(body: Record<string, unknown>) {
    global.fetch = jest.fn(async () => ({
      ok: true,
      status: 200,
      statusText: 'OK',
      text: async () =>
        JSON.stringify({
          tenant_id: 'acme',
          recent_decisions: 1,
          verdicts: { allow: 1 },
          last_decision_at: null,
          killed: false,
          kill_reason: null,
          kill_actor: null,
          killed_at: null,
          local_killed: false,
          sentinel_active: false,
          suspended_agents: 0,
          suspended_sessions: 0,
          policy: { configured: false, digest: null },
          evidence: { head: null, segments: 0 },
          ...body,
        }),
    })) as unknown as typeof fetch;
  }

  it('displays global emergency stop banner with actor, reason, and Manage controls link', async () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    mockStatus({
      killed: true,
      kill_actor: 'operator:alice',
      kill_reason: 'incident 42',
      local_killed: true,
      sentinel_active: true,
    });

    const { container } = wrap(
      <Chrome title="Decisions">
        <p>body</p>
      </Chrome>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      'EMERGENCY STOP ACTIVE — every protected tool call is blocked.',
    );
    expect(alert).toHaveTextContent('Tripped by operator:alice.');
    expect(alert).toHaveTextContent('Reason: incident 42');
    const link = screen.getByRole('link', { name: 'Manage controls' });
    expect(link).toHaveAttribute('href', '/security/controls');
    expect(await axe(container)).toHaveNoViolations();
  });

  it('displays local sentinel banner when only API-host sentinel is active', async () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    mockStatus({
      killed: false,
      local_killed: true,
      sentinel_active: true,
      kill_reason: null,
      kill_actor: null,
    });

    const { container } = wrap(
      <Chrome title="Timeline">
        <p>body</p>
      </Chrome>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      'API HOST SENTINEL ACTIVE — protected tool calls on this host are blocked.',
    );
    expect(screen.getByRole('link', { name: 'Manage controls' })).toHaveAttribute(
      'href',
      '/security/controls',
    );
    expect(await axe(container)).toHaveNoViolations();
  });

  it('does not show emergency banner when telemetry fields are missing/null', async () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    mockStatus({
      killed: null,
      local_killed: null,
      sentinel_active: null,
    });

    wrap(
      <Chrome title="Decisions">
        <p>body</p>
      </Chrome>,
    );

    await waitFor(() => expect(screen.getByText(/tenant acme/)).toBeInTheDocument());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('surfaces the global banner immediately when a WebSocket control.tripped event arrives', async () => {
    window.sessionStorage.setItem('agentwatch.apiKey', 'key-acme');
    let killed = false;
    global.fetch = jest.fn(async () => ({
      ok: true,
      status: 200,
      statusText: 'OK',
      text: async () =>
        JSON.stringify({
          tenant_id: 'acme',
          recent_decisions: 1,
          verdicts: { allow: 1 },
          last_decision_at: null,
          killed,
          kill_reason: killed ? 'ws push stop' : null,
          kill_actor: killed ? 'operator:admin' : null,
          killed_at: killed ? '2026-12-20T10:00:00+00:00' : null,
          local_killed: killed,
          sentinel_active: killed,
          suspended_agents: 0,
          suspended_sessions: 0,
          policy: { configured: false, digest: null },
          evidence: { head: null, segments: 0 },
        }),
    })) as unknown as typeof fetch;

    wrap(
      <Chrome title="Decisions">
        <p>body</p>
      </Chrome>,
    );

    await waitFor(() => expect(screen.getByText(/tenant acme/)).toBeInTheDocument());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    killed = true;
    act(() => {
      MockWebSocket.instances[0].emitMessage({
        event_type: 'control.tripped',
        scope: 'global',
        action: 'trip',
        tenant_id: null,
        actor: 'operator:admin',
        reason: 'ws push stop',
      });
    });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('EMERGENCY STOP ACTIVE');
    expect(alert).toHaveTextContent('Tripped by operator:admin.');
    expect(alert).toHaveTextContent('Reason: ws push stop');
  });
});
