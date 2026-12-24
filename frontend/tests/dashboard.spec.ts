import { mkdir } from 'node:fs/promises'
import { expect, test, type Page } from '@playwright/test'

const firstPayment = (page: Page) => page.getByRole('row').filter({ hasText: 'txn_001' })
const screenshotPrefix = process.env.PLAYWRIGHT_PUBLIC_URL ? 'agenttrust-deployed' : 'agenttrust'

async function ready(page: Page) {
  await page.goto('/')
  await expect(firstPayment(page)).toContainText('$4.99')
  if (process.env.PLAYWRIGHT_PUBLIC_URL) {
    const guided = page.getByText('Guided Demo Mode', { exact: true }).first()
    const switchMode = page.getByRole('button', { name: 'Switch to Guided Demo Mode' })
    await expect(guided.or(switchMode)).toBeVisible()
    if (await switchMode.isVisible()) await switchMode.click()
    await expect(guided).toBeVisible()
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
  await page.route('**/api/chat', route => route.fulfill({ status: 409, json: {
    error: { code: 'session_busy', message: 'Wait for the current action to finish.' },
  } }), { times: 1 })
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

test('public live allowance and explicit guided fallback are labelled', async ({ page }) => {
  test.skip(Boolean(process.env.PLAYWRIGHT_PUBLIC_URL), 'Mocked mode UI check runs locally.')
  let guided = false
  const decorate = async (route: import('@playwright/test').Route) => {
    const response = await route.fetch()
    const body = await response.json()
    await route.fulfill({ response, json: {
      ...body, mode: guided ? 'guided' : 'public_live', remaining_live_requests: 1,
      guided_fallback_available: true, live_paused: false,
    } })
  }
  await page.route('**/api/session', decorate)
  await page.route('**/api/session/guided', async route => {
    guided = true
    await decorate(route)
  })
  await ready(page)
  await expect(page.getByText('Live AI Mode', { exact: true })).toBeVisible()
  await expect(page.getByText('Remaining live provider requests: 1')).toBeVisible()
  await expect(page.getByText(/Do not submit real payment details/)).toBeVisible()
  await page.getByRole('button', { name: 'Switch to Guided Demo Mode' }).click()
  await expect(page.getByText('Guided Demo Mode', { exact: true })).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('scripted response')
})
