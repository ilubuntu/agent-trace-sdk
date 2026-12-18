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

test('Session tree groups turns and confirms turn and session deletions', async t => {
  const trace = { trace_id:'t1', session_id:'s_abcdefgh', engine:'opencode', status:'finished',
    updated_at:'2026-01-01T02:00:00Z', version:1, gaps:[] }
  const page = await openViewer(t, trace)
  await page.evaluate(trace => {
    const add = data=>window.stream.dispatchEvent(new MessageEvent('trace.upsert',{data:JSON.stringify(data)}))
    add({...trace,trace_id:'t2',updated_at:'2026-01-01T02:01:00Z'})
    add({...trace,trace_id:'t3',updated_at:'2026-01-01T01:00:00Z',session_id:'s_2',status:'running'})
    window.erased=[]
    window.fetch=async (url,options)=>{
      if(!options)return Response.json({trace:{...trace,trace_id:url.split('/')[3]},spans:[]})
      const deleted=Object.keys(JSON.parse(options.body))
      window.erased.push([url,options.method,deleted])
      return Response.json({deleted})
    }
  },trace)
  await page.waitForSelector('.sessionHead small:text("2 轮")')
  assert.equal(await page.locator('.session').count(),2)
  assert.equal(await page.locator('.turn').count(),2)
  assert.equal(await page.locator('.sessionHead .trash:disabled').count(),1)
  await page.locator('.sessionHead button:first-child').first().click()
  await page.waitForSelector('.turn',{state:'detached'})
  assert.equal(await page.locator('.turn').count(),0)
  await page.locator('.sessionHead button:first-child').first().click()
  await page.waitForSelector('.turn.chosen [data-trace="t2"]')
  await page.click('.turn.chosen .trash')
  await page.click('#removeCancel')
  assert.deepEqual(await page.evaluate(()=>window.erased),[])
  await page.click('.turn.chosen .trash')
  await page.click('#removeConfirm')
  await page.waitForSelector('.turn.chosen [data-trace="t1"]')
  await page.click('.sessionHead .trash:enabled')
  await page.click('#removeConfirm')
  await page.waitForSelector('.turn.chosen [data-trace="t3"]')
  assert.deepEqual(await page.evaluate(()=>window.erased),[
    ['/v1/projects/__PROJECT__/traces/t2','DELETE',['t2']],
    ['/v1/projects/__PROJECT__/sessions/s_abcdefgh','DELETE',['t1']]
  ])
  await page.evaluate(()=>window.stream.dispatchEvent(new MessageEvent('trace.deleted',
    {data:JSON.stringify({trace_id:'t3'})})))
  await page.waitForSelector('#empty')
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
  await page.waitForSelector('#inspector')
  await page.click('#stepTabs [data-tab=record]')
  await page.waitForSelector('#detailBody pre')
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
  assert.equal(await page.locator('#thinkingTime').textContent(),'2.00 s · 20.0%')
  assert.equal(await page.locator('#toolTime').textContent(),'5.00 s · 50.0%')
  assert.equal(await page.locator('#overlap').isVisible(),false)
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
  await page.evaluate(x=>window.stream.dispatchEvent(new MessageEvent('span.upsert',
    {data:JSON.stringify(x)})), {...spans[3],version:2,ended_at:stamp(6)})
  await page.waitForSelector('#overlap:text("其中重叠 2.00 s")')
  assert.equal(await page.locator('#thinkingTime').textContent(),'5.00 s · 50.0%')
  assert.equal(await page.locator('#toolTime').textContent(),'5.00 s · 50.0%')
})

test('Time between tools is counted in the remainder without extra steps', async t => {
  const stamp=n=>new Date(1700000000000+1000*n).toISOString()
  const trace={trace_id:'tr_clock',engine:'opencode',version:1,gaps:[],status:'finished',
    started_at:stamp(0),ended_at:stamp(20)}
  const page=await openViewer(t,trace)
  const items=[
    ['model_wait',0,3],['model_step',3,15],['reasoning',3,5],
    ['shell',5,9,'a'],['read',6,7,'a'],['shell',11,12,'a'],
    ['search',13,15,'b'],['output',16,19]
  ].map(([name,start,end,step_id],i)=>({trace_id:trace.trace_id,version:1,span_id:'n'+i,
    status:'finished',name,started_at:stamp(start),ended_at:stamp(end),step_id}))
  await page.evaluate(items=>items.forEach(x=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(x)}))),items)
  await page.waitForSelector('#overview .bar.output')
  for(const [key,value] of Object.entries({model_wait:'3.00 s · 15.0%',thinking:'2.00 s · 10.0%',
    tool:'7.00 s · 35.0%',output:'3.00 s · 15.0%',other:'5.00 s · 25.0%'})){
    assert.equal(await page.locator('#'+key+'Time').textContent(),value)
  }
  assert.equal(await page.locator('.bar.tool_gap,#tool_gapTime,#kindMenu [value=tool_gap]').count(),0)
  await page.click('#kind')
  await page.check('#kindMenu [value=output]')
  await page.keyboard.press('Escape')
  await page.waitForSelector('#matches:text("1 / 7 条")')
  assert.equal(await page.locator('#toolTime').textContent(),'7.00 s · 35.0%')
  await page.setViewportSize({width:375,height:810})
  assert.equal(await page.locator('#overview').evaluate(el=>el.scrollWidth>el.clientWidth),false)
})

test('Codex shows attempt usage, measured phase times and tool exit status', async t=>{
  const stamp=n=>new Date(1700000000000+n*1000).toISOString()
  const use={input:80,output:32,reasoning:12,cached:17}
  const trace={trace_id:'tr_codex',engine:'codex',version:1,status:'finished',gaps:[],
    started_at:stamp(0),ended_at:stamp(10),tools:1,failures:1,usage:{'model.a':use}}
  const page=await openViewer(t,trace)
  const items=[['model',1,6,{token_usage:use,reasoning_tokens:12}],
    ['reasoning',2,4,{timing_source:'codex_item'}],['output',4,5,{timing_source:'codex_item'}],
    ['shell',6,7,{status:'failed',exit_code:1,permission_at:stamp(5),timing_source:'codex_item'}]]
    .map(([name,start,end,extra])=>({trace_id:trace.trace_id,span_id:name,name,status:'finished',
      version:1,started_at:stamp(start),ended_at:stamp(end),...extra}))
  await page.evaluate(items=>items.forEach(x=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(x)}))),items)
  await page.waitForSelector('.step.model .thoughtNote')
  assert.equal(await page.locator('.step.model .thoughtNote').textContent(),
    '首段前 1.00 s · 输入 80 · 输出 32 · 思考 12 · 缓存 17')
  assert.equal(await page.locator('#thoughtInfo').textContent(),'缓存 17 Token · 思考 12 Token')
  assert.equal(await page.locator('#thinkingTime').textContent(),'2.00 s · 20.0%')
  assert.equal(await page.locator('#outputTime').textContent(),'1.00 s · 10.0%')
  assert.equal(await page.locator('#otherTime').textContent(),'4.00 s · 40.0%')
  assert.equal(await page.locator('#overlap').textContent(),'其中重叠 3.00 s')
  await page.fill('#query','请求授权')
  await page.waitForSelector('#matches:text("1 / 4 条")')
  assert.equal(await page.locator('.outcome code').textContent(),'exit 1')
})

test('Session closure stops the clock without implying a successful result', async t=>{
  const trace={trace_id:'tr_closed',engine:'codex',version:1,status:'finished',gaps:[],
    end_reason:'thread_shutdown',started_at:'2026-12-17T13:15:04.000Z',ended_at:'2026-12-17T13:16:40.000Z'}
  const page=await openViewer(t,trace)
  await page.waitForSelector('#gaps:text("线程已关闭")')
  assert.match(await page.locator('#gaps').textContent(),/执行结果未知/)
  assert.equal(await page.locator('#total').textContent(),'观测至关闭 1m 36s')
  assert.equal(await page.locator('#status').textContent(),'已结束')
  await page.evaluate(x=>window.stream.dispatchEvent(new MessageEvent('span.upsert',
    {data:JSON.stringify(x)})),{trace_id:trace.trace_id,version:1,span_id:'unresolved',
    name:'shell',status:'unknown',incomplete:true,started_at:trace.started_at})
  await page.waitForSelector('.row .unknown:text("未收到结束")')
  assert.equal(await page.locator('.row .duration').textContent(),'—')
})

test('Parallel work remains covered without synthetic tool gaps', async t => {
  const stamp=n=>new Date(1700000000000+1000*n).toISOString()
  const trace={trace_id:'tr_gaps',engine:'opencode',version:1,gaps:[],status:'finished',
    started_at:stamp(0),ended_at:stamp(20)}
  const page=await openViewer(t,trace)
  const items=[
    ['model_step',0,6],['read',1,2],['shell',4,5],
    ['model_step',6,16],['reasoning',7,13],['output',8,11],['read',9,10],['shell',12,14],
    ['read',15,17],['shell',18,19],['output',null,20]
  ].map(([name,start,end],i)=>({trace_id:trace.trace_id,version:1,span_id:'gap'+i,
    step_id:i<3?'first':i<8?'second':null,
    status:'finished',name,started_at:start===null?null:stamp(start),ended_at:stamp(end)}))
  await page.evaluate(items=>items.forEach(x=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(x)}))),items)
  await page.waitForSelector('#overview .bar.output')
  assert.equal(await page.locator('.row').count(),items.length-2)
  assert.doesNotMatch(await page.innerText('#timeline'),/工具间隔/)
  assert.equal(await page.locator('#model_waitTime').isVisible(),false)
  assert.equal(await page.locator('#outputTime').textContent(),'3.00 s · 15.0%')
  assert.equal(await page.locator('#overlap').textContent(),'其中重叠 4.00 s')
  assert.equal(await page.locator('#otherTime').textContent(),'8.00 s · 40.0%')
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
  await page.click('#kind')
  await page.check('#kindMenu [value=shell]')
  await page.keyboard.press('Escape')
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
  await page.click('#kind')
  await page.uncheck('#kindMenu [value=shell]')
  await page.check('#kindMenu [value=thinking]')
  await page.keyboard.press('Escape')
  await page.waitForSelector('#rows .empty')
  await page.click('#reset')
  await page.waitForSelector('#reset',{state:'hidden'})
  for(const order of [['c','a','b'],['b','a','c'],['a','b','c']]){
    await page.click('#sort')
    await page.waitForSelector('#rows .row:first-child[data-id="'+order[0]+'"]')
    assert.deepEqual(await ids(),order)
  }
})

test('Multiple step types keep chronological thought context even with filters and new events', async t => {
  const stamp=n=>new Date(1700000000000+1000*n).toISOString()
  const trace={trace_id:'tr_multi',engine:'opencode',version:1,gaps:[],status:'finished',
    started_at:stamp(0),ended_at:stamp(20)}
  const page=await openViewer(t,trace)
  const push=items=>page.evaluate(items=>items.forEach(x=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(x)}))),items)
  const item=(id,name,start,end,extra={})=>({trace_id:trace.trace_id,version:1,span_id:id,
    parent_span_id:'root',name,status:'finished',started_at:stamp(start),ended_at:stamp(end),...extra})
  await push([item('s','model_step',0,8,{reasoning_tokens:42}),
    item('a','reasoning',1,2,{text:'SECRET',summary:'PRIVATE'}),
    item('child','edit',3,4,{parent_span_id:'sub'}),
    item('b','shell',4,7,{commands:{'npm test':'运行测试'}}),
    item('c','model_wait',8,10),item('d','reasoning',10,12)])
  const first=page.locator('[data-id=a] .thoughtNote')
  await first.waitFor()
  assert.equal(await first.textContent(),'随后运行测试 · 该步 42 Token')
  assert.equal(await page.locator('[data-id=d] .thoughtIndex').textContent(),'#2')
  assert.equal(await page.locator('[data-id=d] .thoughtNote').count(),0)
  await page.setViewportSize({width:375,height:812})
  await page.click('#kind')
  await page.check('#kindMenu [value=thinking]')
  await page.check('#kindMenu [value=output]')
  await page.waitForSelector('#matches:text("2 / 5 条")')
  assert.equal(await page.locator('#kind').textContent(),'已选 2 项')
  const box=await page.locator('#kindMenu').boundingBox()
  assert.ok(box.x>=0&&box.x+box.width<=375&&box.y>=0&&box.y+box.height<=812)
  await push([item('e','output',13,18)])
  await page.waitForSelector('#matches:text("3 / 6 条")')
  assert.equal(await page.locator('.bar:disabled').count(),3)
  assert.equal(await page.locator('[data-id=d] .thoughtNote').textContent(),'随后输出正文')
  await page.keyboard.press('Escape')
  await page.locator('#kindMenu').waitFor({state:'hidden'})
  await page.fill('#query','运行测试')
  await page.waitForSelector('#matches:text("1 / 6 条")')
  await first.click()
  await page.waitForSelector('.thoughtDetail:text("随后运行测试")')
  await page.click('#kind')
  await page.click('#allKinds')
  await page.waitForSelector('#matches:text("2 / 6 条")')
  await page.click('#reset')
  await page.waitForSelector('#matches:text("6 条")')
  assert.equal(await page.locator('#kindMenu input:checked').count(),0)
  assert.equal(await page.locator('#kind').textContent(),'全部步骤')
})

test('Thought labels distinguish grouped, single and unidentified shell commands', async t => {
  const stamp=n=>new Date(1700000000000+n*1000).toISOString()
  const trace={trace_id:'tr_commands',engine:'opencode',version:1,status:'finished',gaps:[],
    started_at:stamp(0),ended_at:stamp(12)}
  const page=await openViewer(t,trace)
  const groups=[{grep:'匹配文本',head:'查看文件开头'},{wc:'统计内容'},null]
  const items=groups.flatMap((commands,i)=>{
    const base={trace_id:trace.trace_id,parent_span_id:'root',version:1,status:'finished'}
    return [
      {...base,span_id:'r'+i,name:'reasoning',started_at:stamp(i*4),ended_at:stamp(i*4+1)},
      {...base,span_id:'t'+i,name:'shell',started_at:stamp(i*4+2),ended_at:stamp(i*4+3),commands}
    ]
  })
  await page.evaluate(items=>items.forEach(x=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(x)}))),items)
  await page.waitForSelector('.thoughtNote')
  assert.deepEqual(await page.locator('.thoughtNote').allTextContents(),
    ['随后运行 grep、head','随后统计内容','随后调用 Shell（命令名未采集）'])
  await page.click('#kind')
  await page.check('#kindMenu [value=thinking]')
  await page.keyboard.press('Escape')
  await page.fill('#query','head')
  await page.waitForSelector('#matches:text("1 / 6 条")')
  assert.equal(await page.locator('.row').getAttribute('data-id'),'r0')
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
  await page.click('#list .turn [data-trace]')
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

test('File targets and markup in tool results remain literal text', async t => {
  const trace={trace_id:'tr_paths',engine:'opencode',version:1,gaps:[],status:'finished'}
  const page=await openViewer(t,trace)
  const target='/Users/demo/project/src/agent_trace/engines/opencode/adapter.py'
  const result='<path>'+target+'</path>\n<code>example</code>'
  const tool={trace_id:trace.trace_id,version:1,span_id:'read-file',name:'read',kind:'tool',
    tool_name:'Read',status:'succeeded',target,input:{path:target},output:{result}}
  await page.evaluate(x=>window.stream.dispatchEvent(new MessageEvent('span.upsert',{data:JSON.stringify(x)})),tool)
  await page.click('[data-id=read-file]')
  await page.waitForSelector('#detailBody pre')
  const values=await page.locator('#detailBody pre').allTextContents()
  assert.deepEqual(values,[target,result])
  assert.equal(await page.locator('#detailBody pre :is(path,code)').count(),0)
  await page.click('#stepTabs [data-tab=result]')
  assert.equal(await page.locator('#detailBody pre').textContent(),result)
})

test('Thinking rows label and search local activity, then switch to a provider summary', async t => {
  const started_at='2026-01-01T00:00:00Z', ended_at='2026-01-01T00:00:01Z'
  const trace={trace_id:'tr_summary',engine:'opencode',version:1,gaps:[],status:'finished',started_at,ended_at}
  const page=await openViewer(t,trace)
  const row={trace_id:trace.trace_id,span_id:'r',kind:'reasoning',name:'reasoning',model_span_id:'m',
    status:'finished',started_at,ended_at}
  const push=extra=>page.evaluate(data=>window.stream.dispatchEvent(
    new MessageEvent('span.upsert',{data:JSON.stringify(data)})),{...row,...extra})
  await push({version:1,summary_source:'activity',activity_summary:'运行 npm test 失败'})
  await page.waitForSelector('.summarySource:text("步骤摘要")')
  await page.fill('#query','not-a-match')
  await page.waitForSelector('[data-id=r]',{state:'detached'})
  await page.fill('#query','npm test')
  await page.waitForSelector('[data-id=r]')
  await page.fill('#query','')
  await page.click('[data-id=r]')
  await page.waitForSelector('#inspector :text("根据本步执行记录整理")')
  await page.click('[data-tab=result]')
  await page.waitForSelector('#inspector :text("运行 npm test 失败")')
  await push({version:2,summary_source:'provider',public_summary:'检查构建脚本'})
  await page.waitForSelector('.summarySource:text("公开摘要")')
  await page.waitForSelector('#inspector :text("检查构建脚本")')
  assert.doesNotMatch(await page.locator('#inspector').innerText(),/npm test/)
  assert.equal(await page.locator('[data-id=r]').count(),1)
})
