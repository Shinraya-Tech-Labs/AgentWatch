/**
 * Real-time emergency control WebSocket stream (/ws/events).
 *
 * Subscribes only while the user holds an API key in the current tab, validates incoming
 * control envelopes strictly, and triggers targeted TanStack Query invalidation rather than
 * writing WebSocket payloads directly into the cache.
 *
 * Existing 5-second REST polling remains intact as the fallback when disconnected.
 */
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

import {
  nextLiveFeedStatus,
  parseMaxReconnectAttempts,
  wsBackoffDelayMs,
  type LiveFeedStatus,
} from '../wsReconnect';
import { useApiKey } from './client';
import type { ControlStreamEvent, ControlStreamEventType } from './types';

const DEFAULT_WS_PATH = '/ws/events';

const GLOBAL_CONTROL_TYPES = new Set<ControlStreamEventType>([
  'control.tripped',
  'control.reset',
  'control.sentinel_changed',
]);

const SCOPED_CONTROL_TYPES = new Set<ControlStreamEventType>([
  'control.suspended',
  'control.resumed',
]);

const EXPECTED_ACTION: Partial<Record<ControlStreamEventType, string>> = {
  'control.tripped': 'trip',
  'control.reset': 'reset',
  'control.suspended': 'suspend',
  'control.resumed': 'resume',
};

/** Close codes where reconnecting would only repeat an auth or server-config failure. */
export const NO_RECONNECT_CLOSE_CODES = new Set([4001, 4003, 4500]);

/**
 * Build the authenticated WebSocket URL for `/ws/events`.
 *
 * The returned URL contains the caller's API key as a query parameter (browser WebSockets
 * cannot attach custom headers) and must never be logged or persisted.
 */
export function buildControlWsUrl(
  apiKey: string,
  configuredUrl: string | undefined = process.env.NEXT_PUBLIC_WS_URL,
  loc?: Pick<Location, 'protocol' | 'host'>,
): string | null {
  const trimmedKey = apiKey.trim();
  if (!trimmedKey) return null;

  let url: URL;
  const rawEnv = configuredUrl?.trim();
  if (rawEnv) {
    try {
      url = new URL(rawEnv);
    } catch {
      return null;
    }
    if (url.protocol === 'http:') url.protocol = 'ws:';
    else if (url.protocol === 'https:') url.protocol = 'wss:';
    else if (url.protocol !== 'ws:' && url.protocol !== 'wss:') return null;

    if (!url.pathname || url.pathname === '/') {
      url.pathname = DEFAULT_WS_PATH;
    }
  } else {
    const targetLoc = loc ?? (typeof window !== 'undefined' ? window.location : undefined);
    if (!targetLoc?.host) return null;
    const protocol = targetLoc.protocol === 'https:' ? 'wss:' : 'ws:';
    try {
      url = new URL(`${protocol}//${targetLoc.host}${DEFAULT_WS_PATH}`);
    } catch {
      return null;
    }
  }

  url.searchParams.set('api_key', trimmedKey);
  return url.toString();
}

/**
 * Strictly validate an incoming `/ws/events` JSON payload as a control-event envelope.
 * Rejects ordinary AgentEvents, malformed shapes, and invalid scope/action/tenant combos.
 */
export function isControlStreamEvent(raw: unknown): raw is ControlStreamEvent {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return false;
  const o = raw as Record<string, unknown>;
  const eventType = o.event_type;
  const scope = o.scope;
  if (typeof eventType !== 'string' || typeof scope !== 'string') return false;

  const expectedAction = EXPECTED_ACTION[eventType as ControlStreamEventType];
  if (expectedAction !== undefined && o.action !== expectedAction) {
    return false;
  }

  if (GLOBAL_CONTROL_TYPES.has(eventType as ControlStreamEventType)) {
    if (scope !== 'global') return false;
    if (o.tenant_id !== undefined && o.tenant_id !== null) return false;
    return true;
  }

  if (SCOPED_CONTROL_TYPES.has(eventType as ControlStreamEventType)) {
    if (scope !== 'agent' && scope !== 'session') return false;
    if (typeof o.tenant_id !== 'string' || !o.tenant_id.trim()) return false;
    if (typeof o.target !== 'string' || !o.target.trim()) return false;
    return true;
  }

  return false;
}

function invalidateForControlEvent(qc: QueryClient, event: ControlStreamEvent): void {
  void qc.invalidateQueries({ queryKey: ['protect', 'status'] });
  void qc.invalidateQueries({ queryKey: ['protect', 'control'] });
  void qc.invalidateQueries({ queryKey: ['protect', 'agents'] });
  if (event.scope === 'global') {
    void qc.invalidateQueries({ queryKey: ['protect', 'decisions'] });
  }
}

/**
 * Maintain a single authenticated WebSocket connection for real-time control updates.
 * Mount once inside `Chrome` so both Security and v3 views share the same stream.
 */
export function useControlStream(): void {
  const [key] = useApiKey();
  const qc = useQueryClient();

  useEffect(() => {
    if (!key || typeof window === 'undefined' || typeof WebSocket === 'undefined') {
      return;
    }

    let disposed = false;
    let attempt = 0;
    let status: LiveFeedStatus = 'connecting';
    let activeSocket: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    const maxAttempts = parseMaxReconnectAttempts();

    const clearRetry = () => {
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const scheduleReconnect = () => {
      if (disposed) return;
      if (attempt >= maxAttempts) {
        status = nextLiveFeedStatus(status, 'max_attempts');
        return;
      }
      status = nextLiveFeedStatus(status, 'close');
      const delay = wsBackoffDelayMs(attempt);
      attempt += 1;
      clearRetry();
      retryTimer = setTimeout(() => {
        retryTimer = null;
        connect();
      }, delay);
    };

    const connect = () => {
      if (disposed) return;
      const url = buildControlWsUrl(key);
      if (!url) return;

      let ws: WebSocket;
      try {
        ws = new WebSocket(url);
      } catch {
        scheduleReconnect();
        return;
      }
      activeSocket = ws;

      ws.onopen = () => {
        if (disposed || ws !== activeSocket) return;
        attempt = 0;
        status = nextLiveFeedStatus(status, 'open');
      };

      ws.onmessage = (ev: MessageEvent) => {
        if (disposed || ws !== activeSocket) return;
        if (typeof ev.data !== 'string') return;
        let parsed: unknown;
        try {
          parsed = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (!isControlStreamEvent(parsed)) return;
        invalidateForControlEvent(qc, parsed);
      };

      ws.onclose = (ev: CloseEvent) => {
        if (disposed || ws !== activeSocket) return;
        activeSocket = null;
        if (NO_RECONNECT_CLOSE_CODES.has(ev.code)) {
          status = nextLiveFeedStatus(status, 'max_attempts');
          return;
        }
        scheduleReconnect();
      };

      ws.onerror = () => {
        // Error details are intentionally not logged to avoid exposing the authenticated URL.
      };
    };

    connect();

    return () => {
      disposed = true;
      clearRetry();
      const ws = activeSocket;
      activeSocket = null;
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onclose = null;
        ws.onerror = null;
        try {
          ws.close(1000, 'cleanup');
        } catch {
          /* ignore close errors on already-closed sockets */
        }
      }
    };
  }, [key, qc]);
}
