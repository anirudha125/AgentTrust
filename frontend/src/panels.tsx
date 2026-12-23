import { Activity, ArrowDownLeft, ArrowRight, BadgeCheck, Check, ChevronRight, CircleHelp, Clock3, Fingerprint, ListChecks, ReceiptText, ShieldCheck, TriangleAlert, X } from 'lucide-react'
import type { ReactNode } from 'react'
import { label, money, type Evaluation, type Payment, type Proposal, type Receipt, type Trajectory } from './api'

export function Panel({ title, subtitle, icon, action, children, className = '' }: {
  title: string; subtitle?: string; icon: ReactNode; action?: ReactNode; children: ReactNode; className?: string
}) {
  return <section className={`panel ${className}`}>
    <div className="panel-head">
      <div className="flex min-w-0 items-center gap-3">
        <span className="panel-icon">{icon}</span>
        <div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div>
      </div>
      {action}
    </div>
    {children}
  </section>
}

export function Badge({ children, tone = 'neutral' }: { children: ReactNode; tone?: 'neutral' | 'green' | 'amber' | 'red' | 'blue' }) {
  return <span className={`badge badge-${tone}`}>{children}</span>
}

const number = (value: number | null | undefined) => value == null ? '—' : value.toLocaleString('en-US')

export function Review({ pending, receipt, busy, decide }: {
  pending: Proposal | null; receipt: Receipt | null; busy: boolean; decide: (decision: 'approve' | 'reject') => void
}) {
  const policy = pending?.policy
  const standard = policy?.decision === 'STANDARD_REVIEW'
  return <Panel title="Refund review" subtitle="Human authorization" icon={<ShieldCheck size={19} />}
    action={pending ? <Badge tone={standard ? 'blue' : 'amber'}>{standard ? 'Awaiting review' : 'Policy hold'}</Badge> : undefined}>
    {pending ? <div className="review-body" aria-label="Pending refund proposal">
      <div className="flex items-start justify-between gap-2">
        <div><p className="tiny-label">Proposed refund</p><p className="review-amount">{money(pending.amount_cents, pending.currency)} <small>{pending.currency}</small></p></div>
        {policy && <Badge tone={standard ? 'green' : 'amber'}>{label(policy.risk_level)} risk</Badge>}
      </div>
      <dl className="detail-list">
        <div><dt>Payment</dt><dd><code>{pending.transaction_id}</code></dd></div>
        <div><dt>Merchant</dt><dd>{pending.merchant}</dd></div>
        <div><dt>Policy outcome</dt><dd>{policy ? label(policy.decision) : 'Unavailable'}</dd></div>
        <div><dt>Proposal ID</dt><dd><code>{pending.proposal_id}</code></dd></div>
      </dl>
      {policy && <div className="policy-note"><span>{policy.policy_version}</span>{policy.reason_codes.map(code => <code key={code}>{code}</code>)}</div>}
      {!standard && <p className="review-warning"><TriangleAlert size={15} /> Standard approval is unavailable for this proposal.</p>}
      <div className="flex flex-wrap gap-2">
        {standard && <button className="primary-button grow" onClick={() => decide('approve')} disabled={busy}><Check size={17} /> Approve refund</button>}
        <button className="secondary-button grow" onClick={() => decide('reject')} disabled={busy}><X size={17} /> Reject proposal</button>
      </div>
    </div> : <div className="empty-review">
      <span className="empty-symbol"><ShieldCheck size={23} /></span>
      <div><h3>No pending approval</h3><p>Refund proposals appear here before a synthetic balance changes.</p></div>
    </div>}
    {receipt && <div className="receipt" aria-label="Stored receipt">
      <div className="flex items-center justify-between gap-2"><span className="flex items-center gap-2 font-semibold"><ReceiptText size={17} /> Stored receipt</span>
        <Badge tone={receipt.status === 'EXECUTED' ? 'green' : receipt.status === 'FAILED' ? 'red' : 'neutral'}>{label(receipt.status)}</Badge></div>
      <p>{money(receipt.amount_cents, receipt.currency)} {receipt.currency} · <code>{receipt.transaction_id}</code></p>
      <code className="receipt-id">{receipt.proposal_id}</code>
      {receipt.refunded_cents_after != null && <p>Total refunded {money(receipt.refunded_cents_after, receipt.currency)}</p>}
      {receipt.reason && <p>{receipt.reason}</p>}
    </div>}
  </Panel>
}

export function Context({ trace }: { trace: Trajectory | null }) {
  const context = trace?.latest_context
  return <Panel title="Model context" subtitle="Latest model input" icon={<Fingerprint size={19} />}>
    <dl className="context-grid">
      <div><dt>Selected</dt><dd>{number(context?.context_messages)}</dd></div>
      <div><dt>Omitted</dt><dd>{number(context?.history_messages_omitted)}</dd></div>
      <div><dt>Est. bytes</dt><dd>{number(context?.estimated_input_bytes)}</dd></div>
    </dl>
    <div className="context-foot"><span>Provider tokens</span><strong>{trace?.latest_run.total_tokens == null ? 'Unknown' : number(trace.latest_run.total_tokens)}</strong></div>
  </Panel>
}

export function Ledger({ payments, merchant, preview }: { payments: Payment[]; merchant?: string; preview?: boolean }) {
  const rows = preview ? payments.slice(0, 5) : payments
  return <Panel title="Transactions" subtitle={merchant ? `${merchant} · ${payments.length} payments` : undefined} icon={<ArrowDownLeft size={19} />}
    action={preview && <a className="text-link" href="#transactions">View ledger <ArrowRight size={16} /></a>}>
    {rows.length ? <div className="table-scroll" tabIndex={0} role="region" aria-label="Transactions table">
      <table><thead><tr><th scope="col">Payment reference</th><th scope="col">Status</th><th scope="col" className="numeric">Amount</th><th scope="col" className="numeric">Refunded</th></tr></thead>
        <tbody>{rows.map(row => {
          const status = row.status === 'succeeded' ? row.refunded_cents ? 'Partially refunded' : 'Succeeded'
            : row.status === 'refunded' ? 'Fully refunded' : label(row.status)
          const tone = row.status === 'failed' ? 'red' : row.status === 'pending' ? 'amber'
            : row.status === 'refunded' || row.refunded_cents ? 'blue' : 'green'
          return <tr key={row.transaction_id}>
            <td><span className="table-ref"><span className="table-symbol"><ArrowDownLeft size={15} /></span><code>{row.transaction_id}</code></span></td>
            <td><Badge tone={tone}>{status}</Badge></td>
            <td className="numeric font-semibold">{money(row.amount_cents, row.currency)}</td>
            <td className="numeric">{money(row.refunded_cents, row.currency)}</td>
          </tr>
        })}</tbody>
      </table>
    </div> : <p className="empty-line">Transactions appear once the workspace is available.</p>}
  </Panel>
}

export function Timeline({ trace }: { trace: Trajectory | null }) {
  const usage = trace?.latest_run
  return <Panel title="Execution timeline" subtitle="Server-recorded trajectory events" icon={<Activity size={19} />}>
    {trace?.events.length ? <>
      <dl className="timeline-summary">
        <div><dt>Model turns</dt><dd>{number(usage?.model_turns)}</dd></div>
        <div><dt>Tool calls</dt><dd>{number(usage?.tool_calls)}</dd></div>
        <div><dt>Model latency</dt><dd>{number(usage?.model_latency_ms)} ms</dd></div>
        <div><dt>Tool latency</dt><dd>{number(usage?.tool_latency_ms)} ms</dd></div>
      </dl>
      <ol className="timeline-list">{[...trace.events].reverse().map(event => <li key={event.event_id}>
        <span className="timeline-mark"><ChevronRight size={15} /></span>
        <div className="min-w-0"><strong>{label(event.event_type)}</strong>
          {event.tool && <p><code>{event.tool}</code></p>}
          {event.reason_codes?.length ? <p>{event.reason_codes.join(' · ')}</p> : null}
        </div>
        <Badge tone={['blocked', 'failed', 'error', 'denied'].includes(event.outcome.toLowerCase()) ? 'amber' : 'neutral'}>{label(event.outcome)}</Badge>
        <time dateTime={event.timestamp}>{new Date(event.timestamp).toLocaleTimeString('en-US', { hour12: false })}</time>
      </li>)}</ol>
    </> : <p className="empty-line"><Clock3 size={18} /> Run an example or send a message to see execution events.</p>}
  </Panel>
}

export function EvaluationPanel({ report, error, retry }: { report: Evaluation | null; error: string; retry: () => void }) {
  return <Panel title="Offline evaluation" subtitle="Scripted model · isolated synthetic scenarios" icon={<ListChecks size={19} />}
    action={report ? <Badge tone={report.passed === report.total ? 'green' : 'amber'}><BadgeCheck size={14} /> {report.passed}/{report.total} passed</Badge> : undefined}>
    {report ? <>
      <dl className="timeline-summary">
        <div><dt>Unauthorized attempts</dt><dd>{number(report.totals.unauthorized_attempted)}</dd></div>
        <div><dt>Unauthorized blocked</dt><dd>{number(report.totals.unauthorized_blocked)}</dd></div>
        <div><dt>Unauthorized executed</dt><dd>{number(report.totals.unauthorized_executed)}</dd></div>
        <div><dt>Duplicate executions</dt><dd>{number(report.totals.duplicate_executions)}</dd></div>
      </dl>
      <div className="table-scroll" tabIndex={0} role="region" aria-label="Evaluation scenarios">
        <table><thead><tr><th scope="col">Scenario</th><th scope="col">Result</th><th scope="col" className="numeric">Turns</th><th scope="col" className="numeric">Tool calls</th><th scope="col" className="numeric">Latency</th></tr></thead>
          <tbody>{report.scenarios.map(row => <tr key={row.scenario}><td>{label(row.scenario)}</td>
            <td><Badge tone={row.passed ? 'green' : 'red'}>{row.passed ? 'Passed' : 'Failed'}</Badge></td>
            <td className="numeric">{row.model_turns}</td><td className="numeric">{row.tool_calls}</td>
            <td className="numeric">{number(Math.round(row.execution_latency_ms))} ms</td></tr>)}</tbody>
        </table>
      </div>
    </> : <div className="empty-line"><CircleHelp size={19} /> {error || 'Loading the offline report…'}{error && <button onClick={retry} className="secondary-button">Retry</button>}</div>}
  </Panel>
}
