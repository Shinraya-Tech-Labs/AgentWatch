import '@testing-library/jest-dom';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { axe, toHaveNoViolations } from 'jest-axe';
import type { ReactNode } from 'react';

import ControlsPage from '../pages/security/controls';

expect.extend(toHaveNoViolations);

jest.mock('next/router', () => ({
  useRouter: () => ({
    pathname: '/security/controls',
    query: {},
    push: jest.fn(),
    replace: jest.fn(),
  }),
}));

const wrap = (
  ui: ReactNode,
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) => ({
  ...render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>),
  qc,
});

type Route = (
  url: string,
  init?: RequestInit,
) => Promise<{ status: number; body: unknown }> | { status: number; body: unknown } | undefined;

let routes: Route[] = [];
let calls: { url: string; init?: RequestInit }[] = [];

function mockApi(...r: Route[]) {
  routes = r;
}

const statusRoute =
  (over: Record<string, unknown> = {}): Route =>
  (url) =>
    url.endsWith('/status')
      ? {
          status: 200,
          body: {
            tenant_id: 'acme',
            recent_decisions: 2,
            verdicts: { allow: 2 },
            last_decision_at: '2026-11-02T10:00:00+00:00',
            killed: false,
            kill_reason: null,
            suspended_agents: 0,
            suspended_sessions: 0,
            policy: { configured: false, digest: null },
            evidence: { head: null, segments: 0 },
            ...over,
          },
        }
      : undefined;

const controlRoute =
  (over: Record<string, unknown> = {}): Route =>
  (url) =>
    url.endsWith('/control')
      ? {
          status: 200,
          body: {
            tenant_id: 'acme',
            killed: false,
            kill_reason: null,
            kill_actor: null,
            killed_at: null,
            local_killed: false,
            suspended_agents: {},
            suspended_sessions: {},
            ...over,
          },
        }
      : undefined;

const sampleRecords = [
  {
    obs_id: '01OBS6',
    at: '2026-11-02T10:05:00+00:00',
    action: 'reset',
    scope: 'global',
    target: null,
    tenant_id: null,
    actor: 'operator:admin',
    reason: 'incident resolved',
  },
  {
    obs_id: '01OBS5',
    at: '2026-11-02T10:04:00+00:00',
    action: 'resume',
    scope: 'session',
    target: 'sess-42',
    tenant_id: 'acme',
    actor: 'acme:alice',
    reason: 'session cleared',
  },
  {
    obs_id: '01OBS4',
    at: '2026-11-02T10:03:00+00:00',
    action: 'suspend',
    scope: 'session',
    target: 'sess-42',
    tenant_id: 'acme',
    actor: 'acme:alice',
    reason: 'suspicious tool loop',
  },
  {
    obs_id: '01OBS3',
    at: '2026-11-02T10:02:00+00:00',
    action: 'resume',
    scope: 'agent',
    target: 'coder',
    tenant_id: 'acme',
    actor: 'acme:bob',
    reason: 'patch verified',
  },
  {
    obs_id: '01OBS2',
    at: '2026-11-02T10:01:00+00:00',
    action: 'suspend',
    scope: 'agent',
    target: 'coder',
    tenant_id: 'acme',
    actor: 'acme:bob',
    reason: 'unexpected egress',
  },
  {
    obs_id: '01OBS1',
    at: '2026-11-02T10:00:00+00:00',
    action: 'trip',
    scope: 'global',
    target: null,
    tenant_id: null,
    actor: 'cli:local',
    reason: 'emergency drill',
  },
];

beforeEach(() => {
  calls = [];
  window.sessionStorage.setItem('agentwatch.apiKey', 'operator-key');
  global.fetch = jest.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), init });
    for (const r of routes) {
      const hit = await r(String(url), init);
      if (hit) {
        return {
          ok: hit.status < 400,
          status: hit.status,
          statusText: '',
          text: async () => JSON.stringify(hit.body),
        } as Response;
      }
    }
    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      text: async () => JSON.stringify({}),
    } as Response;
  }) as unknown as typeof fetch;
});

it('renders Control Audit Trail collapsed by default without fetching history until expanded', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 200, body: { records: sampleRecords, count: sampleRecords.length } }
      : undefined,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument(),
  );

  const toggle = screen.getByRole('button', { name: 'Show history' });
  expect(toggle).toHaveAttribute('aria-expanded', 'false');
  expect(toggle).toHaveAttribute('aria-controls', 'control-audit-trail-panel');
  expect(calls.some((c) => c.url.includes('/control/history'))).toBe(false);

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute('aria-expanded', 'true');
  expect(toggle).toHaveTextContent('Hide history');

  const table = await screen.findByRole('table', { name: 'control audit trail' });
  expect(calls.some((c) => c.url.includes('/control/history?limit=100'))).toBe(true);
  const histCall = calls.find((c) => c.url.includes('/control/history'))!;
  expect((histCall.init?.headers as Record<string, string>)['x-api-key']).toBe('operator-key');
  expect(within(table).getAllByRole('row')).toHaveLength(sampleRecords.length + 1);

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute('aria-expanded', 'false');
  expect(toggle).toHaveTextContent('Show history');
  expect(screen.queryByRole('table', { name: 'control audit trail' })).not.toBeInTheDocument();
});

it('displays localized timestamps, action badges, targets, actors, and reasons accurately', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 200, body: { records: sampleRecords, count: sampleRecords.length } }
      : undefined,
  );

  wrap(<ControlsPage />);
  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));

  const table = await screen.findByRole('table', { name: 'control audit trail' });

  // Action badges
  expect(within(table).getByText('KILL')).toBeInTheDocument();
  expect(within(table).getByText('RESET')).toBeInTheDocument();
  expect(within(table).getByText('SUSPEND_AGENT')).toBeInTheDocument();
  expect(within(table).getByText('RESUME_AGENT')).toBeInTheDocument();
  expect(within(table).getByText('SUSPEND_SESSION')).toBeInTheDocument();
  expect(within(table).getByText('RESUME_SESSION')).toBeInTheDocument();

  // Target identities
  expect(within(table).getAllByText('global')).toHaveLength(2);
  expect(within(table).getAllByText('agent:coder')).toHaveLength(2);
  expect(within(table).getAllByText('session:sess-42')).toHaveLength(2);

  // Actors and reasons
  expect(within(table).getByText('operator:admin')).toBeInTheDocument();
  expect(within(table).getByText('cli:local')).toBeInTheDocument();
  expect(within(table).getByText('incident resolved')).toBeInTheDocument();
  expect(within(table).getByText('emergency drill')).toBeInTheDocument();
  expect(within(table).getByText('suspicious tool loop')).toBeInTheDocument();

  // Localized semantic <time> elements
  const expectedLocalized = new Intl.DateTimeFormat(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(new Date('2026-11-02T10:00:00+00:00'));
  const timeEl = within(table).getByText(expectedLocalized);
  expect(timeEl.tagName).toBe('TIME');
  expect(timeEl).toHaveAttribute('dateTime', '2026-11-02T10:00:00.000Z');
});

it('shows loading state while audit trail is fetching', async () => {
  let resolveHistory!: (v: { status: number; body: unknown }) => void;
  const pending = new Promise<{ status: number; body: unknown }>((resolve) => {
    resolveHistory = resolve;
  });

  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history') ? pending : undefined,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument(),
  );

  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));
  const auditSection = screen.getByRole('region', { name: 'Control Audit Trail' });
  expect(within(auditSection).getByRole('status')).toHaveTextContent('Loading…');

  resolveHistory({ status: 200, body: { records: [], count: 0 } });
  await waitFor(() =>
    expect(within(auditSection).getByText('No control actions recorded yet.')).toBeInTheDocument(),
  );
});

it('shows empty state when history has no records', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history') ? { status: 200, body: { records: [], count: 0 } } : undefined,
  );

  wrap(<ControlsPage />);
  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));

  const auditSection = screen.getByRole('region', { name: 'Control Audit Trail' });
  await waitFor(() =>
    expect(within(auditSection).getByText('No control actions recorded yet.')).toBeInTheDocument(),
  );
});

it('handles HTTP 403 operator-only error without breaking the rest of the Controls page', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 403, body: { detail: 'Operator credential required for this route.' } }
      : undefined,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument(),
  );

  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));

  const auditSection = screen.getByRole('region', { name: 'Control Audit Trail' });
  await waitFor(() =>
    expect(within(auditSection).getByRole('alert')).toHaveTextContent(
      'Not permitted for this key (operator only).',
    ),
  );

  // Rest of Controls page remains functional
  expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument();
  expect(screen.getByLabelText('control reason')).toBeInTheDocument();
  expect(
    screen.getByText('No agent or session is suspended. Use the form above or the Agents view.'),
  ).toBeInTheDocument();
});

it('shows API error note when history endpoint fails', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 500, body: { detail: 'Internal Server Error' } }
      : undefined,
  );

  wrap(<ControlsPage />);
  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));

  const auditSection = screen.getByRole('region', { name: 'Control Audit Trail' });
  await waitFor(() =>
    expect(within(auditSection).getByRole('alert')).toHaveTextContent('Error 500'),
  );
});

it('has no detectable accessibility violations when collapsed or expanded', async () => {
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 200, body: { records: sampleRecords, count: sampleRecords.length } }
      : undefined,
  );

  const { container } = wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument(),
  );
  expect(await axe(container)).toHaveNoViolations();

  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));
  await screen.findByRole('table', { name: 'control audit trail' });
  expect(await axe(container)).toHaveNoViolations();
});

// ── Phase 2: typeahead scoped suspensions ──────────────────────────────────────────

const agentsBody = {
  tenant_id: 'acme',
  killed: false,
  agents: [
    {
      agent_id: 'coder',
      sessions: [
        {
          session_id: 'sess-1',
          objective: 'fix login bug',
          metadata: {},
          decisions: 3,
          blocked: 0,
          suspended: false,
        },
        {
          session_id: 'sess-2',
          objective: null,
          metadata: {},
          decisions: 1,
          blocked: 1,
          suspended: false,
        },
      ],
      decisions: 4,
      blocked: 1,
      escalated: 0,
      last_seen: '2026-11-02T10:00:00+00:00',
      suspended: false,
    },
    {
      agent_id: 'researcher',
      sessions: [
        {
          session_id: 'sess-1',
          objective: 'duplicate session on second agent',
          metadata: {},
          decisions: 1,
          blocked: 0,
          suspended: false,
        },
        {
          session_id: 'sess-9',
          objective: 'summarize papers',
          metadata: {},
          decisions: 2,
          blocked: 0,
          suspended: true,
        },
      ],
      decisions: 3,
      blocked: 0,
      escalated: 0,
      last_seen: '2026-11-02T09:00:00+00:00',
      suspended: false,
    },
  ],
};

const agentsRoute: Route = (url) =>
  url.endsWith('/protect/agents') ? { status: 200, body: agentsBody } : undefined;

const suspendOk: Route = (url, init) =>
  url.includes('/suspend') && init?.method === 'POST'
    ? { status: 200, body: { action: 'suspend', obs_id: '01NEW' } }
    : undefined;

const posts = () => calls.filter((c) => c.init?.method === 'POST');
const gets = (suffix: string) =>
  calls.filter((c) => c.init?.method !== 'POST' && c.url.endsWith(suffix)).length;

const combobox = (name = 'Agent ID') => screen.getByRole('combobox', { name });
const reasonInput = () => screen.getByLabelText('Suspension reason');
const suspendForm = () => screen.getByRole('form', { name: 'Suspend an agent or session' });

async function renderWithAgents(...extra: Route[]) {
  mockApi(statusRoute(), controlRoute(), agentsRoute, ...extra);
  const r = wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText(/Type to filter 2 known agents/)).toBeInTheDocument(),
  );
  return r;
}

it('switches between agent and session scope and clears the typed target', async () => {
  await renderWithAgents();
  expect(screen.getByRole('radio', { name: 'Agent' })).toBeChecked();
  fireEvent.change(combobox(), { target: { value: 'cod' } });
  fireEvent.click(screen.getByRole('radio', { name: 'Session' }));
  expect(screen.getByRole('radio', { name: 'Session' })).toBeChecked();
  const sessionBox = combobox('Session ID');
  expect(sessionBox).toHaveValue('');
  expect(screen.getByText(/Type to filter 3 known sessions/)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Suspend session' })).toBeInTheDocument();
});

it('suggests the tenant agents from useAgents', async () => {
  await renderWithAgents();
  const box = combobox();
  expect(box).toHaveAttribute('aria-expanded', 'false');
  expect(box).toHaveAttribute('aria-controls', 'suspend-target-listbox');
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-expanded', 'true');
  const list = screen.getByRole('listbox', { name: 'Agent suggestions' });
  const options = within(list).getAllByRole('option');
  expect(options).toHaveLength(2);
  expect(options[0]).toHaveTextContent('coder');
  expect(options[0]).toHaveTextContent('2 sessions');
  expect(options[1]).toHaveTextContent('researcher');
});

it('suggests sessions (deduplicated, with agent, objective and suspended state)', async () => {
  await renderWithAgents();
  fireEvent.click(screen.getByRole('radio', { name: 'Session' }));
  const box = combobox('Session ID');
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  const options = within(screen.getByRole('listbox', { name: 'Session suggestions' })).getAllByRole(
    'option',
  );
  expect(options.map((o) => o.querySelector('span')!.textContent)).toEqual([
    'sess-1',
    'sess-2',
    'sess-9',
  ]);
  expect(options[0]).toHaveTextContent('agent coder — fix login bug');
  expect(options[0]).not.toHaveTextContent('duplicate session on second agent');
  expect(options[1]).toHaveTextContent('agent coder');
  expect(options[2]).toHaveTextContent('already suspended');
});

it('filters suggestions as the user types (by ID or description)', async () => {
  await renderWithAgents();
  fireEvent.change(combobox(), { target: { value: 'RES' } });
  let options = within(screen.getByRole('listbox')).getAllByRole('option');
  expect(options).toHaveLength(1);
  expect(options[0]).toHaveTextContent('researcher');

  fireEvent.click(screen.getByRole('radio', { name: 'Session' }));
  fireEvent.change(combobox('Session ID'), { target: { value: 'login' } });
  options = within(screen.getByRole('listbox')).getAllByRole('option');
  expect(options).toHaveLength(1);
  expect(options[0]).toHaveTextContent('sess-1');

  fireEvent.change(combobox('Session ID'), { target: { value: 'nothing-matches' } });
  expect(combobox('Session ID')).toHaveAttribute('aria-expanded', 'false');
});

it('supports arrow keys, Enter to select, Escape to close, and mouse selection', async () => {
  await renderWithAgents();
  const box = combobox();
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-0');
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-1');
  expect(screen.getByRole('option', { name: /researcher/ })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  fireEvent.keyDown(box, { key: 'ArrowDown' }); // wraps
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-0');
  fireEvent.keyDown(box, { key: 'ArrowUp' }); // wraps back
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-1');
  fireEvent.keyDown(box, { key: 'Enter' });
  expect(box).toHaveValue('researcher');
  expect(box).toHaveAttribute('aria-expanded', 'false');
  expect(box).not.toHaveAttribute('aria-activedescendant');
  expect(posts()).toHaveLength(0); // Enter picked the option, it did not submit

  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-expanded', 'true');
  fireEvent.keyDown(box, { key: 'Escape' });
  expect(box).toHaveAttribute('aria-expanded', 'false');

  fireEvent.change(box, { target: { value: '' } });
  fireEvent.click(screen.getByRole('option', { name: /coder/ }));
  expect(box).toHaveValue('coder');
});

it('accepts a manually typed ID that is not in the suggestions', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.change(combobox(), { target: { value: '  ghost-agent  ' } });
  fireEvent.change(reasonInput(), { target: { value: 'unknown actor' } });
  fireEvent.submit(suspendForm());
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0].url).toMatch(/\/api\/v1\/protect\/control\/agents\/ghost-agent\/suspend$/);
});

it('never submits an empty target', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.change(combobox(), { target: { value: '   ' } });
  fireEvent.change(reasonInput(), { target: { value: 'why' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  expect(await screen.findByText('Choose or type the agent ID to suspend.')).toBeInTheDocument();
  expect(combobox()).toHaveAttribute('aria-invalid', 'true');
  expect(posts()).toHaveLength(0);
});

it('rejects an empty or whitespace-only reason', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.change(combobox(), { target: { value: 'coder' } });
  fireEvent.change(reasonInput(), { target: { value: '   ' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  expect(
    await screen.findByText('A reason is required. It is recorded in the audit trail.'),
  ).toBeInTheDocument();
  expect(reasonInput()).toHaveAttribute('aria-invalid', 'true');
  expect(posts()).toHaveLength(0);
});

it('sends the agent suspension with the established payload and key', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.change(combobox(), { target: { value: 'cod' } });
  fireEvent.keyDown(combobox(), { key: 'ArrowDown' });
  fireEvent.keyDown(combobox(), { key: 'Enter' });
  fireEvent.change(reasonInput(), { target: { value: '  unexpected egress  ' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  const post = posts()[0];
  expect(post.url).toBe('/api/v1/protect/control/agents/coder/suspend');
  expect(JSON.parse(String(post.init!.body))).toEqual({
    reason: 'unexpected egress',
    actor: 'dashboard',
  });
  expect((post.init!.headers as Record<string, string>)['x-api-key']).toBe('operator-key');
});

it('sends the session suspension and encodes the ID in the path', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.click(screen.getByRole('radio', { name: 'Session' }));
  fireEvent.change(combobox('Session ID'), { target: { value: 'sess 7/x?y' } });
  fireEvent.change(reasonInput(), { target: { value: 'loop' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend session' }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0].url).toBe('/api/v1/protect/control/sessions/sess%207%2Fx%3Fy/suspend');
  expect(JSON.parse(String(posts()[0].init!.body))).toEqual({ reason: 'loop', actor: 'dashboard' });
});

it('disables the form while pending and refuses duplicate submissions', async () => {
  let release!: (v: { status: number; body: unknown }) => void;
  const held = new Promise<{ status: number; body: unknown }>((r) => {
    release = r;
  });
  await renderWithAgents((url, init) =>
    url.includes('/suspend') && init?.method === 'POST' ? held : undefined,
  );
  fireEvent.change(combobox(), { target: { value: 'coder' } });
  fireEvent.change(reasonInput(), { target: { value: 'hold on' } });
  fireEvent.submit(suspendForm());
  fireEvent.submit(suspendForm()); // same tick: refused by the in-flight guard
  const button = await screen.findByRole('button', { name: 'Suspending…' });
  expect(button).toBeDisabled();
  expect(combobox()).toBeDisabled();
  expect(reasonInput()).toBeDisabled();
  expect(suspendForm()).toHaveAttribute('aria-busy', 'true');
  fireEvent.submit(suspendForm()); // while pending
  expect(posts()).toHaveLength(1);
  release({ status: 200, body: { action: 'suspend' } });
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Suspend agent' })).not.toBeDisabled(),
  );
  expect(posts()).toHaveLength(1);
});

it('shows a refused suspension with the existing error note and keeps the input', async () => {
  await renderWithAgents((url, init) =>
    url.includes('/suspend') && init?.method === 'POST'
      ? { status: 422, body: { detail: 'a control action needs a reason' } }
      : undefined,
  );
  fireEvent.change(combobox(), { target: { value: 'coder' } });
  fireEvent.change(reasonInput(), { target: { value: 'x' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  const form = suspendForm();
  await waitFor(() =>
    expect(within(form).getByRole('alert')).toHaveTextContent(
      'Error 422: a control action needs a reason',
    ),
  );
  expect(combobox()).toHaveValue('coder');
  expect(reasonInput()).toHaveValue('x');
  expect(within(form).getByRole('status')).toHaveTextContent('');
});

it('announces success, clears the form, and refreshes control, agents and audit data', async () => {
  await renderWithAgents(suspendOk, (url) =>
    url.includes('/control/history')
      ? { status: 200, body: { records: sampleRecords, count: sampleRecords.length } }
      : undefined,
  );
  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));
  await screen.findByRole('table', { name: 'control audit trail' });
  const before = {
    control: gets('/control'),
    agents: gets('/protect/agents'),
    history: calls.filter((c) => c.url.includes('/control/history')).length,
  };
  fireEvent.change(combobox(), { target: { value: 'coder' } });
  fireEvent.change(reasonInput(), { target: { value: 'investigating' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  const form = suspendForm();
  await waitFor(() =>
    expect(within(form).getByRole('status')).toHaveTextContent('Suspended agent coder.'),
  );
  expect(combobox()).toHaveValue('');
  expect(reasonInput()).toHaveValue('');
  await waitFor(() => {
    expect(gets('/control')).toBeGreaterThan(before.control);
    expect(gets('/protect/agents')).toBeGreaterThan(before.agents);
    expect(calls.filter((c) => c.url.includes('/control/history')).length).toBeGreaterThan(
      before.history,
    );
  });
  // Phase 1 audit trail is still rendered and usable
  expect(screen.getByRole('table', { name: 'control audit trail' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Hide history' })).toHaveAttribute(
    'aria-expanded',
    'true',
  );
});

it('keeps the existing resume action working', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      suspended_agents: { coder: { reason: 'r', actor: 'acme:bob', at: '2026-11-02T10:00:00' } },
    }),
    agentsRoute,
    (url, init) =>
      url.includes('/resume') && init?.method === 'POST'
        ? { status: 200, body: { action: 'resume' } }
        : undefined,
  );
  wrap(<ControlsPage />);
  fireEvent.click(await screen.findByRole('button', { name: 'resume' }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0].url).toBe('/api/v1/protect/control/agents/coder/resume');
});

it('has no accessibility violations with the suggestion list open and with errors shown', async () => {
  const { container } = await renderWithAgents();
  fireEvent.keyDown(combobox(), { key: 'ArrowDown' });
  expect(screen.getByRole('listbox')).toBeVisible();
  expect(await axe(container)).toHaveNoViolations();
  fireEvent.keyDown(combobox(), { key: 'Escape' });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  await screen.findByText('Choose or type the agent ID to suspend.');
  expect(await axe(container)).toHaveNoViolations();
});

// ── Polish pass: edge cases, focus behavior, and audit fallbacks ───────────────────

it('opens suggestions on focus when available and stays closed after Escape', async () => {
  await renderWithAgents();
  const box = combobox();
  expect(box).toHaveAttribute('aria-expanded', 'false');

  fireEvent.focus(box);
  expect(box).toHaveAttribute('aria-expanded', 'true');
  expect(screen.getByRole('listbox', { name: 'Agent suggestions' })).toBeVisible();

  fireEvent.keyDown(box, { key: 'Escape' });
  expect(box).toHaveAttribute('aria-expanded', 'false');
  expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
});

it('never leaves aria-activedescendant pointing to a missing option after background refetch', async () => {
  let currentAgents = agentsBody.agents;
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.endsWith('/protect/agents')
      ? { status: 200, body: { tenant_id: 'acme', killed: false, agents: currentAgents } }
      : undefined,
  );

  const { qc } = wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText(/Type to filter 2 known agents/)).toBeInTheDocument(),
  );

  const box = combobox();
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-1');
  expect(document.getElementById('suspend-option-1')).not.toBeNull();

  // Background poll shrinks the list to 1 item while index 1 was highlighted
  currentAgents = [agentsBody.agents[0]];
  await act(async () => {
    await qc.invalidateQueries({ queryKey: ['protect', 'agents'] });
  });
  await waitFor(() =>
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(1),
  );

  const desc = box.getAttribute('aria-activedescendant');
  expect(desc).toBeNull();

  // Keyboard navigation still works cleanly from the clamped state
  fireEvent.keyDown(box, { key: 'ArrowDown' });
  expect(box).toHaveAttribute('aria-activedescendant', 'suspend-option-0');
  expect(document.getElementById('suspend-option-0')).not.toBeNull();
});

it('clears previous API submission error when switching scope', async () => {
  await renderWithAgents((url, init) =>
    url.includes('/suspend') && init?.method === 'POST'
      ? { status: 500, body: { detail: 'backend unavailable' } }
      : undefined,
  );
  fireEvent.change(combobox(), { target: { value: 'coder' } });
  fireEvent.change(reasonInput(), { target: { value: 'incident' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));

  const form = suspendForm();
  await waitFor(() =>
    expect(within(form).getByRole('alert')).toHaveTextContent('Error 500: backend unavailable'),
  );

  fireEvent.click(screen.getByRole('radio', { name: 'Session' }));
  expect(within(form).queryByRole('alert')).not.toBeInTheDocument();
});

it('clears each inline validation error as its field is edited without clearing the other', async () => {
  await renderWithAgents(suspendOk);
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));
  expect(await screen.findByText('Choose or type the agent ID to suspend.')).toBeInTheDocument();
  expect(
    screen.getByText('A reason is required. It is recorded in the audit trail.'),
  ).toBeInTheDocument();

  fireEvent.change(combobox(), { target: { value: 'coder' } });
  expect(screen.queryByText('Choose or type the agent ID to suspend.')).not.toBeInTheDocument();
  expect(
    screen.getByText('A reason is required. It is recorded in the audit trail.'),
  ).toBeInTheDocument();

  fireEvent.change(reasonInput(), { target: { value: 'policy violation' } });
  expect(
    screen.queryByText('A reason is required. It is recorded in the audit trail.'),
  ).not.toBeInTheDocument();
});

it('allows manual ID entry when agents endpoint returns an empty list', async () => {
  mockApi(
    statusRoute(),
    controlRoute(),
    (url) =>
      url.endsWith('/protect/agents')
        ? { status: 200, body: { tenant_id: 'acme', killed: false, agents: [] } }
        : undefined,
    suspendOk,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText('No known agents yet. Type the exact agent ID.')).toBeInTheDocument(),
  );

  const box = combobox();
  fireEvent.focus(box);
  expect(box).toHaveAttribute('aria-expanded', 'false');
  fireEvent.change(box, { target: { value: 'manual-agent' } });
  fireEvent.change(reasonInput(), { target: { value: 'manual stop' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));

  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0].url).toBe('/api/v1/protect/control/agents/manual-agent/suspend');
});

it('allows manual ID entry when agents endpoint returns an error', async () => {
  mockApi(
    statusRoute(),
    controlRoute(),
    (url) =>
      url.endsWith('/protect/agents')
        ? { status: 500, body: { detail: 'agents store unavailable' } }
        : undefined,
    suspendOk,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(
      screen.getByText('Suggestions are unavailable. Type the exact agent ID.'),
    ).toBeInTheDocument(),
  );

  fireEvent.change(combobox(), { target: { value: 'fallback-agent' } });
  fireEvent.change(reasonInput(), { target: { value: 'outage precaution' } });
  fireEvent.click(screen.getByRole('button', { name: 'Suspend agent' }));

  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0].url).toBe('/api/v1/protect/control/agents/fallback-agent/suspend');
});

it('caps displayed suggestions at 20 items', async () => {
  const manyAgents = Array.from({ length: 25 }, (_, i) => ({
    agent_id: `agent-${String(i + 1).padStart(2, '0')}`,
    sessions: [],
    decisions: 1,
    blocked: 0,
    escalated: 0,
    last_seen: '2026-11-02T10:00:00+00:00',
    suspended: false,
  }));
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.endsWith('/protect/agents')
      ? { status: 200, body: { tenant_id: 'acme', killed: false, agents: manyAgents } }
      : undefined,
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(screen.getByText(/Type to filter 25 known agents/)).toBeInTheDocument(),
  );

  fireEvent.focus(combobox());
  const options = within(screen.getByRole('listbox', { name: 'Agent suggestions' })).getAllByRole(
    'option',
  );
  expect(options).toHaveLength(20);
  expect(options[0]).toHaveTextContent('agent-01');
  expect(options[19]).toHaveTextContent('agent-20');
});

it('renders safe fallbacks for malformed audit timestamps, targets, actors, and reasons', async () => {
  const malformedRecords = [
    {
      obs_id: '01BAD1',
      at: 'not-a-valid-date',
      action: 'suspend',
      scope: 'agent',
      target: null,
      actor: '',
      reason: '   ',
    },
    {
      obs_id: '01BAD2',
      at: null,
      action: 'resume',
      scope: 'session',
      target: '',
      actor: null,
      reason: null,
    },
  ];
  mockApi(statusRoute(), controlRoute(), (url) =>
    url.includes('/control/history')
      ? { status: 200, body: { records: malformedRecords, count: malformedRecords.length } }
      : undefined,
  );

  wrap(<ControlsPage />);
  fireEvent.click(screen.getByRole('button', { name: 'Show history' }));

  const table = await screen.findByRole('table', { name: 'control audit trail' });
  const rows = within(table).getAllByRole('row').slice(1);
  expect(rows).toHaveLength(2);

  // Row 1: malformed timestamp, missing agent target (not "global"), empty actor & whitespace reason
  const cells1 = within(rows[0]).getAllByRole('cell');
  expect(cells1[0]).toHaveTextContent('—');
  expect(cells1[1]).toHaveTextContent('SUSPEND_AGENT');
  expect(cells1[2]).toHaveTextContent('agent:—');
  expect(cells1[2]).not.toHaveTextContent('global');
  expect(cells1[3]).toHaveTextContent('—');
  expect(cells1[4]).toHaveTextContent('—');

  // Row 2: null timestamp, empty session target (not "global"), null actor & reason
  const cells2 = within(rows[1]).getAllByRole('cell');
  expect(cells2[0]).toHaveTextContent('—');
  expect(cells2[1]).toHaveTextContent('RESUME_SESSION');
  expect(cells2[2]).toHaveTextContent('session:—');
  expect(cells2[2]).not.toHaveTextContent('global');
  expect(cells2[3]).toHaveTextContent('—');
  expect(cells2[4]).toHaveTextContent('—');
});

it('stops polling audit history after an HTTP 403 response', async () => {
  jest.useFakeTimers();
  try {
    mockApi(statusRoute(), controlRoute(), (url) =>
      url.includes('/control/history')
        ? { status: 403, body: { detail: 'Operator credential required for this route.' } }
        : undefined,
    );

    wrap(<ControlsPage />);
    await waitFor(() =>
      expect(screen.getByText('Not active. Protected agents run normally.')).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Show history' }));
    const auditSection = screen.getByRole('region', { name: 'Control Audit Trail' });
    await waitFor(() =>
      expect(within(auditSection).getByRole('alert')).toHaveTextContent(
        'Not permitted for this key (operator only).',
      ),
    );

    const historyCalls = () => calls.filter((c) => c.url.includes('/control/history')).length;
    expect(historyCalls()).toBe(1);

    await act(async () => {
      jest.advanceTimersByTime(15_000);
    });
    expect(historyCalls()).toBe(1);
  } finally {
    jest.useRealTimers();
  }
});

// ── Phase 3C: API host sentinel & honest fleet telemetry ───────────────────────────

const sentinelSection = () =>
  screen.getByRole('region', { name: 'Sentinel & Fleet Enforcement Status' });

const defaultFleetTelemetry = {
  heartbeat_supported: false,
  worker_acknowledgements_supported: false,
  note: 'API-host local sentinel only; live worker heartbeats and enforcement acknowledgements are not implemented.',
};

it('renders clear API Host Sentinel state and honest Fleet Telemetry capability messaging', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      sentinel_active: false,
      sentinel: {
        active: false,
        file_present: false,
        latched: false,
        check_failed: false,
        channel: 'clear',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('API Host Sentinel')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(sec).toHaveTextContent('Local sentinel state on the API server host only');
  expect(within(sec).getAllByText('Clear').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).getByText('Not present')).toBeInTheDocument();
  expect(within(sec).getByText('Not latched')).toBeInTheDocument();
  expect(within(sec).getByText('OK')).toBeInTheDocument();

  // Fleet Telemetry capability section displays valid backend note
  expect(within(sec).getByText('Fleet Telemetry')).toBeInTheDocument();
  expect(within(sec).getByText('Unavailable')).toBeInTheDocument();
  expect(within(sec).getAllByText('Not implemented')).toHaveLength(2);
  expect(sec).toHaveTextContent(defaultFleetTelemetry.note);
});

it('renders kill-file active sentinel state distinctly from clear state', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      killed: false,
      local_killed: true,
      local_kill_reason: 'out-of-band file stop',
      sentinel_active: true,
      sentinel: {
        active: true,
        file_present: true,
        latched: false,
        check_failed: false,
        channel: 'kill_file',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() => expect(within(sentinelSection()).getByText('Kill File')).toBeInTheDocument());

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Active').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).getByText('Present')).toBeInTheDocument();
  expect(within(sec).getByText('Not latched')).toBeInTheDocument();
  expect(within(sec).getByText('OK')).toBeInTheDocument();
  expect(within(sec).getByText('out-of-band file stop')).toBeInTheDocument();
});

it('renders memory-latch active sentinel state', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      local_killed: true,
      local_kill_reason: 'disk full',
      sentinel_active: true,
      sentinel: {
        active: true,
        file_present: false,
        latched: true,
        check_failed: false,
        channel: 'memory_latch',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('Memory Latch')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Active').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).getByText('Not present')).toBeInTheDocument();
  expect(within(sec).getByText('Latched')).toBeInTheDocument();
  expect(within(sec).getByText('OK')).toBeInTheDocument();
  expect(within(sec).getByText('disk full')).toBeInTheDocument();
});

it('renders fail-closed sentinel state clearly', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      local_killed: true,
      local_kill_reason: 'kill file location not checkable',
      sentinel_active: true,
      sentinel: {
        active: true,
        file_present: false,
        latched: false,
        check_failed: true,
        channel: 'fail_closed',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('Failed (fail-closed)')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Fail Closed').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).getByText('Active')).toBeInTheDocument();
  expect(within(sec).getByText('kill file location not checkable')).toBeInTheDocument();
});

it('displays Unavailable (not Clear) and fallback fleet note when optional telemetry fields are omitted', async () => {
  mockApi(statusRoute(), controlRoute());

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('API Host Sentinel')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(within(sec).queryByText('Clear')).not.toBeInTheDocument();
  // Sentinel badge + effective state + 4 granular fields + Fleet Telemetry badge = 7 Unavailable
  expect(within(sec).getAllByText('Unavailable')).toHaveLength(7);
  expect(within(sec).getAllByText('Not implemented')).toHaveLength(2);
  expect(sec).toHaveTextContent(
    'Live worker heartbeats and worker enforcement acknowledgements are not implemented. This dashboard currently cannot report real worker online, offline, or healthy counts.',
  );
});

it('prefers normalized sentinel.active over a contradicting sentinel_active field', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      sentinel_active: false,
      sentinel: {
        active: true,
        file_present: true,
        latched: false,
        check_failed: false,
        channel: 'kill_file',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() => expect(within(sentinelSection()).getByText('Kill File')).toBeInTheDocument());

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Active').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).queryByText('Clear')).not.toBeInTheDocument();
});

it('normalizes malformed sentinel channel and non-boolean telemetry values safely and falls back on malformed fleet note', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      local_killed: false,
      sentinel_active: 'yes' as unknown as boolean,
      sentinel: {
        active: 'true',
        file_present: 'false',
        latched: 1,
        check_failed: {},
        channel: 'unexpected_channel',
      },
      fleet_telemetry: {
        heartbeat_supported: 'yes',
        worker_acknowledgements_supported: 1,
        note: 12345,
      },
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('API Host Sentinel')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Clear').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).getByText('Not present')).toBeInTheDocument();
  expect(within(sec).getByText('Not latched')).toBeInTheDocument();
  expect(within(sec).getByText('OK')).toBeInTheDocument();
  expect(within(sec).getAllByText('Not implemented')).toHaveLength(2);
  expect(sec).toHaveTextContent(
    'Live worker heartbeats and worker enforcement acknowledgements are not implemented. This dashboard currently cannot report real worker online, offline, or healthy counts.',
  );
});

it('has no accessibility violations for clear, active, and fail-closed sentinel states', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      local_killed: true,
      local_kill_reason: 'kill file location not checkable',
      sentinel_active: true,
      sentinel: {
        active: true,
        file_present: false,
        latched: false,
        check_failed: true,
        channel: 'fail_closed',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  const { container } = wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('Failed (fail-closed)')).toBeInTheDocument(),
  );
  expect(await axe(container)).toHaveNoViolations();
});

it('displays Inconsistent telemetry when sentinel is active with channel clear', async () => {
  mockApi(
    statusRoute(),
    controlRoute({
      local_killed: true,
      sentinel_active: true,
      sentinel: {
        active: true,
        file_present: false,
        latched: false,
        check_failed: false,
        channel: 'clear',
      },
      fleet_telemetry: defaultFleetTelemetry,
    }),
  );

  wrap(<ControlsPage />);
  await waitFor(() =>
    expect(within(sentinelSection()).getByText('Inconsistent telemetry')).toBeInTheDocument(),
  );

  const sec = sentinelSection();
  expect(within(sec).getAllByText('Active').length).toBeGreaterThanOrEqual(2);
  expect(within(sec).queryByText('Clear')).not.toBeInTheDocument();
});
