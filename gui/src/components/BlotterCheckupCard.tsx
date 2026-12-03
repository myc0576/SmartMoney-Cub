import { useEffect, useRef, useState } from 'react';
import { apiStatus, readFileAsBase64, v2 } from '../api';
import { formatNumber, useLocale } from '../i18n';
import { v2Copy } from '../locales/v2';
import type { AttributionDimension, BlotterCheckup, V2Metric, V2Metrics } from '../types';
import { Badge, Empty, Panel } from './common';

type Copy = ReturnType<typeof v2Copy>;
const safety = 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE';
const maxUploadBytes = 2 * 1024 * 1024;
const formats = ['.csv', '.tsv', '.xlsx', '.xls', '.json', '.pdf'];
const capabilities = [
  'stock_picking', 'entry_timing', 'initial_sizing', 'scaling_in',
  'size_adjusting', 'scaling_out', 'exit_timing',
];
const biasKeys = [
  'disposition_effect', 'post_loss_sizing_tilt', 'overtrading_burst', 'profit_giveback',
];

export function V2MetricList({ values, copy }: { values: V2Metrics; copy: Copy }) {
  const items = Object.entries(values).filter(([, value]) => value != null);
  if (!items.length) return <span className="muted">{copy.text('noMetrics')}</span>;
  return (
    <dl className="v2-metrics">
      {items.map(([key, value]) => (
        <div key={key}>
          <dt>{copy.label(key)}</dt>
          <dd><MetricValue value={value} copy={copy} /></dd>
        </div>
      ))}
    </dl>
  );
}

function MetricValue({ value, copy }: { value: V2Metric; copy: Copy }) {
  if (value == null) return <>—</>;
  if (Array.isArray(value)) {
    return <ol className="v2-list">{value.map((item, index) =>
      <li key={index}><MetricValue value={item} copy={copy} /></li>)}</ol>;
  }
  if (typeof value === 'object') return <V2MetricList values={value} copy={copy} />;
  if (typeof value === 'number') return <span className="v2-number">{formatNumber(value, undefined, 4)}</span>;
  if (typeof value === 'boolean') return <>{copy.label(String(value))}</>;
  return <>{copy.label(value)}</>;
}

function AttributionAndStyle({ report, copy }: { report: BlotterCheckup; copy: Copy }) {
  const { attribution, style_profile: style } = report;
  const profiles = style?.profiles;
  const episodes = Object.entries(attribution?.episodes ?? {});
  return (
    <>
      <section className="v2-stack">
        <h3>{copy.text('matrix')}</h3>
        {capabilities.map(key => (
          <AttributionRow key={key} dimension={key} copy={copy} support={attribution?.capability_matrix?.[key]}
            rows={episodes.map(([id, entry]) => [id, entry[key]] as const).filter(([, entry]) => entry)} />
        ))}
      </section>
      <section className="v2-stack">
        <h3>{copy.text('style')}</h3>
        <V2MetricList values={{ status: style?.status, descriptive_episodes: style?.descriptive_episodes, sample_count: style?.sample_count }} copy={copy} />
        {isMetrics(profiles) && Object.entries(profiles).map(([key, profile]) => isMetrics(profile) && (
          <details key={key} className="v2-item v2-details">
            <summary>{copy.label(key)}</summary>
            <V2MetricList values={{ thresholds: profile.thresholds, buckets: profile.buckets, data_missing: profile.data_missing }} copy={copy} />
          </details>
        ))}
      </section>
    </>
  );
}

function isMetrics(value: V2Metric | undefined): value is V2Metrics {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function AttributionRow({ dimension, copy, support, rows }: {
  dimension: string;
  copy: Copy;
  support?: V2Metrics;
  rows: (readonly [string, AttributionDimension])[];
}) {
  const [open, setOpen] = useState(false);
  const counts = new Map<string, number>();
  for (const [, entry] of rows) counts.set(entry.status, (counts.get(entry.status) ?? 0) + 1);
  const measured = rows.filter(([, entry]) => Object.keys(entry).some(key => key !== 'status' && entry[key] != null));
  return (
    <div className="v2-item" data-attribution={dimension}>
      <div className="v2-line">
        <strong>{copy.label(dimension)}</strong>
        {[...counts].map(([status, count]) => (
          <Badge key={status} kind={status === 'ok' ? 'ok' : 'warn'}>
            {copy.label(status)} <span className="v2-number">{count}</span>
          </Badge>
        ))}
        {!counts.size && <span className="muted">{copy.text('noMetrics')}</span>}
      </div>
      {support && <V2MetricList values={support} copy={copy} />}
      {!!measured.length && (
        <details className="v2-details" onToggle={event => setOpen(event.currentTarget.open)}>
          <summary>{copy.text('metrics')}</summary>
          {open && <ul className="v2-list">{measured.map(([id, { status, ...metrics }]) => (
            <li key={id}><code>{id}</code> · {copy.label(status)}<V2MetricList values={metrics} copy={copy} /></li>
          ))}</ul>}
        </details>
      )}
    </div>
  );
}

export function CheckupInsights() {
  const [locale] = useLocale();
  const copy = v2Copy(locale);
  const [open, setOpen] = useState(false);
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<BlotterCheckup | null>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'denied' | 'failure'>('loading');

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setStatus('loading');
    v2.blotterCheckup(controller.signal).then(report => {
      if (controller.signal.aborted) return;
      setResult(report);
      setStatus('ready');
    }).catch(error => {
      if (!controller.signal.aborted) setStatus(apiStatus(error) === 403 ? 'denied' : 'failure');
    });
    return () => controller.abort();
  }, [open, revision]);

  return (
    <details className="panel v2-details" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{copy.text('insight')}</summary>
      {open && (
        <div className="v2-stack">
          {status === 'loading' && <div role="status">{copy.text('running')}</div>}
          {(status === 'denied' || status === 'failure') && (
            <div className="v2-line" role="status">
              {copy.text(status)}
              {status === 'failure' && <button type="button" onClick={() => setRevision(value => value + 1)}>{copy.text('retry')}</button>}
            </div>
          )}
          {status === 'ready' && (
            result?.summary?.fill_count
              ? <AttributionAndStyle report={result} copy={copy} />
              : <Empty text={copy.text('empty')} />
          )}
        </div>
      )}
    </details>
  );
}

export function BlotterCheckupCard() {
  const [locale] = useLocale();
  const copy = v2Copy(locale);
  const input = useRef<HTMLInputElement>(null);
  const inFlight = useRef(false);
  const [market, setMarket] = useState('CN-A');
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<'unsupported' | 'tooLarge' | 'unavailable' | 'denied' | 'failure' | null>(null);
  const [result, setResult] = useState<BlotterCheckup | null>(null);
  const restricted = error === 'denied' || error === 'unavailable';

  async function run(file?: File) {
    if (inFlight.current || restricted) return;
    if (file && !formats.some(ext => file.name.toLowerCase().endsWith(ext))) {
      setError('unsupported');
      return;
    }
    if (file && file.size > maxUploadBytes) {
      setError('tooLarge');
      return;
    }
    inFlight.current = true;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const report = await v2.runBlotterCheckup(file
        ? { filename: file.name, content_base64: await readFileAsBase64(file), market }
        : { use_workspace: true });
      if (!report?.summary || report.safety !== safety) {
        setError('unavailable');
        return;
      }
      setResult(report);
    } catch (failure) {
      const code = apiStatus(failure);
      setError(code === 403 ? 'denied' : code === 404 ? 'unavailable' : code === 413 ? 'tooLarge' : 'failure');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  return (
    <Panel title={copy.text('title')}>
      <div className="v2-stack" data-testid="blotter-checkup">
        <div
          className={'drop v2-drop' + (dragging ? ' over' : '')}
          onDragOver={event => { event.preventDefault(); if (!busy && !restricted) setDragging(true); }}
          onDragLeave={() => setDragging(false)}
          onDrop={event => {
            event.preventDefault();
            setDragging(false);
            const file = event.dataTransfer.files[0];
            if (file) void run(file);
          }}
        >
          <div className="v2-line">
            <button className="primary" type="button" disabled={busy || restricted} onClick={() => input.current?.click()}>
              {copy.text('upload')}
            </button>
            <label className="v2-line">
              {copy.text('market')}
              <select value={market} disabled={busy || restricted} onChange={event => setMarket(event.target.value)}>
                <option value="CN-A">{copy.text('cn')}</option>
                <option value="HK">{copy.text('hk')}</option>
                <option value="US">{copy.text('us')}</option>
              </select>
            </label>
            <button type="button" disabled={busy || restricted} onClick={() => { void run(); }}>{copy.text('workspace')}</button>
          </div>
          <input
            type="file" hidden ref={input} aria-label={copy.text('upload')} data-testid="blotter-file"
            accept={formats.join(',')} disabled={busy || restricted} onChange={event => {
              const file = event.target.files?.[0];
              event.target.value = '';
              if (file) void run(file);
            }}
          />
          <small>{copy.text('formats')}</small>
        </div>
        {busy && <div role="status">{copy.text('running')}</div>}
        {error && <div className="notice" role="alert">{copy.text(error)}</div>}
        {result && <CheckupReport report={result} copy={copy} />}
        <footer className="muted v2-safety">
          <code>{safety}</code>
          <div>{copy.text('safety')}</div>
        </footer>
      </div>
    </Panel>
  );
}

function CheckupReport({ report, copy }: { report: BlotterCheckup; copy: Copy }) {
  const [locale] = useLocale();
  const percentage = (ratio: number | null) => ratio == null ? '—' : new Intl.NumberFormat(locale, {
    style: 'percent', maximumFractionDigits: 1,
  }).format(ratio);
  const { summary } = report;
  const issues = [...(summary.blocking_errors ?? []), ...(summary.warnings ?? [])];
  return (
    <>
      <section className="v2-stack">
        <h3>{copy.text('conclusions')}</h3>
        {report.plain_summary_bullets?.length > 0
          ? <ul className="v2-list">{report.plain_summary_bullets.map((bullet, i) => <li key={i}>{bullet}</li>)}</ul>
          : <Empty text={copy.text('empty')} />}
        <dl className="v2-kpis">
          <div><dt>{copy.text('fills')}</dt><dd>{formatNumber(summary.fill_count, locale, 0)}</dd></div>
          <div><dt>{copy.text('closed')}</dt><dd>{formatNumber(summary.closed_episodes, locale, 0)}</dd></div>
          <div><dt>{copy.text('win')}</dt><dd>{percentage(summary.win_rate)}</dd></div>
          <div><dt>{copy.text('fees')}</dt><dd>{percentage(summary.fees_known_ratio)}</dd></div>
        </dl>
        <small className="muted">{copy.text('sampleNote')} <span className="v2-number">{summary.open_right_censored}</span></small>
        {issues.length > 0 && (
          <div className="notice"><strong>{copy.text('issues')}</strong>
            <ul className="v2-list">{issues.map((issue, i) => (
              <li key={i}>{issue.row != null && <span className="v2-number">{copy.text('row')} {issue.row} · </span>}
                {issue.detail || copy.label(issue.code)}
              </li>
            ))}</ul>
          </div>
        )}
      </section>
      <AttributionAndStyle report={report} copy={copy} />
      <section className="v2-stack">
        <h3>{copy.text('biases')}</h3>
        <V2MetricList values={Object.fromEntries(biasKeys.map(key => [key, report.behavioral_biases?.[key] ?? null]))} copy={copy} />
      </section>
    </>
  );
}
