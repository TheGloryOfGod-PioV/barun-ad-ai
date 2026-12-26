/* Local browser protection uses a non-exportable CryptoKey.
   Portable files have their own passphrase. Never send either to the API. */
window.barunVault = (() => {
  'use strict';
  const enc = new TextEncoder(), dec = new TextDecoder('utf-8', {fatal:true});
  const $ = id => document.getElementById(id);
  const label = 'barun-ad-encrypted-v1', rounds = 600000;
  const random = length => crypto.getRandomValues(new Uint8Array(length));
  const params = (iv, name) => ({name:'AES-GCM',iv,additionalData:enc.encode(name),tagLength:128});
  const serialize = value => enc.encode(JSON.stringify(value));
  const check = ok => { if (!ok) throw new Error('암호화된 작업 파일의 형식 또는 크기를 확인해 주세요.'); };
  const encode = bytes => btoa(String.fromCharCode(...bytes));
  function decode(text, max) {
    check(typeof text === 'string' && text.length <= max);
    let raw;
    try { raw = atob(text); }
    catch { throw new Error('작업 파일을 읽을 수 없습니다. 원본을 확인해 주세요.'); }
    return Uint8Array.from(raw, ch => ch.charCodeAt(0));
  }

  async function init(db) {
    const candidate = await crypto.subtle.generateKey({name:'AES-GCM',length:256}, false, ['encrypt','decrypt']);
    return new Promise((resolve,reject) => {
      const tx = db.transaction('vault','readwrite'), store = tx.objectStore('vault');
      let key;
      const req = store.get('device');
      req.onsuccess = () => {
        key = req.result || candidate;
        if (!req.result) store.add(key,'device');
      };
      tx.oncomplete = () => resolve(key);
      tx.onabort = () => reject(tx.error);
    });
  }

  async function seal(key, doc, name) {
    const iv = random(12);
    return {sealed:1, iv, data:await crypto.subtle.encrypt(params(iv,name),key,serialize(doc))};
  }
  async function unseal(key, doc, name) {
    if (!doc || doc.sealed !== 1) return doc;
    try { return JSON.parse(dec.decode(await crypto.subtle.decrypt(params(doc.iv,name),key,doc.data))); }
    catch { throw new Error('저장한 작업을 열 수 없습니다. 이 브라우저의 원래 프로필을 확인해 주세요.'); }
  }

  function password(saving) {
    const dialog = $('workPassword'), form = $('vaultForm');
    const pass = $('vaultPass'), repeat = $('vaultConfirm');
    form.reset();
    $('vaultRepeat').hidden = !saving;
    repeat.disabled = !saving;
    $('vaultTitle').textContent = saving ? '작업 파일 암호화' : '잠긴 작업 열기';
    $('vaultHint').textContent = saving
      ? '다른 기기에서 열 때 필요합니다. 12자 이상으로 입력하세요. 잊으면 복구할 수 없습니다.'
      : '파일을 저장할 때 정한 비밀번호를 입력하세요.';
    $('vaultError').textContent = '';
    $('vaultProceed').textContent = saving ? '암호화하여 저장' : '잠금 해제';
    return new Promise(resolve => {
      let value = null;
      form.onsubmit = e => {
        e.preventDefault();
        if (saving && pass.value.trim().length < 12) {
          $('vaultError').textContent = '공백을 제외하고 12자 이상 입력해 주세요.';
          return;
        }
        if (saving && pass.value !== repeat.value) {
          $('vaultError').textContent = '비밀번호가 서로 다릅니다.';
          return;
        }
        value = pass.value;
        dialog.close();
      };
      $('vaultCancel').onclick = () => dialog.close();
      dialog.onclose = () => { form.reset(); form.onsubmit = null; dialog.onclose = null; resolve(value); value = null; };
      dialog.showModal();
      pass.focus();
    });
  }

  async function derive(pass, salt) {
    const pw = await crypto.subtle.importKey('raw',enc.encode(pass),'PBKDF2',false,['deriveKey']);
    return crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations:rounds,hash:'SHA-256'},pw,
      {name:'AES-GCM',length:256},false,['encrypt','decrypt']);
  }

  async function exportFile(doc, limit) {
    const data = serialize(doc);
    if (data.length > limit) throw new Error('작업 크기를 128MB 이하로 줄여 주세요.');
    const pass = await password(true);
    if (pass === null) return null;
    const salt = random(16), iv = random(12);
    const bytes = new Uint8Array(await crypto.subtle.encrypt(params(iv,label),await derive(pass,salt),data));
    const chunks = [];
    for (let pos=0;pos<bytes.length;pos+=24576) chunks.push(encode(bytes.subarray(pos,pos+24576)));
    return new Blob([JSON.stringify({format:label,salt:encode(salt),iv:encode(iv),chunks})],{type:'application/json'});
  }

  async function importFile(text, limit) {
    let doc;
    try { doc = JSON.parse(text.replace(/^\uFEFF/,'')); }
    catch { throw new Error('작업 파일을 읽을 수 없습니다. JSON 파일을 확인해 주세요.'); }
    // Process a legacy file only through the existing strict document validator.
    if (doc?.format !== label) {
      check(enc.encode(text).length <= limit);
      return text;
    }
    const salt = decode(doc.salt,24), iv = decode(doc.iv,16);
    check(salt.length === 16 && iv.length === 12 && Array.isArray(doc.chunks) &&
          doc.chunks.length > 0 && doc.chunks.length <= Math.ceil((limit+16)/24576));
    const bytes = new Uint8Array(Math.min(doc.chunks.length*24576,limit+16));
    let pos = 0;
    for (const part of doc.chunks) {
      const chunk = decode(part,32768);
      check(pos+chunk.length <= bytes.length);
      bytes.set(chunk,pos);
      pos += chunk.length;
    }
    const pass = await password(false);
    if (pass === null) return null;
    try { return dec.decode(await crypto.subtle.decrypt(params(iv,label),await derive(pass,salt),bytes.subarray(0,pos))); }
    catch { throw new Error('비밀번호가 다르거나 파일이 손상됐습니다. 현재 작업은 유지됩니다.'); }
  }
  return {init,seal,unseal,exportFile,importFile};
})();
