// DeepSeek Harness owns registration and teardown. All workflows use the same project sources.
import { existsSync, readFileSync, watchFile, unwatchFile } from 'node:fs'
import { homedir } from 'node:os'
import { isAbsolute, join } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'literature-search'
export const inject = ['skills']
const root = fileURLToPath(new URL('../', import.meta.url))
const manifest = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'))
const modules = new Map([
  ['literature-research', 'litsearch.discovery'],
  ['paper-data-extraction', 'litsearch.document_parse'],
  ['word-zotero-citations', 'litsearch_zotero.dynamic_citations'],
])

function developerInterpreter(home) {
  try {
    const config = JSON.parse(readFileSync(join(home, 'literature-search', 'python.json'), 'utf8'))
    if (config.owner === manifest.name && typeof config.python === 'string') return config.python
  } catch {
    // A regular installation does not require or create any development configuration.
  }
}

function interpreter() {
  const windows = process.platform === 'win32'
  const home = process.env.DSH_HOME || join(homedir(), '.dsh')
  const venv = windows ? 'Scripts/python.exe' : 'bin/python'
  const candidates = [
    process.env.LITSEARCH_DSH_PYTHON,
    developerInterpreter(home),
    join(home, 'literature-search', 'venv', venv),
    join(root, '.venv', venv),
    join(home, 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python',
      windows ? 'python.exe' : 'bin/python3'),
  ]
  return candidates.find(p => p && isAbsolute(p) && existsSync(p)) || (windows ? 'python' : 'python3')
}

function launch(module) {
  const windows = process.platform === 'win32'
  const quote = value => "'" + value.replaceAll("'", windows ? "''" : "'\\''") + "'"
  const runner = join(root, 'scripts', 'dsh_run.py')
  return (windows ? '& ' : '') + quote(interpreter()) + ' -I -B -X utf8 ' + quote(runner) + ' -m ' + module + ' --help'
}

function readSkill(id) {
  const dir = join(root, 'skills', id)
  const path = join(dir, 'SKILL.md')
  const text = readFileSync(path, 'utf8').replace(/^\uFEFF/, '').replaceAll('\r\n', '\n')
  const parts = /^---\n([\s\S]*?)\n---\n([\s\S]+)$/.exec(text)
  const description = parts && /^description: +(.+)$/m.exec(parts[1])?.[1].trim()
  if (!description || /^name: +(.+)$/m.exec(parts[1])?.[1].trim() !== id) {
    throw new Error('Invalid literature skill: ' + id)
  }
  const summary = {
    name: id, description, path, source: 'bundled', provider: manifest.name,
    resourceBase: { kind: 'directory', path: dir },
    invocation: { modelInvocable: true, userInvocable: true },
  }
  return { summary, body: parts[2] }
}

export function apply(ctx) {
  ctx.skills.registerProvider(control => {
    // Do not hold directory handles while Windows replaces an installed package.
    // Only a developer checkout needs live discovery of changes to the skill metadata.
    if (!root.split(/[\\/]/).includes('node_modules')) {
      for (const id of modules.keys()) {
        const path = join(root, 'skills', id, 'SKILL.md')
        const changed = () => { if (!control.signal.aborted) control.invalidate() }
        watchFile(path, { persistent: false, interval: 2500 }, changed)
        control.signal.addEventListener('abort', () => unwatchFile(path, changed), { once: true })
      }
    }
    return {
      name: manifest.name,
      async list() {
        return Array.from(modules.keys(), id => ({
          ...readSkill(id).summary, rank: 600, locator: id,
        }))
      },
      async get(candidate) {
        const id = candidate.locator
        if (!modules.has(id)) return
        const { summary, body } = readSkill(id)
        const lang = process.platform === 'win32' ? 'powershell' : 'sh'
        const example = launch(modules.get(id))
        const content = [
          '## DeepSeek Harness 本机入口', '',
          '在用户工作区执行。正文和参考文件中的 python -m 示例统一用下方启动方式，替换 -m 后的模块和参数。保留原始输入，每次使用新的输出目录。',
          '', '```' + lang, example, '```', '', body,
        ].join('\n')
        return { ...summary, content }
      },
    }
  })
  ctx.inject(['commands'], scope => {
    scope.commands.register({
      name: 'literature', description: '查看文献检索插件版本、技能和更新入口',
      handler: () => ({
        kind: 'success',
        text: [
          '文献检索与证据整理 v' + manifest.version,
          '检索与补漏、综述编排与审稿 · literature-research',
          '论文表格与 OCR · paper-data-extraction',
          'Word / Zotero 动态引文 · word-zotero-citations',
          '可直接描述任务。版本检查和升级位于“插件 → 文献检索与证据整理”。',
        ].join('\n'),
      }),
    })
  })
}
