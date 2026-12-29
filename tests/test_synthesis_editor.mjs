import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

// Exercise the exact script embedded in a report, without a network or a DOM dependency.
const source = readFileSync(new URL('../litsearch/synthesis_editor.py', import.meta.url), 'utf8')
const script = /_SCRIPT = r"""([\s\S]*?)"""/.exec(source)[1]

function editor(ids, locked = [], choices = [], assigned = [], suggested = {}, maxBytes = 16 * 1024 * 1024) {
  const points = ids.map(id => ({
    id, question: '问题 ' + id, section: '验证', role: 'any', min_papers: 1, claims: [], terms: [], dois: [],
  }))
  points[0].claims = assigned
  let focused
  function element() {
    return {
      children: [], add() {}, focus(options) { focused = this; this.focusOptions = options },
      setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end },
      scrollIntoView() {},
      after(item) {
        item.remove()
        this.hint = item
        item.remove = () => { delete this.hint }
      },
      remove() {},
      matches(selector) { return selector === ':focus-visible' && !!this.keyboard },
      showModal() {}, click() {},
      addEventListener(name, fn) { this['on' + name] = fn },
      append(...items) { this.children.push(...items) },
      removeChild(item) {
        const i = this.children.indexOf(item)
        assert.notEqual(i, -1)
        this.children.splice(i, 1)
        if (item.children.includes(focused)) focused = undefined
      },
      insertBefore(item, before) {
        if (this.children.includes(item)) this.removeChild(item)
        const i = before === null ? this.children.length : this.children.indexOf(before)
        assert.notEqual(i, -1)
        this.children.splice(i, 0, item)
      },
      replaceChildren(...items) { this.children = items },
    }
  }
  const elements = new Map()
  function get(id) {
    if (!elements.has(id)) elements.set(id, { id, ...element() })
    return elements.get(id)
  }
  const menu = get('point')
  menu.add = option => menu.children.push(option)
  Object.defineProperties(menu, {
    options: { get: () => menu.children },
    selectedIndex: { get: () => menu.options.findIndex(option => option.value === menu.value) },
  })
  get('data').textContent = JSON.stringify({
    outline: { title: '机器学习', points }, choices, roles: { any: '不限', primary: '原始研究' }, locked, suggested, maxBytes,
  })
  const buttons = ids.map(edit => ({ dataset: { edit } }))
  const downloads = []
  const css = { supports: selector => selector === 'selector(:focus-visible)' }
  runInNewContext(script, {
    document: {
      get activeElement() { return focused },
      getElementById: get, querySelectorAll: () => buttons,
      createElement: element,
    },
    window: { CSS: css, addEventListener() {} }, confirm: () => true,
    Option: class { constructor(text, value) { this.text = text; this.value = value } },
    Blob, URL: { createObjectURL(blob) { downloads.push(blob); return 'blob:download' } }, setTimeout() {},
  })
  return {
    get, buttons, css, latestFile: () => downloads.at(-1),
    active: () => focused,
    submit() {
      get('planner').onsubmit({ preventDefault() {} })
      return downloads.length
    },
    open(id) { buttons.find(b => b.dataset.edit === id).onclick() },
    typeQuestion(value) {
      const field = get('question')
      field.value = value
      get('fields').oninput({ target: field })
    },
    async downloadPlan() {
      get('planner').onsubmit({ preventDefault() {} })
      return JSON.parse(await downloads.at(-1).text())
    },
    async download() { return (await this.downloadPlan()).points },
  }
}

test('retitling lists every affected lock without unlocking or changing any question', async () => {
  const ids = ['design', 'test-set', 'independent_3']
  const locked = [ids[0], ids[2]]
  const e = editor(ids, locked)
  e.open(ids[0])
  const initial = await e.downloadPlan()
  const title = e.get('title'), warning = e.get('title-warning')
  title.value = '另一篇综述'
  title.oninput()
  assert.equal(warning.hidden, false)
  assert.ok(e.get('title-impact').textContent.includes('2 个'))
  assert.equal(e.get('title-lock-ids').textContent, locked.join(' '))
  e.open(ids[2])
  assert.equal(e.get('fields').disabled, true)
  assert.deepEqual(await e.downloadPlan(), { ...initial, title: title.value })
  title.value = '  ' + initial.title + '  '
  title.oninput()
  assert.equal(warning.hidden, true)
  // A pasted byte order mark is kept by the backend even though JS trim() drops it.
  title.value = '\uFEFF' + initial.title
  title.oninput()
  assert.equal(warning.hidden, false)
})

test('a new title has no lock warning on an unlocked plan', () => {
  const e = editor(['design'])
  e.open('design')
  e.get('title').value = '另一篇综述'
  e.get('title').oninput()
  assert.equal(e.get('title-warning').hidden, true)
})

test('Enter in the live filter never submits a draft or interferes with composition', async () => {
  const e = editor(['design'], [], sameTitleChoices(2))
  e.open('design')
  e.typeQuestion('保留手改的问题')
  const field = e.get('filter')
  field.value = '相同题名'
  field.oninput()
  function prevented(key, isComposing = false) {
    let cancelled = false
    field.onkeydown?.({ key, isComposing, preventDefault() { cancelled = true } })
    return cancelled
  }
  assert.equal(prevented('Enter'), true)
  assert.equal(prevented('Enter', true), false)
  for (const key of ['Tab', 'Escape', 'ArrowDown', 'Process']) assert.equal(prevented(key), false)
  assert.equal(e.get('notice').textContent, '改动尚未下载。')
  const [question] = await e.download()
  assert.equal(question.question, '保留手改的问题')
  assert.deepEqual(question.claims, [])
})

test('the question menu reflects live wording without rebuilding unchanged options', async () => {
  const e = editor(['first', 'other', 'last'], ['other'])
  e.open('first')
  const menu = e.get('point'), [first, other, last] = menu.options
  e.typeQuestion('如何评估 <测试集>？')
  assert.equal(first.text, '1 · 验证 · 如何评估 <测试集>？')
  const section = e.get('section')
  section.value = '外部验证'
  e.get('fields').oninput({ target: section })
  assert.equal(first.text, '1 · 外部验证 · 如何评估 <测试集>？')
  menu.value = 'other'
  menu.onchange()
  assert.equal(e.get('fields').disabled, true)
  assert.equal(menu.options[0], first)
  assert.equal(menu.options[1], other)
  e.open('last')
  assert.equal(menu.options[2], last)
  assert.equal(e.get('fields').disabled, false)
  const points = await e.download()
  assert.deepEqual(points.map(p => p.id), ['first', 'other', 'last'])
  assert.equal(points[0].question, '如何评估 <测试集>？')
  assert.equal(points[1].section, '验证')
})

test('menu positions and labels track insert, reorder and removal by question ID', async () => {
  const e = editor(['q1', 'q3'])
  e.open('q1')
  const menu = e.get('point')
  const check = async () => {
    const points = await e.download()
    assert.deepEqual(menu.options.map(o => o.value), points.map(p => p.id))
    assert.deepEqual(menu.options.map(o => o.text), points.map((p, i) => (i + 1) + ' · ' + p.section + ' · ' + p.question))
  }
  e.get('add').onclick()
  const fresh = menu.value
  assert.notEqual(fresh, 'q3')
  e.typeQuestion('新增问题')
  await check()
  for (const key of ['down', 'up', 'up']) {
    e.get(key).onclick()
    assert.equal(menu.value, fresh)
    await check()
  }
  e.get('remove').onclick()
  assert.equal(menu.value, 'q1')
  assert.equal(menu.options.length, 2)
  await check()
})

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

function sameTitleChoices(n) {
  return Array.from({ length: n }, (_, i) => ({
    id: (i + 1).toString(16).padStart(24, '0'), title: '相同题名', text: '相同表述',
    doi: '10.1234/example', where: '第 ' + (i + 1) + ' 页', role: 'primary', runs: [1], pdf: i % 2 === 0,
  }))
}

test('resolver links and DOI prefixes find only that paper while keeping literal text search', async () => {
  const choices = sameTitleChoices(8)
  const names = ['10.5555/STUDY', '10.5555/study.2', '10.5555/a#b', '10.5555/a%23b',
    '10.5555/Ñ', '10.5555/ñ', '10.5555/other', '10.5555/study']
  for (const [i, entry] of choices.entries()) {
    entry.doi = names[i]
    entry.text = '论点 ' + i
  }
  choices[6].title = '访问 https://publisher.example/10.5555/study'
  const e = editor(['q1'], [], choices, [], { q1: [choices[7].id] })
  e.open('q1')
  const filter = e.get('filter'), box = e.get('candidates')
  for (const [query, expected] of [
    ['https://doi.org/10.5555/study', [7, 0]],
    ['  DOI : 10.5555/Study  ', [7, 0]],
    ['doi: HTTP://DX.DOI.ORG/10.5555%2FSTUDY?view=1#top', [7, 0]],
    ['https://doi.org/10.5555/a%23b?track=1', [2]],
    ['https://doi.org/10.5555/a%2523b', [3]], ['DOI:10.5555/a%23b', [3]],
    ['https://doi.org/10.5555/%C3%91', [4]], ['doi:10.5555/ñ', [5]],
    ['https://doi.org/10.5555/a%zz', []], ['https://doi.org/10.5555/%C3', []],
    ['https://doi.org.invalid/10.5555/study', []],
    ['https://publisher.example/10.5555/study', [6]],
    ['10.5555/stud', [7, 0, 1, 6]], ['论点 1', [1]], [choices[3].id, [3]],
  ]) {
    filter.value = query
    filter.oninput()
    const hits = box.children.map(el => Number(el.children[1].textContent.split(' ').at(-1)))
    assert.deepEqual(hits, expected, query)
    assert.ok(box.children.every(el => !el.children[0].checked))
  }
  assert.deepEqual((await e.download())[0].claims, [])
})

test('a pasted DOI never bypasses point requirements, selected links or locks', async () => {
  const choices = sameTitleChoices(8)
  for (const [i, entry] of choices.entries()) {
    entry.doi = i ? '10.5555/key' : '10.5555/selected'
    entry.text = '论点 ' + i
    entry.quantitative = i !== 4
  }
  choices[2].role = 'background'
  choices[6].caution = '需要核对'
  const e = editor(['first', 'other'], [], choices, [choices[0].id])
  e.open('first')
  const filter = e.get('filter'), box = e.get('candidates')
  filter.value = 'https://doi.org/10.5555/key'
  filter.oninput()
  assert.equal(box.children.length, 7)
  for (const [key, value] of [['role', 'primary'], ['quantitative', true], ['pdf', true]]) {
    const field = e.get(key)
    if (key === 'role') field.value = value
    else { field.type = 'checkbox'; field.checked = value }
    e.get('fields').oninput({ target: field })
  }
  assert.equal(box.children.length, 1)
  assert.equal(box.children[0].children[0].checked, true)
  assert.deepEqual((await e.download())[0].claims, [choices[0].id])
  const locked = editor(['q1'], ['q1'], choices, [choices[0].id])
  locked.open('q1')
  locked.get('filter').value = filter.value
  locked.get('filter').oninput()
  const pinned = locked.get('candidates').children
  assert.equal(pinned.length, 7)
  assert.ok(pinned.every(el => el.children[0].disabled))
  assert.deepEqual((await locked.download())[0].claims, [choices[0].id])
})

test('report order survives filters with existing links first and other choices in catalog order', async () => {
  const choices = sameTitleChoices(9)
  const ids = indexes => indexes.map(i => choices[i].id)
  for (const [i, c] of choices.entries()) {
    c.text = '论点' + i
    if ([1, 6, 7, 8].includes(i)) c.doi = '10.5555/required'
  }
  choices[7].caution = '暂缓'
  const e = editor(['q1', 'q2'], ['q2'], choices, ids([5, 3]), {
    q1: ids([8, 7, 4, 1, 6]), q2: ids([6, 1, 8]),
  })
  const box = e.get('candidates'), filter = e.get('filter')
  const order = () => box.children.map(el => Number(el.children[1].textContent.at(-1)))
  e.open('q1')
  assert.deepEqual(order(), [5, 3, 8, 4, 1, 6, 0, 2])
  filter.value = 'https://doi.org/10.5555/required'
  filter.oninput()
  assert.deepEqual(order(), [5, 3, 8, 1, 6])
  const pdf = e.get('pdf')
  pdf.type = 'checkbox'
  pdf.checked = true
  e.get('fields').oninput({ target: pdf })
  assert.deepEqual(order(), [5, 3, 8, 6])
  e.open('q2')
  assert.deepEqual(order(), [6, 1, 8, 0, 2, 3, 4, 5])
  assert.ok(box.children.every(el => el.children[0].disabled))
  assert.deepEqual((await e.download()).map(p => p.claims), [ids([5, 3]), []])
})

test('a deselected suggestion returns to its report position with open quotes across pages', async () => {
  const choices = sameTitleChoices(124)
  for (const c of choices) {
    c.text = c.id
    c.quotes = [{ id: 'card-' + c.id, quote: '原句 ' + c.id }]
  }
  const links = [choices[3].id], suggestions = [122, 120, 1, 112].map(i => choices[i].id)
  const e = editor(['q1'], [], choices, links, { q1: suggestions })
  e.open('q1')
  const box = e.get('candidates'), more = e.get('choice-more')
  const order = () => box.children.filter(el => el.children[0].type === 'checkbox')
    .map(el => el.children[1].textContent.slice(-24))
  const first = [...links, ...suggestions]
  const all = [...first, ...choices.map(c => c.id).filter(id => !first.includes(id))]
  assert.deepEqual(order(), all.slice(0, 61))
  const label = box.children[4], preview = box.children[5], cb = label.children[0]
  preview.open = true
  preview.ontoggle()
  cb.checked = true
  cb.onchange()
  assert.deepEqual((await e.download())[0].claims, [...links, suggestions[1]])
  assert.equal(box.children[3], preview)
  more.onclick()
  cb.checked = false
  cb.onchange()
  assert.deepEqual(order(), all.slice(0, 121))
  assert.equal(box.children[4], label)
  assert.equal(box.children[5], preview)
  assert.ok(preview.open)
  more.onclick()
  assert.deepEqual(order(), all)
  assert.deepEqual((await e.download())[0].claims, links)
})

test('editing search criteria keeps report suggestions distinct from explicit links', async () => {
  const choices = sameTitleChoices(3)
  choices[2].text = '原测试集'
  const e = editor(['q1'], [], choices, [choices[0].id], { q1: [choices[2].id] })
  e.open('q1')
  for (const [key, value] of [['terms', 'external evaluation'], ['dois', '10.1234/new']]) {
    const field = e.get(key)
    field.tagName = 'TEXTAREA'
    field.value = value
    e.get('fields').oninput({ target: field })
  }
  e.get('filter').oninput()
  const rows = e.get('candidates').children
  assert.equal(rows[1].children[1].textContent, '【原报告建议】原测试集')
  assert.equal(rows[1].children[0].checked, false)
  const [point] = await e.download()
  assert.deepEqual(point.terms, ['external evaluation'])
  assert.deepEqual(point.dois, ['10.1234/new'])
  assert.deepEqual(point.claims, [choices[0].id])
})

test('an invalid field keeps the current filter, expanded sources and original list text', async () => {
  for (const key of ['terms', 'dois']) {
    const choices = sameTitleChoices(121)
    choices[0].quotes = [{ id: 'card', quote: '已打开的原句' }]
    const e = editor(['q1'], [], choices, [choices[0].id])
    e.open('q1')
    const field = e.get(key), filter = e.get('filter'), box = e.get('candidates')
    field.tagName = 'TEXTAREA'
    const entries = Array.from({ length: 100 }, (_, i) => '10.1234/example-' + i)
    const raw = '  ' + entries.join('\n') + '\n　\n  10.1234/extra  \n'
    field.value = raw
    e.get('fields').oninput({ target: field })
    filter.value = '相同'
    filter.oninput()
    e.get('choice-more').onclick()
    const panel = box.children[1]
    panel.open = true
    panel.ontoggle()
    box.scrollTop = 137
    assert.equal(e.submit(), 0)
    assert.equal(e.active(), field)
    assert.match(field.hint.textContent, key === 'terms' ? /补检索词/ : /必读 DOI/)
    assert.match(field.hint.textContent, /101.*100/)
    assert.equal(field.value, raw)
    assert.equal(raw.slice(field.selectionStart, field.selectionEnd).trim(), '10.1234/extra')
    assert.equal(filter.value, '相同')
    assert.equal(box.children.length, 122)
    assert.equal(box.children[1], panel)
    assert.equal(box.scrollTop, 137)
    field.value = entries.join('\n')
    e.get('fields').oninput({ target: field })
    assert.equal(field.hint, undefined)
    const [point] = await e.download()
    assert.deepEqual(point[key], entries)
    assert.deepEqual(point.claims, [choices[0].id])
  }
})

test('malformed phrases and DOI entries focus the original nonblank line without a download', async () => {
  for (const [key, good, bad] of [
    ['terms', 'model', ['OR', 'and', 'Not', 'val*', 'topic[1]', 'ML (test)', 'n:m', 'x\\y', 'a"b',
      'a?b', 'a~b', '{a}', 'x^y', 'a\u007fb', 'a\tb', '词'.repeat(121)]],
    ['dois', '10.1234/model', ['example', '10.123/a', '10.1234567890/a', '10.1234/', '10.1234/a b',
      '10.1234/ab<cd>', '10.1234/a\\b', '10.1234/' + '图'.repeat(181), 'https://doi.org/10.1234/%zz',
      'https://doi.org/10.1234/%C3', 'https://doi.org/10.1234/a%20b', 'https://doi.org/10.1234/a%22b']],
  ]) {
    const choices = sameTitleChoices(1)
    const e = editor(['q1'], [], choices, [choices[0].id])
    e.open('q1')
    const field = e.get(key)
    field.tagName = 'TEXTAREA'
    for (const invalid of bad) {
      const raw = '  ' + good + '\n　\n' + good + '\n  ' + invalid + '  \n'
      field.value = raw
      e.get('fields').oninput({ target: field })
      assert.equal(e.submit(), 0, invalid)
      assert.equal(e.active(), field)
      assert.match(field.hint.textContent, /第 1 个问题.*第 3 项/)
      assert.match(field.hint.textContent, key === 'terms' ? /补检索词/ : /必读 DOI/)
      assert.equal(field.value, raw)
      assert.equal(raw.slice(field.selectionStart, field.selectionEnd), '  ' + invalid + '  ')
      assert.equal(e.get('notice').textContent, '改动尚未下载。')
    }
    field.value = good
    e.get('fields').oninput({ target: field })
    assert.equal(field.hint, undefined)
    const [saved] = await e.download()
    assert.deepEqual(saved[key], [good])
    assert.deepEqual(saved.claims, [choices[0].id])
  }
})

test('the normalized phrase must also fit when a copied ligature expands', async () => {
  const e = editor(['q1'])
  e.open('q1')
  const field = e.get('terms')
  field.tagName = 'TEXTAREA'
  const valid = ['Eﬃcient ' + 'x'.repeat(110), 'Straße ' + 'x'.repeat(112), 'İ'.repeat(60), 'ẞ'.repeat(60)]
  for (const limit of valid) {
    field.value = 'control\n\n' + limit + 'x'
    e.get('fields').oninput({ target: field })
    assert.equal(e.submit(), 0)
    assert.match(field.hint.textContent, /补检索词第 2 项.*120/)
    assert.equal(field.value.slice(field.selectionStart, field.selectionEnd), limit + 'x')
  }
  field.value = valid.join('\n')
  e.get('fields').oninput({ target: field })
  assert.deepEqual((await e.download())[0].terms, valid)
})

test('a bad entry in an earlier question is still editable when submitting from a locked one', async () => {
  const e = editor(['first', 'second', 'locked'], ['locked'])
  e.open('second')
  const field = e.get('dois')
  field.tagName = 'TEXTAREA'
  field.value = '10.1234/valid\n\nmissing'
  e.get('fields').oninput({ target: field })
  e.open('locked')
  assert.equal(e.submit(), 0)
  assert.equal(e.get('point').value, 'second')
  assert.equal(e.get('fields').disabled, false)
  assert.match(field.hint.textContent, /第 2 个问题.*必读 DOI.*第 2 项/)
  assert.equal(field.value.slice(field.selectionStart, field.selectionEnd), 'missing')
  field.value = '10.1234/fixed'
  e.get('fields').oninput({ target: field })
  e.open('locked')
  assert.equal(e.get('fields').disabled, true)
  const [, saved] = await e.download()
  assert.deepEqual(saved.dois, ['10.1234/fixed'])
})

test('preview validation preserves literal identifiers, resolver links and Unicode code point limits', async () => {
  const e = editor(['example'])
  e.open('example')
  const terms = ['OR gate', 'control and test', 'cross-validation', '学习，检验', '𠀀'.repeat(120)]
  const dois = ['10.1234/raw%zz#x?b', 'DOI : 10.1234/A+B', 'doi: https://dx.doi.org/10.1234%2Fa%23b?ref=1',
    '10.1234/(SICI)1234<1::ABC>3.0.CO;2-X', '10.1234/' + '𠀀'.repeat(180)]
  for (const [key, entries] of Object.entries({ terms, dois })) {
    const field = e.get(key)
    field.tagName = 'TEXTAREA'
    field.value = entries.join('\n')
    e.get('fields').oninput({ target: field })
  }
  const [saved] = await e.download()
  assert.deepEqual(saved.terms, terms)
  assert.deepEqual(saved.dois, dois)
})

test('single-line fields keep up to 500 Unicode characters without browser truncation', async () => {
  // Native maxlength counts UTF-16 units and can silently drop the end of a pasted title.
  for (const key of ['title', 'section', 'question']) {
    const input = source.match(new RegExp('<input\\b[^>]*\\sid="' + key + '"[^>]*>'))[0]
    assert.doesNotMatch(input, /\bmaxlength\s*=/i)
  }
  const e = editor(['first', 'fixed'], ['fixed'])
  e.open('first')
  const title = e.get('title')
  title.value = '𠀀'.repeat(499) + '尾'
  title.oninput()
  const section = e.get('section')
  section.value = '𠀀'.repeat(200) + '段'.repeat(300)
  e.get('fields').oninput({ target: section })
  const question = '如何' + '𠀀'.repeat(497) + '？'
  e.typeQuestion(question)
  e.open('fixed')
  const saved = await e.downloadPlan()
  assert.equal(saved.title, title.value)
  assert.equal(saved.points[0].section, '𠀀'.repeat(200) + '段'.repeat(300))
  assert.equal(saved.points[0].question, question)
  assert.equal(saved.points[1].question, '问题 fixed')
  assert.equal(e.get('title-warning').hidden, false)
})

test('oversize text and pasted controls stay editable without exporting an invalid outline', async () => {
  for (const [key, label] of [['title', '综述题目'], ['section', '章节'], ['question', '问题']]) {
    const e = editor(['first', 'second', 'fixed'], ['fixed'])
    e.open('second')
    const field = e.get(key)
    const type = value => {
      field.value = value
      if (key === 'title') field.oninput()
      else e.get('fields').oninput({ target: field })
    }
    const limit = '𠀀'.repeat(498) + '题目'
    const controls = ['\t', '\u0000', '\u007f', '\u0085', '\u2028', '\u2029']
    for (const [raw, excess] of [
      ['一'.repeat(500) + '尾', '尾'], [limit + '𠀀尾', '𠀀尾'], [' ' + limit, '目'],
      ...controls.map(c => ['标题𠀀' + c + '保留', c]),
    ]) {
      type(raw)
      e.open('fixed')
      assert.equal(e.submit(), 0, key)
      assert.equal(e.active(), field)
      assert.equal(field.value, raw)
      assert.ok(field.hint.textContent.includes(label))
      assert.match(field.hint.textContent, /500|单行/)
      assert.equal(raw.slice(field.selectionStart, field.selectionEnd), excess)
      assert.equal(e.get('notice').textContent, '改动尚未下载。')
      if (key !== 'title') {
        assert.equal(e.get('point').value, 'second')
        assert.equal(e.get('fields').disabled, false)
        assert.match(field.hint.textContent, /第 2 个问题/)
      }
    }
    type(limit)
    assert.equal(field.hint, undefined)
    const saved = await e.downloadPlan()
    assert.equal(key === 'title' ? saved.title : saved.points[1][key], limit)
    assert.equal(saved.points[2].question, '问题 fixed')
  }
})

test('the first invalid question receives focus even when submitting from a locked question', async () => {
  const e = editor(['first', 'second', 'fixed'], ['fixed'])
  e.open('first')
  e.typeQuestion('　')
  e.open('second')
  const count = e.get('min_papers')
  count.type = 'number'
  count.value = '501'
  e.get('fields').oninput({ target: count })
  e.open('fixed')
  assert.equal(e.get('fields').disabled, true)
  assert.equal(e.submit(), 0)
  assert.equal(e.get('point').value, 'first')
  assert.equal(e.active(), e.get('question'))
  assert.equal(e.get('fields').disabled, false)
  e.typeQuestion('明确问题')
  assert.equal(e.submit(), 0)
  assert.equal(e.get('point').value, 'second')
  assert.equal(e.active(), count)
  assert.match(count.hint.textContent, /第 2 个问题.*500/)
  count.value = '500'
  e.get('fields').oninput({ target: count })
  const title = e.get('title')
  title.value = '　'
  title.oninput()
  assert.equal(e.submit(), 0)
  assert.equal(e.active(), title)
  assert.match(title.hint.textContent, /综述题目/)
  title.value = '机器学习'
  title.oninput()
  const [first, second, fixed] = await e.download()
  assert.equal(first.question, '明确问题')
  assert.equal(second.min_papers, 500)
  assert.equal(fixed.question, '问题 fixed')
})

test('browse past 60 matching claims without changing links or forgetting the expanded view', async () => {
  const choices = sameTitleChoices(121)
  const e = editor(['q1', 'q2'], [], choices)
  e.open('q1')
  const box = e.get('candidates'), more = e.get('choice-more')
  assert.equal(box.children.length, 60)
  assert.equal(more.hidden, false)
  more.onclick()
  assert.equal(box.children.length, 120)
  more.onclick()
  assert.equal(box.children.length, 121)
  assert.equal(more.hidden, true)
  assert.deepEqual((await e.download())[0].claims, [])
  const last = box.children.at(-1).children[0]
  last.checked = true
  last.onchange()
  assert.equal(box.children.length, 121)
  assert.equal(box.children[0].children[0].checked, true)
  assert.deepEqual((await e.download())[0].claims, [choices.at(-1).id])
  e.open('q2')
  assert.equal(box.children.length, 60)
  more.onclick()
  const pdf = e.get('pdf')
  pdf.type = 'checkbox'
  pdf.checked = true
  e.get('fields').oninput({ target: pdf })
  assert.equal(box.children.length, 60)
  more.onclick()
  assert.equal(box.children.length, 61)
  assert.equal(more.hidden, true)
})

test('paging past open quotations keeps the same previews and appends each ranked choice once', async () => {
  const choices = sameTitleChoices(122)
  for (const [i, c] of choices.entries()) {
    c.text = c.id
    if (i % 2) c.quotes = [{ id: 'card-' + i, quote: '原句 ' + i }]
  }
  const assigned = choices[1].id, suggested = choices.at(-1).id
  const e = editor(['q1', 'q2'], [], choices, [assigned], { q1: [suggested] })
  e.open('q1')
  const box = e.get('candidates'), more = e.get('choice-more')
  const rows = () => box.children.filter(el => el.children[0].type === 'checkbox')
  const ids = () => rows().map(el => el.children[1].textContent.slice(-24))
  const order = [assigned, suggested, ...choices.filter(c => c.id !== assigned && c.id !== suggested).map(c => c.id)]
  const preview = box.children[3]
  preview.open = true
  preview.ontoggle()
  assert.equal(preview.children[1].textContent, '原句 121')
  assert.deepEqual(ids(), order.slice(0, 61))
  for (const end of [121, 122]) {
    const previous = [...box.children]
    more.onclick()
    assert.deepEqual(ids(), order.slice(0, end))
    assert.ok(previous.every((el, i) => box.children[i] === el))
    assert.equal(box.children[3].open, true)
  }
  assert.equal(more.hidden, true)
  assert.deepEqual((await e.download())[0].claims, [assigned])
  const last = rows().at(-1).children[0]
  last.checked = true
  last.onchange()
  assert.deepEqual((await e.download())[0].claims, [assigned, order.at(-1)])
  e.open('q2')
  assert.deepEqual(ids(), choices.slice(0, 60).map(c => c.id))
  more.onclick()
  assert.deepEqual(ids(), choices.slice(0, 120).map(c => c.id))
})

test('checking and unchecking preserve the exact open quotations, focus and ranked window', async () => {
  const choices = sameTitleChoices(122)
  for (const c of choices) {
    c.text = c.id
    c.quotes = [{ id: 'card-' + c.id, quote: '原句 ' + c.id }]
  }
  const last = choices.at(-1).id
  const e = editor(['a', 'b'], [], choices, [], { a: [last] })
  e.open('a')
  const box = e.get('candidates'), more = e.get('choice-more')
  const ids = () => box.children.filter(el => el.children[0].type === 'checkbox')
    .map(el => el.children[1].textContent.slice(-24))
  const order = [last, ...choices.slice(0, -1).map(c => c.id)]
  const [head, first] = box.children
  const [label, preview] = box.children.slice(-2)
  for (const d of [first, preview]) { d.open = true; d.ontoggle() }
  const cb = label.children[0], target = order[59]
  cb.focus()
  cb.checked = true
  cb.onchange()
  assert.equal(box.children[0], label)
  assert.equal(box.children[1], preview)
  assert.equal(box.children[2], head)
  assert.equal(box.children[3], first)
  assert.equal(e.active(), cb)
  assert.equal(cb.focusOptions.preventScroll, true)
  assert.deepEqual(ids(), [target, ...order.slice(0, 59), order[60]])
  assert.deepEqual((await e.download())[0].claims, [target])
  more.onclick()
  assert.deepEqual(ids(), [target, ...order.slice(0, 59), ...order.slice(60, 121)])
  cb.keyboard = true
  cb.checked = false
  cb.onchange()
  assert.equal(e.active(), cb)
  assert.equal(cb.focusOptions.preventScroll, false)
  assert.deepEqual(ids(), order.slice(0, 120))
  assert.equal(box.children[119], preview)
  assert.equal(first.open && preview.open, true)
  assert.equal(preview.children[1].textContent, '原句 ' + target)
  more.onclick()
  assert.deepEqual(ids(), order)
  assert.deepEqual((await e.download())[0].claims, [])
  e.open('b')
  assert.equal(box.children.includes(preview), false)
  assert.deepEqual(ids(), choices.slice(0, 60).map(c => c.id))
})

test('without focus-visible support selecting evidence still changes the downloaded identifiers', async () => {
  const [choice] = sameTitleChoices(1)
  const e = editor(['one'], [], [choice])
  e.css.supports = () => false
  e.open('one')
  const cb = e.get('candidates').children[0].children[0]
  cb.matches = () => { throw new SyntaxError('unsupported selector') }
  cb.focus()
  cb.checked = true
  cb.onchange()
  assert.deepEqual((await e.download())[0].claims, [choice.id])
})

test('a removed association cannot leave an unlisted quote or stale warning behind', async () => {
  const choices = sameTitleChoices(4)
  choices[0].quotes = [{ id: 'a', quote: '只供核对' }]
  choices[1].caution = '待核'
  choices[1].quotes = [{ id: 'b', quote: '不可见' }]
  const unknown = 'f'.repeat(24)
  const e = editor(['q'], [], choices, [choices[0].id, choices[1].id, unknown])
  e.open('q')
  const filter = e.get('filter'), box = e.get('candidates')
  filter.value = choices[3].id
  filter.oninput()
  assert.equal(box.children.length, 5)
  const preview = box.children[1]
  preview.open = true
  preview.ontoggle()
  for (const size of [3, 2, 1]) {
    const cb = box.children[0].children[0]
    cb.keyboard = true
    cb.focus()
    cb.checked = false
    cb.onchange()
    assert.equal(e.active(), filter)
    assert.equal(box.children.length, size)
    assert.equal(box.children.includes(preview), false)
  }
  assert.equal(box.children[0].children[0].checked, false)
  assert.deepEqual((await e.download())[0].claims, [])
})

test('new filters reset the window and never expose held choices or unlock a point', () => {
  const choices = sameTitleChoices(125)
  choices[0].caution = '需要核对'
  const e = editor(['q1', 'q2'], ['q1'], choices, [choices[1].id])
  e.open('q1')
  const box = e.get('candidates'), more = e.get('choice-more'), filter = e.get('filter')
  more.onclick()
  assert.equal(box.children.length, 121)
  filter.value = '相同题名'
  filter.oninput()
  assert.equal(box.children.length, 61)
  more.onclick()
  more.onclick()
  assert.equal(box.children.length, 124)
  assert.equal(box.children[0].children[0].checked, true)
  assert.ok(box.children.every(row => row.children[0].disabled))
  filter.value = choices[124].id
  filter.oninput()
  assert.equal(box.children.length, 2)
  assert.equal(more.hidden, true)
  assert.ok(box.children.every(row => row.children[0].disabled))
})

test('at 500 links the user can remove one and select a replacement', async () => {
  const choices = sameTitleChoices(501)
  const e = editor(['q1'], [], choices, choices.slice(0, 500).map(c => c.id))
  e.open('q1')
  const box = e.get('candidates')
  assert.equal(box.children[500].children[0].disabled, true)
  const first = box.children[0].children[0]
  assert.equal(first.disabled, false)
  first.checked = false
  first.onchange()
  const replacement = box.children.at(-1).children[0]
  assert.equal(replacement.disabled, false)
  replacement.checked = true
  replacement.onchange()
  assert.deepEqual((await e.download())[0].claims, choices.slice(1).map(c => c.id))
})

test('opening original quotations is independent of choosing evidence and downloading a plan', async () => {
  const choices = sameTitleChoices(1)
  const quotes = [
    { id: 'card-a', quote: 'A < b & c > d' },
    { id: 'card-b', quote: 'Original text from the second card.' },
  ]
  choices[0].quotes = quotes
  const e = editor(['q1'], [], choices)
  e.open('q1')
  const [label, details] = e.get('candidates').children
  assert.equal(label.children[0].checked, false)
  assert.equal(details.children.length, 1)
  details.open = true
  details.ontoggle()
  const cards = details.children.slice(1)
  assert.deepEqual(cards.map(c => c.textContent), quotes.map(q => q.quote))
  assert.deepEqual(cards.map(c => c.children[0].textContent), quotes.map(q => q.id))
  assert.equal(label.children[0].checked, false)
  const [point] = await e.download()
  assert.deepEqual(point.claims, [])
  assert.ok(!JSON.stringify(point).includes('card-b'))
})

test('only remove formatting if the original download exceeds the UTF-8 limit', async () => {
  const label = '模型  验证 𠀀'
  const sample = editor(['p1'])
  sample.open('p1')
  sample.typeQuestion(label)
  const value = await sample.downloadPlan()
  const formatted = JSON.stringify(value, null, 2), compact = JSON.stringify(value)
  const capacity = text => new Blob([text]).size
  assert.ok(capacity(formatted) > formatted.length)
  assert.ok(capacity(formatted) > capacity(compact))
  for (const [limit, expected] of [
    [capacity(formatted), formatted],
    [capacity(formatted) - 1, compact],
    [capacity(compact), compact],
  ]) {
    const e = editor(['p1'], [], [], [], {}, limit)
    e.open('p1')
    e.typeQuestion(label)
    assert.deepEqual(await e.downloadPlan(), value)
    assert.equal(await e.latestFile().text(), expected)
    assert.ok(e.latestFile().size <= limit)
    assert.match(e.get('notice').textContent, /重新核对/)
  }
})

test('a backup above the input limit keeps every edit and remains correctable', async () => {
  const label = '独立站点 🧪'.repeat(68)
  const sample = editor(['p1'])
  sample.open('p1')
  sample.typeQuestion(label)
  const value = await sample.downloadPlan()
  const limit = new Blob([JSON.stringify(value)]).size - 1
  const e = editor(['p1'], [], [], [], {}, limit)
  e.open('p1')
  e.typeQuestion(label)
  assert.deepEqual(await e.downloadPlan(), value)
  assert.equal(await e.latestFile().text(), JSON.stringify(value, null, 2))
  assert.match(e.get('notice').textContent, /无法直接读取.*备份.*拆分/)
  assert.equal(e.get('notice').className, 'wip')
  assert.equal(e.get('question').value, label)
  e.typeQuestion('独立站点')
  assert.equal(e.get('notice').className, 'hint')
  assert.equal((await e.download())[0].question, '独立站点')
  assert.match(e.get('notice').textContent, /重新核对/)
  assert.ok(e.latestFile().size <= limit)
})
