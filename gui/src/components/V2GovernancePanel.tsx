import { useEffect, useId, useRef, useState } from 'react';
import { apiStatus, v2 } from '../api';
import { useLocale } from '../i18n';
import { v2Copy } from '../locales/v2';
import type { ShadowSessionStatus, V2GovernanceStatus, V2Metrics } from '../types';
import { Empty, Panel } from './common';
import { V2MetricList } from './BlotterCheckupCard';

type Copy = ReturnType<typeof v2Copy>;
const abortable = new Set(['ready_for_review', 'shadow_active', 'shadow_ready_for_cutover']);
const recordFields = [
  'scope', 'family', 'champion_hash', 'candidate_hash', 'version', 'status',
  'reservation_id', 'isolation_mode', 'window_start', 'window_end', 'consumed', 'consumed_at', 'verdict',
  'event_type', 'kind', 'task_id', 'name', 'created_at', 'updated_at', 'registered_at',
];

function Records({ rows, copy }: { rows?: V2Metrics[]; copy: Copy }) {
  if (!rows?.length) return <Empty text={copy.text('governanceEmpty')} />;
  return (
    <div className="v2-stack">
      {rows.map((row, index) => {
        const payload = row.payload && typeof row.payload === 'object' && !Array.isArray(row.payload) ? row.payload : {};
        const record = { ...payload, ...row };
        const summary = Object.fromEntries(recordFields.filter(key => key in record).map(key => [key, record[key]]));
        return <div className="v2-item" key={index}><V2MetricList values={summary} copy={copy} /></div>;
      })}
    </div>
  );
}

export function V2GovernancePanel() {
  const [locale] = useLocale();
  const copy = v2Copy(locale);
  const [revision, setRevision] = useState(0);
  const [status, setStatus] = useState<'loading' | 'ready' | 'denied' | 'failure'>('loading');
  const [data, setData] = useState<V2GovernanceStatus | null>(null);
  const [message, setMessage] = useState<'aborted' | 'denied' | 'unavailable' | 'abortFailed' | null>(null);
  const writeBlocked = message === 'denied' || message === 'unavailable';

  useEffect(() => {
    const controller = new AbortController();
    setStatus('loading');
    v2.governanceStatus(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      setData(result);
      setStatus('ready');
    }).catch(error => {
      if (!controller.signal.aborted) setStatus(apiStatus(error) === 403 ? 'denied' : 'failure');
    });
    return () => controller.abort();
  }, [revision]);

  async function abort(sessionId: string, note: string) {
    setMessage(null);
    try {
      await v2.abortShadow({ session_id: sessionId, actor: 'workbench-user', note });
    } catch (error) {
      const code = apiStatus(error);
      setMessage(code === 403 ? 'denied' : code === 404 ? 'unavailable' : 'abortFailed');
      return;
    }
    setMessage('aborted');
    setRevision(value => value + 1);
  }

  const authority = data?.authority;
  const shadow = data?.shadow?.sessions ?? [];
  const holdout = data?.holdout;

  return (
    <Panel title={copy.text('governance')}>
      <div className="v2-stack" data-testid="v2-governance">
        {message && <div className="notice" role="status">{copy.text(message)}</div>}
        {status === 'loading' && <div role="status">{copy.text('running')}</div>}
        {(status === 'denied' || status === 'failure') && (
          <div className="v2-line" role="status">
            {copy.text(status)}
            {status === 'failure' && <button type="button" onClick={() => setRevision(value => value + 1)}>{copy.text('retry')}</button>}
          </div>
        )}
        {status === 'ready' && !data && <Empty text={copy.text('governanceEmpty')} />}
        {status === 'ready' && data && (
          <>
            <section className="v2-stack">
              <h3>{copy.text('authority')}</h3>
              <strong>{copy.text('champions')}</strong>
              <Records rows={authority?.champions} copy={copy} />
              <strong>{copy.text('candidates')}</strong>
              <Records rows={authority?.candidates} copy={copy} />
              <div>{copy.text('outbox')} <span className="v2-number">{authority?.pending_outbox ?? '—'}</span></div>
              {!!authority?.recent_events?.length && <details>
                <summary>{copy.text('events')}</summary>
                <Records rows={authority.recent_events} copy={copy} />
              </details>}
            </section>
            <section className="v2-stack">
              <h3>{copy.text('holdout')}</h3>
              {holdout?.isolation_mode && <div>
                {copy.label(holdout.isolation_mode)} <code>{holdout.isolation_mode}</code>
              </div>}
              <Records rows={holdout?.reservations} copy={copy} />
            </section>
            <section className="v2-stack">
              <h3>{copy.text('shadow')}</h3>
              {shadow.length ? shadow.map(session => (
                <ShadowRow key={session.session_id} session={session} copy={copy} abort={abort} writeBlocked={writeBlocked} />
              )) : <Empty text={copy.text('governanceEmpty')} />}
            </section>
            {!!data.recent_tasks?.length && <details>
              <summary>{copy.text('tasks')}</summary>
              <Records rows={data.recent_tasks} copy={copy} />
            </details>}
            <code className="muted v2-safety">{data.safety}</code>
          </>
        )}
      </div>
    </Panel>
  );
}

function ShadowRow({ session, copy, abort, writeBlocked }: {
  session: ShadowSessionStatus;
  copy: Copy;
  abort: (id: string, note: string) => Promise<void>;
  writeBlocked: boolean;
}) {
  const noteId = useId();
  const noteInput = useRef<HTMLTextAreaElement>(null);
  const inFlight = useRef(false);
  const [confirming, setConfirming] = useState(false);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [invalid, setInvalid] = useState(false);
  const canAbort = abortable.has(session.status);

  return (
    <div className="v2-item v2-stack" data-testid="shadow-session">
      <div className="v2-line">
        <strong>{session.session_id}</strong>
        <span className="badge">{copy.label(session.status)}</span>
      </div>
      <dl className="v2-kpis">
        <div><dt>{copy.text('days')}</dt><dd>{session.trading_days ?? '—'} / {session.spec?.window.min_trading_days ?? '—'}</dd></div>
        <div><dt>{copy.text('aligned')}</dt><dd>{session.aligned_events ?? '—'} / {session.spec?.window.min_aligned_events ?? '—'}</dd></div>
        <div><dt>{copy.text('drift')}</dt><dd>{session.drift_count ?? '—'}</dd></div>
        <div><dt>{copy.text('violations')}</dt><dd>{session.hard_violations ?? '—'}</dd></div>
      </dl>
      {canAbort && !confirming && (
        <div><button type="button" disabled={writeBlocked} onClick={() => setConfirming(true)}>{copy.text('abort')}</button></div>
      )}
      {canAbort && confirming && (
        <form className="v2-stack" noValidate onSubmit={async event => {
          event.preventDefault();
          if (inFlight.current || writeBlocked) return;
          if (!note.trim()) {
            setInvalid(true);
            noteInput.current?.focus();
            return;
          }
          inFlight.current = true;
          setBusy(true);
          try {
            await abort(session.session_id, note.trim());
          } finally {
            setBusy(false);
            inFlight.current = false;
          }
        }}>
          <label htmlFor={noteId}>{copy.text('note')}</label>
          <textarea
            ref={noteInput} id={noteId} rows={2} maxLength={2000} required disabled={busy || writeBlocked}
            aria-invalid={invalid} aria-describedby={invalid ? noteId + '-error' : undefined}
            value={note} onChange={event => { setNote(event.target.value); setInvalid(false); }}
          />
          {invalid && <div id={noteId + '-error'} role="alert">{copy.text('noteMissing')}</div>}
          <div className="v2-line">
            <button className="primary" type="submit" disabled={busy || writeBlocked}>{copy.text('confirm')}</button>
            <button type="button" disabled={busy} onClick={() => {
              setConfirming(false);
              setNote('');
              setInvalid(false);
            }}>{copy.text('cancel')}</button>
          </div>
        </form>
      )}
    </div>
  );
}
