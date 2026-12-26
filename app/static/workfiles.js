/* 작업 보관함. 이 모듈은 서버, 모델 설정, 키 입력란을 읽지 않는다. */
(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const FORMAT = 'barun-ad-work', VERSION = 1;
  const ACTIVE = 'active';
  const FILE_LIMIT = 128 * 1024 * 1024;
  const valid = yes => { if (!yes) throw new Error('작업 파일의 내용이 올바르지 않습니다. 원본 파일을 확인해 주세요.'); };
  const string = x => typeof x === 'string';
  const record = x => x && typeof x === 'object' && !Array.isArray(x);
  const list = (x, max = 10000) => Array.isArray(x) && x.length <= max;
  const number = x => Number.isSafeInteger(x) && x >= 0;
  const range = (x, text) => number(x.start) && number(x.end) && x.start <= x.end && x.end <= text.length;
  const images = xs => list(xs, 4) && xs.every(x => string(x) && x.length <= 5600000 &&
    x.startsWith('data:image/jpeg;base64,/9j/') && !/[^A-Za-z0-9+/=]/.test(x.slice(23)));

  function checkResult(x) {
    valid(record(x) && string(x.text) && record(x.meta) && record(x.timings) && x.suggestions_ready === true);
    for (const key of ['findings','groups','needs_check','by_type','retrieved','reviewed','dropped','rejected_fixes']) {
      valid(list(x[key], 5000) && x[key].every(record));
    }
    const ids = new Set();
    for (const g of x.groups) {
      valid(number(g.id) && !ids.has(g.id) && range(g, x.text) && string(g.before) && list(g.findings));
      valid(g.findings.every(n => number(n) && x.findings[n - 1]?.group === g.id));
      valid(!g.removal || range(g.removal, x.text));
      valid(list(g.suggestions, 32) && g.suggestions.every(s => string(s.text) && string(s.kind)));
      ids.add(g.id);
    }
    for (const f of x.findings) valid(ids.has(f.group) && range(f, x.text) && string(f.rule_id) && string(f.quote));
    for (const a of x.needs_check) valid(string(a.quote) && (!a.edit || range(a.edit, x.text)));
    for (const r of x.retrieved) valid(string(r.rule_id) && Number.isFinite(r.score));
  }

  function validate(doc) {
    if (!record(doc) || doc.format !== FORMAT) throw new Error('바른광고 AI에서 저장한 작업 파일(.json)을 선택해 주세요.');
    if (doc.version !== VERSION) throw new Error('이 버전에서 열 수 없는 작업 파일입니다.');
    valid(string(doc.title) && doc.title.length <= 80 && Number.isFinite(new Date(doc.savedAt).getTime()));
    const s = doc.state;
    valid(record(s) && ['check','batch','chat','rules'].includes(s.tab) && number(s.run));
    const { single: a, batch: b, chat: c } = s;
    valid(record(a) && string(a.text) && string(a.facts) && string(a.category) && typeof a.editing === 'boolean');
    valid(record(a.decisions) && record(a.drafts) && record(a.notes) && string(a.filter) && list(a.details));
    if (a.result !== null) checkResult(a.result);
    for (const [id, v] of Object.entries(a.decisions)) {
      valid(/^x?\d+$/.test(id) && ['fixed','removed','kept'].includes(v.type) && (v.type !== 'fixed' || string(v.text)));
    }
    for (const set of [a.drafts, a.notes]) {
      for (const [id, value] of Object.entries(set)) valid(/^\d+$/.test(id) && string(value));
    }
    valid(record(b) && string(b.text) && list(b.sources, 200) && b.sources.every(f => range(f,b.text) && string(f.name)));
    if (b.report !== null) {
      const parts = b.text.split(/\n\s*\n/).map(t => t.trim()).filter(Boolean);
      valid(record(b.report) && list(b.report.items, 20) && parts.length === b.report.items.length && parts.length);
      valid(list(b.report.types) && b.report.types.every(record));
      b.report.items.forEach((item, i) => {
        if (item === null) return;
        valid(item.index === i + 1 && item.text === parts[i] && number(item.finding_count) && list(item.findings));
        for (const f of item.findings) valid(range(f,item.text) && string(f.quote) && list(f.laws));
      });
    }
    valid(record(c) && string(c.draft) && images(c.photos) && list(c.messages));
    for (const m of c.messages) {
      valid(record(m) && string(m.content) && Number.isFinite(new Date(m.time).getTime()));
      if (m.role === 'user') valid(images(m.images));
      else {
        const d = m.data;
        valid(m.role === 'assistant' && record(d) && number(m.run) && d.answer === m.content && record(d.meta));
        valid(list(d.sources) && d.sources.every(x => list(x.laws) && x.laws.every(string)));
        valid(list(d.rewrites) && d.rewrites.every(r => number(r.finding) && number(r.group) && string(r.text)));
        valid(list(d.help) && d.help.every(h => /^help-[a-z-]+$/.test(h.id)) && list(d.rejected_rewrites));
      }
    }
    if (c.link !== null) {
      const { run, view, payload } = c.link;
      valid(number(run) && record(view) && record(payload) && string(view.text) && string(view.facts));
      valid(list(view.findings, 60) && list(view.notes, 60) && view.text === payload.text && view.facts === payload.product_facts);
      valid(string(payload.category) && string(payload.revised));
      for (const x of view.findings) {
        valid(list(x.proposals, 8) && x.proposals.every(string) && list(x.laws) && x.laws.every(string));
        valid(number(x.group) && ['quote','rule_id','reason','suggestion','fragment','decision'].every(k => string(x[k])));
      }
      for (const x of view.notes) valid(string(x.quote) && string(x.question));
    }
    return doc;
  }

  function parseFile(text) {
    let doc;
    try {
      doc = JSON.parse(text.replace(/^\uFEFF/, ''), (key, value) => {
        if (/^(?:__proto__|prototype|constructor|api_?key|authorization|openai_?key|anthropic_?key)$/i.test(key)) throw new Error();
        return value;
      });
    } catch {
      throw new Error('작업 파일을 읽을 수 없습니다. 바른광고 AI에서 저장한 JSON인지 확인해 주세요.');
    }
    try { return validate(doc); }
    catch (err) { if (err instanceof TypeError) valid(false); throw err; }
  }

  function describe({single, batch, chat}) {
    const count = batch.text.split(/\n\s*\n/).filter(x => x.trim()).length;
    const photos = chat.messages.reduce((n,m) => n + (m.images?.length || 0), chat.photos.length);
    return [single.text ? '문구 ' + single.text.length.toLocaleString('ko-KR') + '자' : '',
      single.result ? '지적 ' + single.result.findings.length + '건' : '', count ? '일괄 ' + count + '건' : '',
      chat.messages.length ? '대화 ' + chat.messages.length + '개' : '', photos ? '사진 ' + photos + '장' : '']
      .filter(Boolean).join('  ·  ') || '새 작업';
  }

  const stamp = t => new Date(t).toLocaleString('ko-KR', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false
  });
  const randomId = () => Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);

  const vault = window.barunVault;
  let deviceKey;
  function openDatabase() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open('barun-ad.work', 2);
      req.onupgradeneeded = () => {
        for (const name of ['work','list','vault']) {
          if (!req.result.objectStoreNames.contains(name)) req.result.createObjectStore(name);
        }
      };
      req.onerror = () => reject(req.error);
      req.onblocked = () => reject(new Error('저장소에 접근할 수 없습니다.'));
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => db.close();
        resolve(db);
      };
    });
  }

  const readyDB = openDatabase().then(async db => {
    deviceKey = await vault.init(db);
    return db;
  });
  // Both the editable writing instructions and saved documents may contain private copy.
  async function saveInstructions(value) {
    const db = await readyDB;
    const data = await vault.seal(deviceKey,value,'instructions');
    await new Promise((resolve,reject) => {
      const tx = db.transaction('vault','readwrite');
      tx.objectStore('vault').put(data,'instructions');
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error);
    });
  }
  async function loadInstructions(key) {
    const db = await readyDB;
    const encrypted = await new Promise((resolve,reject) => {
      const req = db.transaction('vault').objectStore('vault').get('instructions');
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
    if (encrypted) return vault.unseal(deviceKey,encrypted,'instructions');
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const value = JSON.parse(raw);
    await saveInstructions(value);
    if (localStorage.getItem(key) === raw) localStorage.removeItem(key);
    return value;
  }
  window.barunInstructions = {load:loadInstructions,save:saveInstructions};

  function rawRead(db, id) {
    return new Promise((resolve, reject) => {
      const store = id ? 'work' : 'list';
      const data = db.transaction(store).objectStore(store);
      const req = id ? data.get(id) : data.getAll();
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  // 목록과 본문을 한 트랜잭션에 쓴다. 뒤늦게 닫힌 다른 창이 최신 작업을 덮지 않도록 확인한다.
  async function read(db, id) {
    const row = await rawRead(db,id);
    if (id) return vault.unseal(deviceKey,row,'work:'+id);
    return Promise.all(row.map(item => vault.unseal(deviceKey,item,'list:'+item.id)));
  }
  async function migrate(db) {
    for (const entry of await rawRead(db)) {
      if (entry.sealed === 1) continue;
      const doc = await rawRead(db,entry.id);
      if (doc && doc.sealed !== 1) await write(db,entry.id,validate(doc),entry.revision,true);
    }
  }
  async function write(db, id, doc, expected, migrating=false) {
    let data, summary;
    if (doc) {
      const view = {id,revision:doc.revision,title:doc.title,savedAt:doc.savedAt,summary:describe(doc.state)};
      [data,summary] = await Promise.all([
        vault.seal(deviceKey,doc,'work:'+id), vault.seal(deviceKey,view,'list:'+id)
      ]);
    }
    return new Promise((resolve, reject) => {
      const tx = db.transaction(['work', 'list'], 'readwrite');
      const work = tx.objectStore('work'), index = tx.objectStore('list');
      let conflict = false;
      tx.oncomplete = () => resolve(doc?.revision);
      tx.onabort = () => reject(conflict ? new Error('다른 창에서 작업이 바뀌었습니다. 현재 작업을 이름으로 보관한 뒤 새로고침해 주세요.') : tx.error);
      function put() {
        if (doc) {
          work.put(data,id);
          index.put({id,revision:doc.revision,...summary},id);
        } else {
          work.delete(id);
          index.delete(id);
        }
      }
      if (id !== ACTIVE && !migrating) return put();
      const old = index.get(id);
      old.onsuccess = () => {
        if (old.result?.revision !== expected) { conflict = true; tx.abort(); }
        else put();
      };
    });
  }

  window.createWorkShelf = function createWorkShelf({ ready, capture, restore, busy, toast }) {
    const main = $('workDialog'), confirm = $('workConfirm'), name = $('workName'), trigger = $('workBtn');
    let db, revision, timer, dirty = false, restoring = false, loaded = false, sequence = Promise.resolve();
    let title = '', failed = false, pendingAction = false;
    const defaultTitle = state => (state.single.text || state.batch.text || state.chat.draft ||
      state.chat.messages[0]?.content || '').trim().split('\n')[0].slice(0, 40) || '제목 없는 작업';
    function make(state, label) {
      return { format: FORMAT, version: VERSION, revision: randomId(), title: label, savedAt: Date.now(), state };
    }
    function status(state, text) {
      failed = state === 'error';
      trigger.dataset.save = state;
      trigger.title = '작업 저장 및 불러오기 · ' + text;
      $('workStatus').textContent = text;
      $('workStatus').dataset.error = String(failed);
    }
    function message(text, error = false) {
      const p = $('workMessage');
      p.hidden = !text;
      p.dataset.error = String(error);
      p.textContent = text;
      if (main.open && text) p.scrollIntoView({block:'nearest'});
    }
    function reason(err) {
      if (err?.name === 'QuotaExceededError') return '저장 공간이 부족합니다. 파일로 저장해 주세요.';
      if (err instanceof Error && /[가-힣]/.test(err.message)) return err.message;
      return '저장할 수 없습니다. 브라우저 저장 권한과 남은 공간을 확인하고 파일로 저장해 주세요.';
    }
    function diskError(err) {
      const msg = reason(err);
      if (!failed) toast(msg);
      status('error', msg);
    }
    // Never journal an unencrypted document to localStorage. Read legacy recovery
    // data once, and remove it only after a successful encrypted transaction.
    const journal = 'barun-ad.work.pending';
    const inFlight = new Set();
    function finishPending(id) {
      try {
        const text = localStorage.getItem(journal);
        if (text && JSON.parse(text).doc.revision === id) localStorage.removeItem(journal);
      } catch { /* storage unavailable */ }
    }
    function leave() {
      if (loaded && db && !restoring && dirty) flush();
    }
    function queueActive(doc) {
      inFlight.add(doc);
      const run = sequence.then(async () => {
        if (!db) return;
        revision = await write(db,ACTIVE,doc,revision);
        if (doc) finishPending(doc.revision);
        if (!dirty) status('saved', doc ? '이 브라우저에 자동 저장됨 · ' + stamp(doc.savedAt) : '이 브라우저에 자동 저장');
      });
      sequence = run.catch(diskError).finally(() => inFlight.delete(doc));
      return sequence;
    }
    function flush() {
      clearTimeout(timer);
      if (!loaded || restoring || !dirty || !db) return sequence;
      try {
        const state = structuredClone(capture());
        dirty = false;
        return queueActive(make(state,title));
      } catch (err) { diskError(err); return sequence; }
    }
    function changed() {
      if (restoring) return;
      dirty = true;
      if (!loaded || !db) return;
      clearTimeout(timer);
      if (!failed) status('writing','자동 저장 중…');
      timer = setTimeout(flush, 45);
    }
    function ask(caption, text, action) {
      $('workConfirmTitle').textContent = caption;
      $('workConfirmText').textContent = text;
      $('workAccept').textContent = action;
      confirm.returnValue = '';
      return new Promise(resolve => {
        confirm.addEventListener('close', () => resolve(confirm.returnValue === 'yes'), {once:true});
        confirm.showModal();
      });
    }
    $('workAccept').onclick = () => confirm.close('yes');
    $('workCancel').onclick = () => confirm.close('no');

    async function use(doc) {
      if (busy()) throw new Error('현재 진행 중인 점검이나 사진 처리가 끝나면 불러올 수 있어요.');
      const old = structuredClone(capture());
      restoring = true;
      try {
        await restore(structuredClone(doc.state));
        title = doc.title;
      } catch {
        await restore(old);
        throw new Error('저장한 내용을 복원할 수 없습니다. 기존 작업은 유지했습니다.');
      } finally { restoring = false; }
    }
    async function load(doc) {
      validate(doc);
      const label = doc.title || defaultTitle(doc.state);
      if (!await ask('이 작업을 불러올까요?', label + '\n' + stamp(doc.savedAt) + '  ·  ' + describe(doc.state) +
        '\n\n현재 자동 저장본을 교체합니다. 둘 다 보관하려면 취소 후 현재 작업을 이름으로 저장하세요. 이 기기의 모델과 키는 유지됩니다.', '불러오기')) return;
      await flush();
      await use(doc);
      changed();
      await flush();
      main.close();
      toast('작업을 불러왔습니다. ' + (failed ? '자동 저장 상태를 확인해 주세요.' : label));
    }
    async function action(fn) {
      if (pendingAction) return;
      pendingAction = true;
      message('');
      try { await fn(); }
      catch (e) { message(reason(e),true); }
      finally { pendingAction = false; }
    }
    async function listWorks() {
      const box = $('workList');
      box.replaceChildren();
      const rows = db ? (await read(db)).filter(row => row.id !== ACTIVE).sort((a,b) => b.savedAt - a.savedAt) : [];
      $('workTotal').textContent = rows.length + '개';
      const element = (tag, text, cls) => {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (cls) node.className = cls;
        return node;
      };
      if (!rows.length) box.append(element('small',db ? '이름으로 저장한 작업이 여기에 표시됩니다.' : '브라우저 저장소를 사용할 수 없습니다. 파일 저장과 불러오기는 가능합니다.'));
      for (const row of rows) {
        const line = element('div','','work-row'), desc = element('div');
        desc.append(element('strong',row.title),element('small',stamp(row.savedAt)),element('small',row.summary));
        const open = element('button','불러오기','btn ghost'), del = element('button','삭제','work-delete');
        open.type = del.type = 'button';
        open.onclick = () => action(async () => load(await read(db,row.id)));
        del.onclick = () => action(async () => {
          if (!await ask('저장한 작업을 삭제할까요?',row.title + '\n현재 열려 있는 작업과 다운로드한 파일은 그대로 남습니다.','삭제')) return;
          await write(db,row.id,null);
          await listWorks();
          message('보관함에서 삭제했습니다.');
        });
        line.append(desc,open,del);
        box.append(line);
      }
    }

    trigger.onclick = () => action(async () => {
      await loadedPromise;
      await flush();
      const state = capture();
      name.value = title || defaultTitle(state);
      $('workStats').textContent = describe(state);
      $('workSave').disabled = !db;
      main.showModal();
      const body = main.querySelector('.work-body');
      body.scrollTop = 0;
      await listWorks();
      if (busy()) message('진행 중인 요청은 저장되지 않습니다. 입력과 지금까지 도착한 결과만 보관됩니다.');
    });
    $('workClose').onclick = () => main.close();
    name.onkeydown = e => {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); $('workSave').click(); }
    };
    const current = () => {
      const state = structuredClone(capture());
      return make(state,name.value.trim() || defaultTitle(state));
    };
    $('workSave').onclick = () => action(async () => {
      const doc = current();
      validate(doc);
      await write(db,doc.revision,doc);
      title = name.value = doc.title;
      changed();
      await flush();
      await listWorks();
      message('이 브라우저에 별도 보관했습니다. ' + doc.title);
    });
    $('workExport').onclick = () => action(async () => {
      const doc = current();
      validate(doc);
      const file = await vault.exportFile(doc,FILE_LIMIT);
      if (!file) return;
      const href = URL.createObjectURL(file);
      const a = document.createElement('a');
      a.download = '바른광고_' + new Date().toISOString().slice(0,10) + '.json';
      a.href = href;
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(href),60000);
      message('암호화한 작업 파일을 저장했습니다. 파일과 비밀번호를 따로 보관하세요.');
    });
    $('workImport').onclick = () => $('workFile').click();
    $('workFile').onchange = e => {
      const file = e.target.files[0];
      e.target.value = '';
      if (file) action(async () => {
        if (file.size > Math.ceil(FILE_LIMIT*1.34)) throw new Error('작업 파일의 크기 제한을 초과했습니다.');
        const text = await vault.importFile(await file.text(), FILE_LIMIT);
        if (text !== null) await load(parseFile(text));
      });
    };
    $('workNew').onclick = () => action(async () => {
      if (!await ask('새 작업을 시작할까요?', '현재 문구와 점검 결과, 일괄 점검, 대화와 자동 저장본을 비웁니다. 이름으로 저장한 작업과 파일은 남습니다.', '새 작업')) return;
      if (busy()) throw new Error('진행 중인 작업을 마친 뒤 새 작업을 시작해 주세요.');
      await flush();
      if (db) {
        await queueActive(null);
        if (failed) return;
      }
      restoring = true;
      try { await restore(null); title = ''; dirty = false; }
      finally { restoring = false; }
      main.close();
      toast('새 작업을 시작했습니다.');
    });

    const loadedPromise = (async () => {
      try {
        db = await readyDB;
        await migrate(db);
        let saved = await read(db,ACTIVE);
        revision = saved?.revision;
        let recover = false;
        try {
          const text = localStorage.getItem(journal);
          if (text) {
            const {bases, doc} = JSON.parse(text);
            if (doc.revision !== revision && bases.includes(revision ?? null)) {
              saved = validate(doc);
              recover = true;
            } else finishPending(doc.revision);
          }
        } catch { /* 불완전한 임시본 대신 정상 저장된 작업을 사용 */ }
        await ready;
        if (saved && !dirty) {
          validate(saved);
          await use(saved);
          if (recover) {
            await queueActive(saved);
            if (failed) return;
          }
          status('saved','이 브라우저에 자동 저장됨 · ' + stamp(saved.savedAt));
          toast('이전 작업을 이어서 편집할 수 있습니다.');
        } else {
          if (saved && dirty) await write(db,randomId(),{...saved,title:saved.title || defaultTitle(saved.state)});
          status('idle','이 브라우저에 자동 저장');
        }
      } catch (err) {
        db = null;
        diskError(err);
      } finally {
        loaded = true;
        if (dirty && db) flush();
      }
    })();
    window.addEventListener('pagehide', leave);
    document.addEventListener('visibilitychange', () => { if (document.hidden) leave(); });
    return { changed };
  };
})();
