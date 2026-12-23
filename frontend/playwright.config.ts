import { defineConfig, devices } from '@playwright/test'

const apiOrigin = 'http://127.0.0.1:8001'
const devOrigin = 'http://127.0.0.1:5173'
const deployedOrigin = process.env.PLAYWRIGHT_PUBLIC_URL
const python = process.platform === 'win32' ? '.venv\\Scripts\\python.exe' : '.venv/bin/python'

export default defineConfig({
  testDir: './tests',
  timeout: 60_000,
  expect: { timeout: 20_000 },
  workers: 1,
  use: {
    ...devices['Desktop Chrome'],
    channel: process.env.PLAYWRIGHT_CHANNEL || 'chromium',
    baseURL: deployedOrigin || apiOrigin,
    viewport: { width: 1440, height: 1000 },
    screenshot: 'only-on-failure',
  },
  webServer: deployedOrigin ? undefined : [
    {
      command: `${python} api.py`,
      cwd: '..',
      url: `${apiOrigin}/api/health`,
      env: { AGENTTRUST_API_ORIGINS: devOrigin },
    },
    { command: 'npm run dev', url: devOrigin },
  ],
})
