// Optional browser benchmark. Playwright and Chrome are test-only dependencies.
const { chromium } = require('playwright')
const { spawn } = require('node:child_process')
const readline = require('node:readline')
const path = require('node:path')

async function main() {
  const browser = await chromium.launch({ channel: 'chrome', headless: true, chromiumSandbox: true })
  const server = spawn(process.env.PYTHON || 'python3', ['-B', path.join(__dirname, 'load_stream.py')], {
    stdio: ['pipe', 'pipe', 'inherit']
  })
  const lines = readline.createInterface({ input: server.stdout })[Symbol.asyncIterator]()
  try {
    const url = (await lines.next()).value
    const page = await browser.newPage()
    await page.route('**/*', route =>
      route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
    await page.goto(url)
    await page.waitForSelector('#net:not(.off)', { timeout: 10000 })
    await page.evaluate(() => {
      const seen = new Map()
      const lag = []
      window.report = () => {
        const a = lag.slice().sort((a, b) => a - b)
        return [a.length, a[Math.floor(a.length * .95)], a.at(-1)]
      }
      new MutationObserver(() => {
        const batch = []
        document.querySelectorAll('#list [data-trace]').forEach(el => {
          const { trace, updated, version } = el.dataset
          if (seen.get(trace) !== version) {
            batch.push(Date.parse(updated))
            seen.set(trace, version)
          }
        })
        if (batch.length) requestAnimationFrame(() => {
          const now = Date.now()
          batch.forEach(x => lag.push(now - x))
        })
      }).observe(document.querySelector('#list'), { childList: true })
    })
    server.stdin.write('start\n')
    await page.waitForSelector('.row', { timeout: 10000 })
    console.log((await lines.next()).value)
    const result = await page.evaluate(() => window.report())
    console.log('visible versions, p95 and max (ms)', ...result)
    if (!result[0] || result[1] > 500) process.exitCode = 1
  } finally {
    server.stdin.end('stop\n')
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
