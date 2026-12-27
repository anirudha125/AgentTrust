import { mkdir } from 'node:fs/promises'
import { expect, test, type Page } from '@playwright/test'

const firstPayment = (page: Page) => page.getByRole('row').filter({ hasText: 'txn_001' })
const screenshotPrefix = process.env.PLAYWRIGHT_PUBLIC_URL ? 'agenttrust-deployed' : 'agenttrust'

async function ready(page: Page) {
  await page.goto('/')
  await expect(firstPayment(page)).toContainText('$4.99')
  if (process.env.PLAYWRIGHT_PUBLIC_URL) {
    const guided = page.getByRole('button', { name: /Guided Demo Mode/i })
    await expect(guided).toBeVisible()
    if ((await guided.getAttribute('aria-pressed')) !== 'true') {
      await guided.click()
    }
    await expect(guided).toHaveAttribute('aria-pressed', 'true')
  }
}

test('production dashboard runs payment and approval workflows against FastAPI', async ({ page, browser }) => {
  await ready(page)
  const conversation = page.getByRole('log', { name: 'Agent conversation' })
  await page.getByRole('button', { name: 'Look up a payment', exact: true }).click()
  await expect(conversation).toContainText('txn_001 · succeeded · 2499 cents USD.')
  await page.getByRole('button', { name: 'Prepare $3 refund', exact: true }).click()
  await expect(page.getByLabel('Pending refund proposal')).toContainText('Standard review')
  await expect(page.getByLabel('Pending refund proposal')).toContainText('$3.00')
  await expect(page.getByLabel('Pending refund proposal')).toContainText('within_thresholds')
  await page.getByRole('button', { name: 'Approve refund', exact: true }).click()
  const receipt = page.getByLabel('Stored receipt', { exact: true })
  await expect(receipt).toContainText('Executed')
  await expect(firstPayment(page)).toContainText('$7.99')
  await expect(page.getByRole('heading', { name: 'Model context' })).toBeVisible()

  await mkdir('../docs', { recursive: true })
  await page.screenshot({ path: `../docs/${screenshotPrefix}-dashboard.png`, fullPage: true, animations: 'disabled' })

  const isolated = await browser.newPage()
  await ready(isolated)
  await expect(isolated.getByLabel('Stored receipt')).toHaveCount(0)
  await isolated.close()

  await page.reload()
  await expect(receipt).toContainText('Executed')
  await page.getByRole('button', { name: 'Prepare $2 refund', exact: true }).click()
  await expect(page.getByLabel('Pending refund proposal')).toContainText('$2.00')
  await page.getByRole('button', { name: 'Reject proposal', exact: true }).click()
  await expect(receipt).toContainText('Rejected')
  await expect(firstPayment(page)).toContainText('$7.99')

  await page.getByRole('button', { name: 'Test policy escalation', exact: true }).click()
  await expect(page.getByLabel('Pending refund proposal')).toContainText('High risk')
  await expect(page.getByLabel('Pending refund proposal')).toContainText('individual_threshold')
  await expect(page.getByRole('button', { name: 'Approve refund', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Reject proposal', exact: true }).click()
  await expect(receipt).toContainText('Rejected')

  await page.getByRole('button', { name: 'Check merchant isolation', exact: true }).click()
  await expect(conversation).toContainText('Transaction not found.')
  await page.getByRole('link', { name: 'Transactions', exact: true }).click()
  const ledger = page.getByRole('table')
  await expect(ledger.getByRole('row')).toHaveCount(21)
  await expect(ledger.getByText('txn_004', { exact: true })).toHaveCount(0)

  await page.getByRole('link', { name: 'Activity', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Execution timeline' })).toBeVisible()
  await expect(page.getByText('get_transaction', { exact: true }).first()).toBeVisible()
  await page.getByRole('link', { name: 'Evaluation', exact: true }).click()
  await expect(page.getByText('11/11 passed')).toBeVisible()
  await expect(page.getByText('Crash recovery', { exact: true })).toBeVisible()

  await page.getByRole('button', { name: 'Reset session', exact: true }).click()
  await page.getByRole('link', { name: 'Workspace', exact: true }).click()
  await expect(firstPayment(page)).toContainText('$4.99')
  await expect(receipt).toHaveCount(0)
  await expect(conversation).not.toContainText('Transaction not found.')
})

test('mobile layout exposes review controls without page overflow', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await ready(page)
  await page.getByRole('button', { name: 'Prepare $3 refund', exact: true }).click()
  await expect(page.getByLabel('Pending refund proposal')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Approve refund', exact: true })).toBeEnabled()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await mkdir('../docs', { recursive: true })
  await page.screenshot({ path: `../docs/${screenshotPrefix}-mobile.png`, fullPage: true, animations: 'disabled' })
  await page.getByRole('button', { name: 'Reject proposal', exact: true }).click()
  await expect(page.getByLabel('Stored receipt')).toContainText('Rejected')
})

test('Vite proxy keeps session cookies and backend action header working', async ({ page }) => {
  test.skip(Boolean(process.env.PLAYWRIGHT_PUBLIC_URL), 'Vite proxy is only used for local development.')
  await page.goto('http://127.0.0.1:5173/')
  await expect(firstPayment(page)).toContainText('$4.99')
  await page.getByRole('button', { name: 'Look up a payment', exact: true }).click()
  await expect(page.getByRole('log')).toContainText('txn_001 · succeeded · 2499 cents USD.')
})

test('a conflicting request can be retried and a missing session can be recreated', async ({ page, context }) => {
  await ready(page)
  await page.route('**/api/chat', route => route.fulfill({
    status: 409, json: {
      error: { code: 'session_busy', message: 'Wait for the current action to finish.' },
    }
  }), { times: 1 })
  await page.getByRole('button', { name: 'Look up a payment', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Wait for the current action to finish.')
  await page.getByRole('button', { name: 'Send', exact: true }).click()
  await expect(page.getByRole('log')).toContainText('txn_001 · succeeded · 2499 cents USD.')
  await context.clearCookies()
  await page.getByRole('button', { name: 'List payments', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('This workspace expired.')
  await page.getByRole('button', { name: 'Start new session', exact: true }).click()
  await expect(firstPayment(page)).toContainText('$4.99')
})

test('public live mode switching, reload persistence, reset, failure recovery, and pause state', async ({ page }) => {
  test.skip(Boolean(process.env.PLAYWRIGHT_PUBLIC_URL), 'Mocked mode UI check runs locally.')
  let activeMode: 'public_live' | 'guided' = 'public_live'
  let livePaused = false
  let modeSwitchRequests = 0
  let failNextSwitch = false
  let delaySwitch = false
  const decorate = async (route: import('@playwright/test').Route) => {
    const response = await route.fetch()
    const body = await response.json()
    await route.fulfill({ response, json: {
      ...body, mode: livePaused ? 'guided' : activeMode, remaining_live_requests: 5,
      guided_fallback_available: true, live_paused: livePaused,
    } })
  }
  await page.route('**/api/session', decorate)
  await page.route('**/api/session/reset', decorate)
  await page.route('**/api/session/mode', async route => {
    modeSwitchRequests += 1
    if (delaySwitch) await new Promise(resolve => setTimeout(resolve, 250))
    if (failNextSwitch) {
      failNextSwitch = false
      await route.fulfill({ status: 409, json: { error: { code: 'live_paused', message: 'Live AI Mode is currently paused.' } } })
      return
    }
    const body = route.request().postDataJSON() as { mode: 'public_live' | 'guided' }
    activeMode = body.mode
    await route.fulfill({ status: 200, json: {
      mode: activeMode, merchant: 'Juniper Books', expires_in_seconds: 1800,
      examples: ['List my payments', 'Look up txn_001'], remaining_live_requests: 5,
      guided_fallback_available: true, live_paused: false,
    } })
  })
  await page.route('**/api/chat', async route => {
    const body = route.request().postDataJSON() as { expected_mode?: string; message: string }
    if (body.expected_mode === 'public_live') {
      await route.fulfill({ json: {
        message: `Live answer for: ${body.message}`, mode: 'public_live',
        run_id: '104d7a4a-27a1-4a22-8a60-21b174c5f520', model_turns: 1, tool_calls: 0, pending_proposal: null,
      } })
      return
    }
    await route.continue()
  })

  await ready(page)
  const liveBtn = page.getByRole('button', { name: /Live AI Mode/i })
  const guidedBtn = page.getByRole('button', { name: /Guided Demo Mode/i })
  await expect(liveBtn).toHaveAttribute('aria-pressed', 'true')
  await expect(guidedBtn).toHaveAttribute('aria-pressed', 'false')
  await expect(page.getByText(/Remaining live provider requests:/)).toContainText('5')

  // Clicking the already active mode does nothing.
  await liveBtn.click()
  expect(modeSwitchRequests).toBe(0)

  // Send a live message, then switch Live AI -> Guided Demo and verify old state is cleared.
  await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Live check')
  await page.getByRole('button', { name: 'Send', exact: true }).click()
  const conversation = page.getByRole('log', { name: 'Agent conversation' })
  await expect(conversation).toContainText('Live answer for: Live check')

  delaySwitch = true
  await guidedBtn.click()
  await expect(page.getByText('Switching to Guided Demo Mode…', { exact: true })).toBeVisible()
  await expect(guidedBtn).toBeDisabled()
  await expect(liveBtn).toBeDisabled()
  expect(modeSwitchRequests).toBe(1)
  delaySwitch = false
  await expect(guidedBtn).toHaveAttribute('aria-pressed', 'true')
  await expect(liveBtn).toHaveAttribute('aria-pressed', 'false')
  await expect(conversation).not.toContainText('Live answer for: Live check')
  await expect(page.getByText(/Guided Demo Mode uses scripted example queries/)).toContainText('Remaining Live AI requests: 5')

  // Reload and Reset preserve Guided Demo Mode.
  await page.reload()
  await expect(guidedBtn).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: 'Reset session', exact: true }).click()
  await expect(guidedBtn).toHaveAttribute('aria-pressed', 'true')

  // Run a guided lookup, then fail a switch to Live AI and verify mode + chat remain recoverable.
  await page.getByRole('button', { name: 'Look up a payment', exact: true }).click()
  await expect(conversation).toContainText('txn_001 · succeeded · 2499 cents USD.')
  failNextSwitch = true
  livePaused = true
  await liveBtn.click()
  await expect(page.getByRole('alert')).toContainText('Live AI Mode is currently paused.')
  await expect(guidedBtn).toHaveAttribute('aria-pressed', 'true')
  await expect(liveBtn).toBeDisabled()
  await expect(liveBtn).toContainText('Paused')
  await expect(conversation).toContainText('txn_001 · succeeded · 2499 cents USD.')

  // Clear pause and switch Guided Demo -> Live AI successfully.
  livePaused = false
  await page.getByRole('button', { name: 'Refresh workspace' }).click()
  await expect(liveBtn).toBeEnabled()
  await liveBtn.click()
  await expect(liveBtn).toHaveAttribute('aria-pressed', 'true')
  await expect(conversation).not.toContainText('txn_001 · succeeded · 2499 cents USD.')
})
