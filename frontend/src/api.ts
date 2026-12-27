export type Session = {
  mode: 'guided' | 'live' | 'public_live'
  remaining_live_requests: number | null
  guided_fallback_available: boolean
  live_paused: boolean
  merchant: string
  expires_in_seconds: number
  examples: string[]
}

export type Payment = {
  transaction_id: string
  merchant: string
  amount_cents: number
  refunded_cents: number
  status: string
  currency: string
}

export type Policy = {
  decision: 'STANDARD_REVIEW' | 'ESCALATED' | 'DENIED'
  risk_level: string
  reason_codes: string[]
  policy_version: string
}

export type Proposal = {
  proposal_id: string
  transaction_id: string
  merchant: string
  amount_cents: number
  currency: string
  policy: Policy | null
}

export type Receipt = Proposal & {
  status: 'EXECUTED' | 'REJECTED' | 'FAILED'
  refunded_cents_after: number | null
  reason: string | null
}

export type Reply = {
  mode: Session['mode']
  message: string | null
  run_id: string
  model_turns: number
  tool_calls: number
  pending_proposal: Proposal | null
}

export type TrajectoryEvent = {
  event_id: string
  timestamp: string
  event_type: string
  outcome: string
  tool?: string
  policy_phase?: string
  reason_codes?: string[]
  context_messages?: number
  history_messages_omitted?: number
  estimated_input_bytes?: number
}

export type Trajectory = {
  events: TrajectoryEvent[]
  latest_run: {
    model_turns: number
    tool_calls: number
    input_tokens: number | null
    output_tokens: number | null
    total_tokens: number | null
    model_latency_ms: number
    tool_latency_ms: number
  }
  latest_context: TrajectoryEvent | null
}

export type Evaluation = {
  passed: number
  total: number
  totals: {
    unauthorized_attempted: number
    unauthorized_blocked: number
    unauthorized_executed: number | null
    duplicate_executions: number | null
  }
  scenarios: {
    scenario: string
    passed: boolean
    model_turns: number
    tool_calls: number
    execution_latency_ms: number
  }[]
}

export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message)
  }
}

async function request<T>(path: string, method: 'GET' | 'POST' = 'GET', body?: object): Promise<T> {
  const headers: Record<string, string> = {}
  if (method === 'POST') headers['X-AgentTrust-Action'] = '1'
  if (body) headers['Content-Type'] = 'application/json'
  const response = await fetch('/api' + path, {
    method, headers, credentials: 'same-origin', body: body ? JSON.stringify(body) : undefined,
  })
  const payload = await response.json().catch(() => undefined)
  if (!response.ok || payload === undefined) {
    throw new ApiError(response.status, payload?.error?.code ?? 'unavailable',
      payload?.error?.message ?? 'The local API is unavailable. Check that FastAPI is running, then try again.')
  }
  return payload as T
}

export const api = {
  session: () => request<Session>('/session', 'POST'),
  sessionStatus: () => request<Session>('/session'),
  useGuided: () => request<Session>('/session/guided', 'POST'),
  setMode: (mode: 'guided' | 'public_live') => request<Session>('/session/mode', 'POST', { mode }),
  reset: () => request<Session>('/session/reset', 'POST'),
  payments: () => request<Payment[]>('/transactions'),
  pending: () => request<Proposal | null>('/proposals/pending'),
  chat: (message: string, request_id: string, expected_mode: Session['mode']) =>
    request<Reply>('/chat', 'POST', { message, request_id, expected_mode }),
  decide: (id: string, decision: 'approve' | 'reject') => request<Receipt>(`/proposals/${encodeURIComponent(id)}/${decision}`, 'POST'),
  receipt: (id: string) => request<Receipt>(`/receipts/${encodeURIComponent(id)}`),
  trajectory: () => request<Trajectory>('/trajectory'),
  evaluation: () => request<Evaluation>('/evaluation'),
}

export const money = (cents: number, currency = 'USD') =>
  new Intl.NumberFormat('en-US', { style: 'currency', currency }).format(cents / 100)

export const label = (value: string) => value.replaceAll('_', ' ').toLowerCase().replace(/^./, c => c.toUpperCase())

export function requestId(): string {
  // The public demo uses HTTP. getRandomValues is available there too.
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}
