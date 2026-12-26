import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

// Exercise the exact script embedded in a report, without a network or a DOM dependency.
const source = readFileSync(new URL('../litsearch/synthesis_editor.py', import.meta.url), 'utf8')
const script = /_SCRIPT = r"""([\s\S]*?)"""/.exec(source)[1]

function editor(ids, locked = []) {
  const points = ids.map(id => ({
    id, question: '问题 ' + id, section: '验证', role: 'any', min_papers: 1, claims: [], terms: [], dois: [],
  }))
  const elements = new Map()
  function get(id) {
    if (!elements.has(id)) elements.set(id, { id, add() {}, replaceChildren() {}, focus() {}, showModal() {} })
    return elements.get(id)
  }
  get('data').textContent = JSON.stringify({
    outline: { title: '机器学习', points }, choices: [], roles: { any: '不限' }, locked, suggested: {},
  })
  const buttons = ids.map(edit => ({ dataset: { edit } }))
  const downloads = []
  runInNewContext(script, {
    document: {
      getElementById: get, querySelectorAll: () => buttons,
      createElement: () => ({ click() {} }),
    },
    window: { addEventListener() {} }, Option: class {}, confirm: () => true,
    Blob, URL: { createObjectURL(blob) { downloads.push(blob); return 'blob:download' } }, setTimeout() {},
  })
  return {
    get, buttons,
    open(id) { buttons.find(b => b.dataset.edit === id).onclick() },
    typeQuestion(value) {
      const field = get('question')
      field.value = value
      get('fields').oninput({ target: field })
    },
    async download() {
      get('planner').onsubmit({ preventDefault() {} })
      return JSON.parse(await downloads.at(-1).text()).points
    },
  }
}

test('a new question does not inherit a removed question’s revision key', async () => {
  const e = editor(['q1', 'q2', 'q4'])
  e.open('q2')
  e.get('remove').onclick()
  assert.equal(e.buttons[1].disabled, true)
  e.get('add').onclick()
  const first = e.get('point').value
  assert.ok(!['q1', 'q2', 'q4'].includes(first))
  e.get('remove').onclick()
  e.get('add').onclick()
  e.typeQuestion('新模型推理速度？')
  const result = await e.download()
  assert.deepEqual(result.map(p => p.question), ['问题 q1', '新模型推理速度？', '问题 q4'])
  assert.ok(!['q1', 'q2', 'q4', first].includes(result[1].id))
})

test('at 500 questions the user can remove one and add a fresh replacement', async () => {
  const ids = Array.from({ length: 500 }, (_, i) => 'q' + (i + 1))
  const e = editor(ids, ['q1'])
  e.open('q1')
  assert.equal(e.get('remove').disabled, true)
  assert.equal(e.get('add').disabled, true)
  e.get('add').onclick()
  assert.equal(e.get('point').value, 'q1')
  e.open('q500')
  e.get('remove').onclick()
  assert.equal(e.get('add').disabled, false)
  e.get('add').onclick()
  e.typeQuestion('另一个问题')
  assert.equal(e.get('add').disabled, true)
  const points = await e.download()
  assert.equal(points.length, 500)
  assert.equal(new Set(points.map(p => p.id)).size, 500)
  assert.equal(points.some(p => p.id === 'q500'), false)
})
