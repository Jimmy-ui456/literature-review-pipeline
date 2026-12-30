import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import { setImmediate as tick } from 'node:timers/promises'
import { runInNewContext } from 'node:vm'
import { fileURLToPath } from 'node:url'
import * as host from '../dsh/host.js'

const root = fileURLToPath(new URL('../', import.meta.url))
const read = path => readFileSync(join(root, path), 'utf8')
const manifest = JSON.parse(read('package.json'))
const script = read('dsh/client.js')
const name = manifest.name
const repo = 'Jimmy-ui456/literature-review-pipeline'
const api = 'https://api.github.com/repos/' + repo
const sha = 'a'.repeat(40)
const pinned = 'git+https://github.com/' + repo + '.git#' + sha
const current = { name, version: '1.0.0', installed: true, enabled: true, removable: true,
  availability: 'profile', source: 'file:/test/插件 目录/release.tgz' }
const release = (version, extra) => ({ tag_name: 'dsh-v' + version, prerelease: false, draft: false, ...extra })
const ok = value => ({ ok: true, value })
const response = (data, status = 200) => ({ status, ok: status === 200, json: async () => data })

test('the bundle has its own icon, locale files, short descriptions and no install scripts', () => {
  assert.equal(name, 'dsh-literature-search')
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/)
  assert.equal(manifest.scripts, undefined)
  assert.ok(read(manifest.dsh.bundle.patch).includes('name: ' + name))
  assert.match(read(manifest.exports['./icon']), /<svg/)
  assert.equal(read(manifest.exports['./client']), script)
  for (const language of ['en', 'zh']) {
    const path = 'locale/' + language + '.json'
    assert.equal(manifest.exports['./locale/*.json'].replace('*', language), './' + path)
    const { meta } = JSON.parse(read(path))
    assert.ok(meta.title && meta.description)
    assert.match(read(meta.detail), /\/literature/)
  }
})

test('the host registers three source-backed skills and a local help command', async t => {
  const ac = new AbortController()
  t.after(() => ac.abort())
  let provider, command
  host.apply({
    skills: { registerProvider: fn => { provider = fn({ signal: ac.signal, invalidate() {} }) } },
    inject: (_, use) => use({ commands: { register: c => { command = c } } }),
  })
  const items = await provider.list()
  assert.equal(provider.name, name)
  assert.deepEqual(items.map(item => item.name).sort(), ['literature-research', 'paper-data-extraction', 'word-zotero-citations'])
  assert.equal(command.name, 'literature')
  const help = await command.handler()
  assert.equal(help.kind, 'success')
  assert.ok(help.text.includes(manifest.version))
  for (const item of items) {
    assert.ok(help.text.includes(item.name))
    const skill = await provider.get(item)
    assert.ok(skill.content.includes('dsh_run.py'))
    assert.ok(skill.content.includes(' -I -B -X utf8 '))
    assert.ok(skill.content.endsWith(read(item.path.slice(root.length)).replaceAll('\r\n', '\n').split('\n---\n').slice(1).join('\n---\n')))
    assert.equal(skill.resourceBase.path, join(root, 'skills', item.name))
    assert.ok(readFileSync(join(skill.resourceBase.path, 'references', 'workflows.md')).length)
  }
  assert.equal(await provider.get({ locator: '../package.json' }), undefined)
})

// Run the unmodified client through its public DSH registrations. The test double
// records the actual event handlers and never loads a browser or contacts GitHub.
function mount(t, options = {}) {
  const timers = new Map(), slots = new Map(), requests = [], writes = [], disposers = []
  let registered, messages, lookup = 0
  const bundle = { ...current, ...options.bundle }
  const json = value => JSON.parse(JSON.stringify(value))
  const element = (type, props, ...children) => ({ type, props: props || {}, children })
  const React = { createElement: element, useSyncExternalStore: (_, snapshot) => snapshot() }
  const manager = {
    async listBundles(query) {
      assert.deepEqual(json(query), { names: [name] })
      return options.list?.(++lookup, bundle) ?? ok([bundle])
    },
    async installBundle(...args) {
      writes.push(['install', ...json(args)])
      return options.install ?? ok({ application: 'applied' })
    },
    async updateBundle(...args) {
      writes.push(['update', ...json(args)])
      return options.update ?? ok({ result: { application: 'applied' } })
    },
  }
  const version = '1.10.0'
  const fetch = async (url, config) => {
    requests.push({ url, config })
    if (!url.startsWith(api + '/')) throw new Error('unexpected host')
    const path = url.slice(api.length)
    if (options.fetch) return options.fetch(path, config)
    if (path === '/releases?per_page=100') return response(options.releases ?? [release(version)])
    if (path === '/releases/tags/dsh-v' + version) return response(options.release ?? release(version))
    if (path === '/commits/dsh-v' + version) return response({ sha: options.sha ?? sha })
    if (path === '/contents/package.json?ref=' + sha) return response({ ...manifest, version, ...options.package })
    throw new Error('unexpected path')
  }
  runInNewContext(script, {
    window: { __ModuleLoader__: { load: obj => { registered = obj } } },
    AbortController, AbortSignal, fetch,
    setInterval: (fn, ms) => { timers.set(fn, ms); return fn },
    clearInterval: id => timers.delete(id),
  })
  assert.equal(registered.id, name)
  const plugin = registered.factory(id => { assert.equal(id, 'react'); return React })
  const navigation = []
  plugin.apply({
    effect: fn => disposers.push(fn()),
    get: key => key === 'pluginNavigation' && { openBundle: id => navigation.push(id) },
    locale: {
      register: (key, text) => { assert.equal(key, name); messages = text; return () => {} },
      bind: () => key => messages[options.language ?? 'zh'][key] ?? '<missing translation>',
    },
    remote: { pluginManager: manager },
    remoteAccess: { whenAccess(key, fn) {
      assert.equal(key, 'pluginManager/listBundles')
      disposers.push(...fn())
    } },
    slots: {
      inject: (_, fn) => fn(),
      register(info, component) {
        if (info.name === 'plugins.bundle.config') assert.equal(info.key, name)
        slots.set(info.name, component)
        return () => slots.delete(info.name)
      },
    },
  })
  const dispose = () => { while (disposers.length) disposers.pop()() }
  t.after(dispose)
  const panel = () => slots.get('plugins.bundle.config')()
  const notice = () => slots.get('shell.overlay')()
  const flatten = n => n && typeof n === 'object' ? [n, ...n.children.flatMap(flatten)] : [n]
  const text = (fn = panel) => flatten(fn()).filter(n => typeof n === 'string').join(' ')
  const button = (label, fn = panel) => flatten(fn()).find(node => node?.type === 'button' && node.children[0] === label)
  const click = (label, fn) => {
    const target = button(label, fn)
    assert.ok(target && !target.props.disabled, 'missing active button ' + label + ' in ' + text(fn))
    return target.props.onClick()
  }
  return { timers, dispose, panel, notice, navigation, text, button, click, requests, writes, slots }
}

test('checks on activation and every 12 hours, ignores drafts, previews and Python versions', async t => {
  const ui = mount(t, { releases: [
    release('1.9.0'), release('1.10.0'), release('6.0.0', { draft: true }),
    release('8.0.0', { prerelease: true }), release('4.0.0-rc.1'), release('02.0.0'),
    release('1.1.0', { tag_name: 'v70.0.0' }), null,
  ] })
  await tick()
  assert.deepEqual([...ui.timers.values()], [12 * 60 * 60 * 1000])
  assert.equal(ui.requests.length, 1)
  assert.match(ui.text(), /发现新版本 · v1\.10\.0/)
  assert.ok(ui.notice())
  assert.match(ui.text(), /切换到 GitHub/)
  ui.click('稍后提醒', ui.notice)
  assert.equal(ui.notice(), null)
  const timer = [...ui.timers.keys()][0]
  await timer()
  assert.equal(ui.requests.length, 2)
  ui.click('查看更新', ui.notice)
  assert.deepEqual(ui.navigation, [name])
  assert.equal(ui.notice(), null)
  assert.deepEqual(ui.writes, [])
  ui.dispose()
  assert.equal(ui.slots.size + ui.timers.size, 0)
  assert.ok(ui.requests.every(item => item.config.signal.aborted))
  await timer()
  assert.equal(ui.requests.length, 2)
})

test('no upgrade for empty, equal, older, restricted or unavailable installations', async t => {
  for (const [options, expected] of [
    [{ releases: [] }, '暂无正式插件版本'],
    [{ releases: [release('0.9.9'), release('1.0.0')] }, '已是最新版本'],
    [{ bundle: { source: 'github:other/project#main' } }, '不支持直接升级'],
    [{ bundle: { source: 'link:/test/project' } }, '链接到源码目录'],
    [{ bundle: { source: 'file:/test/project' } }, '链接到源码目录'],
    [{ bundle: { source: 'github:other/project#' + sha, update: 'git' } }, '不支持直接升级'],
    [{ bundle: { readOnlyReason: 'management-required' } }, '不支持直接升级'],
    [{ bundle: { enabled: false } }, '安装信息已变化'],
    [{ list: () => ({ ok: false }) }, '连接中断'],
    [{ fetch: async () => response(null, 429) }, 'GitHub 请求受限'],
    [{ fetch: async () => { throw new DOMException('timeout', 'TimeoutError') } }, '无法连接 GitHub'],
    [{ fetch: async () => response({}) }, '不匹配'],
    [{ fetch: async () => response(null, 500), language: 'en' }, 'unavailable'],
  ]) {
    const ui = mount(t, options)
    await tick()
    assert.ok(ui.text().includes(expected), ui.text())
    assert.equal(ui.button('立即更新'), undefined)
    assert.deepEqual(ui.writes, [])
    ui.dispose()
  }
})

test('one click migrates a local package to an exact, verified GitHub commit in a single DSH operation', async t => {
  const ui = mount(t)
  await tick()
  const upgrade = ui.button('立即更新').props.onClick
  await Promise.all([upgrade(), upgrade()])
  assert.deepEqual(ui.writes, [['install', pinned, { expected: { name, version: '1.10.0' }, enabled: true }]])
  assert.equal(ui.requests.length, 4)
  for (const { url, config } of ui.requests) {
    assert.ok(url.startsWith(api + '/'))
    assert.equal(config.credentials, 'omit')
    assert.equal(config.referrerPolicy, 'no-referrer')
    assert.equal(config.redirect, 'error')
    assert.equal(config.body, undefined)
  }
  assert.equal(ui.requests.at(-1).config.headers.Accept, 'application/vnd.github.raw+json')
  assert.match(ui.text(), /当前版本\s+v1\.10\.0 更新已完成/)
  assert.equal(ui.notice(), null)
})

test('refuses stale, withdrawn, malformed and mismatched releases before making changes', async t => {
  for (const options of [
    { release: release('1.10.0', { draft: true }) }, { release: release('9.0.0') },
    { sha: 'main' }, { package: { name: 'unrelated' } }, { package: { version: '1.10.1' } },
    { package: { scripts: { prepare: 'unwanted' } } }, { package: { dsh: {} } },
    { list: (n, b) => ok([n === 1 ? b : { ...b, source: 'link:/another' }]) },
  ]) {
    const ui = mount(t, options)
    await tick()
    await ui.click('立即更新')
    assert.match(ui.text(), /不匹配|安装信息已变化/)
    assert.deepEqual(ui.writes, [])
    ui.dispose()
  }
})

test('the native updater receives the correct pinned Git or registry target and reports recovery', async t => {
  for (const [update, source] of [
    ['git', 'github:' + repo + '#' + 'b'.repeat(40)],
    ['git', 'git+ssh://git@github.com/' + repo + '.git#' + 'c'.repeat(40)],
    ['registry', name + '@1.0.0'],
  ]) {
    const ui = mount(t, { bundle: { update, source }, update: ok({
      result: { application: 'failed' }, restore: { application: 'applied' },
    }) })
    await tick()
    await ui.click('立即更新')
    assert.deepEqual(ui.writes, [['update', name, '1.10.0', update === 'git' ? { spec: pinned } : {}]])
    assert.match(ui.text(), /已恢复原版本/)
    ui.dispose()
  }
})

test('restart, failed checks and activation errors have distinct results', async t => {
  for (const [answer, expected] of [
    [{ application: 'restart-required' }, '重启'],
    [{ application: 'failed', error: { code: 'incompatible-version' } }, '不兼容'],
    [{ application: 'failed', failedAt: 'spec-host', changed: false }, '下载失败'],
    [{ application: 'failed', stage: 'enable' }, '检查加载状态'],
    [{ application: 'overridden' }, '检查加载状态'],
    [{ application: 'cancelled' }, '更新未完成'],
  ]) {
    const ui = mount(t, { install: ok(answer) })
    await tick()
    await ui.click('立即更新')
    assert.ok(ui.text().includes(expected), ui.text())
    assert.equal(ui.writes.length, 1)
    if (answer.application === 'restart-required') {
      assert.equal(ui.button('检查更新'), undefined)
      await [...ui.timers.keys()][0]()
      assert.ok(ui.text().includes('重启'))
    }
    ui.dispose()
  }
})

test('disposal during release verification cancels any pending change', async t => {
  const ui = mount(t)
  await tick()
  const pending = ui.click('立即更新')
  ui.dispose()
  await pending
  assert.deepEqual(ui.writes, [])
})
