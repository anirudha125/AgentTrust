import { Activity, ArrowDownLeft, ArrowRight, ArrowUpRight, CircleAlert, Clock3, LayoutGrid, ListChecks, LoaderCircle, RotateCcw, Send, ShieldCheck, Sparkles, Wallet } from 'lucide-react'
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { api, ApiError, money, requestId, type Evaluation, type Payment, type Proposal, type Receipt, type Session, type Trajectory } from './api'
import { AssistantMarkdown } from './AssistantMarkdown'
import { Context, EvaluationPanel, Ledger, Panel, Review, Timeline } from './panels'

const views = [
  { id: 'workspace', title: 'Workspace', icon: LayoutGrid },
  { id: 'transactions', title: 'Transactions', icon: Wallet },
  { id: 'activity', title: 'Activity', icon: Activity },
  { id: 'evaluation', title: 'Evaluation', icon: ListChecks },
] as const
type View = typeof views[number]['id']
type ChatLine = { id: string; role: 'user' | 'assistant'; text: string; mode?: Session['mode'] }
const modeName = { guided: 'Guided Demo Mode', live: 'Local Live AI Mode', public_live: 'Live AI Mode' }
const receiptKey = 'agenttrust.receipt-ids'
const exampleLabels = ['List payments', 'Look up a payment', 'Prepare $3 refund', 'Check merchant isolation',
  'Check refund eligibility', 'Prepare $2 refund', 'Test policy escalation']

function currentView(): View {
  return views.find(view => '#' + view.id === window.location.hash)?.id ?? 'workspace'
}

function receiptIds(): string[] {
  try {
    const ids: unknown = JSON.parse(sessionStorage.getItem(receiptKey) ?? '[]')
    return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === 'string').slice(0, 30) : []
  } catch {
    return []
  }
}

function storeReceipts(receipts: Receipt[]) {
  try { sessionStorage.setItem(receiptKey, JSON.stringify(receipts.map(row => row.proposal_id))) } catch { /* Optional browser storage. */ }
}

function errorText(error: unknown): string {
  return error instanceof ApiError ? error.message : 'Could not reach the local API. Check the connection and try again.'
}

export function App() {
  const [view, setView] = useState(currentView)
  const [session, setSession] = useState<Session | null>(null)
  const [payments, setPayments] = useState<Payment[]>([])
  const [pending, setPending] = useState<Proposal | null>(null)
  const [trace, setTrace] = useState<Trajectory | null>(null)
  const [report, setReport] = useState<Evaluation | null>(null)
  const [reportError, setReportError] = useState('')
  const [receipts, setReceipts] = useState<Receipt[]>([])
  const [selectedReceipt, setSelectedReceipt] = useState('')
  const [lines, setLines] = useState<ChatLine[]>([])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [expired, setExpired] = useState(false)
  const action = useRef(false)
  const retry = useRef<{ text: string; id: string } | null>(null)
  const chatLog = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const change = () => setView(currentView())
    window.addEventListener('hashchange', change)
    return () => window.removeEventListener('hashchange', change)
  }, [])

  useEffect(() => {
    if (chatLog.current) chatLog.current.scrollTop = chatLog.current.scrollHeight
  }, [lines, busy])

  function addReceipt(receipt: Receipt) {
    setReceipts(previous => {
      const next = [receipt, ...previous.filter(row => row.proposal_id !== receipt.proposal_id)]
      storeReceipts(next)
      return next
    })
    setSelectedReceipt(receipt.proposal_id)
  }

  function clearWorkspace() {
    setPayments([]); setPending(null); setTrace(null); setLines([]); setDraft('')
    setReceipts([]); setSelectedReceipt(''); storeReceipts([])
    retry.current = null
  }

  async function sync() {
    // The API protects all workspace requests with the same session lock.
    setSession(await api.sessionStatus())
    setPayments(await api.payments())
    setPending(await api.pending())
    setTrace(await api.trajectory())
  }

  async function evaluate() {
    setReportError('')
    try { setReport(await api.evaluation()) } catch (error) { setReportError(errorText(error)) }
  }

  async function run(activity: string, task: () => Promise<void>) {
    if (action.current) return
    action.current = true
    setBusy(activity)
    setNotice('')
    try {
      await task()
    } catch (error) {
      if (error instanceof ApiError && error.code === 'session_not_found') {
        clearWorkspace()
        setSession(null)
        setExpired(true)
        setNotice('This workspace expired. Start a new session to continue.')
      } else if (error instanceof ApiError && ['mode_changed', 'live_paused', 'live_unavailable'].includes(error.code)) {
        try { setSession(await api.sessionStatus()) } catch { /* The notice offers a manual refresh. */ }
        setNotice(error.message)
      } else {
        setNotice(errorText(error))
      }
    } finally {
      action.current = false
      setBusy('')
    }
  }

  function open() {
    return run('Opening workspace', async () => {
      setSession(await api.session())
      setExpired(false)
      await sync()
      const saved: Receipt[] = []
      for (const id of receiptIds()) {
        try { saved.push(await api.receipt(id)) } catch (error) {
          if (!(error instanceof ApiError) || error.code !== 'receipt_not_found') throw error
        }
      }
      storeReceipts(saved)
      setReceipts(saved)
      setSelectedReceipt(saved[0]?.proposal_id ?? '')
    })
  }

  useEffect(() => {
    void open()
    void evaluate()
  }, [])

  function send(text: string) {
    const message = text.trim()
    if (!message || pending || !session || action.current) return
    const previous = retry.current?.text === message ? retry.current : null
    const id = previous?.id ?? requestId()
    retry.current = { text: message, id }
    setDraft(message)
    if (!previous) setLines(current => [...current, { id, role: 'user', text: message }])
    void run('Agent is working', async () => {
      const reply = await api.chat(message, id, session.mode)
      setDraft('')
      retry.current = null
      if (reply.message) {
        const text = reply.message
        setLines(current => [...current, { id: reply.run_id, role: 'assistant', text, mode: reply.mode }])
      }
      setPending(reply.pending_proposal)
      await sync()
    })
  }

  function decide(decision: 'approve' | 'reject') {
    if (!pending || (decision === 'approve' && pending.policy?.decision !== 'STANDARD_REVIEW')) return
    const id = pending.proposal_id
    void run(decision === 'approve' ? 'Approving refund' : 'Rejecting refund', async () => {
      addReceipt(await api.decide(id, decision))
      setPending(null)
      await sync()
    })
  }

  function refresh() {
    if (!session) { void open(); return }
    void run('Refreshing workspace', async () => {
      if (pending) {
        try { addReceipt(await api.receipt(pending.proposal_id)) } catch (error) {
          if (!(error instanceof ApiError) || error.code !== 'receipt_not_found') throw error
        }
      }
      await sync()
    })
  }

  function reset() {
    void run('Resetting workspace', async () => {
      setSession(await api.reset())
      clearWorkspace()
      await sync()
    })
  }

  function switchMode(targetMode: 'guided' | 'public_live') {
    if (!session || action.current || busy) return
    if (targetMode === session.mode) return
    if (targetMode === 'public_live' && (!session.guided_fallback_available || session.live_paused)) return
    void run(targetMode === 'guided' ? 'Switching to Guided Demo Mode' : 'Switching to Live AI Mode', async () => {
      setSession(await api.setMode(targetMode))
      setExpired(false)
      clearWorkspace()
      await sync()
    })
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    send(draft)
  }

  const receipt = receipts.find(row => row.proposal_id === selectedReceipt) ?? receipts[0] ?? null
  const isLive = Boolean(session && session.mode !== 'guided')
  const canUsePublicLive = Boolean(session?.guided_fallback_available && !session?.live_paused)
  const scope = session?.merchant ?? 'Merchant workspace'
  const canChat = Boolean(session && !pending && !busy &&
    (session.mode !== 'public_live' || session.remaining_live_requests !== 0))
  const captured = payments.filter(row => ['succeeded', 'refunded'].includes(row.status)).reduce((total, row) => total + row.amount_cents, 0)
  const heading = views.find(entry => entry.id === view)?.title

  return <div className="app-shell">
    <aside className="sidebar">
      <a href="#workspace" className="brand"><span className="brand-symbol"><ShieldCheck size={23} /></span><span>AgentTrust<small>PAYMENT OPERATIONS</small></span></a>
      <nav aria-label="Dashboard sections">
        {views.map(({ id, title, icon: Icon }) => <a key={id} href={`#${id}`} className={view === id ? 'nav-active' : ''}
          aria-current={view === id ? 'page' : undefined}><Icon size={19} /> <span>{title}</span></a>)}
      </nav>
      <div className="sidebar-mode">
        <span className="mode-icon"><ShieldCheck size={19} /></span>
        <h2>{isLive ? 'Live Groq workspace' : 'Guided workspace'}</h2>
        <p>{isLive ? 'Live Groq model with synthetic payments.' : 'Scripted example model with synthetic payments—no external LLM calls.'}</p>
      </div>
    </aside>

    <div className="workspace">
      <header className="topbar">
        <div className="breadcrumb"><span>{scope}</span><span className="crumb-separator">/</span><strong>{heading}</strong></div>
        <div className="topbar-actions">
          <div className="mode-switch" role="group" aria-label="Session mode">
            <button
              type="button"
              className={`mode-option${isLive ? ' mode-option-active' : ''}`}
              aria-pressed={isLive}
              disabled={!session || !!busy || (!isLive && !canUsePublicLive)}
              title={!session ? 'Connecting…'
                : session.live_paused ? 'Live AI Mode is paused by the server'
                  : (!isLive && !session.guided_fallback_available) ? 'Live AI Mode is unavailable in this environment'
                    : 'Switch to Groq-backed Live AI Mode'}
              onClick={() => switchMode('public_live')}
            >
              <span className={`status-dot${session?.live_paused ? ' paused' : !isLive && !canUsePublicLive ? ' off' : ''}`} />
              <span>{session?.mode === 'live' ? 'Local Live AI Mode' : 'Live AI Mode'}</span>
              {session?.live_paused && <span className="mode-tag">Paused</span>}
              {!isLive && session && !session.live_paused && !session.guided_fallback_available && <span className="mode-tag">Unavailable</span>}
            </button>
            <button
              type="button"
              className={`mode-option${session?.mode === 'guided' ? ' mode-option-active' : ''}`}
              aria-pressed={session?.mode === 'guided'}
              disabled={!session || !!busy || session.mode === 'live'}
              title={session?.mode === 'live' ? 'Local live workspace' : 'Switch to scripted Guided Demo Mode'}
              onClick={() => switchMode('guided')}
            >
              <span className={`status-dot${session?.mode === 'guided' ? ' guided' : ' off'}`} />
              <span>Guided Demo Mode</span>
            </button>
          </div>
          <button type="button" className="reset-button" disabled={!session || !!busy} onClick={reset}><RotateCcw size={16} /><span>Reset session</span></button>
        </div>
      </header>

      <main className="content">
        <div className="page-head">
          <div><p className="eyebrow"><span /> {scope}</p>
            <h1>{view === 'workspace' ? 'Payment operations' : heading}</h1>
            <p>{view === 'workspace' ? 'Inspect payments, review refunds, and follow the agent’s execution.'
              : view === 'transactions' ? 'View the synthetic payments available to this merchant.'
                : view === 'activity' ? 'Inspect model activity, tool calls, and context decisions.'
                  : 'Review the measured results of the offline execution scenarios.'}</p>
          </div>
          {view === 'workspace' && <a className="head-link" href="#activity"><Activity size={17} /> View activity <ArrowUpRight size={16} /></a>}
        </div>
        {session?.mode === 'guided' && <p className="mobile-mode-note">Scripted model · synthetic payments · real execution harness</p>}
        <p className="mb-2 text-sm">Use synthetic examples only. Do not submit real payment details or personal information.</p>
        {busy.startsWith('Switching') && <p className="working mb-2" role="status"><LoaderCircle size={15} className="animate-spin" /> {busy}…</p>}
        {session?.live_paused && <p className="mb-2 text-sm" role="status">Live inference is paused. This workspace uses scripted examples.</p>}
        {session?.mode === 'public_live' && <p className="mb-3 text-sm" role="status">
          Live AI Mode (Groq <code>openai/gpt-oss-20b</code>) · Remaining live provider requests: <strong>{session.remaining_live_requests ?? 'Unavailable'}</strong>
        </p>}
        {session?.mode === 'guided' && <p className="mb-3 text-sm text-[#53647a]" role="status">
          Guided Demo Mode uses scripted example queries and makes no external LLM requests.
          {canUsePublicLive && session.remaining_live_requests != null &&
            <> Remaining Live AI requests: <strong>{session.remaining_live_requests}</strong>.</>}
        </p>}

        {notice && <div className="notice" role="alert"><CircleAlert size={19} /><span>{notice}</span>
          <button className="secondary-button" onClick={refresh} disabled={!!busy}>{expired ? 'Start new session' : 'Refresh workspace'}</button></div>}
        {busy && <p className="sr-only" role="status">{busy}</p>}

        {view === 'workspace' && <>
          <div className="summary-grid">
            <div className="summary-card"><span className="summary-icon blue"><Wallet size={20} /></span>
              <div><p>Merchant payments</p><strong>{session ? payments.length : '—'}</strong></div></div>
            <div className="summary-card"><span className="summary-icon teal"><ArrowDownLeft size={21} /></span>
              <div><p>Captured volume</p><strong>{payments.length ? money(captured, payments[0].currency) : '—'}</strong></div></div>
            <div className="summary-card"><span className="summary-icon amber"><Clock3 size={20} /></span>
              <div><p>Pending review</p><strong>{pending ? money(pending.amount_cents, pending.currency) : session ? 'None' : '—'}</strong></div></div>
          </div>

          <div className={`work-grid${pending ? ' review-first' : ''}`}>
            <Panel title="Agent workspace" subtitle="Payment lookup and refund proposals" icon={<Sparkles size={19} />}
              className="chat-panel" action={trace?.events.length ? <a className="text-link compact" href="#activity"><Activity size={15} /><span>Latest run</span></a> : undefined}>
              <div className="chat-history" ref={chatLog} role="log" aria-label="Agent conversation">
                {!lines.length && <div className="chat-empty">
                  <div className="chat-orb"><Sparkles size={24} /></div>
                  <h3>What would you like to check?</h3>
                  <p>Look up a payment, check refund eligibility, or prepare a refund for human review.</p>
                </div>}
                {lines.map(line => <div key={line.id} className={`chat-line ${line.role}`}>
                  {line.role === 'assistant' && <span className="assistant-symbol"><Sparkles size={15} /></span>}
                  <div>
                    <p className="chat-author">{line.role === 'user' ? 'You' : line.mode ? modeName[line.mode] : 'AgentTrust'}</p>
                    {line.role === 'assistant' ? <AssistantMarkdown text={line.text} /> : <p className="bubble">{line.text}</p>}
                  </div>
                </div>)}
                {busy === 'Agent is working' && <p className="working"><LoaderCircle size={15} className="animate-spin" /> Running agent workflow…</p>}
              </div>
              <div className="chat-controls">
                <p className="tiny-label">Example queries</p>
                <div className="example-list">{session?.examples.map((example, index) => <button key={example}
                  title={example} onClick={() => send(example)} disabled={!canChat}>{exampleLabels[index] ?? example}<ArrowUpRight size={13} /></button>)}</div>
                <form className="composer" onSubmit={submit}>
                  <label htmlFor="chat-message" className="sr-only">Message</label>
                  <input id="chat-message" placeholder={pending ? 'Review the pending refund first' : 'Ask about a payment…'}
                    maxLength={1500} value={draft} onChange={event => setDraft(event.target.value)} disabled={!canChat} />
                  <button type="submit" className="primary-button send-button" disabled={!canChat || !draft.trim()}><Send size={16} /><span>Send</span></button>
                </form>
              </div>
            </Panel>

            <div className="side-panels">
              <Review pending={pending} receipt={receipt} decide={decide} busy={!!busy} />
              {receipts.length > 1 && <div className="receipt-selector"><label htmlFor="saved-receipts">Stored receipts</label>
                <select id="saved-receipts" value={receipt?.proposal_id} onChange={event => setSelectedReceipt(event.target.value)}>
                  {receipts.map(row => <option key={row.proposal_id} value={row.proposal_id}>{row.status} · {money(row.amount_cents, row.currency)} · {row.proposal_id.slice(0, 8)}</option>)}
                </select></div>}
              <Context trace={trace} />
            </div>
          </div>
          <Ledger payments={payments} merchant={session?.merchant} preview />
        </>}
        {view === 'transactions' && <Ledger payments={payments} merchant={session?.merchant} />}
        {view === 'activity' && <div className="activity-grid"><Timeline trace={trace} /><Context trace={trace} /></div>}
        {view === 'evaluation' && <EvaluationPanel report={report} error={reportError} retry={() => void evaluate()} />}
        {view !== 'workspace' && <a className="back-link" href="#workspace">Open agent workspace <ArrowRight size={16} /></a>}
      </main>
    </div>
  </div>
}
