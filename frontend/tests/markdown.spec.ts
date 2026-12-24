import { expect, test } from '@playwright/test'

const markdown = [
  '**Payment** is *synthetic* and uses `txn_001`.',
  '',
  '3. First step',
  '4. Second step',
  '',
  '- Scoped payment',
  '- Read-only check',
  '',
  '| ID | Amount |',
  '| --- | ---: |',
  '| txn_001 | $24.99 |',
  '',
  '[Documentation](https://example.org/docs) [Unsafe](javascript:alert%281%29)',
  '[Relative](/api/health) [Protocol-relative](//example.org) [Credentials](https://user@example.org)',
  '',
  '<iframe src="https://example.org/raw"></iframe>',
  '',
  '![Remote image](https://example.org/track.png)',
].join('\n')

for (const mode of ['guided', 'public_live'] as const) {
  test(`${mode} assistant Markdown is formatted and links are constrained`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    // Mock only the reply. The browser must never dispatch a provider call from this test.
    await page.route('**/api/chat', route => route.fulfill({ json: {
      message: markdown, mode, run_id: '104d7a4a-27a1-4a22-8a60-21b174c5f520',
      model_turns: 1, tool_calls: 0, pending_proposal: null,
    } }))
    await page.goto('/')
    const input = page.getByRole('textbox', { name: 'Message', exact: true })
    await input.fill('Show **Markdown** for a synthetic payment')
    await page.getByRole('button', { name: 'Send', exact: true }).click()

    const conversation = page.getByRole('log', { name: 'Agent conversation' })
    const reply = conversation.locator('.chat-line.assistant')
    await expect(reply).toContainText(mode === 'guided' ? 'Guided Demo Mode' : 'Live AI Mode')
    await expect(reply.locator('strong')).toHaveText('Payment')
    await expect(reply.locator('em')).toHaveText('synthetic')
    await expect(reply.locator('code')).toHaveText('txn_001')
    await expect(reply.locator('ol')).toHaveAttribute('start', '3')
    await expect(reply.locator('ol li')).toHaveCount(2)
    await expect(reply.locator('ul li')).toHaveCount(2)
    await expect(reply.getByRole('table')).toContainText('$24.99')
    const link = reply.getByRole('link', { name: 'Documentation' })
    await expect(link).toHaveAttribute('href', 'https://example.org/docs')
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    await expect(reply.getByRole('link')).toHaveCount(1)
    await expect(reply).toContainText('Unsafe')
    await expect(reply.locator('iframe, img')).toHaveCount(0)
    await expect(conversation.locator('.chat-line.user')).toContainText('**Markdown**')
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  })
}
