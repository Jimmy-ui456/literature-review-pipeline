"""Inline, network-free outline editor for a saved report. Writes only a download."""
from __future__ import annotations

import json

from .synthesis_draft import Block
from .synthesis_plan import ROLES
from .synthesis_sources import MAX_SYNTHESIS_JSON_BYTES, Catalog, Claim


def _choice(c: Claim) -> dict:
    cards = c.data["evidence"]
    places = c.locations
    quotes = [] if c.caution else [{"id": card["id"], "quote": card["quote"]}
                                   for card in cards if card.get("eligible") is True]
    if not c.caution and len(quotes) != len(places):
        places = [loc for card, loc in zip(cards, places, strict=True) if card.get("eligible") is True]
    return {"id": c.uid, "title": c.paper["title"], "doi": c.paper["doi"] or c.key, "role": c.paper["role"],
            "text": c.text, "where": " / ".join(places), "pdf": c.pdf, "quantitative": c.data["kind"] == "quantitative",
            "caution": c.caution, "runs": c.runs, "quotes": quotes}


def editor(outline: dict, catalog: Catalog, blocks: list[Block]) -> str:
    choices = [_choice(c) for c in catalog.claims.values()]
    payload = {"outline": outline, "choices": choices, "roles": ROLES, "maxBytes": MAX_SYNTHESIS_JSON_BYTES,
               "locked": [block.item.uid for block in blocks if block.locked],
               "suggested": {block.item.uid: block.item.suggestions for block in blocks}}
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    return "".join((_FORM, '<script type="application/json" id="data">', encoded,
                    '</script><script>', _SCRIPT, '</script>'))


_FORM = """
<dialog id="edit" aria-labelledby="editor-label">
<form id="planner">
<div class="spread"><h2 id="editor-label">编辑下一版大纲</h2>
<button type="button" id="close">返回报告</button></div>
<p class="hint">改动只写入下载的大纲。请在文献库助手中重新生成报告，更新建议和缺口。本页可含已审原句，分享前请检查授权。</p>
<label>综述题目<input id="title" required aria-describedby="title-impact"></label>
<div id="title-warning" hidden>
<p class="wip" id="title-impact" role="status"></p>
<details><summary>查看受影响的问题编号</summary><code id="title-lock-ids"></code></details>
</div>
<div class="spread"><label class="wide">选择问题<select id="point"></select></label>
<div class="actions"><button type="button" id="up">上移</button><button type="button" id="down">下移</button>
<button type="button" id="add">新增</button><button type="button" id="remove">移除</button></div></div>
<fieldset id="fields">
<div class="pair"><label>章节<input id="section" required></label>
<label>拟回答的问题<input id="question" required></label></div>
<div class="pair"><label>补检索词，每行一个<textarea id="terms" rows="2"></textarea></label>
<label>必读 DOI，每行一个<textarea id="dois" rows="2"></textarea></label></div>
<div class="actions"><label>文献用途<select id="role"></select></label>
<label>至少几篇<input id="min_papers" type="number" min="1" max="500" required></label>
<label><input id="pdf" type="checkbox"> 要求 PDF 证据</label>
<label><input id="quantitative" type="checkbox"> 要求定量论点</label></div>
</fieldset>
<div class="spread"><h3 id="selection">关联已审论点</h3>
<input type="search" id="filter" size="32" placeholder="搜题名、DOI、论点或编号"
 aria-label="按题名、DOI、论点或编号查找可关联的论点"></div>
<div id="candidates"></div>
<button id="choice-more" type="button" aria-controls="candidates" hidden></button>
<div class="spread" style="margin:14px 0 0">
<span role="status" id="notice" class="hint"></span>
<button class="solid" type="submit">下载下一版大纲</button></div>
</form></dialog>
"""

_SCRIPT = r"""
'use strict';
const $ = id => document.getElementById(id);
const node = tag => document.createElement(tag);
const {outline, choices, roles, locked, suggested, maxBytes} = JSON.parse($('data').textContent);
const lookup = new Map(choices.map(c=>[c.id,c])), points=outline.points;
// Previous drafts are bound by ID. Never reissue an original or newly allocated ID.
const originalIds=new Set(points.map(p=>p.id));
let nextNumber=points.length+1;
let current=points[0], dirty=false;
const originalTitle=outline.title;
const fieldError=node('small');
fieldError.className='wip';
fieldError.role='alert';
$('title').value=originalTitle;
$('title-lock-ids').textContent=locked.join(' ');
for(const [k,label] of Object.entries(roles)) $('role').add(new Option(label,k));
function changed(){
  fieldError.remove();
  dirty=true;
  $('notice').className='hint';
  $('notice').textContent='改动尚未下载。';
  $('edit-open').textContent='继续编辑 · 未下载';
}
const batchSize=60;
let visible=batchSize;
function resetChoices(){
  visible=batchSize;
  redrawChoices();
  $('candidates').scrollTop=0;
}
function quotePreview(c){
  const panel=node('details'), title=node('summary');
  panel.className='hint';
  title.textContent='核对原句 · '+c.quotes.length+' 条';
  panel.append(title);
  panel.addEventListener('toggle',()=>{
    const places=c.where.split(' / ');
    for(const [i,card] of c.quotes.entries()){
      const quote=node('blockquote'), id=node('small');
      quote.textContent=card.quote;
      id.textContent=card.id+(places.length===c.quotes.length?' · '+places[i]:'');
      quote.append(id); panel.append(quote);
    }
  },{once:true});
  return panel;
}
function redrawChoices(){
  const box=$('candidates'), query=$('filter').value.trim(), term=query.toLowerCase();
  // Preserve literal substring search. A pasted resolver link can also match the exact DOI.
  const doi=/^(?:doi *:|https?:\/\/)/i.test(query) && doiName(query);
  box.replaceChildren();
  const assigned=new Set(current.claims), hints=new Set(suggested[current.id]||[]);
  const allowed=c=> !c.caution && (current.role==='any'||c.role===current.role)
    && (!current.pdf||c.pdf) && (!current.quantitative||c.quantitative);
  const matches=c=>allowed(c) && (
    [c.text,c.doi,c.title,c.id].some(s=>s.toLowerCase().includes(term)) || (doi && matchesDoi(c.doi,doi)));
  // Preserve the report's DOI-first order and the catalog order of other choices.
  // Include selected matches so unchecking restores their original positions.
  const ranked=[...hints].map(id=>lookup.get(id)).filter(c=>c&&matches(c));
  for(const c of choices) if(!hints.has(c.id)&&matches(c)) ranked.push(c);
  const frozen=locked.includes(current.id), shown=new Map(), more=$('choice-more');
  const focusVisible=window.CSS?.supports?.('selector(:focus-visible)');
  let list, full;
  function makeRow(id){
    const c=lookup.get(id), el=node('label'), cb=node('input');
    cb.type='checkbox'; cb.checked=assigned.has(id); cb.disabled=frozen||(full&&!cb.checked);
    cb.addEventListener('change',()=>{
      const y=box.scrollTop, focused=document.activeElement===cb;
      const keyboard=focused&&focusVisible&&cb.matches(':focus-visible');
      if(cb.checked) assigned.add(id); else assigned.delete(id);
      current.claims=[...assigned];
      changed(); refresh(id);
      box.scrollTop=y;
      // Follow keyboard focus when a link moves. A filtered-out link has no remaining checkbox.
      if(focused && shown.has(id)) cb.focus({preventScroll:!keyboard});
      else if(keyboard) $('filter').focus();
    });
    const wrap=node('span'), meta=node('small');
    if(!c||!allowed(c)) el.className='warning';
    const label=!c?'关联已失效，请取消选择':!allowed(c)?(c.caution||'不满足当前条件，需重新选择'):
      hints.has(id)?'原报告建议':'';
    wrap.textContent=(label?'【'+label+'】':'')+(c?c.text:id);
    meta.textContent=c?roles[c.role]+' · 来源 '+c.runs.join(', ')+' · '+c.title+' · '+c.doi+' · '+c.where:'';
    wrap.append(meta); el.append(cb,wrap);
    const nodes=[el];
    // Keep the disclosure outside the label so opening a source never checks its box.
    if(c?.quotes?.length && allowed(c)){
      el.className='with-quotes';
      nodes.push(quotePreview(c));
    }
    return {cb,nodes};
  }
  function place(id,before=null){
    const view=shown.get(id)||makeRow(id);
    shown.set(id,view);
    for(const el of view.nodes) box.insertBefore(el,before);
  }
  function updateMore(){
    more.hidden=list.length<=visible;
    if(!more.hidden) more.textContent='再显示 '+Math.min(batchSize,list.length-visible)+' 项 · 已显示 '+visible+' / '+list.length+' 项待选论点';
  }
  function appendChoices(from){
    list.slice(from,visible).forEach(c=>place(c.id));
    updateMore();
  }
  function refresh(moved){
    const wasFull=full;
    full=assigned.size>=500;
    $('selection').textContent='已关联 '+assigned.size+' 项'+
      (frozen?' · 上一版已锁定':full?' · 已达上限，请先取消一项':'');
    list=ranked.filter(c=>!assigned.has(c.id));
    const order=[...assigned,...list.slice(0,visible).map(c=>c.id)];
    const keep=new Set(order);
    for(const [id,view] of shown){
      if(!keep.has(id)){
        for(const el of view.nodes) box.removeChild(el);
        shown.delete(id);
      }else if(wasFull!==full) view.cb.disabled=frozen||(full&&!assigned.has(id));
    }
    // All other rows retain their relative order. Insert a moved or new row before its successor.
    let before=null;
    for(const id of order.reverse()){
      if(id===moved||!shown.has(id)) place(id,before);
      before=shown.get(id).nodes[0];
    }
    updateMore();
    if(!order.length) box.textContent=choices.length?'没有符合条件的论点。请更换关键词或核对条件。':'尚无通过人工审核的论点，可以先规划问题和检索词。';
  }
  refresh();
  more.onclick=()=>{
    // Rebuilding open quotations would collapse them and invalidate this scroll position.
    const start=box.scrollHeight, from=visible;
    visible+=batchSize;
    appendChoices(from);
    box.scrollTop=start;
  };
}
const pointMenu=$('point');
const pointLabel=(p,i)=>(i+1)+' · '+p.section+' · '+p.question;
function show(point,rebuildMenu=false){
  fieldError.remove();
  current=point;
  if(rebuildMenu||!pointMenu.options.length){
    pointMenu.replaceChildren(...points.map((p,i)=>new Option(pointLabel(p,i),p.id)));
  }
  pointMenu.value=point.id;
  const i=points.indexOf(point), frozen=locked.includes(point.id);
  $('up').disabled=i===0; $('down').disabled=i===points.length-1;
  $('fields').disabled=frozen; $('remove').disabled=frozen||points.length===1;
  $('add').disabled=points.length>=500;
  $('add').textContent=$('add').disabled?'已达 500 个问题':'新增';
  for (const key of ['section','question','min_papers','role']) $(key).value=point[key];
  for (const key of ['terms','dois']) $(key).value=point[key].join('\n');
  for (const key of ['pdf','quantitative']) $(key).checked=point[key];
  $('filter').value=''; resetChoices();
}
$('title').oninput=()=>{
  outline.title=$('title').value;
  // Match the outline reader's strip() for valid titles. JS trim() also removes U+FEFF.
  const canonical=outline.title.replace(/^\p{White_Space}+|\p{White_Space}+$/gu,'');
  const warning=$('title-warning'), hidden=!locked.length || canonical===originalTitle;
  if(warning.hidden!==hidden){
    warning.hidden=hidden;
    $('title-impact').textContent=hidden?'':
      '改题会影响 '+locked.length+' 个已锁定问题。可恢复原题目，或在继续上一版时逐项核对，将这些编号填入“解锁编号”。';
  }
  changed();
};
$('fields').oninput=event=>{
  const key=event.target.id, el=$(key);
  current[key]=el.type==='checkbox'?el.checked:el.type==='number'?Number(el.value):
    el.tagName==='TEXTAREA'?el.value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean):el.value;
  changed();
  if(key==='section'||key==='question'){
    const i=pointMenu.selectedIndex;
    pointMenu.options[i].text=pointLabel(current,i);
  }
  if(['role','pdf','quantitative'].includes(key)) resetChoices();
};
$('filter').oninput=resetChoices;
$('filter').onkeydown=event=>{
  // Filtering is live. Keep Enter available to the IME without submitting the outline.
  if(event.key==='Enter' && !event.isComposing) event.preventDefault();
};
pointMenu.onchange=()=>show(points.find(p=>p.id===pointMenu.value));
$('add').onclick=()=>{
  if(points.length>=500) return;
  while(originalIds.has('q'+nextNumber)) nextNumber++;
  const p={id:'q'+(nextNumber++),section:current.section,question:'',terms:[],dois:[],claims:[],role:'any',
    min_papers:1,quantitative:false,pdf:false};
  points.splice(points.indexOf(current)+1,0,p); show(p,true); changed(); $('question').focus();
};
$('remove').onclick=()=>{
  if(!locked.includes(current.id)&&points.length>1&&confirm('从下一版大纲中移除本问题？原报告会保留。')){
    document.querySelectorAll('[data-edit]').forEach(b=>{
      if(b.dataset.edit===current.id){b.disabled=true; b.textContent='已从下一版移除'}
    });
    points.splice(points.indexOf(current),1); show(points[0],true); changed();
  }
};
for(const [key,d] of [['up',-1],['down',1]]) $(key).onclick=()=>{
  const i=points.indexOf(current); points.splice(i,1); points.splice(i+d,0,current); show(current,true); changed();
};
document.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>{
  show(points.find(p=>p.id===b.dataset.edit)||current); $('edit').showModal();
});
$('close').onclick=()=>$('edit').close();
// Mirror the input checks in topics.validate_aliases and discovery._doi.
// Keep the original entries for Python to normalize after download.
function validTerm(value){
  if(!/^[^"\\\[\]{}:()*?~^\x00-\x1f\x7f]{1,120}$/u.test(value)) return false;
  const term=value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu,'');
  // Python revalidates the case-folded phrase. Measure expansions such as ﬃ and ẞ
  // without changing the spelling or counting supplementary characters twice.
  const expanded=term.toLowerCase().toUpperCase();
  return /^.{1,120}$/su.test(expanded) && !['AND','OR','NOT'].includes(term.toUpperCase());
}
// Extract the name once for either catalog lookup or a new search plan.
function parseDoi(value){
  let name=value.replace(/^doi *: */i,'');
  const proxy=/^https?:\/\/(?:dx\.)?doi\.org\//i.exec(name);
  if(proxy){
    // Decode a resolver path once. Percent signs and # can be literal in a bare DOI.
    const path=name.slice(proxy[0].length).split(/[?#]/,1)[0];
    try {name=decodeURIComponent(path)} catch {return ''}
  }
  return name;
}
function doiName(value){
  // Match existing identifiers like core.norm_doi. Fold only ASCII case.
  const name=parseDoi(value);
  if(!/^10\.[0-9]{4,9}\/[^\p{White_Space}\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffd]+$/u.test(name)) return '';
  return name.replace(/[A-Z]+/g,s=>s.toLowerCase());
}
function matchesDoi(value,name){
  // Already normalized names need no decoding or case conversion while typing.
  if(value.startsWith('10.') && !/[A-Z]/.test(value)) return value===name;
  return doiName(value)===name;
}
function validDoi(value){
  // New search plans have additional restrictions in discovery._doi.
  if(/[\x00-\x1f\x7f]/.test(value)) return false;
  const name=parseDoi(value);
  if(!/^10\.[0-9]{4,9}\/[^\p{White_Space}\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffd"\\]{1,180}$/u.test(name))
    return false;
  // A legacy SICI contribution may contain one <...:...> segment.
  return !/[<>]/.test(name) || /^[^<>]+<[^<>:]*:[^<>]+>[^<>]*$/.test(name);
}
function headingProblem(key,value,label){
  if(!value.trim()) return [key,'请填写'+label+'。'];
  const at=value.search(/[\x00-\x1f\x7f\u0085\u2028\u2029]/);
  if(at>=0) return [key,label+'应为单行文字，请去掉选中的控制字符或换行符。',{start:at,end:at+1}];
  // Native maxlength can clip a paste. Count code points like synthesis_plan._text,
  // then use the browser's UTF-16 offsets to select only the excess text.
  const prefix=/^.{500}(?=.)/su.exec(value);
  if(prefix) return [key,label+'最多 500 个字符，含首尾空格。已选中超出部分，请缩短后再下载。',
    {start:prefix[0].length,end:value.length}];
}
function pointProblem(p){
  const heading=headingProblem('section',p.section,'章节') || headingProblem('question',p.question,'拟回答的问题');
  if(heading) return heading;
  if(!Number.isInteger(p.min_papers)||p.min_papers<1||p.min_papers>500)
    return ['min_papers','篇数须为 1 至 500 的整数。'];
  if(p.terms.length>100) return ['terms','补检索词共 '+p.terms.length+' 项，最多 100 项。',{entry:101}];
  if(p.dois.length>100) return ['dois','必读 DOI 共 '+p.dois.length+' 项，最多 100 项。',{entry:101}];
  const term=p.terms.findIndex(value=>!validTerm(value))+1;
  if(term) return ['terms','补检索词第 '+term+' 项无效。每项限 1 至 120 个字符，大小写转换后也须符合。'+
    '请去掉英文括号、双引号和通配符等检索符号，避免单独填写 AND、OR 或 NOT。',{entry:term}];
  const doi=p.dois.findIndex(value=>!validDoi(value))+1;
  if(doi) return ['dois','必读 DOI 第 '+doi+' 项无效。请填写完整的 DOI 或 doi.org 链接，每行一个。',{entry:doi}];
  if(p.claims.length>500) return ['filter','已关联论点超过 500 项，请先取消多余的关联。'];
}
function showProblem(id,message,{entry,start,end}={}){
  const field=$(id);
  field.after(fieldError);
  fieldError.textContent=message;
  field.focus();
  field.scrollIntoView({block:'center'});
  if(start!==undefined) return field.setSelectionRange(start,end);
  if(!entry) return;
  // The stored list omits blank lines. Select the offending entry in the original text.
  let count=0;
  for(const line of field.value.matchAll(/[^\n]+/g)){
    if(line[0].trim() && ++count===entry){
      field.setSelectionRange(line.index,line.index+line[0].length);
      break;
    }
  }
}
$('planner').onsubmit=e=>{
  e.preventDefault();
  for(const [i,p] of points.entries()){
    const problem=pointProblem(p);
    if(!problem) continue;
    if(p!==current) show(p);
    return showProblem(problem[0],'第 '+(i+1)+' 个问题 · '+problem[1],problem[2]);
  }
  const title=headingProblem('title',outline.title,'综述题目');
  if(title) return showProblem(...title);
  // Keep the readable original as a backup if even compact JSON is too large.
  const jsonFile=indent=>new Blob([JSON.stringify(outline,null,indent)],{type:'application/json'});
  let file=jsonFile(2);
  if(file.size>maxBytes){
    const compact=jsonFile(0);
    if(compact.size<=maxBytes) file=compact;
  }
  const link=node('a');
  link.href=URL.createObjectURL(file);
  link.download='outline.next.json'; link.click(); setTimeout(()=>URL.revokeObjectURL(link.href),5000);
  dirty=false; $('edit-open').textContent='编辑大纲与关联';
  const oversized=file.size>maxBytes;
  $('notice').className=oversized?'wip':'hint';
  $('notice').textContent=oversized?
    '文件超过 '+maxBytes/(1024*1024)+' MiB，文献库助手无法直接读取。本次下载保留完整内容，可作备份。请在副本中拆分后再试。':
    '请将下载的大纲交给文献库助手重新核对。';
};
window.addEventListener('beforeunload',event=>{if(dirty){event.preventDefault();event.returnValue=''}});
"""
