import { useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';

import { SecurityShell } from '../../components/security/SecurityShell';
import { Card, ErrorNote, QueryState, Table, Td, Time, toDate } from '../../components/security/ui';
import {
  useAgents,
  useControl,
  useControlAction,
  useControlHistory,
} from '../../lib/protect/client';
import type {
  AgentInfo,
  ControlHistoryRecord,
  ControlState,
  SentinelChannel,
} from '../../lib/protect/types';

const SENTINEL_CHANNEL_LABELS: Record<SentinelChannel, string> = {
  clear: 'Clear',
  kill_file: 'Kill File',
  memory_latch: 'Memory Latch',
  fail_closed: 'Fail Closed',
};

const DEFAULT_FLEET_TELEMETRY_NOTE =
  'Live worker heartbeats and worker enforcement acknowledgements are not implemented. This dashboard currently cannot report real worker online, offline, or healthy counts.';

function SentinelFleetPanel({ control }: { control: ControlState }) {
  const sentinel = control.sentinel;
  const fleet = control.fleet_telemetry;
  const hasSentinelTelemetry =
    sentinel !== undefined || typeof control.sentinel_active === 'boolean';
  const effectiveActive =
    sentinel !== undefined
      ? sentinel.active
      : typeof control.sentinel_active === 'boolean'
        ? control.sentinel_active
        : null;
  const isFailClosed = sentinel?.check_failed === true || sentinel?.channel === 'fail_closed';

  const badgeLabel = !hasSentinelTelemetry
    ? 'Unavailable'
    : isFailClosed
      ? 'Fail Closed'
      : effectiveActive
        ? 'Active'
        : 'Clear';
  const badgeTone = !hasSentinelTelemetry
    ? 'border-zinc-500/50 bg-zinc-800/60 text-zinc-200'
    : isFailClosed
      ? 'border-amber-300/60 bg-amber-500/20 text-amber-100'
      : effectiveActive
        ? 'border-rose-300/50 bg-rose-500/15 text-rose-200'
        : 'border-emerald-300/40 bg-emerald-400/10 text-emerald-200';

  const effectiveStateLabel =
    effectiveActive === null ? 'Unavailable' : effectiveActive ? 'Active' : 'Clear';
  const effectiveStateTone =
    effectiveActive === null
      ? 'text-zinc-300'
      : effectiveActive
        ? 'text-rose-200'
        : 'text-emerald-200';

  const channelLabel = sentinel
    ? sentinel.active && sentinel.channel === 'clear'
      ? 'Inconsistent telemetry'
      : SENTINEL_CHANNEL_LABELS[sentinel.channel]
    : 'Unavailable';
  const killFileLabel = sentinel
    ? sentinel.file_present
      ? 'Present'
      : 'Not present'
    : 'Unavailable';
  const latchLabel = sentinel ? (sentinel.latched ? 'Latched' : 'Not latched') : 'Unavailable';
  const checkLabel = sentinel
    ? sentinel.check_failed
      ? 'Failed (fail-closed)'
      : 'OK'
    : 'Unavailable';

  const heartbeatSupported = fleet?.heartbeat_supported === true;
  const ackSupported = fleet?.worker_acknowledgements_supported === true;
  const fleetNote =
    typeof fleet?.note === 'string' && fleet.note.trim()
      ? fleet.note.trim()
      : DEFAULT_FLEET_TELEMETRY_NOTE;

  return (
    <div className="space-y-4 text-sm">
      <div className="space-y-2 rounded-lg border border-white/10 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-100">
              API Host Sentinel
            </h3>
            <p className="text-[12px] text-zinc-400">
              Local sentinel state on the API server host only. It does not represent remote hosts.
            </p>
          </div>
          <span className={`rounded-full border px-2.5 py-0.5 font-mono text-[11px] ${badgeTone}`}>
            {badgeLabel}
          </span>
        </div>
        <dl className="grid gap-2 pt-1 sm:grid-cols-2 lg:grid-cols-5">
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">Effective state</dt>
            <dd className={`mt-0.5 font-mono text-xs ${effectiveStateTone}`}>
              {effectiveStateLabel}
            </dd>
          </div>
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">Channel</dt>
            <dd className="mt-0.5 font-mono text-xs text-zinc-100">{channelLabel}</dd>
          </div>
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">Kill file</dt>
            <dd className="mt-0.5 font-mono text-xs text-zinc-100">{killFileLabel}</dd>
          </div>
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">In-memory latch</dt>
            <dd className="mt-0.5 font-mono text-xs text-zinc-100">{latchLabel}</dd>
          </div>
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">Sentinel check</dt>
            <dd
              className={`mt-0.5 font-mono text-xs ${sentinel?.check_failed ? 'text-amber-200' : 'text-zinc-100'}`}
            >
              {checkLabel}
            </dd>
          </div>
        </dl>
        {control.local_kill_reason ? (
          <p className="text-xs text-rose-200">
            Local sentinel reason: <span className="font-mono">{control.local_kill_reason}</span>
          </p>
        ) : null}
      </div>

      <div className="space-y-2 rounded-lg border border-white/10 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-100">
            Fleet Telemetry
          </h3>
          <span className="rounded-full border border-zinc-500/50 bg-zinc-800/60 px-2.5 py-0.5 font-mono text-[11px] text-zinc-200">
            Unavailable
          </span>
        </div>
        <dl className="grid gap-2 sm:grid-cols-2">
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">
              Worker heartbeats
            </dt>
            <dd className="mt-0.5 font-mono text-xs text-zinc-300">
              {heartbeatSupported ? 'Supported' : 'Not implemented'}
            </dd>
          </div>
          <div className="rounded border border-white/5 bg-zinc-900/50 px-2.5 py-1.5">
            <dt className="text-[11px] uppercase tracking-wider text-zinc-400">
              Enforcement acknowledgements
            </dt>
            <dd className="mt-0.5 font-mono text-xs text-zinc-300">
              {ackSupported ? 'Supported' : 'Not implemented'}
            </dd>
          </div>
        </dl>
        <p className="text-[12px] text-zinc-300">{fleetNote}</p>
      </div>
    </div>
  );
}

type SuspendScope = 'agent' | 'session';

interface Suggestion {
  id: string;
  detail: string;
  suspended: boolean;
}

const MAX_SUGGESTIONS = 20;

/** Known IDs of the caller's tenant (GET /agents is tenant-scoped by the server). */
function buildSuggestions(agents: AgentInfo[] | undefined, scope: SuspendScope): Suggestion[] {
  const list = agents ?? [];
  if (scope === 'agent') {
    return list
      .filter((a) => a.agent_id)
      .map((a) => ({
        id: a.agent_id,
        detail: `${a.sessions.length} session${a.sessions.length === 1 ? '' : 's'}`,
        suspended: !!a.suspended,
      }));
  }
  const seen = new Map<string, Suggestion>();
  for (const a of list) {
    for (const s of a.sessions) {
      if (!s.session_id || seen.has(s.session_id)) continue;
      seen.set(s.session_id, {
        id: s.session_id,
        detail: s.objective ? `agent ${a.agent_id} — ${s.objective}` : `agent ${a.agent_id}`,
        suspended: !!s.suspended,
      });
    }
  }
  return [...seen.values()];
}

function SuspendForm() {
  const agents = useAgents();
  const suspend = useControlAction();
  const [scope, setScope] = useState<SuspendScope>('agent');
  const [target, setTarget] = useState('');
  const [reason, setReason] = useState('');
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [errors, setErrors] = useState<{ target?: string; reason?: string }>({});
  const [done, setDone] = useState<string | null>(null);
  // set synchronously, so a second submit in the same tick is refused before re-render
  const inFlight = useRef(false);

  const noun = scope === 'agent' ? 'agent' : 'session';
  const Noun = scope === 'agent' ? 'Agent' : 'Session';
  const all = useMemo(() => buildSuggestions(agents.data?.agents, scope), [agents.data, scope]);
  const query = target.trim().toLowerCase();
  const matches = useMemo(
    () =>
      (query
        ? all.filter(
            (s) => s.id.toLowerCase().includes(query) || s.detail.toLowerCase().includes(query),
          )
        : all
      ).slice(0, MAX_SUGGESTIONS),
    [all, query],
  );
  const showList = open && matches.length > 0;
  const safeActive = showList && active >= 0 && active < matches.length ? active : -1;
  const pending = suspend.isPending;

  const closeList = () => {
    setOpen(false);
    setActive(-1);
  };

  const changeScope = (next: SuspendScope) => {
    setScope(next);
    setTarget('');
    closeList();
    setErrors({});
    setDone(null);
    suspend.reset();
  };

  const choose = (s: Suggestion) => {
    setTarget(s.id);
    closeList();
    setErrors((e) => ({ ...e, target: undefined }));
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (!matches.length) return;
      setOpen(true);
      setActive(() => (showList ? (safeActive + 1) % matches.length : 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (!matches.length) return;
      setOpen(true);
      setActive(() =>
        showList ? (safeActive <= 0 ? matches.length - 1 : safeActive - 1) : matches.length - 1,
      );
    } else if (e.key === 'Enter') {
      if (safeActive >= 0) {
        e.preventDefault(); // pick the option; do not submit the form
        choose(matches[safeActive]);
      }
    } else if (e.key === 'Escape') {
      if (open) {
        e.preventDefault();
        closeList();
      }
    }
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (inFlight.current || pending) return;
    const t = target.trim();
    const r = reason.trim();
    const next = {
      target: t ? undefined : `Choose or type the ${noun} ID to suspend.`,
      reason: r ? undefined : 'A reason is required. It is recorded in the audit trail.',
    };
    setErrors(next);
    setDone(null);
    if (next.target || next.reason) return;
    inFlight.current = true;
    closeList();
    suspend.mutate(
      {
        path: `/${scope === 'agent' ? 'agents' : 'sessions'}/${encodeURIComponent(t)}/suspend`,
        reason: r,
      },
      {
        onSuccess: () => {
          setTarget('');
          setReason('');
          setErrors({});
          setDone(`Suspended ${noun} ${t}.`);
        },
        onSettled: () => {
          inFlight.current = false;
        },
      },
    );
  };

  const hint = agents.error
    ? `Suggestions are unavailable. Type the exact ${noun} ID.`
    : agents.isLoading
      ? `Loading known ${noun}s…`
      : all.length
        ? `Type to filter ${all.length} known ${noun}${all.length === 1 ? '' : 's'}, or enter an exact ID. Use the arrow keys and Enter to pick one.`
        : `No known ${noun}s yet. Type the exact ${noun} ID.`;

  const focusRing =
    'focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 focus-visible:ring-offset-1 focus-visible:ring-offset-zinc-900';

  return (
    <form
      onSubmit={submit}
      noValidate
      aria-label="Suspend an agent or session"
      aria-busy={pending}
      className="mb-4 space-y-3 rounded-lg border border-white/10 p-3 text-sm"
    >
      <fieldset className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <legend className="mb-1 text-[11px] uppercase tracking-wider text-zinc-300">
          Suspend in this tenant
        </legend>
        {(['agent', 'session'] as const).map((s) => (
          <label key={s} className="inline-flex items-center gap-1.5">
            <input
              type="radio"
              name="suspend-scope"
              value={s}
              checked={scope === s}
              onChange={() => changeScope(s)}
              disabled={pending}
              className={focusRing}
            />
            {s === 'agent' ? 'Agent' : 'Session'}
          </label>
        ))}
      </fieldset>
      <div className="grid gap-3 md:grid-cols-2">
        <div className="relative min-w-0">
          <label htmlFor="suspend-target" className="block">
            {Noun} ID
          </label>
          <input
            id="suspend-target"
            type="text"
            role="combobox"
            autoComplete="off"
            spellCheck={false}
            maxLength={200}
            aria-autocomplete="list"
            aria-expanded={showList}
            aria-controls="suspend-target-listbox"
            aria-activedescendant={safeActive >= 0 ? `suspend-option-${safeActive}` : undefined}
            aria-describedby={`suspend-target-hint${errors.target ? ' suspend-target-error' : ''}`}
            aria-invalid={errors.target ? true : undefined}
            value={target}
            disabled={pending}
            onFocus={() => {
              if (matches.length > 0) setOpen(true);
            }}
            onChange={(e) => {
              setTarget(e.target.value);
              setOpen(true);
              setActive(-1);
              setErrors((prev) => (prev.target ? { ...prev, target: undefined } : prev));
              setDone(null);
            }}
            onKeyDown={onKeyDown}
            onBlur={closeList}
            className={`mt-1 w-full rounded border border-zinc-700 bg-zinc-900 px-2 py-1 font-mono text-[12px] ${focusRing}`}
          />
          <ul
            id="suspend-target-listbox"
            role="listbox"
            aria-label={`${Noun} suggestions`}
            hidden={!showList}
            className="absolute z-10 mt-1 max-h-60 w-full overflow-y-auto rounded border border-zinc-700 bg-zinc-900 py-1 shadow-lg"
          >
            {matches.map((s, i) => (
              <li
                key={s.id}
                id={`suspend-option-${i}`}
                role="option"
                aria-selected={i === safeActive}
                onMouseDown={(e) => e.preventDefault()} // keep focus in the input
                onClick={() => choose(s)}
                className={`cursor-pointer px-2 py-1 ${i === safeActive ? 'bg-sky-500/25 text-zinc-50' : 'hover:bg-white/10'}`}
              >
                <span className="block break-all font-mono text-[12px]">{s.id}</span>
                <span className="block text-[11px] text-zinc-400">
                  {s.detail}
                  {s.suspended ? ' · already suspended' : ''}
                </span>
              </li>
            ))}
          </ul>
          <p id="suspend-target-hint" className="mt-1 text-[11px] text-zinc-400">
            {hint}
          </p>
          {errors.target ? (
            <p id="suspend-target-error" role="alert" className="mt-1 text-[12px] text-rose-300">
              {errors.target}
            </p>
          ) : null}
        </div>
        <div className="min-w-0">
          <label htmlFor="suspend-reason" className="block">
            Suspension reason
          </label>
          <input
            id="suspend-reason"
            type="text"
            maxLength={500}
            aria-describedby={`suspend-reason-hint${errors.reason ? ' suspend-reason-error' : ''}`}
            aria-invalid={errors.reason ? true : undefined}
            value={reason}
            disabled={pending}
            onChange={(e) => {
              setReason(e.target.value);
              setErrors((prev) => (prev.reason ? { ...prev, reason: undefined } : prev));
              setDone(null);
            }}
            className={`mt-1 w-full rounded border border-zinc-700 bg-zinc-900 px-2 py-1 ${focusRing}`}
          />
          <p id="suspend-reason-hint" className="mt-1 text-[11px] text-zinc-400">
            Recorded with your identity in the audit trail.
          </p>
          {errors.reason ? (
            <p id="suspend-reason-error" role="alert" className="mt-1 text-[12px] text-rose-300">
              {errors.reason}
            </p>
          ) : null}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="submit"
          disabled={pending}
          className={`rounded bg-amber-700 px-3 py-1 text-white disabled:opacity-50 ${focusRing}`}
        >
          {pending ? 'Suspending…' : `Suspend ${noun}`}
        </button>
        <p role="status" aria-live="polite" className="text-[12px] text-emerald-200">
          {done}
        </p>
      </div>
      {suspend.error ? <ErrorNote error={suspend.error} /> : null}
    </form>
  );
}

const AUDIT_TIME_FORMAT = new Intl.DateTimeFormat(undefined, {
  year: 'numeric',
  month: 'short',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
});

function formatAuditAction(r: ControlHistoryRecord): {
  label: string;
  description: string;
  tone: string;
} {
  const action = (r.action || '').toLowerCase();
  const scope = (r.scope || '').toLowerCase();
  if (action === 'trip' || action === 'kill') {
    return {
      label: 'KILL',
      description: 'Emergency stop tripped',
      tone: 'border-rose-300/50 bg-rose-500/15 text-rose-200',
    };
  }
  if (action === 'reset') {
    return {
      label: 'RESET',
      description: 'Emergency stop lifted',
      tone: 'border-emerald-300/40 bg-emerald-400/10 text-emerald-200',
    };
  }
  if (action === 'suspend') {
    if (scope === 'agent') {
      return {
        label: 'SUSPEND_AGENT',
        description: 'Agent suspended',
        tone: 'border-amber-300/50 bg-amber-400/15 text-amber-100',
      };
    }
    if (scope === 'session') {
      return {
        label: 'SUSPEND_SESSION',
        description: 'Session suspended',
        tone: 'border-amber-300/50 bg-amber-400/15 text-amber-100',
      };
    }
    return {
      label: 'SUSPEND',
      description: 'Target suspended',
      tone: 'border-amber-300/50 bg-amber-400/15 text-amber-100',
    };
  }
  if (action === 'resume') {
    if (scope === 'agent') {
      return {
        label: 'RESUME_AGENT',
        description: 'Agent resumed',
        tone: 'border-sky-300/40 bg-sky-400/10 text-sky-200',
      };
    }
    if (scope === 'session') {
      return {
        label: 'RESUME_SESSION',
        description: 'Session resumed',
        tone: 'border-sky-300/40 bg-sky-400/10 text-sky-200',
      };
    }
    return {
      label: 'RESUME',
      description: 'Target resumed',
      tone: 'border-sky-300/40 bg-sky-400/10 text-sky-200',
    };
  }
  return {
    label: action ? action.toUpperCase() : 'UNKNOWN',
    description: action || 'Unknown control action',
    tone: 'border-white/20 text-zinc-200',
  };
}

function formatAuditTarget(r: ControlHistoryRecord): string {
  const scope = (r.scope || '').toLowerCase();
  const target = r.target?.trim();
  if (scope === 'global') return 'global';
  if (!scope) return target || 'global';
  if (!target) return `${scope}:—`;
  if (scope === 'agent') return `agent:${target}`;
  if (scope === 'session') return `session:${target}`;
  return `${scope}:${target}`;
}

function AuditTime({ t }: { t?: string | null }) {
  const d = toDate(t);
  if (!d) return <span className="text-zinc-400">—</span>;
  return (
    <time
      dateTime={d.toISOString()}
      title={`${d.toISOString().slice(0, 19).replace('T', ' ')} UTC`}
      className="whitespace-nowrap font-mono text-[11px] text-zinc-300"
    >
      {AUDIT_TIME_FORMAT.format(d)}
    </time>
  );
}

export default function ControlsPage() {
  const control = useControl();
  const action = useControlAction();
  const [reason, setReason] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [auditOpen, setAuditOpen] = useState(false);
  const history = useControlHistory(100, auditOpen);
  const c = control.data;
  const run = (path: string) => {
    if (!reason.trim()) return;
    action.mutate({ path, reason: reason.trim() });
    setConfirm(false);
  };
  return (
    <SecurityShell title="Controls">
      <h1 className="text-base font-semibold text-zinc-100">Emergency controls</h1>
      <Card title="Emergency stop (all tenants)">
        <QueryState q={control}>
          {c ? (
            <div className="space-y-2 text-sm">
              <p
                role="status"
                className={c.killed ? 'font-semibold text-rose-300' : 'text-zinc-300'}
              >
                {c.killed
                  ? `ACTIVE since ${c.killed_at ?? '?'} by ${c.kill_actor ?? '?'}: ${c.kill_reason ?? ''}`
                  : 'Not active. Protected agents run normally.'}
              </p>
              <p className="text-[12px] text-zinc-400">
                Stops every protected agent before its next tool call. Running tools finish. Pending
                approvals are withdrawn. Operator key required.
              </p>
              <label className="block">
                reason (recorded)
                <input
                  aria-label="control reason"
                  className="mt-1 w-full rounded border border-zinc-700 bg-zinc-900 px-2 py-1"
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                />
              </label>
              {c.killed ? (
                <button
                  type="button"
                  disabled={!reason.trim() || action.isPending}
                  onClick={() => run('/reset')}
                  className="rounded bg-emerald-700 px-3 py-1 text-white disabled:opacity-50"
                >
                  Lift emergency stop
                </button>
              ) : confirm ? (
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={!reason.trim() || action.isPending}
                    onClick={() => run('/kill')}
                    className="rounded bg-rose-700 px-3 py-1 text-white disabled:opacity-50"
                  >
                    Confirm: stop all agents
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirm(false)}
                    className="rounded border border-zinc-700 px-3 py-1"
                  >
                    Cancel
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  disabled={!reason.trim()}
                  onClick={() => setConfirm(true)}
                  className="rounded bg-rose-800 px-3 py-1 text-white disabled:opacity-50"
                >
                  Emergency stop…
                </button>
              )}
              {action.error ? <ErrorNote error={action.error} /> : null}
            </div>
          ) : null}
        </QueryState>
      </Card>
      <Card title="Sentinel & Fleet Enforcement Status">
        <QueryState q={control}>{c ? <SentinelFleetPanel control={c} /> : null}</QueryState>
      </Card>
      <Card title="Suspensions in this tenant">
        <SuspendForm />
        <QueryState
          q={control}
          isEmpty={
            !c ||
            (!Object.keys(c.suspended_agents).length && !Object.keys(c.suspended_sessions).length)
          }
          empty="No agent or session is suspended. Use the form above or the Agents view."
        >
          <Table label="suspensions" head={['kind', 'id', 'reason', 'by', 'since', 'action']}>
            {c
              ? [
                  ...Object.entries(c.suspended_agents).map(
                    ([id, m]) => ['agents', id, m] as const,
                  ),
                  ...Object.entries(c.suspended_sessions).map(
                    ([id, m]) => ['sessions', id, m] as const,
                  ),
                ].map(([kind, id, m]) => (
                  <tr key={`${kind}-${id}`}>
                    <Td>{kind === 'agents' ? 'agent' : 'session'}</Td>
                    <Td mono>{id}</Td>
                    <Td>{m.reason}</Td>
                    <Td mono>{m.actor}</Td>
                    <Td>
                      <Time t={m.at} />
                    </Td>
                    <Td>
                      <button
                        type="button"
                        className="text-[11px] text-sky-400 underline"
                        onClick={() =>
                          action.mutate({
                            path: `/${kind}/${encodeURIComponent(id)}/resume`,
                            reason: reason.trim() || 'resumed from dashboard',
                          })
                        }
                      >
                        resume
                      </button>
                    </Td>
                  </tr>
                ))
              : null}
          </Table>
        </QueryState>
      </Card>
      <Card
        title="Control Audit Trail"
        right={
          <button
            type="button"
            aria-expanded={auditOpen}
            aria-controls="control-audit-trail-panel"
            onClick={() => setAuditOpen((open) => !open)}
            className="rounded border border-zinc-700 px-2.5 py-1 text-xs text-zinc-200 hover:bg-white/10"
          >
            {auditOpen ? 'Hide history' : 'Show history'}
          </button>
        }
      >
        <div id="control-audit-trail-panel" hidden={!auditOpen}>
          {auditOpen ? (
            <QueryState
              q={history}
              isEmpty={!history.data?.records.length}
              empty="No control actions recorded yet."
            >
              <Table
                label="control audit trail"
                head={['timestamp', 'action', 'target', 'actor', 'reason']}
              >
                {history.data?.records.map((r, i) => {
                  const badge = formatAuditAction(r);
                  return (
                    <tr key={r.obs_id ?? r.record_id ?? `${r.at ?? 'row'}-${i}`}>
                      <Td>
                        <AuditTime t={r.at} />
                      </Td>
                      <Td>
                        <span
                          title={badge.description}
                          className={`rounded-full border px-2 py-0.5 font-mono text-[11px] ${badge.tone}`}
                        >
                          {badge.label}
                        </span>
                      </Td>
                      <Td mono>{formatAuditTarget(r)}</Td>
                      <Td mono>{r.actor?.trim() || '—'}</Td>
                      <Td>{r.reason?.trim() || '—'}</Td>
                    </tr>
                  );
                })}
              </Table>
            </QueryState>
          ) : null}
        </div>
        {!auditOpen ? (
          <p className="text-xs text-zinc-400">
            Expand to view recorded emergency stops and suspensions (operator key required).
          </p>
        ) : null}
      </Card>
    </SecurityShell>
  );
}
