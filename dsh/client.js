// Client bundle for the DSH module loader. No external scripts or model calls.
(() => {
  const NAME = 'dsh-literature-search'
  const REPO = 'Jimmy-ui456/literature-review-pipeline'
  const API = 'https://api.github.com/repos/' + REPO
  const HOME = 'https://github.com/' + REPO
  const PERIOD = 12 * 60 * 60 * 1000
  const VERSION = /^(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})$/
  const text = {
    zh: {
      title: '版本更新', product: '文献检索与证据整理', current: '当前版本', check: '检查更新',
      update: '立即更新', close: '稍后提醒', checking: '正在检查 GitHub 发布版本…',
      available: '发现新版本', latest: '已是最新版本', empty: 'GitHub 暂无正式插件版本',
      offline: '暂时无法连接 GitHub，现有功能可继续使用。', limited: 'GitHub 请求受限，请稍后再试。',
      invalid: '发布版本或插件信息不匹配，已停止更新。', changed: '安装信息已变化，请重新检查。',
      unsupported: '当前安装来源不支持直接升级。请核对安装来源和管理权限。',
      local: '首次更新将切换到 GitHub 发布版，保留本地安装包和研究资料。',
      linked: '当前插件链接到源码目录。请在原项目中同步，或改用独立插件包后再更新。',
      schedule: '启用时自动检查，此后每 12 小时检查一次。仅在点击更新后安装。',
      updating: '正在通过 DSH 更新插件，请保持窗口打开…', updated: '更新已完成',
      restart: '新版已安装，重启 DeepSeek Harness 后生效。', restored: '更新未完成，已恢复原版本。',
      failed: '更新未完成，请查看 DSH 插件管理中的安装状态。', reconnect: '连接中断，请在插件管理中核对安装状态。',
      attention: '请在插件管理中检查加载状态，必要时重新启用插件。',
      show: '查看更新', notes: '查看发布说明', incompatible: '新版与当前 DSH 不兼容，请先更新 DSH。',
      download: '下载失败，已保留旧版。请检查 Git 和 GitHub 网络连接。',
    },
    en: {
      title: 'Updates', product: 'Literature search', current: 'Installed version', check: 'Check for updates',
      update: 'Update now', close: 'Remind me later', checking: 'Checking GitHub releases…',
      available: 'New version available', latest: 'Up to date', empty: 'No stable plugin releases on GitHub yet',
      offline: 'GitHub is unavailable. You can keep using this version.', limited: 'GitHub rate limit reached. Try again later.',
      invalid: 'The release or its package metadata did not match. Update stopped.', changed: 'Installation changed. Check again.',
      unsupported: 'This installation cannot be updated directly. Check its source and permissions.',
      local: 'The first update switches to a GitHub release. Your original package and research files stay in place.',
      linked: 'This is a source directory link. Sync the checkout or install the standalone plugin package to use updates.',
      schedule: 'Checks when enabled and every 12 hours. Installs only when you click Update.',
      updating: 'Updating through DSH. Keep this window open…', updated: 'Updated successfully',
      restart: 'Installed. Restart DeepSeek Harness to activate the new version.', restored: 'Update failed. Previous version restored.',
      failed: 'Update incomplete. Check the installation in Plugins.', reconnect: 'Connection lost. Check the installation in Plugins.',
      attention: 'Check the loading status in Plugins and enable the bundle if needed.',
      show: 'View update', notes: 'Release notes', incompatible: 'This version requires a different DSH version.',
      download: 'Download failed. Your current version is unchanged. Check Git and your connection to GitHub.',
    },
  }

  class UpdateError extends Error {}

  function fail(code) { throw new UpdateError(code) }

  function reason(error, fallback) {
    return error instanceof UpdateError ? error.message : fallback
  }

  function compare(a, b) {
    const left = a.split('.').map(Number), right = b.split('.').map(Number)
    return left[0] - right[0] || left[1] - right[1] || left[2] - right[2]
  }

  // The Python project has its own version line. Ignore unrelated tags and previews.
  function latest(releases) {
    if (!Array.isArray(releases)) fail('invalid')
    const versions = releases.filter(r => r && r.draft === false && r.prerelease === false
      && typeof r.tag_name === 'string' && r.tag_name.startsWith('dsh-v'))
      .map(r => r.tag_name.slice(5)).filter(v => VERSION.test(v))
    return versions.sort(compare).at(-1)
  }

  async function github(path, signal, raw = false) {
    const deadline = AbortSignal.timeout(12000)
    const response = await fetch(API + path, {
      signal: AbortSignal.any([signal, deadline]), credentials: 'omit', referrerPolicy: 'no-referrer',
      redirect: 'error', cache: 'no-store',
      headers: { Accept: raw ? 'application/vnd.github.raw+json' : 'application/vnd.github+json' },
    }).catch(() => fail('offline'))
    if (response.status === 403 || response.status === 429) fail('limited')
    if (!response.ok) fail(response.status === 404 ? 'invalid' : 'offline')
    return response.json().catch(() => fail('invalid'))
  }

  async function releaseTarget(version, signal) {
    if (!VERSION.test(version)) fail('invalid')
    const release = await github('/releases/tags/dsh-v' + version, signal)
    if (latest([release]) !== version) fail('invalid')
    const sha = (await github('/commits/dsh-v' + version, signal))?.sha
    if (typeof sha !== 'string' || !/^[a-f0-9]{40}$/.test(sha)) fail('invalid')
    const pkg = await github('/contents/package.json?ref=' + sha, signal, true)
    if (pkg?.name !== NAME || pkg.version !== version || pkg.main !== './dsh/host.js'
      || pkg.dsh?.bundle?.patch !== './dsh/cordis.patch.yml' || !pkg.dsh?.client
      || pkg.exports?.['./client'] !== './dsh/client.js' || Object.keys(pkg.scripts || {}).length) fail('invalid')
    return 'git+' + HOME + '.git#' + sha
  }

  async function call(result) {
    const reply = await result
    if (!reply?.ok) fail('reconnect')
    return reply.value
  }

  async function installed(manager) {
    const entries = await call(manager.listBundles({ names: [NAME] }))
    const found = Array.isArray(entries) && entries.find(b => b.name === NAME)
    if (!found?.installed || !found.enabled || !VERSION.test(found.version)) fail('changed')
    return found
  }

  function sourceKind(bundle) {
    if (bundle.readOnlyReason || bundle.availability !== 'profile' || !bundle.removable) return 'unsupported'
    if (bundle.update === 'registry') return 'registry'
    if (bundle.update === 'git') {
      const match = /^(?:github:|(?:git\+)?https:\/\/github\.com\/|(?:git\+)?ssh:\/\/git@github\.com\/|git@github\.com:)([^#]+)#[a-f0-9]{40}$/i.exec(bundle.source)
      return match?.[1].replace(/\.git$/i, '').toLowerCase() === REPO.toLowerCase() ? 'git' : 'unsupported'
    }
    // A folder link can be a Windows junction into a source checkout. Never
    // overwrite it with pnpm. Only a standalone tarball is safe to migrate.
    if (/^file:(?:[A-Za-z]:[\\/]|\/).+\.(?:tgz|tar\.gz)$/i.test(bundle.source || '')) return 'local'
    if (/^(?:file|link):/.test(bundle.source || '')) return 'linked'
    return 'unsupported'
  }

  function outcome(answer) {
    if (!answer) return 'reconnect'
    if (answer.application === 'restart-required') return 'restart'
    if (answer.application === 'applied') return 'updated'
    if (answer.application === 'overridden' || answer.stage === 'enable') return 'attention'
    if (answer.error?.code === 'incompatible-version') return 'incompatible'
    if (answer.error?.code === 'unexpected-package' || answer.error?.code === 'not-bundle') return 'invalid'
    if (!answer.changed && (answer.failedAt === 'spec-host' || answer.packageResult?.kind === 'network'
      || /ERR_PNPM_GIT_FETCH_FAILED/.test(answer.packageResult?.output || ''))) return 'download'
    return 'failed'
  }

  async function install(manager, bundle, version, signal) {
    const kind = sourceKind(bundle)
    if (kind === 'unsupported' || kind === 'linked') fail(kind)
    if (!VERSION.test(version) || compare(version, bundle.version) <= 0) fail('invalid')
    const spec = await releaseTarget(version, signal)
    const current = await installed(manager)
    if (current.version !== bundle.version || current.source !== bundle.source || sourceKind(current) !== kind) fail('changed')
    signal.throwIfAborted()
    if (kind !== 'local') {
      const result = await call(manager.updateBundle(NAME, version, kind === 'git' ? { spec } : {}))
      if (result.restore) return result.restore.application === 'applied' ? 'restored' : 'failed'
      return outcome(result.result)
    }

    // A pinned Git spec can replace a standalone tarball in a single DSH install.
    // DSH validates the exact package before activation and owns restart handling.
    // Never uninstall before a download or write profile files here.
    return outcome(await call(manager.installBundle(spec, { expected: { name: NAME, version }, enabled: true })))
  }

  function updates(manager) {
    const life = new AbortController()
    const listeners = new Set()
    let state = { phase: 'checking', busy: false, notice: false }
    let timer
    function set(patch) {
      if (life.signal.aborted) return
      state = { ...state, ...patch }
      for (const fn of listeners) fn()
    }
    async function check() {
      if (state.busy || life.signal.aborted || state.phase === 'restart') return
      set({ busy: true, phase: 'checking', notice: false, next: undefined })
      try {
        const bundle = await installed(manager)
        set({ bundle })
        const version = latest(await github('/releases?per_page=100', life.signal))
        if (!version) return set({ phase: 'empty' })
        if (compare(version, bundle.version) <= 0) return set({ phase: 'latest' })
        const kind = sourceKind(bundle)
        set({ phase: ['unsupported', 'linked'].includes(kind) ? kind : 'available', next: version, notice: true })
      } catch (err) {
        set({ phase: reason(err, 'reconnect') })
      } finally {
        set({ busy: false })
      }
    }
    async function upgrade() {
      if (state.busy || life.signal.aborted || state.phase !== 'available') return
      const { bundle, next } = state
      set({ busy: true, phase: 'updating', notice: false })
      try {
        const phase = await install(manager, bundle, next, life.signal)
        set({ phase, bundle: phase === 'updated' || phase === 'restart' ? { ...bundle, version: next } : bundle })
      } catch (err) {
        set({ phase: reason(err, 'reconnect') })
      } finally {
        set({ busy: false })
      }
    }
    return {
      check, upgrade,
      start() {
        void check()
        timer = setInterval(check, PERIOD)
        return () => { clearInterval(timer); life.abort(); listeners.clear() }
      },
      subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn) },
      snapshot: () => state,
      dismiss: () => set({ notice: false }),
    }
  }

  window.__ModuleLoader__.load({
    id: NAME,
    factory(require) {
      const React = require('react')
      const h = React.createElement
      return {
        inject: ['slots', 'locale', 'remote', 'remote.pluginManager', 'remoteAccess'],
        apply(ctx) {
          ctx.effect(() => ctx.locale.register(NAME, text), 'literature-search: locales')
          const t = ctx.locale.bind(NAME)
          ctx.remoteAccess.whenAccess('pluginManager/listBundles', function* () {
            const controller = updates(ctx.remote.pluginManager)
            const useState = () => React.useSyncExternalStore(controller.subscribe, controller.snapshot)
            const button = (label, action, primary = false, disabled = false) => h('button', {
              type: 'button', disabled, onClick: action,
              style: {
                font: 'inherit', fontSize: 13, fontWeight: 500, whiteSpace: 'nowrap',
                padding: '7px 13px', borderRadius: 9, cursor: disabled ? 'wait' : 'pointer',
                border: '1px solid var(--dsw-alias-border-l2)', opacity: disabled ? .65 : 1,
                background: primary ? 'var(--dsw-alias-button-primary-fill)' : 'var(--dsw-alias-bg-base)',
                color: primary ? 'var(--dsw-alias-label-primary-foreground)' : 'var(--dsw-alias-label-primary)',
              },
            }, t(label))
            const row = { display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }
            const card = {
              border: '1px solid var(--dsw-alias-border-l2)', borderRadius: 14,
              background: 'var(--dsw-alias-bg-layer-1)', color: 'var(--dsw-alias-label-primary)',
              padding: 16, fontSize: 14, lineHeight: 1.6, overflowWrap: 'anywhere',
            }
            function Panel() {
              const { phase, busy, bundle, next } = useState()
              const available = phase === 'available'
              const status = t(phase) + (available || phase === 'unsupported' || phase === 'linked' ? ' · v' + next : '')
              return h('section', { style: card, 'aria-label': t('title') },
                h('div', { style: { ...row, justifyContent: 'space-between' } },
                  h('strong', null, t('title')),
                  bundle && h('span', { style: { fontSize: 13 } }, t('current') + '  v' + bundle.version)),
                h('div', { style: { ...row, marginTop: 12, marginBottom: 10 } },
                  h('span', { role: 'status', style: { flex: '1 1 155px' } }, status),
                  available && h('a', { href: HOME + '/releases/tag/dsh-v' + next, target: '_blank',
                    rel: 'noopener noreferrer', style: { fontSize: 13, color: 'inherit', textDecoration: 'underline' } }, t('notes')),
                  phase !== 'restart' && button('check', controller.check, false, busy),
                  available && button('update', controller.upgrade, true, busy)),
                busy && h('progress', { 'aria-label': status, style: { width: '100%', height: 5 } }),
                h('div', { style: { color: 'var(--dsw-alias-label-secondary)', fontSize: 13 } },
                  available && sourceKind(bundle) === 'local' && h('p', null, t('local')),
                  t('schedule')))
            }
            function Notice() {
              const state = useState()
              if (!state.notice) return null
              return h('aside', { role: 'status', style: {
                ...card, position: 'fixed', right: 20, bottom: 24, maxWidth: 'min(360px, 90vw)',
                boxSizing: 'border-box', pointerEvents: 'auto', boxShadow: '0 8px 25px var(--dsw-alias-border-l2)',
              } },
              h('strong', null, t('product')), h('div', null, t('available') + ' · v' + state.next),
              h('div', { style: { ...row, marginTop: 10, justifyContent: 'flex-end' } },
                button('close', controller.dismiss), button('show', () => {
                  ctx.get('pluginNavigation')?.openBundle(NAME)
                  controller.dismiss()
                }, true)))
            }
            yield ctx.slots.inject('plugins.bundle.config', () => ctx.slots.register({
              name: 'plugins.bundle.config', key: NAME, locale: NAME,
            }, Panel))
            yield ctx.slots.inject('shell.overlay', () => ctx.slots.register({
              name: 'shell.overlay', id: NAME + '.notice', locale: NAME,
            }, Notice))
            yield controller.start()
          })
        },
      }
    },
  })
})()
