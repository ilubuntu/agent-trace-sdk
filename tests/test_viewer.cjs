// Optional UI regression test. Uses the same Playwright and Chrome as measure_browser.cjs.
const test = require('node:test')
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

async function openViewer(t, trace) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true, chromiumSandbox: true })
  t.after(() => browser.close())
  const page = await browser.newPage({ timezoneId: 'Asia/Shanghai' })
  page.setDefaultTimeout(3000)
  await page.evaluate(trace => {
    window.fetch = async url => Response.json(url.endsWith('/snapshot')
      ? { trace, spans: [] } : { traces: [trace], cursor: 0 })
    window.EventSource = class extends EventTarget {
      constructor() { super(); window.stream = this }
    }
  }, trace)
  await page.setContent(readFileSync(path.join(__dirname, '../src/agent_trace/index.html'), 'utf8'))
  await page.waitForSelector('#detail')
  return page
}

test('Token totals use one scope per field on initial load and live updates', async t => {
  const trace = {
    trace_id: 'tr_example', engine: 'opencode', status: 'running', version: 1, gaps: [],
    usage: { 'model.a': { input: 12, output: 4 }, 'model.b': { input: 8, output: 2 } }
  }
  const page = await openViewer(t, trace)
  async function check(input, output) {
    await page.waitForSelector('#list [data-version="' + trace.version + '"]', { timeout: 3000 })
    const values = await page.locator('#numbers b').allTextContents()
    assert.deepEqual(values.slice(-2), [input, output])
  }
  async function update(usage) {
    trace.version++
    await page.evaluate(data => window.stream.dispatchEvent(
      new MessageEvent('trace.upsert', { data: JSON.stringify(data) })
    ), { ...trace, usage })
  }
  await check('20', '6')
  assert.deepEqual(await page.locator('#numbers small:last-child').allTextContents(),
    ['2 条明细合计', '2 条明细合计'])
  await update({ ...trace.usage, 'model.b': { input: 10, output: 5 }, session: { input: 900 } })
  await check('22', '9')
  await update({ ...trace.usage, turn: { input: 0 } })
  await check('0', '6')
  await update({ ...trace.usage, turn: { input: 35, output: 11 } })
  await check('35', '11')
  await update({ session: { input: 900 }, 'model.unknown': { output: 2 } })
  await check('—', '—')
})

test('Timeline updates one row per call and keeps retries and missing starts distinct', async t => {
  const page = await openViewer(t, {
    trace_id: 'tr_example', engine: 'opencode', status: 'running', version: 1, gaps: [], usage: {}
  })
  const command = {
    trace_id: 'tr_example', span_id: 'cmd', name: 'shell', status: 'running', version: 1,
    started_at: '2026-01-01T02:00:00.100Z', commands: { 'git status': '查看工作区状态' }
  }
  async function push(span) {
    await page.evaluate(data => window.stream.dispatchEvent(
      new MessageEvent('span.upsert', { data: JSON.stringify(data) })
    ), span)
    await page.waitForSelector('[data-id="' + span.span_id + '"] .' + span.status)
  }
  await push(command)
  const row = page.locator('[data-id="cmd"]')
  assert.equal(await row.locator('.command').textContent(), 'git status · 查看工作区状态')
  assert.deepEqual(await row.locator('time').allTextContents(), ['10:00:00.100', '—'])
  await push({ ...command, version: 2, status: 'succeeded', exit_code: 0, ended_at: '2026-01-01T02:00:00.148Z' })
  assert.equal(await page.locator('.row').count(), 1)
  assert.deepEqual(await row.locator('time').allTextContents(), ['10:00:00.100', '10:00:00.148'])
  assert.equal(await row.locator('.duration').textContent(), '48 ms')
  assert.equal(await row.locator('.outcome code').textContent(), 'exit 0')
  await push({ ...command, span_id: 'lost', started_at: null, requested_at: command.started_at,
    ended_at: '2026-01-01T02:00:01.148Z', status: 'failed', exit_code: 1 })
  const failed = page.locator('[data-id="lost"]')
  assert.deepEqual(await failed.locator('time').allTextContents(), ['—', '10:00:01.148'])
  assert.equal(await failed.locator('.duration').textContent(), '—')
  await push({ ...command, span_id: 'retry', retry_of: 'lost', started_at: new Date().toISOString(),
    commands: { cat: '读取文件', diff: '对比文件' } })
  assert.equal(await page.locator('.row').count(), 3)
  assert.equal(await page.locator('[data-id="retry"] .step small').textContent(), '重试')
  assert.equal(await page.locator('[data-id="retry"] .command').textContent(), 'cat · diff')
  assert.match(await page.locator('[data-id="retry"] .step').getAttribute('title'), /diff · 对比文件/)
  await page.setViewportSize({ width: 375, height: 800 })
  assert.equal(await page.locator('#timeline').evaluate(el => el.scrollWidth > el.clientWidth), false)
  await row.click()
  await page.waitForSelector('#rows pre')
})

test('One track links thinking and overlapping tools, without duplicate model steps', async t => {
  const stamp = seconds => new Date(1700000000000 + seconds * 1000).toISOString()
  const trace = { trace_id: 'tr_test', engine: 'opencode', version: 1, gaps: [], status: 'finished',
    started_at: stamp(0), ended_at: stamp(10) }
  const page = await openViewer(t, trace)
  await page.waitForSelector('#thoughtInfo')
  assert.equal(await page.locator('#thoughtInfo').textContent(), '未收到思考事件')
  const spans = [
    ['step', 'model_step', 0, 6], ['a', 'shell', 4, 8], ['b', 'shell', 5, 9],
    ['r', 'reasoning', 1, 3], ['point', 'reasoning', null, 10]
  ].map(([span_id, name, start, end]) => ({ trace_id: trace.trace_id, span_id, name, version: 1,
    started_at: start == null ? null : stamp(start), ended_at: stamp(end),
    reasoning_tokens: name === 'model_step' ? 38 : null, status: span_id === 'b' ? 'failed' : 'finished' }))
  await page.evaluate(items => items.forEach(x => window.stream.dispatchEvent(
    new MessageEvent('span.upsert', {data: JSON.stringify(x)}))), spans)
  await page.waitForSelector('#overview .thinking.point')
  assert.equal(await page.locator('#total').textContent(), '总耗时 10.00 s')
  assert.equal(await page.locator('[data-span="r"]').evaluate(el => el.style.width.includes('20%')), true)
  assert.equal(await page.locator('#overview .track').count(), 1)
  assert.equal(await page.locator('#overview .tool.error').count(), 1)
  assert.equal(await page.locator('[data-id="step"],[data-span="step"]').count(), 0)
  assert.equal(await page.locator('#overview .bar:not(.point)').evaluateAll(
    els => new Set(els.map(e => e.getBoundingClientRect().top)).size), 1)
  assert.equal(await page.locator('#thoughtInfo').textContent(), '思考 38 Token')
  for (const id of ['b','a']) {
    await page.locator('[data-span="b"]').click()
    await page.waitForSelector('[data-id="'+id+'"][aria-expanded=true]')
  }
  await page.locator('[data-span="r"]').click()
  await page.waitForSelector('[data-id="r"][aria-expanded=true]')
  assert.equal(await page.locator('.row').first().locator('b').textContent(), '模型思考')
  await page.setViewportSize({width:375, height:800})
  assert.equal(await page.locator('#overview').evaluate(el => el.scrollWidth > el.clientWidth), false)
})

test('Live thinking stays on one bar, then stops on its reported end', async t => {
  const started_at = new Date(Date.now()-1500).toISOString()
  const trace = {trace_id:'tr_live', engine:'opencode', version:1, gaps:[], status:'running', started_at}
  const page = await openViewer(t, trace)
  const span = {trace_id:trace.trace_id, span_id:'r', name:'reasoning', status:'running', version:1, started_at}
  const push = x => page.evaluate(data => window.stream.dispatchEvent(
    new MessageEvent('span.upsert', {data:JSON.stringify(data)})), x)
  await push(span)
  const active = await page.waitForSelector('.thinking.bar.active')
  const initial = await page.locator('#total').textContent()
  await page.waitForFunction(value => document.querySelector('#total').textContent !== value, initial)
  assert.equal(await active.evaluate(el => el.isConnected), true)
  await push({...span, status:'finished', ended_at:new Date(Date.parse(started_at)+800).toISOString(), version:2})
  await page.waitForSelector('.thinking.bar:not(.active)')
  assert.equal(await page.locator('.thinking.bar').count(), 1)
  assert.equal(await page.locator('.row .duration').textContent(), '800 ms')
})

test('Search, type, status and duration sorting work together as events arrive', async t => {
  const stamp = n => new Date(1700000000000 + n * 1000).toISOString()
  const trace = { trace_id:'tr_filter', engine:'opencode', version:1, gaps:[], status:'running',
    started_at:stamp(0), updated_at:stamp(10) }
  const page = await openViewer(t, trace)
  const push = items => page.evaluate(items => items.forEach(x => window.stream.dispatchEvent(
    new MessageEvent('span.upsert', {data:JSON.stringify(x)}))),items)
  const base = { trace_id:trace.trace_id, name:'shell', version:1, status:'succeeded',
    commands:{'git status':'查看工作区状态'} }
  const a = {...base, span_id:'a', status:'failed', started_at:stamp(1), ended_at:stamp(3)}
  const b = {...base, span_id:'b', retry_of:'a', started_at:stamp(4), ended_at:stamp(5)}
  const c = {...base, span_id:'c', name:'reasoning', commands:null, started_at:stamp(5), ended_at:stamp(9)}
  await push([a,b,c])
  const rows = page.locator('#rows .row')
  const ids = () => rows.evaluateAll(els => els.map(el=>el.dataset.id))
  await page.fill('#query','  GIT status ')
  await page.selectOption('#kind','shell')
  await page.selectOption('#outcome','failed')
  await page.waitForSelector('#matches:text("1 / 3 条")')
  assert.deepEqual(await ids(), ['a'])
  assert.equal(await page.locator('.bar:disabled').count(),2)
  await push([{...b, version:2, status:'failed'}])
  await page.waitForSelector('#matches:text("2 / 3 条")')
  await page.fill('#query','工作区')
  await page.selectOption('#outcome','retry')
  await page.waitForSelector('#matches:text("1 / 3 条")')
  assert.deepEqual(await ids(), ['b'])
  await page.selectOption('#kind','thinking')
  await page.waitForSelector('#rows .empty')
  await page.click('#reset')
  await page.waitForSelector('#reset',{state:'hidden'})
  for(const order of [['c','a','b'],['b','a','c'],['a','b','c']]){
    await page.click('#sort')
    await page.waitForSelector('#rows .row:first-child[data-id="'+order[0]+'"]')
    assert.deepEqual(await ids(),order)
  }
})

test('Compact layout keeps long traces searchable beyond the visible page', async t => {
  const trace = { trace_id:'tr_long', engine:'opencode', version:1, gaps:[], status:'finished',
    started_at:'2026-01-01T02:00:00Z', ended_at:'2026-01-01T02:10:00Z' }
  const page = await openViewer(t,trace)
  await page.setViewportSize({width:1270,height:720})
  await page.evaluate(trace=>{
    for(let i=0;i<260;i++){
      const span = {trace_id:trace.trace_id,span_id:'s'+i,version:1,status:'succeeded',name:'shell',
        started_at:new Date(Date.parse(trace.started_at)+i*2000).toISOString(),
        ended_at:new Date(Date.parse(trace.started_at)+i*2000+1000).toISOString(),
        commands:i===2?{'git diff':'查看代码差异'}:{ls:'列出目录'}}
      window.stream.dispatchEvent(new MessageEvent('span.upsert',{data:JSON.stringify(span)}))
    }
  },trace)
  await page.waitForSelector('[data-id="s259"]')
  assert.equal(await page.locator('.row').count(),250)
  assert.equal(await page.locator('[data-id="s2"]').count(),0)
  const visible = await page.locator('.row').evaluateAll(rows=>rows.filter(
    row=>row.getBoundingClientRect().bottom<=document.getElementById('timeline').getBoundingClientRect().bottom).length)
  assert.ok(visible>=10)
  await page.click('#rows .action')
  await page.waitForSelector('[data-id="s2"]')
  assert.equal(await page.locator('.row').count(),10)
  await page.click('#rows .action')
  await page.waitForSelector('[data-id="s259"]')
  await page.fill('#query','git diff')
  await page.waitForSelector('#matches:text("1 / 260 条")')
  assert.equal(await page.locator('.row').getAttribute('data-id'),'s2')
  await page.setViewportSize({width:375,height:812})
  assert.equal(await page.locator('#sidebar').isVisible(),false)
  await page.click('#tasks')
  await page.waitForSelector('#sidebar')
  await page.click('#list button')
  await page.waitForSelector('#sidebar',{state:'hidden'})
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true)
})

test('A curl result stays distinct from the shell exit code', async t => {
  const page = await openViewer(t, {
    trace_id: 'tr_curl', engine: 'opencode', status: 'finished', version: 1, gaps: [], usage: {}
  })
  const base = { trace_id: 'tr_curl', name: 'shell', version: 1, commands: { curl: '发送请求' }, exit_code: 0 }
  const ok = { target: 'example.com', status: 'succeeded', http: 200, route: 'default' }
  const timeout = { ...ok, http: 0, status: 'timeout', exit_code: 28, route: 'direct', timeout_s: 20 }
  await page.evaluate(spans => {
    for (const span of spans) window.stream.dispatchEvent(
      new MessageEvent('span.upsert', { data: JSON.stringify(span) }))
  }, [
    { ...base, span_id: 'a', status: 'failed', curl_requests: [timeout] },
    { ...base, span_id: 'b', status: 'succeeded', curl_requests: [ok, ok] },
    { ...base, span_id: 'c', status: 'succeeded' }
  ])
  await page.waitForSelector('.row .failed')
  assert.deepEqual(await page.locator('.row .tag').allTextContents(), ['超时 · 28', 'HTTP 200 ×2', '结果未知'])
  assert.equal(await page.locator('[data-id="a"] .shell').textContent(), 'Shell 0')
  assert.match(await page.locator('[data-id="a"] .command').textContent(), /直连.*example.com/)
  await page.locator('[data-id="b"]').click()
  await page.waitForSelector('.calls')
  assert.equal(await page.locator('.calls div').count(), 2)
  await page.selectOption('#outcome','unknown')
  await page.waitForSelector('#matches:text("1 / 3 条")')
  assert.equal(await page.locator('.row').getAttribute('data-id'),'c')
  await page.selectOption('#outcome','failed')
  await page.fill('#query','超时')
  await page.waitForSelector('[data-id="a"]')
  assert.equal(await page.locator('.row').getAttribute('data-id'),'a')
  await page.setViewportSize({ width: 375, height: 800 })
  assert.equal(await page.locator('#timeline').evaluate(el => el.scrollWidth > el.clientWidth), false)
})
