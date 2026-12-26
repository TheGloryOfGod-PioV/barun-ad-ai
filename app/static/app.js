(() => {
  'use strict';

  const tabId = Array.from(crypto.getRandomValues(new Uint8Array(32)),
    b => b.toString(16).padStart(2, '0')).join('');
  const $ = (id) => document.getElementById(id);
  const limits = { maxChars: 2000, maxBatch: 20, maxFacts: 1000, maxQuestion: 500 };
  const motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
  let reduced = motionQuery.matches;

  const EXAMPLES = [
    '업계 최고의 보습력! 바르는 즉시 주름이 사라집니다.\n피부과 테스트 완료, 부작용 없는 순한 크림.',
    '오늘만 이 가격! 마감 임박!\n타사 대비 흡입력 2배, 먼지를 100% 제거하는 무선 청소기.',
    '국내산 햅쌀 100%로 지은 즉석밥입니다. 전자레인지에 2분만 데우면 됩니다.',
  ];
  let exampleIndex = 0;
  let shelf;
  const saveSoon = () => shelf?.changed();

  // ------------------------------------------------------------ 공통 도구

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function button(className, label, onClick) {
    const node = el('button', className, label);
    node.type = 'button';
    node.addEventListener('click', onClick);
    return node;
  }

  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, reduced ? 0 : ms));

  async function readError(response) {
    let data = null;
    try {
      data = await response.json();
    } catch (err) {
      data = null;
    }
    const detail = data && typeof data.detail === 'string' ? data.detail : null;
    return detail || `요청을 처리하지 못했습니다. (오류 ${response.status})`;
  }

  async function request(path, body) {
    if (body !== undefined) {
      if (!selected) await healthReady;
      if (!selected) throw new Error('모델을 확인할 수 없습니다. 설정에서 다시 연결해 주세요.');
      if (body.model && versionOf(body) !== versionOf(selected)) {
        throw new Error('AI 실행 방식이 바뀌어 요청을 중단했습니다. 현재 설정을 확인하고 다시 시도해 주세요.');
      }
      const batch = path === '/api/batch' || path === '/api/batch/stream';
      if (versionOf(selected) === 'builtin' && !batch && !['/api/check/stream', '/api/check'].includes(path)) {
        throw new Error('No AI에서는 텍스트 점검만 지원합니다.');
      }
      body = { model: selected.model, ...body };
      const check = path === '/api/check/stream' || path === '/api/check';
      if ((check || batch || path === '/api/chat') && versionOf(selected) !== 'builtin') {
        const { primary, writer } = describeModels(selected);
        const edits = requestGuides(primary, writer, check ? 'check' : batch ? 'batch' : 'chat');
        if (Object.keys(edits).length) body.instructions = edits;
      }
      if (check) {
        body.rewrite_model = selected.rewrite_model;
        if (selected.rewrite_effort) body.rewrite_effort = selected.rewrite_effort;
        if (selected.rewrite_max_tokens) body.rewrite_max_tokens = selected.rewrite_max_tokens;
      }
      if (check || batch) {
        if (selected.review_effort) body.review_effort = selected.review_effort;
        if (selected.review_max_tokens) body.review_max_tokens = selected.review_max_tokens;
      }
    }
    const options = body === undefined
      ? {}
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    try {
      options.headers = { ...options.headers, 'X-Barun-Tab': tabId };
      options.redirect = 'error';
      options.cache = 'no-store';
      return await fetch(path, options);
    } catch (err) {
      throw new Error('서버에 연결하지 못했습니다. 서버가 켜져 있는지 확인해 주세요.');
    }
  }

  async function api(path, body) {
    const response = await request(path, body);
    if (!response.ok) throw new Error(await readError(response));
    try {
      return await response.json();
    } catch {
      throw new Error('앱 서버의 응답을 JSON 형식으로 읽지 못했습니다.');
    }
  }

  // 서버가 단계가 끝날 때마다 한 줄씩 보내는 응답을 받아, 줄마다 onEvent를 부른다.
  async function stream(path, body, onEvent) {
    const response = await request(path, body);
    if (!response.ok) throw new Error(await readError(response));
    if (!response.body) throw new Error('앱 서버가 빈 응답을 보냈습니다.');
    function parseEvent(line) {
      try {
        return JSON.parse(line);
      } catch {
        throw new Error('앱 서버의 점검 응답이 잘렸거나 JSON 형식이 올바르지 않습니다.');
      }
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (err) {
        throw new Error('서버와 연결이 끊겼습니다. 다시 시도해 주세요.');
      }
      if (chunk.value) buffer += decoder.decode(chunk.value, { stream: true });
      let newline = buffer.indexOf('\n');
      while (newline >= 0) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (line) await onEvent(parseEvent(line));
        newline = buffer.indexOf('\n');
      }
      if (chunk.done) break;
    }
    if (buffer.trim()) await onEvent(parseEvent(buffer));
  }

  function showError(node, message) {
    node.textContent = message;
    node.hidden = !message;
    if (!message || !['copyError', 'checkError', 'batchError'].includes(node.id)
        || !/출력 (?:토큰 )?한도/.test(message) || versionOf(selected) !== 'cloud') return;
    const copy = node.id === 'copyError';
    const link = el('button', 'link', (copy ? '카피 작성' : '문구 점검') + ' 출력 한도 설정');
    link.type = 'button';
    link.addEventListener('click', () => openSettings(copy ? writerLimit : reviewLimit));
    node.append(link);
  }

  async function withBusy(target, busyLabel, task) {
    const original = target.textContent;
    target.disabled = true;
    target.textContent = busyLabel;
    try {
      await task();
    } finally {
      target.disabled = false;
      target.textContent = original;
      saveSoon();
    }
  }

  // 화면 하단에는 설정에 저장된 점검·카피 추론 수준을 각각 표시한다.
  function fillMeta(node, meta, primary, writer) {
    const chip = (label, value) => {
      const item = el('span', 'meta-chip');
      item.append(el('span', 'meta-key', label), el('b', null, value));
      return item;
    };
    if (meta.mode === 'builtin') {
      node.replaceChildren(chip('점검', 'No AI'), chip('추천', '저장된 예문'), chip('글꼴', activeFont.text));
      return node;
    }
    const modelChip = (label, profile, level) => {
      const effort = profile.unavailable ? '확인 필요'
        : profile.effort_levels?.length ? effortLabel(level) : '조절 미지원';
      return chip(label, profile.name + ' · 추론 ' + effort);
    };
    node.replaceChildren(
      modelChip('점검 모델', primary, selected.review_effort),
      modelChip('카피 모델', writer, selected.rewrite_effort),
      chip('프롬프트', meta.mode === 'mock' ? '모의 실행' : instructionLabel(primary, writer) + ' · ' + meta.prompt_version),
      chip('글꼴', activeFont.text));
    return node;
  }

  // 장식은 문구와 분리하고 테마가 바뀔 때 CSS에서 빛과 모양을 바꾼다.
  const sky = $('skyLight');
  for (let i = 0; i < 28; i += 1) {
    const point = el('i');
    point.style.cssText = `left:${(i * 37 + 11) % 98}%;top:${(i * 47 + 7) % 90}%;`
      + `--size:${i % 5 ? 2 + i % 3 : 10 + i % 7}px;--delay:-${i * .61}s;--period:${5 + i % 7}s`;
    sky.append(point);
  }

  function pulse(target, color = 'var(--key)') {
    if (reduced || !target?.animate || !target.getClientRects().length) return;
    const glow = 'color-mix(in srgb,' + color + ' 40%,transparent)';
    target.animate([
      { boxShadow: '0 0 0 1px ' + color + ', 0 0 22px ' + glow },
      { boxShadow: '0 0 0 7px transparent, 0 0 36px transparent' },
    ], { duration: 740, easing: 'ease-out' });
  }

  function flash(node) {
    if (!node) return;
    node.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'center' });
    node.classList.remove('flash');
    node.getBoundingClientRect();
    node.classList.add('flash');
    setTimeout(() => node.classList.remove('flash'), 1300);
  }

  // ------------------------------------------------------------ 탭

  function showTab(name) {
    document.querySelectorAll('.tab').forEach((tab) => {
      tab.classList.toggle('active', tab.dataset.tab === name);
      tab.setAttribute('aria-selected', String(tab.dataset.tab === name));
    });
    ['check', 'batch', 'rules', 'chat'].forEach((key) => {
      $(`tab-${key}`).hidden = key !== name;
    });
    $('stepBox').hidden = name !== 'check';
    if (name === 'check') resizeDrafts();
    if (name === 'chat') openChat();
    saveSoon();
  }

  const tabs = document.querySelector('.bar .tabs');
  const tabButtons = [...tabs.querySelectorAll('.tab')];
  for (const tab of tabButtons) tab.addEventListener('click', () => showTab(tab.dataset.tab));
  tabs.addEventListener('keydown', event => {
    const index = tabButtons.indexOf(event.target);
    if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
    const vertical = tabs.getAttribute('aria-orientation') === 'vertical';
    const keys = vertical ? ['ArrowUp', 'ArrowDown'] : ['ArrowLeft', 'ArrowRight'];
    const step = keys.indexOf(event.key);
    if (step < 0) return;
    event.preventDefault();
    const next = tabButtons[(index + (step ? 1 : -1) + tabButtons.length) % tabButtons.length];
    showTab(next.dataset.tab);
    next.focus();
  });

  // 설정을 미리 볼 때는 화면만 바꾸고, 저장한 테마는 닫을 때까지 따로 둔다.
  const themeChoices = Array.from(document.querySelectorAll('input[name="themeChoice"]'));
  const defaultTheme = themeChoices.find(option => option.defaultChecked);
  let activeTheme = themeChoices.find(option => option.value === document.documentElement.dataset.theme) || defaultTheme;
  const pickedTheme = () => themeChoices.find(option => option.checked) || defaultTheme;
  const themeName = option => option.labels[0].querySelector('.theme-name').textContent;
  const navChoices = [...document.querySelectorAll('input[name="navChoice"]')];
  const defaultNav = navChoices.find(option => option.defaultChecked);
  let activeNav = navChoices.find(option => option.value === document.documentElement.dataset.nav) || defaultNav;
  const pickedNav = () => navChoices.find(option => option.checked) || defaultNav;
  const navName = option => option.value === 'vertical' ? '왼쪽 세로바' : '상단 가로바';
  const screenChanged = () => fontSelect.value !== activeFont.value || pickedTheme() !== activeTheme || pickedNav() !== activeNav;
  tabs.setAttribute('aria-orientation', activeNav.value);

  function resizeDrafts() {
    requestAnimationFrame(() => document.querySelectorAll('.card.open .fix-input').forEach(grow));
  }

  function showAppearance(theme, nav) {
    const screen = document.documentElement.dataset;
    if (screen.theme === theme.value && screen.nav === nav.value) return;
    screen.theme = theme.value;
    screen.nav = nav.value;
    tabs.setAttribute('aria-orientation', nav.value);
    resizeDrafts();
  }

  // ------------------------------------------------------------ 사용법
  // 화면에는 짧은 안내만 두고, 자세한 설명은 이 창에 모았다.

  const helpDialog = $('helpDialog');
  const helpBody = $('helpBody');
  const HELP_FOR_TAB = { check: 'help-quick', batch: 'help-batch', rules: 'help-rules', chat: 'help-chat' };
  let helpPinned = false;
  const helpSearch = $('helpSearch');
  const helpSections = [...helpBody.querySelectorAll('section')];
  const helpLinks = [...helpDialog.querySelectorAll('.help-nav button')];
  let helpHits = [];
  let helpIndex = -1;
  let helpOrigin = null;

  // 제목과 문단 안에서만 찾는다. 굵은 글씨나 단축키 태그에 걸친 구절도 한 건으로 센다.
  function findHelpHits(query) {
    const letters = Array.from(query, ch => ch.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&'));
    const pattern = new RegExp(letters.join('\\s*'), 'giu');
    const hits = [];
    for (const block of helpBody.querySelectorAll('h3, p, li, dt, dd')) {
      if (block.querySelector('ul, ol')) continue; // 목록을 담은 dd는 하위 li에서 찾는다.
      const matches = [...block.textContent.matchAll(pattern)];
      if (!matches.length) continue;
      const section = block.closest('section');
      const found = matches.map(() => ({ section, marks: [] }));
      const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      let start = 0;
      for (const node of nodes) {
        const end = start + node.length;
        // 앞쪽 글자의 위치가 바뀌지 않도록 한 텍스트 노드에서는 뒤부터 표시한다.
        for (let i = matches.length - 1; i >= 0; i--) {
          const match = matches[i];
          const from = Math.max(match.index, start);
          const to = Math.min(match.index + match[0].length, end);
          if (to <= from) continue;
          const range = document.createRange();
          range.setStart(node, from - start);
          range.setEnd(node, to - start);
          const mark = el('mark', 'help-hit');
          range.surroundContents(mark);
          found[i].marks.push(mark);
        }
        start = end;
      }
      hits.push(...found);
    }
    return hits;
  }

  function showHelpHit(index) {
    if (!helpHits.length) return;
    helpHits[helpIndex]?.marks.forEach(mark => mark.classList.remove('current'));
    helpIndex = (index + helpHits.length) % helpHits.length;
    const hit = helpHits[helpIndex];
    hit.marks.forEach(mark => mark.classList.add('current'));
    $('helpCount').textContent = (helpIndex + 1) + ' / ' + helpHits.length;
    helpPinned = true;
    const y = hit.marks[0].getBoundingClientRect().top - helpBody.getBoundingClientRect().top;
    helpBody.scrollTop = Math.max(hit.section.offsetTop, helpBody.scrollTop + y - helpBody.clientHeight * .3);
    markHelpNav(hit.section.id);
  }

  function searchHelp() {
    const query = helpSearch.value.replace(/\s+/g, '');
    if (query && !helpOrigin) {
      helpOrigin = { top: helpBody.scrollTop, id: helpLinks.find(link => link.classList.contains('on'))?.dataset.help };
    }
    helpBody.querySelectorAll('mark.help-hit').forEach(mark => mark.replaceWith(mark.firstChild));
    helpBody.normalize();
    helpHits = query ? findHelpHits(query) : [];
    helpIndex = -1;
    const counts = new Map();
    for (const { section } of helpHits) counts.set(section.id, (counts.get(section.id) || 0) + 1);
    for (const section of helpSections) section.hidden = !!query && !counts.has(section.id);
    for (const link of helpLinks) {
      const count = counts.get(link.dataset.help);
      link.hidden = !!query && !count;
      if (count) link.dataset.hits = String(count);
      else delete link.dataset.hits;
    }
    const empty = !!query && !helpHits.length;
    $('helpEmpty').hidden = !empty;
    helpBody.parentElement.classList.toggle('no-hits', empty);
    $('helpShortcut').hidden = !!query;
    $('helpSearchActions').hidden = !query;
    $('helpPrev').disabled = $('helpNext').disabled = helpHits.length < 2;
    $('helpCount').textContent = empty ? '결과 없음' : '';
    if (helpHits.length) showHelpHit(0);
    else if (empty) markHelpNav(null);
    else if (helpOrigin) {
      helpPinned = true;
      helpBody.scrollTop = helpOrigin.top;
      markHelpNav(helpOrigin.id);
      helpOrigin = null;
    }
  }

  function clearHelpSearch() {
    helpSearch.value = '';
    searchHelp();
    if (helpDialog.open) helpSearch.focus({ preventScroll: true });
  }

  helpSearch.addEventListener('input', searchHelp);
  $('helpPrev').addEventListener('click', () => showHelpHit(helpIndex - 1));
  $('helpNext').addEventListener('click', () => showHelpHit(helpIndex + 1));
  $('helpClear').addEventListener('click', clearHelpSearch);
  helpDialog.addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f') {
      event.preventDefault();
      helpSearch.focus();
      helpSearch.select();
    } else if (event.key === 'Escape' && helpSearch.value) {
      event.preventDefault();
      clearHelpSearch();
    } else if (event.key === 'Enter' && event.target === helpSearch) {
      event.preventDefault();
      showHelpHit(helpIndex + (event.shiftKey ? -1 : 1));
    }
  });
  helpDialog.addEventListener('close', () => {
    if (helpSearch.value || helpOrigin) clearHelpSearch();
  });

  function markHelpNav(id) {
    helpLinks.forEach((item) => {
      const on = item.dataset.help === id;
      item.classList.toggle('on', on);
      if (on) {
        item.setAttribute('aria-current', 'true');
        if (helpDialog.open) item.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      } else item.removeAttribute('aria-current');
    });
  }

  function goHelp(id, smooth) {
    const hit = helpHits.findIndex(entry => entry.section.id === id);
    if (hit >= 0) return showHelpHit(hit);
    const section = $(id);
    if (!section) return;
    helpPinned = true;
    helpBody.scrollTo({ top: section.offsetTop, behavior: smooth && !reduced ? 'smooth' : 'auto' });
    markHelpNav(id);
  }

  // 지금 보고 있는 탭에 맞는 대목부터 보여 준다.
  function openHelp(id) {
    if (!helpDialog.open) helpDialog.showModal();
    const active = document.querySelector('.tab.active');
    goHelp(id || HELP_FOR_TAB[active ? active.dataset.tab : 'check'] || 'help-quick', false);
    // 휴대폰에서는 사용법을 열자마자 키보드가 본문을 가리지 않게 한다.
    const target = window.matchMedia('(pointer: fine)').matches ? helpSearch : helpBody;
    target.focus({ preventScroll: true });
  }

  $('helpBtn').addEventListener('click', () => openHelp());
  $('helpClose').addEventListener('click', () => helpDialog.close());
  // 창 바깥(어두운 곳)을 누르면 닫는다.
  helpDialog.addEventListener('click', (event) => {
    if (event.target === helpDialog) helpDialog.close();
  });

  document.addEventListener('click', (event) => {
    const link = event.target.closest('[data-help]');
    if (!link) return;
    if (link.closest('.help-nav')) goHelp(link.dataset.help, true);
    else openHelp(link.dataset.help);
  });

  // 직접 굴려 읽는 동안에는 지금 보이는 대목을 목차에 표시한다.
  ['wheel', 'touchmove', 'keydown'].forEach((type) => {
    helpBody.addEventListener(type, () => { helpPinned = false; }, { passive: true });
  });
  helpBody.addEventListener('scroll', () => {
    if (helpPinned) return;
    let current = null;
    helpSections.forEach((section) => {
      if (!section.hidden && section.offsetTop <= helpBody.scrollTop + 40) current = section.id;
    });
    if (current) markHelpNav(current);
  });

  // 역할별 모델, 추론 수준과 출력 한도를 저장하고 각 작업에 필요한 값만 보낸다.
  const MODEL_KEY = 'ad-copy.model-selection.v1';
  const settingsDialog = $('settingsDialog');
  const fontSelect = $('fontChoice');
  const defaultFont = fontSelect.options[0];
  const root = document.documentElement;
  let activeFont = Array.from(fontSelect.options).find(option => option.value === root.dataset.font) || defaultFont;
  root.dataset.font = activeFont.value;
  const reviewSelect = $('reviewModel');
  const writerSelect = $('writerModel');
  const reviewEffort = $('reviewEffort');
  const writerEffort = $('writerEffort');
  const reviewLimit = $('reviewLimit');
  const writerLimit = $('writerLimit');
  const effortNames = {
    none: '끄기', on: '켜기', low: '낮음', medium: '중간', high: '높음', xhigh: '매우 높음', max: '최대',
  };
  let modelInfo = null;
  let selected = null;
  let toastTimer;

  const executionMode = $('executionMode');
  const isLocal = id => typeof id === 'string' && id.startsWith('ollama:');
  const versionOf = choice => choice?.model === 'builtin' ? 'builtin' : isLocal(choice?.model) ? 'local' : 'cloud';
  const builtinChoice = () => ({ model: 'builtin', rewrite_model: '', review_effort: '', rewrite_effort: '' });
  const usingBuiltin = () => versionOf(selected) === 'builtin';
  let localOptions = [];
  let localLoading = false;
  let localError = '';
  let modelDrafts = {};
  let formMode = 'cloud';

  function profileFor(id) {
    if (!isLocal(id)) return modelInfo.model_options.find(p => p.id === id);
    // 저장한 로컬 모델을 찾지 못하더라도 클라우드 기본 모델로 바꾸지 않는다.
    return localOptions.find(p => p.id === id) || {
      id, name: id.slice(7), provider: 'Ollama', tag: '공통 지침', unavailable: true,
    };
  }

  function describeModels(choice) {
    const primary = profileFor(choice.model);
    const writer = profileFor(choice.rewrite_model) || primary;
    return { primary, writer };
  }

  function pickedModels() {
    if (formMode === 'builtin') return builtinChoice();
    return {
      model: reviewSelect.value, rewrite_model: writerSelect.value,
      review_effort: reviewEffort.value, rewrite_effort: writerEffort.value,
      ...(formMode === 'cloud' && reviewLimit.value && { review_max_tokens: Number(reviewLimit.value) }),
      ...(formMode === 'cloud' && writerLimit.value && { rewrite_max_tokens: Number(writerLimit.value) }),
    };
  }

  // 두 선택란이 같은 모델을 가리켜도 각각의 추론 수준은 별도로 관리한다.
  function fillEffort(select, profile, value) {
    if (value === undefined && select.dataset.model === profile.id) return;
    const levels = profile.effort_levels || [];
    select.dataset.model = profile.id;
    select.disabled = !levels.length;
    const label = select.disabled ? '모델 기본값 · 조절 미지원' : '모델 기본값';
    select.replaceChildren(new Option(label, ''));
    for (const level of levels) select.add(new Option(effortNames[level] + ' (' + level + ')', level));
    select.value = levels.includes(value) ? value : '';
  }

  const tokenLabel = n => n.toLocaleString('ko-KR') + '토큰';
  const limitSuffix = n => n ? ' · 최대 ' + tokenLabel(n) : '';

  function fillLimit(select, profile, value) {
    if (value === undefined && select.dataset.model === profile.id) return;
    const limits = profile.token_limits || [];
    const fallback = profile.default_output_tokens;
    const label = fallback ? '기본값 · ' + tokenLabel(fallback) : '모델 기본값';
    select.dataset.model = profile.id;
    select.disabled = !limits.length;
    select.replaceChildren(new Option(label, ''));
    for (const limit of limits) select.add(new Option(tokenLabel(limit), String(limit)));
    select.value = limits.includes(value) ? String(value) : '';
  }

  const effortLabel = level => effortNames[level] || '기본값';

  function effortSuffix(model, level) {
    return model?.effort_levels?.length ? ' (' + effortLabel(level) + ')' : '';
  }

  // 점검 모델은 점검 지침을, 카피 모델은 나머지 네 항목을 결정한다.
  // 로컬에서 쓴 지침은 클라우드 요청에 넣지 않는다.
  const GUIDES_KEY = 'ad-copy.instructions.v1';
  const guideRows = [...$('guideEditor').querySelectorAll('[data-guide]')].map(node => ({
    node, key: node.dataset.guide, field: node.querySelector('textarea'), count: node.querySelector('small'),
    restore: node.querySelector('button'), label: node.querySelector('label').textContent,
  }));

  function copyGuides(data) {
    const groups = { mini: {}, cloud: {}, local: {} };
    for (const [name, group] of Object.entries(groups)) {
      for (const { key, field } of guideRows) {
        const value = data?.[name]?.[key];
        if (typeof value === 'string' && value.trim() && value.length <= field.maxLength) group[key] = value.trim();
      }
    }
    return groups;
  }

  let activeGuides = copyGuides(savedChoice(GUIDES_KEY));
  let draftGuides = copyGuides(activeGuides);
  const instructionsReady = window.barunInstructions.load(GUIDES_KEY).then(saved => {
    if (saved) {
      activeGuides = copyGuides(saved);
      draftGuides = copyGuides(activeGuides);
    }
  }).catch(() => { /* Browser storage is unavailable. Keep the in-memory defaults. */ });
  const guideGroup = profile => isLocal(profile.id) ? 'local' : profile.id === 'gpt-4o-mini' ? 'mini' : 'cloud';
  const guidesChanged = () => Object.keys(activeGuides).some(group =>
    guideRows.some(({ key }) => draftGuides[group][key] !== activeGuides[group][key]));

  function requestGuides(primary, writer, task) {
    const review = activeGuides[guideGroup(primary)];
    const copy = task === 'chat' ? review : activeGuides[guideGroup(writer)];
    const edits = {};
    if (review.review) edits.review = review.review;
    if (task !== 'batch') {
      const fields = task === 'chat' ? ['creative', 'common'] : ['creative', 'factual', 'numeric', 'common'];
      for (const key of fields) if (copy[key]) edits[key] = copy[key];
    }
    return edits;
  }

  function instructionLabel(primary, writer = primary, edited) {
    const label = primary.tag === writer.tag ? primary.tag : '점검 ' + primary.tag + ' · 카피 ' + writer.tag;
    const custom = edited ?? (Object.keys(requestGuides(primary, writer, 'check')).length > 0);
    return label + (custom ? ' · 사용자 수정' : '');
  }

  function updateGuideRow(row) {
    const changed = !!draftGuides[row.group][row.key];
    row.node.classList.toggle('edited', changed);
    row.restore.hidden = !changed;
    row.count.textContent = row.field.value.length + ' / 1,000';
  }

  function updateCloudSave() {
    const needsKey = !$('keyWarning').hidden && (modelsChanged() || !(screenChanged() || guidesChanged()));
    $('saveModel').disabled = verifyingKey || needsKey;
  }

  function updateGuideControls() {
    const count = guideRows.filter(row => !row.restore.hidden).length;
    $('restoreGuides').disabled = count === 0;
    $('guideStatus').textContent = guidesChanged() ? '지침을 수정했습니다. 아직 저장하지 않았습니다.'
      : count ? '수정한 지침 ' + count + '개를 사용 중입니다.' : '';
    if (formMode === 'cloud') updateCloudSave();
  }

  function showGuides(primary, writer) {
    const local = isLocal(primary.id);
    const separate = guideGroup(primary) !== guideGroup(writer);
    $('previewModels').textContent = local ? '로컬 공통 지침' : instructionLabel(primary, writer, false);
    $('guideScope').textContent = separate
      ? '점검은 ' + primary.name + ', 카피 네 항목은 ' + writer.name + '의 지침입니다. 공통 지침은 GPT-4o mini 외의 클라우드 모델이 함께 씁니다.'
      : local ? '이 지침은 로컬 AI 모델끼리만 공유합니다.'
      : guideGroup(primary) === 'mini' ? '이 지침은 GPT-4o mini에만 적용됩니다.'
      : 'GPT-4o mini를 제외한 클라우드 모델이 함께 쓰는 지침입니다.';
    for (const row of guideRows) {
      const profile = row.key === 'review' ? primary : writer;
      row.group = guideGroup(profile);
      row.original = profile[row.key] || '';
      const next = draftGuides[row.group][row.key] || row.original;
      if (row.field.value !== next) row.field.value = next;
      updateGuideRow(row);
    }
    updateGuideControls();
  }

  function restoreGuides(rows) {
    for (const row of rows) delete draftGuides[row.group][row.key];
    previewModels();
    $('guideStatus').textContent = (rows.length === 1 ? rows[0].label + ' 지침' : '현재 보이는 지침') +
      '을 기본값으로 되돌렸습니다.' + (guidesChanged() ? ' 저장하면 적용됩니다.' : '');
  }

  for (const row of guideRows) {
    row.field.addEventListener('input', () => {
      const text = row.field.value.trim();
      const group = draftGuides[row.group];
      if (!text || text === row.original) delete group[row.key];
      else group[row.key] = text;
      updateGuideRow(row);
      updateGuideControls();
    });
    row.restore.addEventListener('click', () => {
      restoreGuides([row]);
      row.field.focus({ preventScroll: true });
    });
  }
  $('restoreGuides').addEventListener('click', () => restoreGuides(guideRows));
  $('editGuides').addEventListener('click', () => {
    $('guideEditor').scrollIntoView({ block: 'start' });
    $('previewReview').focus({ preventScroll: true });
  });

  function resultInstructions(meta) {
    const { primary, writer } = describeModels({
      model: meta.selected_model || meta.text_model, rewrite_model: meta.rewrite_model,
    });
    return primary ? instructionLabel(primary, writer, !!meta.custom_instructions) : '지침 정보 없음';
  }

  function differentModels(a, b) {
    return ['model', 'rewrite_model', 'review_effort', 'rewrite_effort', 'review_max_tokens', 'rewrite_max_tokens']
      .some(key => (a[key] ?? '') !== (b[key] ?? ''));
  }

  function modelsChanged() {
    return differentModels(pickedModels(), selected);
  }

  function previewModels(initial) {
    if (formMode === 'builtin') {
      $('editGuides').hidden = true;
      $('saveModel').disabled = false;
      return;
    }
    const local = formMode === 'local';
    const { primary, writer } = describeModels(pickedModels());
    const missingLocal = local && (!primary || primary.unavailable || writer.unavailable);
    const pending = local && (localLoading || missingLocal);
    $('localStatus').classList.toggle('warning', !!missingLocal && !localLoading);
    $('localStatus').textContent = localLoading ? '설치된 모델을 확인하고 있습니다…'
      : localError || (missingLocal ? '사용할 수 있는 점검·카피 모델을 다시 선택해 주세요.'
        : 'Ollama 연결됨 · 모델 ' + localOptions.length + '개');
    $('refreshLocal').disabled = localLoading;
    $('keyWarning').hidden = true;
    $('saveModel').disabled = !!pending;
    reviewSelect.disabled = writerSelect.disabled = local && (localLoading || !localOptions.length);
    for (const select of [reviewSelect, writerSelect]) select.title = select.selectedOptions[0]?.text || '';
    $('guideEditor').hidden = $('editGuides').hidden = !!pending;
    if (pending) {
      // 연결이 끊겨도 로컬 추론 설정은 재조회 후 복원한다.
      for (const [field, key] of [[reviewEffort, 'review_effort'], [writerEffort, 'rewrite_effort']]) {
        const value = initial ? initial[key] ?? '' : field.value;
        field.dataset.model = '';
        field.disabled = true;
        field.replaceChildren(new Option('모델 연결 후 선택', value));
      }
      $('saveModel').disabled = localLoading || modelsChanged() || !screenChanged();
      $('tokenHint').textContent = '';
      return;
    }
    fillEffort(reviewEffort, primary, initial && (initial.review_effort || ''));
    fillEffort(writerEffort, writer, initial && (initial.rewrite_effort || ''));
    if (!local) {
      fillLimit(reviewLimit, primary, initial && (initial.review_max_tokens || 0));
      fillLimit(writerLimit, writer, initial && (initial.rewrite_max_tokens || 0));
    }
    $('tokenHint').textContent = local
      ? '앱은 로컬 AI의 출력 토큰 수에 한도를 두지 않습니다. 한 번에 처리할 수 있는 문맥 크기는 모델과 Ollama 설정에 따라 달라집니다.'
      : '한도를 높이면 실제 사용량에 따라 비용과 대기 시간이 늘 수 있습니다.';
    if (local) {
      showGuides(primary, writer);
      return;
    }
    const missing = [primary, writer].filter(p => !modelInfo.configured_providers.includes(p.provider));
    const blocked = modelInfo.mode === 'real' && missing.length > 0;
    const warning = $('keyWarning');
    warning.hidden = !blocked;
    showGuides(primary, writer);
    const keys = [...new Set(missing.map(p => p.provider))];
    warning.textContent = blocked
      ? '선택한 모델을 쓰려면 위의 API 키 연결에서 ' + keys.join(', ') + ' 키를 확인해 주세요.'
      : '';
  }

  function previewSettings(initial) {
    showAppearance(pickedTheme(), pickedNav());
    $('fontPreview').dataset.font = fontSelect.value;
    previewModels(initial);
  }

  function savedChoice(key) {
    try { return JSON.parse(localStorage.getItem(key)); } catch { return null; }
  }

  function cloudChoice(saved) {
    const choice = defaultSelection();
    const ids = modelInfo.model_options.map(p => p.id);
    if (ids.includes(saved?.model)) choice.model = saved.model;
    if (ids.includes(saved?.rewrite_model)) choice.rewrite_model = saved.rewrite_model;
    const { primary, writer } = describeModels(choice);
    if (primary.id === saved?.model) {
      if (primary.effort_levels?.includes(saved.review_effort)) choice.review_effort = saved.review_effort;
      if (primary.token_limits?.includes(saved.review_max_tokens)) choice.review_max_tokens = saved.review_max_tokens;
    }
    if (saved && writer.id === (saved.rewrite_model || saved.model)) {
      if (writer.effort_levels?.includes(saved.rewrite_effort)) choice.rewrite_effort = saved.rewrite_effort;
      if (writer.token_limits?.includes(saved.rewrite_max_tokens)) choice.rewrite_max_tokens = saved.rewrite_max_tokens;
    }
    return choice;
  }

  function localChoice(saved) {
    // 이전 버전에서 고른 출력 한도는 복원하지 않는다.
    return {
      model: isLocal(saved?.model) ? saved.model : localOptions[0]?.id || '',
      rewrite_model: isLocal(saved?.rewrite_model) ? saved.rewrite_model : '',
      review_effort: saved?.review_effort || '', rewrite_effort: saved?.rewrite_effort || '',
    };
  }

  function localFields(choice) {
    const options = localOptions.slice();
    for (const id of [choice.model, choice.rewrite_model]) {
      if (id && !options.some(p => p.id === id)) options.push(profileFor(id));
    }
    if (!options.length) reviewSelect.add(new Option(localLoading ? '모델 확인 중…' : '사용 가능한 모델 없음', ''));
    for (const p of options) {
      const label = p.name + (p.unavailable ? ' · 연결 안 됨' : p.vision ? ' · 이미지 지원' : '');
      for (const field of [reviewSelect, writerSelect]) field.add(new Option(label, p.id));
    }
  }

  const keyRows = [...$('keyStatus').querySelectorAll('.api-key-row')].map(row => ({
    unlink: row.querySelector('.unlink'), provider: row.dataset.provider, input: row.querySelector('input'), button: row.querySelector('button'),
    badge: row.querySelector('.key-badge'), result: row.querySelector('.key-result'),
  }));
  let verifyingKey = false;
  const localSettings = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname);
  if (!localSettings) {
    for (const row of keyRows) {
      row.input.disabled = row.button.disabled = true;
      row.input.title = row.button.title = '키를 입력하려면 앱이 실행 중인 PC에서 127.0.0.1 또는 localhost로 접속해 주세요.';
    }
  }

  function renderKeyRow(row) {
    const ready = modelInfo.configured_providers.includes(row.provider);
    row.unlink.hidden = !ready;
    const state = row.result.dataset.state;
    row.input.placeholder = ready ? '교체할 때만 새 키 입력' : 'API 키 입력';
    row.button.textContent = state === 'pending' ? '확인 중…' : ready && !row.input.value ? '재확인' : '확인';
    row.button.setAttribute('aria-label', row.provider + ' 연결 ' + row.button.textContent);
    row.badge.classList.toggle('configured', ready);
    row.badge.dataset.state = state || '';
    row.badge.textContent = state === 'success' ? '연결 확인됨' : ready ? '키 등록됨' : '키 미등록';
  }

  function keyNotice(row, state, detail) {
    const titles = { pending: '연결 확인 중…', failure: '연결 실패', success: '연결 성공', needed: '확인 필요', removed: '연결 해제' };
    row.result.dataset.state = state;
    row.result.replaceChildren();
    if (state) {
      row.result.append(el('b', '', row.provider + ' ' + titles[state]), detail);
      row.result.scrollIntoView({ block: 'nearest' });
    }
    renderKeyRow(row);
  }

  function clearKeys() {
    for (const row of keyRows) {
      row.input.value = '';
      keyNotice(row, '', '');
    }
  }

  function lockKeys(busy) {
    verifyingKey = busy;
    for (const row of keyRows) row.unlink.disabled = row.input.disabled = row.button.disabled = busy;
    for (const control of [executionMode, $('settingsCancel'), $('settingsClose'), $('resetModel')]) {
      control.disabled = busy;
    }
    if (busy) $('saveModel').disabled = true;
    else previewModels();
  }

  async function checkKey(row, disconnect = false) {
    if (verifyingKey || !localSettings || formMode !== 'cloud') return;
    const { provider, input } = row;
    const existing = modelInfo.configured_providers.includes(provider);
    const value = disconnect ? "" : input.value.trim();
    if (!disconnect && !value && (!existing || input.value)) {
      input.value = '';
      input.focus();
      return keyNotice(row, 'needed', '확인할 API 키를 입력해 주세요.');
    }
    lockKeys(true);
    keyNotice(row, 'pending', '모델 목록을 조회하고 있습니다.');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 25000);
    try {
      // 일반 점검 요청과 분리한다. 키는 이 요청의 본문에만 넣고 모델 설정에는 넣지 않는다.
      const response = await fetch('/api/keys/check', {
        method: 'POST', cache: 'no-store', redirect: 'error', signal: controller.signal,
        headers: { 'Content-Type': 'application/json', 'X-Key-Check': '1', 'X-Barun-Tab': tabId },
        body: JSON.stringify({ provider, api_key: value || null, disconnect }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok || data?.connected !== (!disconnect) || data.provider !== provider
          || !Array.isArray(data.configured_providers) || data.configured_providers.includes(provider) === disconnect) {
        const detail = typeof data?.detail === 'string' ? data.detail
          : '앱 서버에서 연결 확인 결과를 받지 못했습니다. (HTTP ' + response.status + ')';
        return keyNotice(row, 'failure', detail + (existing && value && data?.detail ? ' 기존 키는 그대로 유지됩니다.' : ''));
      }
      const choice = pickedModels();
      modelInfo.configured_providers = data.configured_providers;
      modelInfo.mode = data.mode;
      modelInfo.text_model = data.text_model;
      showFields('cloud', choice);
      displaySelection();
      if (disconnect) return keyNotice(row, 'removed', '이 탭에서 키를 삭제했습니다.');
      const applied = value ? '이 탭에서만 키를 사용합니다.' : '등록된 키로 모델 목록을 확인했습니다.';
      keyNotice(row, 'success', applied + (data.mode === 'mock' ? ' 서버가 모의 실행으로 고정돼 있습니다.' : ''));
    } catch (err) {
      keyNotice(row, 'failure', err.name === 'AbortError'
        ? '앱 서버의 응답 시간이 초과됐습니다. 잠시 후 다시 확인해 주세요.'
        : '앱 서버에 연결할 수 없습니다. 서버가 실행 중인지 확인해 주세요.');
    } finally {
      clearTimeout(timeout);
      input.value = '';
      renderKeyRow(row);
      lockKeys(false);
    }
  }

  for (const row of keyRows) {
    row.unlink.addEventListener('click', () => checkKey(row, true));
    row.button.addEventListener('click', () => checkKey(row));
    row.input.addEventListener('input', () => keyNotice(row, '', ''));
    row.input.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        checkKey(row);
      }
    });
  }
  window.addEventListener('pagehide', () => {
    for (const {provider} of keyRows) {
      if (!modelInfo?.configured_providers?.includes(provider)) continue;
      fetch('/api/keys/check', {
        method: 'POST', redirect: 'error', cache: 'no-store', keepalive: true,
        headers: {'Content-Type':'application/json', 'X-Key-Check':'1', 'X-Barun-Tab':tabId},
        body: JSON.stringify({provider, api_key:null, disconnect:true}),
      }).catch(() => {});
    }
  });
  async function refreshKeys() {
    if (!modelInfo || verifyingKey || document.hidden) return;
    try {
      const state = await api('/api/health');
      if (verifyingKey) return;
      modelInfo.configured_providers = state.configured_providers;
      modelInfo.mode = state.mode;
      keyRows.forEach(row => keyNotice(row, '', ''));
      if (settingsDialog.open && formMode === 'cloud') previewModels();
      displaySelection();
    } catch { /* normal requests surface connection errors */ }
  }
  settingsDialog.addEventListener('toggle', () => { if (settingsDialog.open) refreshKeys(); });
  window.addEventListener('pageshow', e => { if (e.persisted) refreshKeys(); });
  settingsDialog.addEventListener('cancel', event => {
    if (verifyingKey) event.preventDefault();
  });

  function cloudFields(health) {
    for (const row of keyRows) {
      const { provider } = row;
      renderKeyRow(row);
      const ready = health.configured_providers.includes(provider);
      const label = provider === 'Anthropic' ? 'Anthropic · Claude' : 'OpenAI · GPT';
      for (const select of [reviewSelect, writerSelect]) {
        const group = el('optgroup');
        group.label = label + (ready || health.mode === 'mock' ? '' : ' (키 필요)');
        for (const model of health.model_options.filter(p => p.provider === provider)) {
          group.append(new Option(model.name, model.id));
        }
        select.append(group);
      }
    }
  }

  function showFields(mode, choice) {
    formMode = executionMode.value = mode;
    const local = mode === 'local';
    $('executionPanel').dataset.mode = mode;
    if (mode !== 'cloud') clearKeys();
    $('localControls').hidden = !local;
    for (const group of document.querySelectorAll('#aiFields .cloud-limit')) group.hidden = mode !== 'cloud';
    if (mode !== 'cloud') {
      for (const field of [reviewLimit, writerLimit]) {
        field.disabled = true;
        field.dataset.model = '';
        field.replaceChildren();
      }
    }
    $('aiFields').hidden = mode === 'builtin';
    $('builtinPanel').hidden = mode !== 'builtin';
    if (mode === 'builtin') {
      previewSettings(choice);
      return;
    }
    $('modelDemo').hidden = local || modelInfo.mode === 'real';
    $('keyStatus').hidden = local;
    reviewSelect.replaceChildren();
    writerSelect.replaceChildren(new Option('점검 모델과 동일', ''));
    if (local) localFields(choice);
    else cloudFields(modelInfo);
    reviewSelect.value = choice.model;
    writerSelect.value = choice.rewrite_model;
    previewSettings(choice);
  }

  async function refreshLocal(choice) {
    if (localLoading) return;
    localLoading = true;
    localError = '';
    if (formMode === 'local') {
      modelDrafts.local = choice;
      showFields('local', choice);
    }
    try {
      const options = await api('/api/local-models');
      localOptions = options.filter(p => isLocal(p.id) && p.provider === 'Ollama');
      if (!localOptions.length) localError = 'Ollama에 설치된 대화용 모델이 없습니다. 모델을 설치하고 새로고침해 주세요.';
    } catch (err) {
      localOptions = [];
      localError = err.message;
    } finally {
      localLoading = false;
      $('refreshLocal').disabled = false;
    }
    if (formMode === 'local') showFields('local', localChoice(modelDrafts.local));
    if (versionOf(selected) === 'local') displaySelection();
  }

  function setModelForm(choice, font, theme, nav = activeNav) {
    theme.checked = true;
    nav.checked = true;
    fontSelect.value = font.value;
    modelDrafts = { [versionOf(choice)]: choice };
    showFields(versionOf(choice), choice);
    if (formMode === 'local' && !localOptions.length && !localError) refreshLocal(choice);
  }

  function notifyModel(message) {
    const toast = $('modelToast');
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
  }

  function displaySelection() {
    const builtin = usingBuiltin();
    root.toggleAttribute('data-builtin', builtin);
    $('builtinNotice').hidden = $('builtinChat').hidden = !builtin;
    if (!$('tab-chat').hidden) renderChat();
    else syncChatControls();
    $('factsZone').hidden = builtin;
    categorySelect.options[0].textContent = builtin ? '일반 상품·서비스 (기본값)' : '자동 판별';
    syncAskBot();
    if (!R && !checkBtn.disabled) {
      builtinRun = builtin;
      setStep(-1);
    }
    if (builtin) {
      $('activeModel').textContent = 'No AI';
      $('modeBadge').hidden = true;
      $('settingsBtn').title = 'No AI · 테마 ' + themeName(activeTheme) + ' · 글꼴 ' + activeFont.text;
      $('privacyNote').textContent = 'No AI는 외부 API와 로컬 AI를 호출하지 않습니다.';
      fillMeta($('siteMeta'), { mode: 'builtin' });
      return;
    }
    const { primary, writer } = describeModels(selected);
    const short = p => p.provider === 'Anthropic' ? (p.name.split(' ')[1] || p.name)
      : p.name.replace(/^GPT-6(?:\.\d+)?\s+/, '').replace(/^GPT-/, '');
    const local = versionOf(selected) === 'local';
    const names = primary.id === writer.id ? short(primary) : short(primary) + ' / ' + short(writer);
    $('activeModel').textContent = (local ? '로컬 · ' : '') + names;
    const badge = $('modeBadge');
    badge.textContent = local ? '로컬 연결 확인 필요' : '가짜 응답 모드 (AI 호출 없음)';
    badge.hidden = local ? localLoading || !(primary.unavailable || writer.unavailable) : modelInfo.mode === 'real';
    $('privacyNote').textContent = local
      ? '로컬 AI 실행 중에는 입력과 자료 검색을 앱 서버가 실행되는 PC에서 처리합니다.'
      : modelInfo.mode === 'mock' ? '모의 실행 중에는 예시 응답을 사용합니다.'
        : '선택한 모델과 검색 설정에 따라 입력이 OpenAI 또는 Anthropic에 전송됩니다.';
    $('settingsBtn').title = '테마 ' + themeName(activeTheme) + ' · 글꼴 ' + activeFont.text
      + ' · 점검 ' + primary.name + effortSuffix(primary, selected.review_effort) + limitSuffix(selected.review_max_tokens)
      + ' · 카피 ' + writer.name + effortSuffix(writer, selected.rewrite_effort) + limitSuffix(selected.rewrite_max_tokens);
    fillMeta($('siteMeta'), local ? { ...modelInfo, mode: 'local' } : modelInfo, primary, writer);
  }

  function defaultSelection() {
    return { model: modelInfo.default_model, rewrite_model: '', review_effort: '', rewrite_effort: '' };
  }

  function initModelSettings(health) {
    modelInfo = health;
    const saved = savedChoice(MODEL_KEY);
    const mode = versionOf(saved);
    selected = mode === 'builtin' ? builtinChoice() : mode === 'local' ? localChoice(saved) : cloudChoice(saved);
    if (saved && mode !== 'builtin' && differentModels(selected, saved)) {
      if (mode === 'cloud') notifyModel('사용할 수 없는 모델, 추론 수준 또는 출력 한도만 기본값으로 복원했습니다.');
      try { localStorage.setItem(MODEL_KEY, JSON.stringify(selected)); } catch { /* 현재 화면만 적용 */ }
    }
    setModelForm(selected, activeFont, activeTheme);
    displaySelection();
  }

  function resultCaption(meta) {
    if (meta.mode === 'builtin') return 'No AI · 규칙 점검';
    const { primary, writer } = describeModels({
      model: meta.selected_model || meta.text_model, rewrite_model: meta.rewrite_model,
    });
    const check = (meta.prompt_profile || meta.text_model) + effortSuffix(primary, meta.review_effort)
      + limitSuffix(meta.review_max_tokens);
    const copy = meta.rewrite_profile ? ' · 카피 ' + meta.rewrite_profile + effortSuffix(writer, meta.rewrite_effort)
      + limitSuffix(meta.rewrite_max_tokens) : '';
    const prefix = meta.mode === 'local' ? '로컬 · ' : meta.mode === 'mock' ? '가짜 응답 · ' : '';
    return prefix + '점검 ' + check + copy + ' · ' + resultInstructions(meta);
  }

  function showResultModel(result) {
    $('resultModel').textContent = resultCaption(result.meta);
    $('resultModel').hidden = false;
  }

  async function openSettings(field) {
    if (!modelInfo) await healthReady;
    if (!modelInfo) await loadHealth();
    if (!modelInfo) return notifyModel('모델 목록을 불러오지 못했습니다. 서버 연결을 확인해 주세요.');
    draftGuides = copyGuides(activeGuides);
    setModelForm(selected, activeFont, activeTheme);
    settingsDialog.showModal();
    if (field && !usingBuiltin() && !field.disabled) {
      field.scrollIntoView({ block: 'center' });
      field.focus({ preventScroll: true });
    } else {
      settingsDialog.querySelector('.model-body').scrollTop = 0;
      activeTheme.focus({ preventScroll: true });
    }
  }

  $('settingsBtn').addEventListener('click', () => openSettings());
  $('refreshLocal').addEventListener('click', () => refreshLocal(pickedModels()));
  $('modelForm').addEventListener('change', event => {
    if (event.target === executionMode) {
      if (!(formMode === 'local' && (localLoading || !reviewSelect.value))) modelDrafts[formMode] = pickedModels();
      const mode = executionMode.value;
      const stored = modelDrafts[mode] || savedChoice(MODEL_KEY + '.' + mode);
      const choice = mode === 'builtin' ? builtinChoice() : mode === 'local' ? localChoice(stored) : cloudChoice(stored);
      modelDrafts[mode] = choice;
      showFields(mode, choice);
      if (mode === 'local') refreshLocal(choice);
      $('executionPanel').scrollIntoView({ block: 'start' });
      return;
    }
    previewSettings();
    // 작은 화면에서도 새로 고른 모델의 추론 수준과 한도를 함께 보여 준다.
    if (event.target === reviewSelect || event.target === writerSelect) {
      const primary = event.target === reviewSelect;
      const last = formMode === 'local' ? (primary ? reviewEffort : writerEffort) : (primary ? reviewLimit : writerLimit);
      last.scrollIntoView({ block: 'nearest' });
    }
  });
  $('settingsClose').addEventListener('click', () => settingsDialog.close());
  $('settingsCancel').addEventListener('click', () => settingsDialog.close());
  settingsDialog.addEventListener('close', () => {
    clearKeys();
    activeTheme.checked = true;
    activeNav.checked = true;
    showAppearance(activeTheme, activeNav);
  });
  $('resetModel').addEventListener('click', () => {
    clearKeys();
    setModelForm(defaultSelection(), defaultFont, defaultTheme, defaultNav);
    settingsDialog.querySelector('.model-body').scrollTop = 0;
  });
  $('modelForm').addEventListener('submit', async event => {
    event.preventDefault();
    if ($('saveModel').disabled || verifyingKey) return;
    const unconfirmed = formMode === 'cloud' && keyRows.find(row => row.input.value);
    if (unconfirmed) {
      unconfirmed.input.focus();
      return keyNotice(unconfirmed, 'needed', '입력한 키 옆의 확인을 누르거나 키를 지워 주세요.');
    }
    const fontChanged = activeFont.value !== fontSelect.value;
    const themeChanged = pickedTheme() !== activeTheme;
    const navChanged = pickedNav() !== activeNav;
    const edited = guidesChanged();
    const appearanceOnly = screenChanged() && !modelsChanged() && !edited;
    if (edited) activeGuides = copyGuides(draftGuides);
    activeTheme = pickedTheme();
    activeNav = pickedNav();
    showAppearance(activeTheme, activeNav);
    activeFont = fontSelect.selectedOptions[0];
    root.dataset.font = activeFont.value;
    const previous = selected;
    selected = pickedModels();
    let saved = true;
    try {
      if (edited) await window.barunInstructions.save(activeGuides);
      if (fontChanged) localStorage.setItem(FONT_KEY, activeFont.value);
      if (navChanged || localStorage.getItem(NAV_KEY) === null) localStorage.setItem(NAV_KEY, activeNav.value);
      if (themeChanged) localStorage.setItem(THEME_KEY, activeTheme.value);
      if (!appearanceOnly) {
        localStorage.setItem(MODEL_KEY, JSON.stringify(selected));
        if (versionOf(previous) !== versionOf(selected)) {
          localStorage.setItem(MODEL_KEY + '.' + versionOf(previous), JSON.stringify(previous));
        }
      }
    } catch (err) { saved = false; }
    displaySelection();
    settingsDialog.close();
    const lead = saved ? (edited ? '지침을 저장했습니다.' : '설정을 저장했습니다.')
      : '저장할 수 없어 이 화면에서만 변경합니다.';
    if (appearanceOnly) {
      const changes = [themeChanged && themeName(activeTheme) + ' 테마', navChanged && navName(activeNav),
        fontChanged && activeFont.text];
      resizeDrafts();
      return notifyModel(lead + ' ' + changes.filter(Boolean).join(' · '));
    }
    if (usingBuiltin()) return notifyModel(lead + ' No AI로 점검하고 저장된 예문을 보여 드립니다.');
    const { primary, writer } = describeModels(selected);
    const names = primary === writer ? primary.name : primary.name + ' 점검 · ' + writer.name + ' 카피';
    const message = instructionLabel(primary, writer)
      + (formMode === 'local' ? ' · 로컬 AI 적용' : modelInfo.mode === 'mock' ? ' (모의 실행)' : ' 적용');
    notifyModel(lead + ' ' + names + ' · ' + message);
  });

  // ------------------------------------------------------------ 시작 정보

  async function loadHealth() {
    try {
      const health = await api('/api/health');
      limits.maxChars = health.max_text_chars;
      limits.maxBatch = health.max_batch_items;
      limits.maxFacts = health.max_facts_chars || limits.maxFacts;
      limits.maxQuestion = health.max_question_chars || limits.maxQuestion;
      document.querySelectorAll('[data-limit="question"]').forEach((node) => { node.textContent = limits.maxQuestion; });
      updateChatCount();
      // 어느 모델과 어느 점검 지시문으로 점검하는지는 첫 화면부터 맨 아래에 늘 보여 준다.
      await instructionsReady;
      initModelSettings(health);
      factsText.maxLength = limits.maxFacts;
      updateFactsCount();
      document.querySelectorAll('[data-limit="chars"]').forEach((node) => { node.textContent = limits.maxChars; });
      document.querySelectorAll('[data-limit="batch"]').forEach((node) => { node.textContent = limits.maxBatch; });
      updateCharCount();
      updateBatchCount();
    } catch (err) {
      showError($('checkError'), err.message);
    }
  }

  // ------------------------------------------------------------ 법령 자료
  // 조문은 서버가 국가법령정보센터 원문에서 옮겨 둔 것이다. 화면은 그대로 보여 주기만 한다.

  let LAWS = null;
  const ruleLaws = {};
  const categorySelect = $('categorySelect');

  const dotted = (iso) => iso.split('-').map(Number).join('. ') + '.';
  const isCommon = (provision) => provision.categories.includes('all');

  function categoryLabel(id) {
    const found = LAWS && LAWS.categories.find((category) => category.id === id);
    return found ? found.label : '일반 상품·서비스';
  }

  // 지금 조문을 고르는 기준이 되는 상품 종류: 직접 고른 값 → AI가 판별한 값 → 일반
  function currentCategory() {
    return categorySelect.value || (R && R.category) || 'general';
  }

  // 서버(app/laws.py의 pick)와 같은 규칙. 상품 종류에 맞는 조문만 고르고, 그 상품에만 적용되는 조문을 앞에 둔다.
  function pickLaws(ruleId, category) {
    if (!LAWS) return [];
    const list = (ruleLaws[ruleId] || [])
      .map((id) => LAWS.byId[id])
      .filter((provision) => provision && (isCommon(provision) || provision.categories.includes(category)));
    return list.filter((p) => !isCommon(p)).concat(list.filter(isCommon));
  }

  function lawItem(provision, showScope) {
    const law = LAWS.lawById[provision.law];
    const item = el('li', isCommon(provision) ? 'law' : 'law specific');
    const head = el('div', 'law-head');
    const link = el('a', null, `「${law.name}」 ${provision.cite}`);
    link.href = provision.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    head.append(link);
    if (showScope) {
      const scope = isCommon(provision) ? '모든 상품' : provision.categories.map(categoryLabel).join(' · ');
      head.append(el('span', 'scope', scope));
    }
    item.append(head, el('div', 'law-title', provision.title));
    if (provision.lead) item.append(el('p', 'law-lead', provision.lead));
    item.append(el('p', 'law-text', provision.text));
    item.append(el('div', 'law-meta',
      `${law.kind} · 시행 ${dotted(law.effective)} · ${law.promulgation}${provision.partial ? ' · 조문의 일부만 옮김' : ''}`));
    return item;
  }

  // 지적 카드에 넣는 "해당할 수 있는 법령" 묶음
  function lawBlock(ruleId) {
    return lawsBox(pickLaws(ruleId, currentCategory()));
  }

  // 조문 목록을 접었다 펴는 묶음으로 만든다. 지적 카드와 챗봇의 답이 함께 쓴다.
  function lawsBox(picked) {
    const box = el('details', 'laws');
    const summary = el('summary');
    if (picked.length === 0) {
      summary.append('해당할 수 있는 법령: 연결된 조문이 없습니다.');
      box.append(summary);
      return box;
    }
    const names = picked.slice(0, 2).map((provision) => provision.id).join(', ');
    summary.append(el('b', null, '해당할 수 있는 법령 '), `${names}${picked.length > 2 ? ` 외 ${picked.length - 2}건` : ''}`,
      el('span', 'more', '조문 보기'));
    const list = el('ul', 'law-list');
    picked.forEach((provision) => list.append(lawItem(provision, false)));
    box.append(summary, list, el('p', 'hint',
      `국가법령정보센터 현행 조문(확인일 ${dotted(LAWS.checked_on)}) · 실제 위반 여부는 담당 기관이 판단합니다.`));
    return box;
  }

  // 상품 종류를 바꾸면 AI를 다시 부르지 않고 카드의 조문만 다시 고른다.
  function syncCategory() {
    const note = $('categoryNote');
    showError($('categoryError'), R?.category_error || '');
    if (!R) {
      note.hidden = true;
      return;
    }
    note.hidden = false;
    note.textContent = categorySelect.value
      ? `'${categoryLabel(categorySelect.value)}'에 적용되는 조문을 보여 줍니다.`
      : R.meta.mode === 'builtin'
        ? 'No AI에서는 상품 종류를 직접 선택합니다. 선택하지 않으면 일반 상품·서비스로 점검합니다.'
      : R.category_source === '판별하지 못함'
        ? '상품 종류를 판별하지 못해 공통 법령만 붙였습니다. 상품 종류를 직접 골라 주세요.'
        : R.category_source === '품목 표'
          ? `고시에 품목으로 적힌 상품이어서 '${R.category_label}'(으)로 정했습니다(${R.category_basis}). 다르면 직접 골라 주세요.`
          : `문구를 보고 '${R.category_label}'(으)로 판별했습니다(읽어 낸 상품: ${R.product_name}). 다르면 직접 골라 주세요.`;
    cards.querySelectorAll('.card').forEach((card) => {
      const old = card.querySelector('.laws');
      const finding = R.findings[Number(card.dataset.n) - 1];
      if (!old || !finding) return;
      const fresh = lawBlock(finding.rule_id);
      fresh.open = old.open;
      old.replaceWith(fresh);
    });
  }

  function renderLawsBox() {
    const box = $('lawsBox');
    box.replaceChildren();
    if (!LAWS) return;
    const wrap = el('details', 'laws-table');
    wrap.append(el('summary', null,
      `연결한 법령 ${LAWS.laws.length}개 · 조문 ${LAWS.provisions.length}개 (확인일 ${dotted(LAWS.checked_on)}, ${LAWS.source.name})`));
    const table = el('table');
    const head = el('tr');
    ['법령', '종류', '시행일', '소관', '옮긴 조문'].forEach((label) => head.append(el('th', null, label)));
    const thead = el('thead');
    thead.append(head);
    const tbody = el('tbody');
    LAWS.laws.forEach((law) => {
      const row = el('tr');
      const name = el('td');
      const link = el('a', null, law.name);
      link.href = law.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      name.append(link);
      const count = LAWS.provisions.filter((provision) => provision.law === law.id).length;
      row.append(name, el('td', null, law.kind), el('td', null, dotted(law.effective)),
        el('td', null, law.agency), el('td', null, `${count}개`));
      tbody.append(row);
    });
    table.append(thead, tbody);
    wrap.append(table, el('h4', null, '점검 기준에 넣지 않은 법령'));
    const skipped = el('ul', 'skipped');
    LAWS.not_covered.forEach((item) => {
      const line = el('li');
      line.append(el('b', null, item.name), ` — ${item.why}`);
      skipped.append(line);
    });
    wrap.append(skipped);
    box.append(wrap);
  }

  async function loadLaws() {
    try {
      const data = await api('/api/laws');
      data.byId = {};
      data.provisions.forEach((provision) => { data.byId[provision.id] = provision; });
      data.lawById = {};
      data.laws.forEach((law) => { data.lawById[law.id] = law; });
      LAWS = data;
      data.categories.forEach((category) => {
        const option = el('option', null, category.label);
        option.value = category.id;
        option.title = category.hint;
        categorySelect.append(option);
      });
      renderLawsBox();
    } catch (err) {
      showError($('checkError'), `법령 자료를 불러오지 못했습니다. ${err.message}`);
    }
  }

  // request: 미리 보내 둔 /api/guidelines 요청. 법령 자료를 기다리는 동안 함께 받아 둔다.
  async function loadRules(request) {
    const list = $('rulesList');
    try {
      const rules = await request;
      list.replaceChildren();
      let group = null;
      let currentType = null;
      rules.forEach((rule) => {
        if (rule.type_code !== currentType) {
          currentType = rule.type_code;
          group = el('div', 'rule-group');
          group.append(el('h3', null, `${rule.type_code}. ${rule.type_label}`));
          list.append(group);
        }
        const card = el('div', 'rule-card');
        card.id = `rule-${rule.rule_id}`;
        const title = el('h4');
        title.append(el('span', 'rule-id', rule.rule_id), document.createTextNode(rule.title));
        const items = el('ul');
        rule.body.split('\n').forEach((line) => {
          const cleaned = line.replace(/^-\s*/, '').trim();
          if (cleaned) items.append(el('li', null, cleaned));
        });
        card.append(title, items);
        ruleLaws[rule.rule_id] = rule.laws;
        if (LAWS && rule.laws.length > 0) {
          const laws = el('details', 'laws');
          laws.append(el('summary', null, `관련 법령 ${rule.laws.length}개 조문`));
          const lawList = el('ul', 'law-list');
          rule.laws.forEach((id) => {
            if (LAWS.byId[id]) lawList.append(lawItem(LAWS.byId[id], true));
          });
          laws.append(lawList);
          card.append(laws);
        }
        group.append(card);
      });
    } catch (err) {
      list.replaceChildren(el('p', 'error', err.message));
    }
  }

  function openRule(ruleId) {
    showTab('rules');
    flash($(`rule-${ruleId}`));
  }

  // ------------------------------------------------------------ 문구 점검: 입력

  const copyText = $('copyText');
  const source = $('source');
  const scan = $('scan');
  const copy = $('copy');
  const rules = $('rules');
  const cards = $('cards');
  const asks = $('asks');
  const revised = $('revised');
  const checkBtn = $('checkBtn');

  // 입력칸 아래의 "쓴 글자 수 / 한도". 한도를 넘으면 빨갛게 보인다.
  function showCount(node, length, max) {
    node.textContent = `${length} / ${max}자`;
    node.classList.toggle('over', length > max);
  }

  function updateCharCount() {
    showCount($('charCount'), copyText.value.length, limits.maxChars);
  }

  // 'edit': 문구를 쓰는 칸을 보여 준다. 'view': 점검한 원문에 지적 표시를 얹어 보여 준다.
  function setMode(mode) {
    const view = mode === 'view';
    $('editBox').hidden = view;
    source.hidden = !view;
    $('exampleBtn').hidden = view;
    $('editBtn').hidden = !view;
    $('sourceTitle').textContent = view ? '원문' : '홍보 문구';
  }

  copyText.addEventListener('input', updateCharCount);
  copyText.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) runCheck();
  });

  $('exampleBtn').addEventListener('click', () => {
    copyText.value = EXAMPLES[exampleIndex % EXAMPLES.length];
    exampleIndex += 1;
    $('imageNote').hidden = true;
    updateCharCount();
  });

  $('editBtn').addEventListener('click', () => {
    setMode('edit');
    copyText.focus();
  });

  // ------------------------------------------------------------ 문구 점검: 처리 단계 표시
  //
  // 서버가 단계를 마칠 때마다 알려 주므로, 여기 표시는 실제 처리 순서와 같다.

  const STEP_NOTES = [
    '입력한 문구와 관련된 조항을 찾고 있어요.',
    '원문과 상품 정보를 점검 기준에 대조하고 있어요.',
    '검증을 마친 표현을 원문에 표시하고 있어요.',
  ];
  const BUILTIN_STEPS = ['내장 기준 확인', '규칙 점검', '결과 검증', '저장 예문 선택'];
  const BUILTIN_NOTES = ['내장 점검 기준을 확인하고 있어요.', '등록된 표현을 찾고 있어요.', STEP_NOTES[2], '저장된 예문을 고르고 있어요.'];
  let builtinRun = false;
  const PHASES = ['search', 'review', 'reveal', 'writing', 'done'];
  const checkTab = $('tab-check');
  const inspection = $('inspection');
  const phaseBadge = $('checkBadge');

  // 검색·지적·추천은 서버에서 받은 순서대로 표시한다. 숫자는 실제 입력과 응답에서만 읽는다.
  function setStep(current) {
    const idle = current < 0;
    const done = current === 4;
    const noCopy = done && !R.findings.length;
    const phase = PHASES[current] || 'idle';
    checkTab.dataset.phase = phase;
    $('stepBox').dataset.state = idle ? 'idle' : done ? 'done' : 'run';
    $('stepBox').classList.toggle('failed', done && Boolean(suggestNote));
    document.querySelectorAll('#steps li').forEach((item, i) => {
      const skipped = i === 3 && noCopy;
      const failed = done && i === 3 && Boolean(suggestNote);
      item.classList.toggle('done', current > i && !skipped && !failed);
      item.classList.toggle('failed', failed);
      item.classList.toggle('skipped', skipped);
      item.classList.toggle('active', current === i);
      if (current === i) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
      item.lastElementChild.textContent = skipped ? '추천 대상 없음'
        : failed ? '카피 작성 실패' : (builtinRun ? BUILTIN_STEPS : STEP_NAMES)[i];
    });
    $('stepFill').style.width = Math.max(0, current) * 25 + '%';
    const notes = builtinRun ? BUILTIN_NOTES : STEP_NOTES;
    $('stepNote').textContent = current === 3 && !builtinRun
      ? `카피 작성 중 · 응답은 한 번에 ${R?.meta.mode === 'local' ? 8 : 4}분까지 기다리며, 일시 오류는 최대 3회 재시도합니다.`
      : notes[current] || (idle ? '대기 중' : '');
    phaseBadge.hidden = idle;
    phaseBadge.classList.toggle('failed', done && Boolean(suggestNote));
    phaseBadge.textContent = (done && suggestNote) ? '카피 작성 실패' :
      ['기준 검색 중', builtinRun ? '규칙 점검 중' : 'AI 점검 중', '결과 표시 중',
        builtinRun ? '저장 예문 선택 중' : '추천 문구 작성 중', '점검 완료'][current] || '';
    inspection.hidden = idle || current > 2;
    if (!inspection.hidden) {
      $('inspectTitle').textContent = ['관련 기준을 찾고 있어요', '표현을 하나씩 살펴보고 있어요', '점검 결과를 표시하고 있어요'][current];
      const length = R ? R.text.length : copy.textContent.length;
      $('inspectInfo').textContent = current === 2
        ? `검토한 후보 ${R.reviewed.length}개 · 지적 ${R.findings.length}건`
        : current === 1
          ? `원문 ${length}자 · 검색된 기준 조항 ${rules.childElementCount}개`
          : `원문 ${length}자 · 기준 문서 검색`;
    }
  }
  const STEP_NAMES = Array.from($('steps').children, item => item.lastElementChild.textContent);

  // 광선의 하단이 원문을 통과할 때 해당 줄에 표시한다. 크기가 바뀌어도 원문 높이를 따른다.
  let scanLoop = null;
  function sweep(duration, iterations = 1) {
    scan.style.opacity = 1;
    scanLoop = scan.animate([
      { transform: 'translateY(-100%)' },
      { transform: 'translateY(0%)' },
    ], { duration, iterations, easing: 'linear' });
    return scanLoop;
  }

  function startScan() {
    stopScan();
    if (!reduced && scan.animate) {
      const duration = Math.max(1850, Math.min(5400, source.clientHeight * 4));
      sweep(duration, Infinity);
    }
  }

  function stopScan() {
    scanLoop?.cancel();
    scanLoop = null;
    scan.style.opacity = 0;
  }

  motionQuery.addEventListener('change', event => {
    reduced = event.matches;
    if (reduced) stopScan();
    else if (['search', 'review'].includes(checkTab.dataset.phase)) startScan();
  });

  async function revealMarks(id) {
    const marks = [...copy.querySelectorAll('.m')];
    stopScan();
    const height = source.clientHeight;
    if (!reduced && scan.animate && height && marks.length && !document.hidden) {
      const duration = 640;
      const pass = sweep(duration);
      marks.forEach(mark => {
        const delay = duration * Math.min(1, (mark.offsetTop + mark.offsetHeight / 2) / height);
        setTimeout(() => {
          if (id === runId && scanLoop === pass) mark.classList.add('on');
        }, delay);
      });
      // 모션 감소로 전환하거나 점검을 다시 시작해도 처리 결과를 잃지 않는다.
      try { await pass.finished; } catch (error) { if (error.name !== 'AbortError') throw error; }
      if (scanLoop === pass) stopScan();
    }
    if (id === runId) marks.forEach(mark => mark.classList.add('on'));
  }

  // ------------------------------------------------------------ 문구 점검: 상태
  //
  // 서버는 지적마다 "고쳐 쓸 자리"(묶음, groups)와 그 자리에 넣을 추천 문구를 준다.
  // 문구를 고치는 것은 판매자다. 화면은 묶음마다 판매자가 정한 것을 기억했다가 원문에 적용한다.

  let R = null;           // 서버가 준 점검 결과
  let decisions = {};     // 묶음 번호 → {type:'fixed', text} | {type:'removed'} | {type:'kept'}. 없으면 아직 정하지 않음
                          // 'x' + 순번 → {type:'removed'} : 홍보 문구가 아닌 문장을 빼기로 함
  let draftNotes = {};
  let drafts = {};        // 묶음 번호 → 입력칸에 쓰다 만 글
  let typeFilter = 'all'; // 유형 코드. 'all'이면 전체
  let runId = 0;          // 점검을 새로 시작할 때마다 1씩 늘린다. 늦게 끝난 이전 점검의 화면 갱신을 막는다
  let finalText = '';     // 지금 '고친 문구'에 보이는 글
  let justFixed = null;   // 방금 고친 묶음 번호(글자가 찍히는 효과를 줄 대상)
  let suggestNote = '';   // 추천 문구를 받지 못했을 때 카드에 보일 말

  const groupById = (id) => R.groups.find((group) => group.id === id);
  const pending = () => R !== null && !R.suggestions_ready;
  const quotesOf = (group) => group.findings.map((n) => R.findings[n - 1].quote);

  function counts() {
    let fixed = 0;
    let kept = 0;
    R.groups.forEach((group) => {
      const decision = decisions[group.id];
      if (!decision) return;
      if (decision.type === 'kept') kept += group.findings.length;
      else fixed += group.findings.length;
    });
    return { fixed, kept, left: R.findings.length - fixed - kept };
  }

  // 판매자가 써 넣은 글을 원문의 어느 자리에 넣을지 정한다.
  function typedEdit(group, text) {
    let end = group.end;
    let value = text;
    const rest = R.text.slice(end);
    if (/[.!?]$/.test(value)) {
      // 문장부호까지 써 넣었으면 원문의 문장부호와 겹치지 않게 원문 쪽을 지운다.
      const marks = rest.match(/^[.!?]+/);
      if (marks) end += marks[0].length;
    } else if (/,$/.test(value) && rest.startsWith(',')) {
      value = value.replace(/,+$/, '');
    }
    return { start: group.start, end, text: value };
  }

  function chosenEdits() {
    const edits = [];
    R.groups.forEach((group) => {
      const decision = decisions[group.id];
      if (!decision) return;
      if (decision.type === 'fixed') edits.push(typedEdit(group, decision.text));
      if (decision.type === 'removed' && group.removal) {
        edits.push({ start: group.removal.start, end: group.removal.end, text: '' });
      }
    });
    R.needs_check.forEach((item, index) => {
      if (item.edit && decisions[`x${index}`]) {
        edits.push({ start: item.edit.start, end: item.edit.end, text: '' });
      }
    });
    return edits.sort((a, b) => a.start - b.start || a.end - b.end);
  }

  // 서버(checker.py)의 tidy와 같은 규칙이다.
  function tidy(text) {
    return text
      .replace(/[ \t]+,/g, ',')
      .replace(/,[ \t]*(?=[.!?])/g, '')
      .replace(/(^|\n|[.!?][ \t]+)[,.!?]+[ \t]*/g, '$1')
      .replace(/[ \t]{2,}/g, ' ')
      .split('\n')
      .map((line) => line.trim())
      .join('\n')
      .trim();
  }

  // 서버(checker.py)의 apply_edits와 같은 방식이다.
  function compose() {
    let out = '';
    let cursor = 0;
    chosenEdits().forEach((edit) => {
      const start = Math.max(edit.start, cursor);
      const end = Math.max(edit.end, start);
      out += R.text.slice(cursor, start) + edit.text;
      cursor = end;
    });
    return tidy(out + R.text.slice(cursor));
  }

  // ------------------------------------------------------------ 문구 점검: 원문 표시

  function renderPlainSource(text) {
    copy.replaceChildren(document.createTextNode(text));
  }

  function renderSource() {
    const ranges = R.findings.map((finding, index) => ({ start: finding.start, end: finding.end, n: index + 1 }));
    R.needs_check.forEach((item, index) => {
      const start = R.text.indexOf(item.quote);
      if (start < 0) return;
      const end = start + item.quote.length;
      if (ranges.some((range) => start < range.end && range.start < end)) return;
      ranges.push({ start, end, x: index });
    });
    ranges.sort((a, b) => a.start - b.start);

    copy.replaceChildren();
    let cursor = 0;
    ranges.forEach((range) => {
      copy.append(R.text.slice(cursor, range.start));
      const mark = el('span', range.n ? 'm' : 'm ask', R.text.slice(range.start, range.end));
      if (range.n) {
        mark.dataset.n = range.n;
        mark.append(el('sup', null, String(range.n)));
      } else {
        mark.dataset.x = range.x;
      }
      copy.append(mark);
      cursor = range.end;
    });
    copy.append(R.text.slice(cursor));
  }

  function syncMarks() {
    copy.querySelectorAll('.m').forEach((mark) => {
      if (mark.dataset.x !== undefined) {
        mark.classList.toggle('gone', Boolean(decisions[`x${mark.dataset.x}`]));
        return;
      }
      const finding = R.findings[Number(mark.dataset.n) - 1];
      const decision = decisions[finding.group];
      mark.classList.toggle('fixed', Boolean(decision) && decision.type !== 'kept');
      mark.classList.toggle('kept', Boolean(decision) && decision.type === 'kept');
      mark.classList.toggle('dim', typeFilter !== 'all' && finding.type_code !== typeFilter);
    });
  }

  function setHot(number, on) {
    document.querySelectorAll(`.m[data-n="${number}"], .card[data-n="${number}"]`).forEach((node) => {
      node.classList.toggle('hot', on);
    });
  }

  function watchHover(container, selector) {
    container.addEventListener('mouseover', (event) => {
      const node = event.target.closest(selector);
      if (node) setHot(node.dataset.n, true);
    });
    container.addEventListener('mouseout', (event) => {
      const node = event.target.closest(selector);
      if (node) setHot(node.dataset.n, false);
    });
  }

  watchHover(copy, '.m[data-n]');
  watchHover(cards, '.card');

  copy.addEventListener('click', (event) => {
    const mark = event.target.closest('.m[data-n]');
    if (!mark) return;
    const card = cards.querySelector(`.card[data-n="${mark.dataset.n}"]`);
    if (card) openCard(card, true);
  });

  // ------------------------------------------------------------ 문구 점검: 검색된 조항, 요약

  function showRetrieved(list, id) {
    rules.replaceChildren();
    document.querySelector('.score-head').hidden = builtinRun;
    $('rulesEmpty').hidden = list.length > 0;
    if (!list.length) $('rulesEmpty').textContent = '일치하는 내장 기준이 없습니다.';
    for (const rule of list) {
      if (id !== runId) return;
      const row = el('li');
      row.dataset.id = rule.rule_id;
      row.title = `${rule.rule_id} ${rule.title} · 눌러서 기준 보기`;
      const track = el('div', 'track');
      const fill = el('div', 'fill');
      track.append(fill);
      row.append(el('span', 'id', rule.rule_id), el('span', 'title', rule.title), track,
        el('span', 'score', builtinRun ? '일치' : `${Math.round(Math.max(0, Math.min(1, rule.score)) * 100)}%`));
      track.hidden = builtinRun;
      row.addEventListener('click', () => openRule(rule.rule_id));
      row.style.setProperty('--stagger', Math.min(7, rules.childElementCount) * 54 + 'ms');
      rules.append(row);
      row.getBoundingClientRect();
      row.classList.add('on');
      fill.style.width = `${Math.max(0, Math.min(1, rule.score)) * 100}%`;
    }
  }

  function markUsedRules() {
    const used = new Set(R.findings.map((finding) => finding.rule_id));
    rules.querySelectorAll('li').forEach((row) => row.classList.toggle('used', used.has(row.dataset.id)));
  }

  function countUp(node, target) {
    if (reduced || target === 0) {
      node.textContent = target;
      return;
    }
    const started = performance.now();
    const id = runId;
    const tick = (now) => {
      if (id !== runId) return;
      const progress = Math.min(1, (now - started) / 700);
      node.textContent = Math.round(target * (1 - Math.pow(1 - progress, 3)));
      if (progress < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }

  function renderSummary() {
    countUp($('count'), R.findings.length);
    const bars = $('bars');
    bars.replaceChildren();
    const max = Math.max(1, ...R.by_type.map((type) => type.count));
    R.by_type.forEach((type) => {
      const row = el('div', 'bar-row');
      const track = el('div', 'track');
      const fill = el('div', 'fill');
      track.append(fill);
      row.append(el('span', null, type.type_label), track, el('span', null, `${type.count}건`));
      bars.append(row);
      row.getBoundingClientRect();
      fill.style.width = `${(type.count / max) * 100}%`;
    });
  }

  function renderProgress() {
    const node = $('progress');
    node.replaceChildren();
    if (R.findings.length === 0) return;
    const { fixed, kept, left } = counts();
    for (const [kind, label, value] of [
      ['fixed', '고침', fixed], ['kept', '그대로 둠', kept], ['left', '남음', left],
    ]) {
      const item = el('span', kind, label + ' ');
      item.append(el('b', null, String(value)));
      node.append(item);
    }
    if (!left) node.append(el('span', 'done', '모든 지적을 확인했습니다.'));
  }

  function renderFilters() {
    const filters = $('filters');
    filters.replaceChildren();
    if (R.by_type.length < 2) return;
    const add = (code, label) => {
      const node = button(`filter${typeFilter === code ? ' on' : ''}`, label, () => {
        typeFilter = code;
        filters.querySelectorAll('.filter').forEach((item) => item.classList.toggle('on', item === node));
        applyFilter();
      });
      filters.append(node);
    };
    add('all', '전체');
    R.by_type.forEach((type) => add(type.type_code, type.type_label));
  }

  function applyFilter() {
    cards.querySelectorAll('.card').forEach((card) => {
      card.classList.toggle('off', typeFilter !== 'all' && card.dataset.type !== typeFilter);
    });
    syncMarks();
  }

  // ------------------------------------------------------------ 문구 점검: 지적 카드

  function openCard(target, scroll) {
    cards.querySelectorAll('.card').forEach((card) => card.classList.toggle('open', card === target));
    if (scroll) target.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'nearest' });
  }

  function toggleCard(target) {
    if (target.classList.contains('open')) target.classList.remove('open');
    else openCard(target, false);
  }

  function grow(input) {
    input.style.height = 'auto';
    input.style.height = `${Math.max(40, input.scrollHeight + 2)}px`;
  }

  function kindClass(kind) {
    if (kind === '수치성') return 'kind slot';
    if (kind === '사실성') return 'kind fact';
    if (kind === '빈칸 채우기') return 'kind slot';
    if (kind === '상품 정보 반영') return 'kind fact';
    return 'kind';
  }

  // 추천 문구를 누르면 입력칸에 들어간다. 판매자가 다듬은 뒤 적용한다.
  function pick(groupId, text, box, note = '') {
    draftNotes[groupId] = note;
    drafts[groupId] = text;
    document.querySelectorAll(`.fix[data-g="${groupId}"] .fix-input`).forEach((input) => {
      input.value = text;
      grow(input);
    });
    document.querySelectorAll(`.fix[data-g="${groupId}"]`).forEach(syncSuggestionChoice);
    const input = box.querySelector('.fix-input');
    input.focus();
    pulse(input);
    const blank = text.match(/○+/);
    if (blank) input.setSelectionRange(blank.index, blank.index + blank[0].length);
    else input.setSelectionRange(text.length, text.length);
    saveSoon();
    setMessage(groupId, blank ? '○○ 자리를 실제 값으로 바꾼 뒤 적용을 누르세요.' : '');
  }

  function setMessage(groupId, message) {
    document.querySelectorAll(`.fix[data-g="${groupId}"] .fix-msg`).forEach((node) => {
      node.textContent = message;
    });
  }

  function applyTyped(groupId, input) {
    const group = groupById(groupId);
    const text = input.value.replace(/\s+/g, ' ').trim();
    if (!text) {
      setMessage(groupId, '바꿀 표현을 써 넣거나 추천 문구를 골라 주세요. 구절을 없애려면 "이 구절 빼기"를 누르세요.');
      input.focus();
      return;
    }
    if (text === group.before) {
      setMessage(groupId, '원문과 같습니다. 바꾸지 않으려면 "그대로 두기"를 누르세요.');
      input.focus();
      return;
    }
    const suggested = group.suggestions.find(item => item.text === text);
    decide(groupId, { type: 'fixed', text, note: suggested?.note || draftNotes[groupId] || '' });
  }

  function buildFix(groupId, number) {
    const group = groupById(groupId);
    const box = el('div', 'fix');
    box.dataset.g = groupId;

    const label = el('div', 'fix-label');
    label.append(el('span', 'fix-tag', '고칠 구절'), el('s', null, group.before));
    const others = group.findings.filter((n) => n !== number);
    if (others.length) label.append(el('span', 'hint', `지적 ${others.join(', ')}번과 한 구절이라 함께 고칩니다`));

    const row = el('div', 'fix-row');
    const input = el('textarea', 'fix-input');
    input.rows = 1;
    input.maxLength = 300;
    input.placeholder = '이 구절을 어떻게 바꿀지 직접 써 주세요';
    input.setAttribute('aria-label', `지적 ${number}번 구절 고쳐 쓰기`);
    input.addEventListener('input', () => {
      drafts[groupId] = input.value;
      if (!input.value.trim()) delete draftNotes[groupId];
      saveSoon();
      syncSuggestionChoice(box);
      grow(input);
    });
    input.addEventListener('keydown', (event) => {
      // 한글을 조합하는 중의 Enter는 글자를 확정하는 것이므로 넘긴다.
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
      event.preventDefault();
      applyTyped(groupId, input);
    });
    row.append(input, button('btn small apply', '적용', () => applyTyped(groupId, input)));

    const sugs = el('div', 'sugs');
    const swap = el('div', 'swap');
    const actions = el('div', 'fix-actions');
    actions.append(
      button('btn ghost small remove', '이 구절 빼기', () => decide(groupId, { type: 'removed' })),
      button('btn ghost small keep', '그대로 두기', () => decide(groupId, { type: 'kept' })),
      button('btn ghost small undo', '되돌리기', () => decide(groupId, null)),
      el('span', 'hint'),
    );
    box.append(label, swap, row, sugs, actions, el('div', 'fix-msg'));
    return box;
  }

  function syncSuggestionChoice(box) {
    const value = box.querySelector('.fix-input').value.trim();
    const chips = box.querySelectorAll('.sug');
    let current;
    chips.forEach(chip => {
      const chosen = chip.querySelector('.sug-copy').textContent === value;
      chip.setAttribute('aria-pressed', String(chosen));
      if (chosen) current = chip;
    });
    const sample = box.querySelector('.sug-preview');
    if (sample) sample.textContent = (current || chips[0]).querySelector('.sug-copy').textContent;
  }

  function fillSuggestions(box, group) {
    const sugs = box.querySelector('.sugs');
    sugs.replaceChildren();
    if (pending()) {
      sugs.append(el('span', 'waiting', '추천 문구를 만드는 중'));
      return;
    }
    const saved = group.suggestions.filter(item => item.basic);
    const allSaved = saved.length > 0 && saved.length === group.suggestions.length;
    const mixed = saved.length > 0 && !allSaved;
    const rejected = R.rejected_fixes.filter(item => group.findings.includes(item.finding));
    if (allSaved && R.meta.mode !== 'builtin' && !suggestNote) {
      const reason = rejected.find(item => item.kind !== '수치성')?.why;
      sugs.append(el('div', 'copy-reason', reason || '창의성과 사실성에 사용할 AI 문구가 없어 저장된 예문을 골랐습니다.'));
    }
    const label = R.meta.mode === 'builtin' ? 'No AI · 저장된 예문'
      : allSaved ? '저장된 예문 · 상품 정보 미반영' : '추천 문구';
    sugs.append(el('span', 'sug-label', label));
    group.suggestions.forEach((suggestion, index) => {
      const chip = el('button', 'sug');
      chip.type = 'button';
      chip.style.animationDelay = `${index * 60}ms`;
      chip.title = '누르면 입력칸에 들어갑니다. 다듬은 뒤 적용하세요.';
      const kind = el('span', kindClass(suggestion.kind), suggestion.kind);
      if (mixed) {
        const source = suggestion.basic ? '저장 예문' : R.meta.mode === 'mock' ? '모의' : 'AI';
        const tag = el('span', 'sug-type');
        tag.append(kind, el('small', 'sug-source', source));
        chip.append(tag);
      } else {
        chip.append(kind);
      }
      chip.append(el('span', 'sug-copy', suggestion.text));
      chip.addEventListener('click', () => pick(group.id, suggestion.text, box, suggestion.note));
      sugs.append(chip);
    });
    if (group.suggestions.length) {
      const sample = el('p', 'sug-preview');
      sample.setAttribute('aria-live', 'polite');
      sugs.append(sample);
    }
    if (mixed) {
      const kinds = saved.map(item => item.kind).join('·');
      const why = rejected.find(item => saved.some(option => option.kind === item.kind))?.why;
      const message = why ? kinds + ' 문구가 검사를 통과하지 못해 저장 예문으로 채웠습니다. (' + why + ')'
        : kinds + ' 문구가 빠져 저장 예문으로 채웠습니다.';
      sugs.append(el('span', 'hint sug-info', message + ' 저장 예문은 상품 정보와 수치를 반영하지 않습니다.'));
    }
    const sources = group.suggestions.filter(item => item.basis);
    if (sources.length) {
      const details = el('details', 'ad-notes');
      details.append(el('summary', null, '문구별 근거 보기'));
      sources.forEach(item => {
        const line = el('p');
        line.append(el('b', null, item.kind + ' · '), item.basis);
        details.append(line);
      });
      sugs.append(details);
    }
    const notes = new Set(group.suggestions.map(item => item.note).filter(Boolean));
    notes.forEach(note => sugs.append(el('div', 'ad-condition', '적용 조건 · ' + note)));
    if (!allSaved && R.meta.rewrite_model && !group.suggestions.some(item => item.kind === '수치성')) {
      const sale = group.findings.some(n => R.findings[n - 1].rule_id === 'E-2');
      const why = rejected.find(item => item.kind === '수치성')?.why;
      const hint = sale ? '할인율을 쓰려면 상품 정보에 적용 대상과 할인율, 한도 등 실제 조건을 적어 주세요.'
        : '숫자를 강조하려면 상품 정보에 관련 수치와 적용 조건을 함께 적어 주세요.';
      sugs.append(el('span', 'hint', why ? '수치성 문구를 제외했습니다. (' + why + ')' : hint));
    }
  }

  function syncFix(box) {
    const group = groupById(Number(box.dataset.g));
    const decision = decisions[group.id];
    const waiting = pending();
    const input = box.querySelector('.fix-input');
    const swap = box.querySelector('.swap');
    const note = box.querySelector('.fix-actions .hint');

    if (document.activeElement !== input) {
      input.value = drafts[group.id] ?? (decision?.type === 'fixed' ? decision.text : '');
    }
    input.disabled = waiting;
    grow(input);
    box.querySelector('.apply').disabled = waiting;
    box.querySelector('.apply').textContent = decision && decision.type === 'fixed' ? '다시 적용' : '적용';
    box.querySelector('.keep').hidden = Boolean(decision);
    box.querySelector('.keep').disabled = waiting;
    box.querySelector('.remove').hidden = Boolean(decision) || !group.removal;
    box.querySelector('.remove').disabled = waiting;
    box.querySelector('.undo').hidden = !decision;
    box.querySelectorAll('.sug').forEach((chip) => { chip.disabled = waiting; });
    syncSuggestionChoice(box);

    swap.hidden = !decision;
    swap.className = `swap${decision && decision.type === 'kept' ? ' kept' : ''}`;
    swap.replaceChildren();
    note.textContent = '';
    let message = '';
    if (decision && decision.type === 'fixed') {
      swap.append(el('s', null, group.before), ' → ', el('b', null, decision.text));
      if (decision.text.includes('○')) {
        message = '○○ 자리가 남아 있습니다. 실제 값으로 채운 뒤 다시 적용하세요.';
      } else {
        const left = quotesOf(group).filter((quote) => decision.text.includes(quote));
        if (left.length) {
          message = `지적된 표현 "${left[0]}"이(가) 그대로 들어 있습니다. 근거(출처·기간·조건)를 함께 적었는지 확인하세요.`;
        }
      }
    } else if (decision && decision.type === 'removed') {
      swap.append(el('s', null, group.before), ' → ', el('b', null, '삭제'));
    } else if (decision && decision.type === 'kept') {
      swap.append(el('b', null, '그대로 둠'), ` · "${group.before}"`);
      note.textContent = '근거 자료가 있을 때만 그대로 두세요.';
    }
    box.querySelector('.fix-msg').textContent = message;
  }

  function syncCards() {
    cards.querySelectorAll('.card').forEach((card) => {
      const finding = R.findings[Number(card.dataset.n) - 1];
      const decision = decisions[finding.group];
      card.dataset.g = finding.group;
      card.classList.toggle('fixed', Boolean(decision) && decision.type !== 'kept');
      card.classList.toggle('kept', Boolean(decision) && decision.type === 'kept');
      const state = card.querySelector('.state');
      state.textContent = !decision ? '' : { fixed: '고침', removed: '뺌', kept: '그대로 둠' }[decision.type];
      syncFix(card.querySelector('.fix'));
    });
  }

  function buildCard(finding, number) {
    const card = el('div', 'card');
    card.dataset.n = number;
    card.dataset.g = finding.group;
    card.dataset.type = finding.type_code;

    const head = el('button', 'card-head');
    head.type = 'button';
    head.append(el('span', 'num', String(number)), el('span', 'quote', `"${finding.quote}"`),
      el('span', 'chip', finding.type_label), el('span', 'state'), el('span', 'chev', '▾'));
    head.addEventListener('click', () => toggleCard(card));

    const pad = el('div', 'card-pad');
    const ruleLine = el('div', 'rule-line');
    ruleLine.append(`근거: ${finding.rule_id} ${finding.rule_title} · `,
      button('link', '기준 보기', () => openRule(finding.rule_id)));
    pad.append(ruleLine, el('div', null, finding.reason));
    if (finding.suggestion) pad.append(el('div', 'how', `고치는 방법: ${finding.suggestion}`));
    pad.append(lawBlock(finding.rule_id));
    const fix = buildFix(finding.group, number);
    pad.append(fix);

    const inner = el('div', 'card-inner');
    inner.append(pad);
    const body = el('div', 'card-body');
    body.append(inner);
    card.append(head, body);
    fillSuggestions(fix, groupById(finding.group));
    return card;
  }

  // 추천 문구가 도착하면 카드의 고쳐 쓰기 칸만 새로 만든다(고칠 구절이 달라질 수 있다).
  function rebuildFixes() {
    cards.querySelectorAll('.card').forEach((card) => {
      const number = Number(card.dataset.n);
      const finding = R.findings[number - 1];
      const fix = buildFix(finding.group, number);
      card.querySelector('.fix').replaceWith(fix);
      fillSuggestions(fix, groupById(finding.group));
    });
    syncCards();
  }

  // ------------------------------------------------------------ 문구 점검: 따로 확인할 표현

  function renderAsks() {
    asks.replaceChildren();
    R.needs_check.forEach((item, index) => {
      const key = `x${index}`;
      const gone = Boolean(decisions[key]);
      const card = el('div', `ask-card${gone ? ' gone' : ''}`);
      const top = el('div');
      top.append(el('span', 'kind', item.kind === '홍보 문구 아님' ? '홍보 문구가 아닌 문장' : '근거 자료 확인'),
        el('span', 'quote', `"${item.quote}"`));
      card.append(top, el('div', 'q', item.question));
      if (item.edit) {
        const actions = el('div', 'fix-actions');
        actions.append(button('btn ghost small', gone ? '되돌리기' : '이 문장 빼기', () => {
          if (gone) delete decisions[key];
          else decisions[key] = { type: 'removed' };
          refresh();
        }));
        card.append(actions);
      }
      asks.append(card);
    });
  }

  // ------------------------------------------------------------ 문구 점검: 고친 문구

  let typing = 0;

  async function typeOut(span) {
    typing += 1;
    const token = typing;
    const full = span.textContent;
    const caret = el('span', 'caret');
    span.textContent = '';
    span.after(caret);
    for (const char of full) {
      if (token !== typing || !span.isConnected) return;
      span.textContent += char;
      await wait(18);
    }
    await wait(700);
    caret.remove();
  }

  function renderRevisionStatus(total, left, original) {
    const box = $('revisedHint');
    const title = $('revisionTitle');
    const meter = $('revisionProgress');
    const count = $('revisionCount');
    const confirmed = total - left;
    const state = !total ? 'clear' : !left ? 'done' : original && !confirmed ? 'original' : 'pending';
    // 추천 문구가 도착할 때 같은 상태를 다시 읽거나 효과를 재생하지 않는다.
    const summary = `${state}-${total}-${left}`;
    if (box.dataset.summary === summary) return;
    box.dataset.summary = summary;
    box.dataset.state = state;
    if (state === 'pending') {
      title.replaceChildren('아직 정하지 않은 지적이 ', el('b', null, `${left}건`), ' 있습니다.');
    } else {
      title.textContent = {
        original: '아직 원문 그대로입니다.',
        done: '모든 지적을 확인했습니다.',
        clear: '지적할 표현을 찾지 못했습니다.',
      }[state];
    }
    meter.hidden = !total;
    meter.style.setProperty('--checked', total ? confirmed / total : 0);
    count.textContent = !total ? '' : !confirmed ? `${left}건 남음` : `${total}건 중 ${confirmed}건 확인`;
    if (!reduced && title.animate) {
      title.animate([{ transform: 'translateY(4px)', opacity: 0.6 }, { transform: 'none', opacity: 1 }],
        { duration: 320, easing: 'ease-out' });
    }
  }

  function renderRevised() {
    const text = compose();
    const notes = [...new Set(R.groups.map(group => decisions[group.id]?.note).filter(Boolean))];
    const noteBox = $('revisedNotes');
    noteBox.replaceChildren(...notes.map(note => el('p', null, '※ ' + note)));
    noteBox.hidden = !notes.length;
    finalText = [text, ...notes.map(note => '※ ' + note)].join('\n');
    typing += 1;
    revised.replaceChildren();

    // 고쳐 쓴 부분을 초록색으로 보여 준다. 정리(tidy)한 글에서 순서대로 찾는다.
    const pieces = R.groups
      .filter((group) => decisions[group.id] && decisions[group.id].type === 'fixed')
      .sort((a, b) => a.start - b.start)
      .map((group) => ({ id: group.id, text: typedEdit(group, decisions[group.id].text).text }));
    let cursor = 0;
    let fresh = null;
    pieces.forEach((piece) => {
      const at = text.indexOf(piece.text, cursor);
      if (at < 0) return;
      revised.append(text.slice(cursor, at));
      const span = el('span', 'new', piece.text);
      if (piece.id === justFixed) fresh = span;
      revised.append(span);
      cursor = at + piece.text.length;
    });
    revised.append(text.slice(cursor));
    if (!text) revised.append(el('span', 'empty', '문구가 모두 빠졌습니다. 남길 내용을 직접 써 넣어 주세요.'));
    if (fresh && !reduced) {
      pulse($('revisedPanel'), 'var(--ok)');
      typeOut(fresh);
    }
    justFixed = null;

    const { kept, left } = counts();
    const warnings = [];
    if (text.includes('○')) warnings.push('○○ 자리가 남아 있습니다. 실제 값으로 채운 뒤 게시하세요.');
    if (kept > 0) {
      const names = R.groups
        .filter((group) => decisions[group.id] && decisions[group.id].type === 'kept')
        .flatMap(quotesOf)
        .map((quote) => `"${quote}"`)
        .join(', ');
      warnings.push(`그대로 둔 표현 ${kept}건은 게시 전에 근거 자료를 확인하세요: ${names}`);
    }
    $('revisionWarnings').textContent = warnings.join('\n');
    $('revisedWarn').hidden = warnings.length === 0;
    const removedSentence = R.needs_check.some((item, index) => item.edit && decisions[`x${index}`]);
    renderRevisionStatus(R.findings.length, left, !removedSentence);

    $('copyBtn').disabled = !text;
    $('recheckBtn').disabled = !text || finalText === R.text.trim();
  }

  $('copyBtn').addEventListener('click', async () => {
    const target = $('copyBtn');
    try {
      await navigator.clipboard.writeText(finalText);
      target.textContent = '복사됨';
    } catch (err) {
      target.textContent = '복사 실패';
    }
    setTimeout(() => { target.textContent = '복사'; }, 1400);
  });

  $('recheckBtn').addEventListener('click', () => {
    if (!finalText) return;
    copyText.value = finalText;
    updateCharCount();
    $('imageNote').hidden = true;
    window.scrollTo({ top: 0, behavior: reduced ? 'auto' : 'smooth' });
    runCheck();
  });

  // ------------------------------------------------------------ 문구 점검: 처리 내역

  function renderProcess() {
    const box = $('processBox');
    const body = $('processBody');
    const t = R.timings;
    $('processSummary').textContent = '법령 조문을 고른 기준';
    body.replaceChildren();

    // 제목이 없으면 펼침 제목 바로 아래에 목록만 넣는다.
    const section = (title, rows) => {
      if (rows.length === 0) return;
      const list = el('ul');
      rows.forEach((parts) => {
        const item = el('li');
        item.append(el('b', null, parts[0]), ` ${parts[1]}`);
        list.append(item);
      });
      if (title) body.append(el('h3', null, title));
      body.append(list);
    };
    const builtin = R.meta.mode === 'builtin';
    if (builtin) {
      section('', [
        ['상품 종류', R.category_label + ' (' + R.category_source + ')'],
        ['점검 방법', '내장 기준의 문제 표현과 일부 변형을 찾았습니다. 근거와 적용 조건은 직접 확인하세요.'],
        ['추천 방법', '주제와 지적 유형이 맞는 저장 예문을 고릅니다. 상품 정보와 수치를 반영하지 않습니다.'],
      ]);
    } else section('', [[
      '상품 종류',
      `${R.category_label} (${R.category_source}) — 조항에 연결해 둔 조문 가운데 이 상품에 적용되는 것만 서버가 붙였습니다. AI는 조문을 쓰지 않습니다.`,
    ], [
      'AI가 읽어 낸 상품',
      `${R.product_name}${R.functional_declared ? ' · 건강기능식품 또는 기능성화장품이라고 밝힌 문구' : ''} (판별 ${t.classify}초)`,
    ], ...(R.category_basis ? [[
      '품목 표에서 찾은 근거',
      `${R.category_basis} — 상품 이름을 법령·고시의 품목 목록에서 찾았습니다. AI를 더 부르지 않습니다.`,
    ]] : [])]);
    section(builtin ? '내장 기준에 일치한 표현' : 'AI가 검토한 후보와 판정', R.reviewed.map((item) => [
      `"${item.quote}"`,
      `→ ${item.rule_id} · ${item.verdict}`
        + (item.evidence_in_text && item.evidence_in_text !== '없음' ? ` · 문구 안 근거: ${item.evidence_in_text}` : '')
        + (item.measurable_fact ? ' · 확인할 수 있는 사실' : ''),
    ]));
    section(builtin ? '검증에서 제외한 표현' : '서버 검증에서 걸러 낸 AI의 지적', R.dropped.map((item) => [
      `"${item.quote}"`, `(${item.rule_id}) — ${item.why}`,
    ]));
    section('서버 검증에서 걸러 낸 AI의 추천 문구', R.rejected_fixes.map((item) => [
      `지적 ${item.finding}번` + (item.kind ? ` · ${item.kind}` : ''), item.replacement ? `"${item.replacement}" — ${item.why}` : item.why,
    ]));
    section('처리한 양과 걸린 시간', [
      ['검토', `후보 ${R.reviewed.length}개 → 지적 ${R.findings.length}건 확정`],
      ['시간', `검색 ${t.search}초 / 점검 ${t.check}초 / 추천 ${suggestNote ? '실패' : t.rewrite + '초'}`],
    ]);
    box.hidden = false;
  }

  // ------------------------------------------------------------ 문구 점검: 정하기

  function refresh() {
    syncCards();
    syncMarks();
    renderAsks();
    renderProgress();
    renderRevised();
  }

  function advanceFrom(groupId) {
    const all = [...cards.querySelectorAll('.card')];
    const from = all.findIndex((card) => Number(card.dataset.g) === groupId);
    for (let step = 1; step <= all.length; step += 1) {
      const card = all[(from + step) % all.length];
      if (card.classList.contains('off') || decisions[Number(card.dataset.g)]) continue;
      openCard(card, true);
      card.querySelector('.fix-input').focus({ preventScroll: true });
      return;
    }
    // 긴 본문의 가운데로 이동하면 맨 위의 확인 상태가 화면 밖에 놓인다.
    flash($('revisedPanel').offsetHeight > window.innerHeight ? $('revisedHint') : $('revisedPanel'));
  }

  function decide(groupId, decision) {
    if (pending()) return;
    if (decision) decisions[groupId] = decision;
    else delete decisions[groupId];
    if (decision && decision.type === 'fixed') {
      drafts[groupId] = decision.text;
      justFixed = groupId;
    }
    refresh();
    if (!decision) return;
    saveSoon();
    const id = runId;
    setTimeout(() => { if (id === runId) advanceFrom(groupId); }, reduced ? 0 : 450);
  }

  // ------------------------------------------------------------ 문구 점검: 실행

  function resetResult() {
    R = null;
    decisions = {};
    drafts = {};
    draftNotes = {};
    typeFilter = 'all';
    finalText = '';
    suggestNote = '';
    showError($('copyError'), '');
    typing += 1;
    rules.replaceChildren();
    cards.replaceChildren();
    asks.replaceChildren();
    revised.replaceChildren();
    $('bars').replaceChildren();
    $('filters').replaceChildren();
    $('progress').replaceChildren();
    $('count').textContent = '0';
    $('rulesEmpty').hidden = false;
    $('rulesEmpty').textContent = '점검하면 여기에 나옵니다.';
    $('processBox').hidden = true;
    $('resultEmpty').hidden = true;
    $('revisedPanel').classList.remove('on');
    $('resultModel').hidden = true;
    $('revisedNotes').hidden = true;
    $('revisedWarn').hidden = true;
    $('revisedHint').dataset.state = 'idle';
    delete $('revisedHint').dataset.summary;
    $('revisionTitle').textContent = '카드에서 고치면 여기에 모입니다.';
    $('revisionProgress').hidden = true;
    $('revisionCount').textContent = '';
    $('copyBtn').disabled = true;
    $('recheckBtn').disabled = true;
    syncCategory();
    syncAskBot();
  }

  async function showFindings(result, id, restored = false) {
    R = result;
    syncCategory();
    renderSource();
    setStep(2);
    if (restored) copy.querySelectorAll('.m').forEach(mark => mark.classList.add('on'));
    else await revealMarks(id);
    if (id !== runId) return;
    inspection.hidden = true;
    $('resultPanel').classList.toggle('no-findings', R.findings.length === 0);
    showResultModel(result);
    markUsedRules();
    renderSummary();
    renderFilters();
    syncAskBot();
    renderProgress();
    renderAsks();
    renderProcess();
    renderRevised();
    $('revisedPanel').classList.add('on');

    if (R.findings.length === 0) {
      cards.append(el('div', 'ok-note', R.meta.mode === 'builtin'
        ? '내장 규칙에 일치하는 표현이 없습니다. 문맥에 따른 과장은 놓칠 수 있습니다.'
        : '점검 기준에 걸리는 표현을 찾지 못했습니다.'));
      return;
    }
    for (let index = 0; index < R.findings.length; index += 1) {
      if (id !== runId) return;
      const card = buildCard(R.findings[index], index + 1);
      card.style.setProperty('--stagger', Math.min(index, 5) * 72 + 'ms');
      cards.append(card);
      syncFix(card.querySelector('.fix'));
      card.getBoundingClientRect();
      card.classList.add('on');
      if (index === 0) card.classList.add('open');
    }
    syncMarks();
  }

  function showBasicSuggestions(reason, result) {
    suggestNote = reason || '카피 작성에 실패했습니다. 세부 원인을 확인할 수 없습니다.';
    const hasAI = result?.groups.some(group => group.suggestions.some(item => !item.basic));
    const kept = hasAI ? '점검 결과와 검증된 AI 문구를 유지하고 빈자리는 저장된 예문으로 채웠습니다.'
      : '점검 결과를 유지했습니다. 창의성과 사실성은 저장된 예문으로 보여 드립니다.';
    showError($('copyError'), suggestNote + '\n' + kept);
    showSuggestions(result || { ...R, suggestions_ready: true });
  }

  // 추천 문구까지 붙은 최종 결과로 바꾼다. 지적 자체는 같고, 고쳐 쓸 자리와 추천 문구가 달라진다.
  function showSuggestions(result) {
    // 추천 문구를 기다리는 동안 정한 것은 "문장 빼기"뿐이다. 순번이 같으므로 그대로 둔다.
    R = result;
    showResultModel(result);
    rebuildFixes();
    renderAsks();
    renderProcess();
    renderRevised();
    syncAskBot();
  }

  function finish(startedAt) {
    stopScan();
    setStep(4);
    pulse($('resultPanel'), suggestNote ? 'var(--amber)' : 'var(--second)');
    const seconds = ((performance.now() - startedAt) / 1000).toFixed(1);
    if (R.meta.mode === 'builtin') {
      $('stepNote').textContent = `No AI 점검 완료 · ${seconds}초 · 일치한 기준 ${R.retrieved.length}개 · 지적 ${R.findings.length}건`;
      return;
    }
    $('stepNote').textContent =
      `${suggestNote ? '점검 완료 · 카피 작성 실패' : '완료'} · ${seconds}초 · 조항 ${R.retrieved.length}개 검색 → 후보 ${R.reviewed.length}개 검토 → 지적 ${R.findings.length}건 확정`;
  }

  async function runCheck() {
    if (checkBtn.disabled) return;
    const errorNode = $('checkError');
    showError(errorNode, '');
    const text = copyText.value.trim();
    if (!text) {
      showError(errorNode, '점검할 홍보 문구를 입력해 주세요.');
      return;
    }
    if (text.length > limits.maxChars) {
      showError(errorNode, `문구가 너무 깁니다. ${limits.maxChars}자 이하로 줄여 주세요.`);
      return;
    }

    runId += 1;
    const id = runId;
    const startedAt = performance.now();
    if (!selected) await healthReady;
    builtinRun = usingBuiltin();
    resetResult();
    renderPlainSource(text);
    setMode('view');
    setStep(0);
    startScan();
    checkBtn.disabled = true;
    checkBtn.textContent = '점검 중';
    saveSoon();

    let shown = false;
    try {
      const body = { text, product_facts: builtinRun ? '' : $('factsText').value.trim(), category: categorySelect.value };
      await stream('/api/check/stream', body, async (message) => {
        if (id !== runId) return;
        const { event, data } = message;
        if (event === 'search') {
          showRetrieved(data.retrieved, id);
          setStep(1);
        } else if (event === 'findings') {
          shown = true;
          await showFindings(data, id);
          if (data.suggestions_ready) finish(startedAt);
          else setStep(3);
        } else if (event === 'done') {
          showSuggestions(data);
          finish(startedAt);
        } else if (event === 'suggestions_failed') {
          showBasicSuggestions(data.detail, data.result);
          finish(startedAt);
        } else if (event === 'error') {
          throw new Error(data.detail);
        }
      });
      if (id === runId && !shown) throw new Error('점검 결과를 받지 못했습니다. 다시 시도해 주세요.');
      if (id === runId && pending()) {
        showBasicSuggestions('카피 작성 결과를 받기 전에 앱 서버의 응답이 끝났습니다.');
        finish(startedAt);
      }
    } catch (err) {
      if (id !== runId) return;
      stopScan();
      if (shown && pending()) {
        showBasicSuggestions(err.message);
        finish(startedAt);
      } else if (shown) {
        showError(errorNode, err.message);
      } else {
        showError(errorNode, err.message);
        setStep(-1);
        setMode('edit');
        $('resultEmpty').hidden = false;
      }
    } finally {
      if (id === runId) {
        checkBtn.disabled = false;
        checkBtn.textContent = '점검 시작';
        saveSoon();
      }
    }
  }

  // 원문을 보는 중에 누르면 입력칸에 있는 글(방금 점검한 글)을 다시 점검한다.
  checkBtn.addEventListener('click', runCheck);

  // ------------------------------------------------------------ 이미지 읽기

  // 올리기 전에 브라우저에서 크기를 줄여 전송량과 AI 비용을 줄인다.
  function shrinkImage(file, maxSide) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const image = new Image();
      image.onload = () => {
        try {
          const scale = Math.min(1, maxSide / Math.max(image.width, image.height));
          const canvas = document.createElement('canvas');
          canvas.width = Math.max(1, Math.round(image.width * scale));
          canvas.height = Math.max(1, Math.round(image.height * scale));
          const context = canvas.getContext('2d');
          context.fillStyle = '#ffffff';
          context.fillRect(0, 0, canvas.width, canvas.height);
          context.drawImage(image, 0, 0, canvas.width, canvas.height);
          resolve(canvas.toDataURL('image/jpeg', 0.85));
        } catch {
          reject(new Error('사진 크기를 줄이지 못했습니다. 더 작은 이미지로 시도해 주세요.'));
        } finally {
          URL.revokeObjectURL(url);
        }
      };
      image.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error('이미지를 열지 못했습니다. PNG, JPG, WEBP 파일인지 확인해 주세요.'));
      };
      image.src = url;
    });
  }

  // 이미지는 홍보 문구용과 상품 정보용을 따로 올린다. 어느 칸의 버튼을 눌렀는지(또는 어느 칸에 놓았는지)로 정한다.
  const factsText = $('factsText');
  const IMAGE_BUTTONS = { copy: 'imageBtn', facts: 'factsImageBtn' };
  let imageTarget = 'copy';

  function updateFactsCount() {
    showCount($('factsCount'), factsText.value.length, limits.maxFacts);
  }

  factsText.addEventListener('input', updateFactsCount);

  Object.entries(IMAGE_BUTTONS).forEach(([target, id]) => {
    $(id).addEventListener('click', () => {
      imageTarget = target;
      $('imageInput').click();
    });
  });

  const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp'];
  const IMAGE_READS_AT_ONCE = 3; // 여러 장을 넣었을 때 한 번에 겹쳐 읽는 장 수

  // 이미지 한 장을 줄여서 서버로 보내고, 읽은 글자를 돌려받는다.
  async function extractImage(file, model = selected?.model) {
    const dataUrl = await shrinkImage(file, 1600);
    // 읽은 글의 꾸밈(줄 끝 빈칸, 표의 구분 줄)은 서버가 걷어 내고 보낸다.
    return api('/api/extract-image', { image_data_url: dataUrl, ...(model ? { model } : {}) });
  }

  // target: 'copy'면 홍보 문구 칸에, 'facts'면 상품 정보 칸에 읽은 글자를 넣는다.
  async function readImage(file, target) {
    const busy = Object.values(IMAGE_BUTTONS).some((id) => $(id).disabled);
    if (!file || busy) return;
    const errorNode = $('checkError');
    if (usingBuiltin()) return showError(errorNode, 'No AI에서는 이미지를 읽을 수 없습니다. 글을 직접 입력해 주세요.');
    if (!IMAGE_TYPES.includes(file.type)) {
      showError(errorNode, 'PNG, JPG, WEBP 이미지만 읽을 수 있습니다.');
      return;
    }
    const note = $('imageNote');
    showError(errorNode, '');
    note.hidden = true;
    // 점검 결과를 보던 중이면 문구를 쓰는 칸으로 돌려, 읽는 중인 것이 보이게 한다.
    if (target === 'copy') setMode('edit');
    await withBusy($(IMAGE_BUTTONS[target]), '읽는 중…', async () => {
      try {
        const result = await extractImage(file);
        const notes = [];
        if (result.mock) notes.push('가짜 응답 모드라서 실제 이미지 내용이 아닌 예시 글자를 넣었습니다.');
        if (target === 'facts') {
          const text = result.text.trim();
          factsText.value = text.slice(0, limits.maxFacts);
          updateFactsCount();
          if (text.length > limits.maxFacts) {
            notes.push(`상품 정보는 ${limits.maxFacts}자까지라서 이미지에서 읽은 글의 뒷부분은 넣지 않았습니다.`);
          }
          factsText.focus();
        } else {
          copyText.value = result.text;
          updateCharCount();
          if (!result.mock) notes.push('이미지에서 읽은 글자입니다. 틀린 곳을 고친 뒤 점검 시작을 눌러 주세요.');
          copyText.focus();
        }
        note.textContent = notes.join(' ');
        note.hidden = notes.length === 0;
      } catch (err) {
        showError(errorNode, err.message);
      }
    });
  }

  $('imageInput').addEventListener('change', (event) => {
    const file = event.target.files[0];
    event.target.value = '';
    readImage(file, imageTarget);
  });

  // 이미지 끌어다 놓기: 상자 어디에 놓아도 받는다. 놓인 파일들을 onFiles로 넘긴다.
  const hasFiles = (event) => Array.from(event.dataTransfer?.types || []).includes('Files');
  const dropZones = [];

  function endDrag() {
    dropZones.forEach((zone) => {
      zone.depth = 0;
      zone.node.classList.remove('dropping');
    });
  }

  // 칸 밖에 놓았을 때 브라우저가 이미지 파일을 열어 화면을 떠나지 않게 막는다.
  window.addEventListener('dragover', (event) => { if (hasFiles(event)) event.preventDefault(); });
  window.addEventListener('drop', (event) => { if (hasFiles(event)) event.preventDefault(); endDrag(); });

  function watchDrop(node, onFiles) {
    const zone = { node, depth: 0 };
    dropZones.push(zone);
    node.addEventListener('dragenter', (event) => {
      if (!hasFiles(event)) return;
      zone.depth += 1;
      node.classList.add('dropping');
    });
    node.addEventListener('dragover', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = 'copy';
    });
    node.addEventListener('dragleave', (event) => {
      if (!hasFiles(event)) return;
      zone.depth = Math.max(0, zone.depth - 1);
      if (!zone.depth) node.classList.remove('dropping');
    });
    node.addEventListener('drop', (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      endDrag();
      onFiles(Array.from(event.dataTransfer.files));
    });
  }

  watchDrop($('copyZone'), (files) => readImage(files[0], 'copy'));
  watchDrop($('factsZone'), (files) => readImage(files[0], 'facts'));

  // ------------------------------------------------------------ 일괄 점검

  const batchText = $('batchText');
  // 인쇄본과 손글씨가 같은 내용이어도 각 행의 파일명은 구분한다.
  let batchSources = [];
  let batchReport = null;
  let beforeEdit = null;
  let trackedValue = '';

  batchText.addEventListener('beforeinput', () => {
    if (!batchSources.length) return;
    const { selectionStart, selectionEnd } = batchText;
    beforeEdit = { selectionStart, selectionEnd };
  });

  function trackBatchEdit() {
    const old = beforeEdit;
    beforeEdit = null;
    const value = batchText.value;
    // 여러 줄을 붙여넣으면 같은 값으로 input 이벤트가 여러 번 올 수 있다.
    if (!batchSources.length || value === trackedValue) return;
    if (!old) {
      batchSources = [];
      trackedValue = '';
      return;
    }
    const delta = value.length - trackedValue.length;
    // 같은 내용이 연속될 때도 실제 편집한 구간 양쪽의 원본만 유지한다.
    let left = 0;
    while (left < old.selectionStart && left < value.length && trackedValue[left] === value[left]) left++;
    let right = trackedValue.length;
    while (right > old.selectionEnd && right + delta > left
        && trackedValue[right - 1] === value[right + delta - 1]) right--;
    batchSources = batchSources.filter(source => {
      if (source.end <= left) return true;
      if (source.start < right) return false;
      source.start += delta;
      source.end += delta;
      return true;
    });
    trackedValue = batchSources.length ? value : '';
  }

  function splitBatch() {
    return batchText.value.split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean);
  }

  // 이미지 한 장을 문구 하나로 센다.
  async function readBatchImages(files) {
    const button = $('batchImageBtn');
    if (!files.length || button.disabled) return;
    const errorNode = $('batchError');
    if (usingBuiltin()) return showError(errorNode, 'No AI에서는 글을 직접 입력해 주세요.');
    const note = $('batchImageNote');
    showError(errorNode, '');
    note.hidden = true;

    const images = files.filter((file) => IMAGE_TYPES.includes(file.type));
    const skipped = files.length - images.length;
    const room = limits.maxBatch - splitBatch().length;
    if (images.length === 0) {
      showError(errorNode, 'PNG, JPG, WEBP 이미지만 읽을 수 있습니다.');
      return;
    }
    if (room <= 0) {
      showError(errorNode, `한 번에 ${limits.maxBatch}개까지 점검할 수 있습니다. 문구를 줄인 뒤 이미지를 넣어 주세요.`);
      return;
    }
    const picked = images.slice(0, room);
    const problems = [];
    if (skipped > 0) problems.push(`이미지가 아닌 파일 ${skipped}개는 넣지 않았습니다.`);
    if (images.length > picked.length) {
      problems.push(`한 번에 ${limits.maxBatch}개까지라서 ${images.length - picked.length}장은 넣지 않았습니다.`);
    }

    let done = 0;
    let mock = false;
    const original = button.textContent;
    button.disabled = $('batchExampleBtn').disabled = batchText.readOnly = true;
    $('batchBtn').disabled = true;
    try {
      // 한 장씩 기다리지 않고 몇 장씩 겹쳐 읽는다. 읽은 글은 넣은 순서대로 붙인다.
      const imageModel = selected?.model;
      const outcomes = new Array(picked.length);
      let next = 0;
      let finished = 0;
      const showProgress = () => { button.textContent = `글자 읽는 중… (${finished}/${picked.length})`; };
      const reader = async () => {
        while (next < picked.length) {
          const index = next;
          next += 1;
          try {
            outcomes[index] = { result: await extractImage(picked[index], imageModel) };
          } catch (err) {
            outcomes[index] = { error: err };
          }
          finished += 1;
          showProgress();
        }
      };
      showProgress();
      await Promise.all(Array.from({ length: Math.min(IMAGE_READS_AT_ONCE, picked.length) }, reader));

      const additions = [];
      const originalText = batchText.value.trimEnd();
      let offset = originalText.length;
      picked.forEach((file, index) => {
        const { result, error } = outcomes[index];
        if (error) {
          problems.push(`${file.name}: ${error.message}`);
          return;
        }
        // 한 장이 문구 하나가 되도록, 읽은 글 안의 빈 줄은 없앤다(빈 줄은 문구를 나누는 표시다).
        const text = result.text.split('\n').map((line) => line.trim()).filter(Boolean).join('\n');
        if (!text) {
          problems.push(`${file.name}: 읽을 글자가 없습니다.`);
          return;
        }
        mock = mock || result.mock;
        if (offset) offset += 2;
        batchSources.push({ start: offset, end: offset + text.length, name: file.name });
        additions.push(text);
        offset += text.length;
        done += 1;
      });
      if (done) {
        // 한 번만 갱신해 앞서 입력한 문구와 파일 순서를 보존한다.
        batchText.value = [originalText, ...additions].filter(Boolean).join('\n\n');
        trackedValue = batchText.value;
        beforeEdit = null;
        batchInputChanged();
      }
    } finally {
      button.disabled = $('batchExampleBtn').disabled = batchText.readOnly = false;
      button.textContent = original;
      $('batchBtn').disabled = false;
    }

    // 실제로 읽었을 때는 안내를 띄우지 않는다. 가짜 응답일 때만 실제 내용이 아님을 알린다.
    if (done > 0 && mock) {
      note.textContent = `가짜 응답 모드라서 이미지 ${done}장에 실제 내용이 아닌 예시 글자를 넣었습니다.`;
      note.hidden = false;
    }
    showError(errorNode, problems.join('\n'));
  }

  $('batchImageBtn').addEventListener('click', () => $('batchImageInput').click());
  $('batchImageInput').addEventListener('change', (event) => {
    const files = Array.from(event.target.files);
    event.target.value = '';
    readBatchImages(files);
  });
  watchDrop($('batchPanel'), readBatchImages);

  function updateBatchCount() {
    const count = $('batchCount');
    const length = splitBatch().length;
    count.textContent = `문구 ${length}개 (최대 ${limits.maxBatch}개)`;
    count.classList.toggle('over', length > limits.maxBatch);
    const meter = $('batchCapacity');
    meter.parentElement.style.setProperty('--limit', limits.maxBatch);
    meter.style.width = Math.min(length / limits.maxBatch, 1) * 100 + '%';
    meter.classList.toggle('over', length > limits.maxBatch);
  }

  batchText.addEventListener('input', () => {
    trackBatchEdit();
    batchInputChanged();
  });

  $('batchExampleBtn').addEventListener('click', () => {
    batchSources = [];
    trackedValue = '';
    beforeEdit = null;
    batchText.value = EXAMPLES.join('\n\n');
    batchInputChanged();
  });

  function openInCheckTab(text) {
    copyText.value = text;
    updateCharCount();
    $('imageNote').hidden = true;
    showTab('check');
    window.scrollTo({ top: 0, behavior: reduced ? 'auto' : 'smooth' });
    runCheck();
  }

  const batchMonitor = $('batchMonitor');
  const batchRows = $('batchRows');
  const batchEditor = $('batchEditor');
  const batchBtn = $('batchBtn');
  const twoDigits = n => String(n).padStart(2, '0');

  function showBatchEditor(open) {
    batchEditor.hidden = !open;
    $('batchEdit').setAttribute('aria-expanded', String(open));
    $('batchEdit').textContent = open ? '입력칸 접기' : '입력 문구 수정';
    $('batchExampleBtn').hidden = !open;
  }

  $('batchEdit').addEventListener('click', () => {
    showBatchEditor(batchEditor.hidden);
    if (!batchEditor.hidden) batchText.focus({ preventScroll: true });
  });

  function batchInputChanged() {
    batchReport = null;
    saveSoon();
    updateBatchCount();
    if (!batchMonitor.hidden) {
      batchMonitor.hidden = $('batchResult').hidden = $('batchEdit').hidden = true;
      batchBtn.textContent = '한꺼번에 점검';
      showBatchEditor(true);
    }
    showError($('batchError'), '');
  }

  function batchTile(index, text) {
    const li = el('li');
    const tile = button('batch-tile', twoDigits(index), () => {
      const target = $('batchRow' + index);
      if (!target) return;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'center', behavior: reduced ? 'auto' : 'smooth' });
      pulse(target.querySelector('.batch-copy'));
    });
    tile.disabled = true;
    tile.dataset.state = 'waiting';
    tile.style.setProperty('--stamp-delay', (index - 1) * 40 + 'ms');
    tile.title = `${index}번 · 대기 중 · ${text.slice(0, 80)}`;
    tile.setAttribute('aria-label', tile.title);
    tile.append(el('i'));
    li.append(tile);
    $('batchMap').append(li);
    return { index, text, tile, card: null, item: null };
  }

  function setBatchPhase(entry, state, label) {
    const { tile, index, text } = entry;
    tile.dataset.state = state;
    tile.title = `${index}번 · ${label} · ${text.slice(0, 80)}`;
    tile.setAttribute('aria-label', tile.title);
    if (!entry.card) {
      const card = el('article', 'batch-sheet');
      const head = el('div');
      head.append(el('b', null, twoDigits(index)), el('strong', null, label), el('i'));
      card.append(head, el('p', null, text));
      $('batchActive').append(card);
      entry.card = card;
    }
    entry.card.dataset.state = state;
    entry.card.querySelector('strong').textContent = label;
  }

  function updateBatchMeter(entries, state) {
    batchMonitor.dataset.state = state;
    const total = entries.length;
    const items = entries.map(e => e.item).filter(Boolean);
    const failed = items.filter(i => i.error).length;
    const flagged = items.filter(i => i.finding_count > 0).length;
    const hits = items.reduce((n, item) => n + item.finding_count, 0);
    const active = entries.filter(e => e.card).length;
    const count = items.length;
    const percent = Math.round(count * 100 / total);
    const finished = state !== 'running';
    $('batchDial').setAttribute('aria-valuenow', String(percent));
    $('batchPercent').textContent = percent + '%';
    $('batchArc').style.strokeDashoffset = String(100 - percent);
    $('batchPhase').textContent = state === 'stopped' ? '점검 중단'
      : !finished ? '문구 검증 중' : failed ? '점검 종료 · 미점검 있음' : '검증 완료';
    $('batchHeadline').textContent = `${total}개 중 ${count}개 처리`;
    $('batchActivity').textContent = finished
      ? (state === 'stopped' ? (total === count ? '전체 집계를 받지 못했습니다.' : `결과를 받지 못한 문구 ${total - count}개`)
        : '번호를 누르면 해당 결과로 이동합니다.')
      : `점검 중 ${active}개 · 대기 ${total - count - active}개`;
    $('batchFlagged').textContent = flagged + '개';
    $('batchClean').textContent = count - failed - flagged + '개';
    $('batchHits').textContent = hits + '건';
    $('batchFailed').textContent = failed + '개';
    $('batchFailed').parentElement.hidden = !failed;
  }

  // 서버가 확인한 원문 위치만 강조한다. 원문을 HTML로 해석하지 않는다.
  function batchCopy(item) {
    const copy = el('div', 'batch-copy');
    let cursor = 0;
    for (const { start, end } of [...item.findings].sort((a, b) => a.start - b.start)) {
      if (end <= cursor) continue;
      if (start > cursor) copy.append(item.text.slice(cursor, start));
      copy.append(el('mark', null, item.text.slice(Math.max(start, cursor), end)));
      cursor = end;
    }
    copy.append(item.text.slice(cursor));
    return copy;
  }

  function addBatchRow(entry, item) {
    const state = item.error ? 'failed' : item.finding_count ? 'flagged' : 'clean';
    const label = item.error ? '미점검' : item.finding_count ? `지적 ${item.finding_count}건` : '지적 없음';
    entry.card?.remove();
    entry.card = null;
    entry.item = item;
    entry.tile.disabled = false;
    entry.tile.dataset.state = state;
    entry.tile.title = `${item.index}번 · ${label} · ${entry.text.slice(0, 80)}`;
    entry.tile.setAttribute('aria-label', entry.tile.title + ' 결과 보기');
    const row = el('tr');
    row.id = 'batchRow' + item.index;
    row.dataset.state = state;
    row.tabIndex = -1;
    const cell = el('td');
    const source = entry.source;
    if (source) cell.append(el('div', 'src', `이미지 · ${source}`));
    cell.append(batchCopy(item));
    if (item.category_error) cell.append(el('div', 'copy-reason', item.category_error));
    if (item.error) {
      cell.append(el('div', 'batch-reason', item.error));
      if (versionOf(selected) === 'cloud' && /출력 (?:토큰 )?한도/.test(item.error)) {
        cell.append(button('link', '문구 점검 출력 한도 설정', () => openSettings(reviewLimit)));
      }
    } else if (item.finding_count) {
      const notes = el('div', 'batch-details');
      for (const finding of item.findings) {
        const info = [finding.rule_id, finding.type_label, finding.laws[0]].filter(Boolean).join(' · ');
        const line = el('div');
        line.append(el('strong', null, '“' + finding.quote + '”'), el('span', null, info));
        notes.append(line);
      }
      cell.append(notes);
    }
    const status = el('td');
    status.append(el('span', 'batch-verdict', label));
    const action = el('td');
    if (!item.error && item.finding_count > 0) {
      action.append(button('link', '고치러 가기', () => openInCheckTab(item.text)));
    }
    // 응답은 완료 순서로 오지만 입력한 번호와 결과의 위치는 바꾸지 않는다.
    row.append(el('td', null, twoDigits(item.index)), cell, status, action);
    const next = Array.from(batchRows.rows).find(r => Number(r.cells[0].textContent) > item.index);
    batchRows.insertBefore(row, next || null);
    $('batchResult').hidden = false;
  }

  function showBatchBars(result) {
    const box = $('batchBars');
    if (!result.by_type.length) return;
    const bars = el('div', 'bars');
    const max = Math.max(...result.by_type.map(type => type.count));
    result.by_type.forEach(type => {
      const row = el('div', 'bar-row');
      const track = el('div', 'track');
      const fill = el('div', 'fill');
      fill.style.width = (type.count / max) * 100 + '%';
      track.append(fill);
      row.append(el('span', null, type.type_label), track, el('span', null, `${type.count}건`));
      bars.append(row);
    });
    box.replaceChildren(el('h3', null, '유형별 지적 수'), bars);
    box.hidden = false;
  }

  function makeBatchEntries(texts) {
    const input = batchText.value;
    let cursor = 0;
    return texts.map((text, i) => {
      const start = input.indexOf(text, cursor);
      cursor = start + text.length;
      const source = batchSources.find(file => file.start === start && file.end === cursor);
      return { ...batchTile(i + 1, text), source: source?.name };
    });
  }

  async function runBatch(texts) {
    const errorNode = $('batchError');
    const started = performance.now();
    const elapsed = () => {
      const seconds = Math.floor((performance.now() - started) / 1000);
      $('batchElapsed').textContent = twoDigits(Math.floor(seconds / 60)) + ':' + twoDigits(seconds % 60);
    };
    const timer = setInterval(elapsed, 1000);
    elapsed();
    $('batchPanel').dataset.running = 'true';
    batchBtn.setAttribute('aria-busy', 'true');
    $('batchEdit').hidden = $('batchImageBtn').disabled = true;
    showBatchEditor(false);
    $('batchResult').hidden = $('batchBars').hidden = true;
    batchRows.replaceChildren();
    $('batchMap').replaceChildren();
    $('batchActive').replaceChildren();
    $('batchModel').textContent = '';
    const entries = makeBatchEntries(texts);
    const total = entries.length;
    batchReport = {items: Array(total).fill(null), types: [], caption:'', elapsed:'00:00'};
    saveSoon();
    $('batchMap').style.setProperty('--tiles', Math.min(total, 10));
    batchMonitor.hidden = false;
    updateBatchMeter(entries, 'running');
    if (batchMonitor.getBoundingClientRect().top > innerHeight / 2) {
      $('batchPanel').scrollIntoView({ block: 'start', behavior: reduced ? 'auto' : 'smooth' });
    }
    let finished = false;
    let builtin = false;
    try {
      await stream('/api/batch/stream', { texts }, ({ event, data }) => {
        if (event === 'start' && data.total === total) {
          builtin = data.meta.mode === 'builtin';
          batchReport.caption = $('batchModel').textContent = resultCaption(data.meta);
        } else if (event === 'done' && entries.every(e => e.item)) {
          batchReport.types = data.by_type;
          showBatchBars(data);
          finished = true;
        } else {
          const entry = entries[data.index - 1];
          if (!entry || entry.item) throw new Error('일괄 점검 응답에서 문구 번호를 확인할 수 없습니다.');
          if (event === 'search') {
            setBatchPhase(entry, 'search', builtin ? '규칙 검색 중' : '기준 검색 중');
          } else if (event === 'review') {
            const stage = builtin ? '결과 검증 중' : '표현 점검 중';
            setBatchPhase(entry, 'review', `${stage} · 기준 ${data.rule_count}개`);
          } else if (event === 'item') {
            addBatchRow(entry, data);
            batchReport.items[entry.index-1] = data;
            saveSoon();
          } else {
            throw new Error('일괄 점검 단계를 확인할 수 없습니다.');
          }
          updateBatchMeter(entries, 'running');
        }
      });
      if (!finished) throw new Error('일괄 점검 결과를 모두 받기 전에 연결이 끝났습니다.');
      updateBatchMeter(entries, 'complete');
      pulse(batchMonitor, 'var(--second)');
    } catch (err) {
      showError(errorNode, err.message);
      for (const entry of entries.filter(e => !e.item)) {
        entry.card?.remove();
        entry.card = null;
        entry.tile.dataset.state = 'stopped';
        entry.tile.title = `${entry.index}번 · 결과 미수신`;
        entry.tile.setAttribute('aria-label', entry.tile.title);
      }
      updateBatchMeter(entries, 'stopped');
      if (!entries.some(e => e.item)) {
        batchMonitor.hidden = true;
        showBatchEditor(true);
      }
    } finally {
      clearInterval(timer);
      elapsed();
      $('batchEdit').hidden = batchMonitor.hidden;
      $('batchImageBtn').disabled = false;
      batchBtn.removeAttribute('aria-busy');
      delete $('batchPanel').dataset.running;
      batchReport.elapsed = $('batchElapsed').textContent;
      saveSoon();
    }
  }

  batchBtn.addEventListener('click', async () => {
    const errorNode = $('batchError');
    showError(errorNode, '');
    const texts = splitBatch();
    if (texts.length === 0) return showError(errorNode, '점검할 홍보 문구를 한 개 이상 입력해 주세요.');
    if (texts.length > limits.maxBatch) {
      return showError(errorNode, `한 번에 ${limits.maxBatch}개까지 점검할 수 있습니다.`);
    }
    await withBusy(batchBtn, '검증 중', () => runBatch(texts));
    batchBtn.textContent = batchMonitor.hidden ? '한꺼번에 점검' : '다시 점검';
  });

  // ------------------------------------------------------------ 챗봇
  //
  // 대화는 이 화면에만 둔다(서버는 저장하지 않는다). 질문할 때마다 지금까지의 대화와, 붙여 둔 점검 결과를 함께 보낸다.

  const chatLog = $('chatLog');
  const chatInput = $('chatInput');
  const chatPanel = $('chatPanel');
  const chatWelcome = $('chatWelcome');
  const chatStarters = $('chatStarters');
  const chatLatest = $('chatLatest');
  const chatPhoto = $('chatPhoto');
  const chatClock = new Intl.DateTimeFormat('ko-KR', { hour: 'numeric', minute: '2-digit' });
  const chatDay = new Intl.DateTimeFormat('ko-KR', { month: 'long', day: 'numeric', weekday: 'long' });
  const CHAT_STARTERS = [
    ['“업계 최고”라고 쓰려면 어떤 근거가 필요한가요?', 'M10.5 3.5a7 7 0 1 0 0 14 7 7 0 1 0 0-14ZM16 16l5 5', '표현 점검'],
    ['창의성·사실성·수치성 문구는 어떻게 다른가요?', 'M4 5h10M4 10h6M4 15h4M12 20l1-4L20 9l3 3-7 7-4 1ZM18 11l3 3', '수정 방향'],
    ['한 번에 몇 자까지 점검할 수 있나요?', 'M4 7V4h16v3m-8-3v16m-4 0h8', '입력 범위'],
    ['입력한 광고 문구는 저장되나요?', 'M12 3 4 6v5c0 5 4 8 8 10 4-2 8-5 8-10V6ZM8.8 11.5l2.1 2.1 4.5-4.5', '정보 보호'],
  ];
  const CHAT_FOLLOW_UPS = [['지적마다 고쳐 쓴 문구를 보여 주세요'], ['그대로 둬도 되는 경우가 있나요?']];
  const CHAT_SENT_AT_ONCE = 13; // 서버로 보내는 대화의 길이. 서버는 이 가운데 뒤쪽 몇 개만 AI에게 다시 보여 준다

  let chatMessages = [];     // {role, content, data, run}. data는 서버가 준 답 전체, run은 그 답을 받을 때 붙어 있던 점검
  let chatCheck = null;      // 대화에 붙여 둔 점검 결과: {run, view: 화면에 보여 줄 내용, payload: 서버로 보내는 모양}
  let chatCheckOpen = false; // 붙여 둔 점검 결과를 펼쳐 두었는지
  let chatBusy = false;
  let chatId = 0;            // 새 대화를 시작할 때마다 1씩 늘린다. 늦게 온 이전 대화의 답을 버린다

  // 미리보기는 브라우저 메모리에만 둔다. 전송 버튼을 누른 질문의 사진만 모델에 보낸다.
  let chatImages = [];
  let chatPreparing = false;

  function chatIcon(id, path) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('aria-hidden', 'true');
    const shape = document.createElementNS(ns, path ? 'path' : 'use');
    if (path) {
      svg.setAttribute('viewBox', '0 0 24 24');
      shape.setAttribute('d', path);
    } else shape.setAttribute('href', '#' + id);
    svg.classList.add('ui-icon');
    svg.append(shape);
    return svg;
  }

  function chatPhotoButton(url, index, sent = false) {
    const zoom = button('chat-thumb', '', () => {
      chatPhoto.querySelector('img').src = url;
      $('chatReuse').hidden = !sent || chatBusy || chatPreparing || usingBuiltin();
      chatPhoto.showModal();
    });
    const img = el('img');
    img.src = url;
    img.alt = '사진 ' + (index + 1) + ' 크게 보기';
    zoom.append(img);
    return zoom;
  }

  function chatVisionError() {
    if (usingBuiltin()) return '사진으로 질문하려면 설정에서 클라우드나 로컬 AI를 선택해 주세요.';
    if (!modelInfo?.max_chat_images) return '사진 첨부를 지원하는 서버인지 확인한 뒤 화면을 다시 열어 주세요.';
    if (isLocal(selected.model) && !profileFor(selected.model).vision) {
      return '설정에서 이미지를 지원하는 로컬 점검 모델을 선택해 주세요.';
    }
    return '';
  }

  function syncChatControls() {
    const builtin = usingBuiltin();
    const model = selected && !builtin ? profileFor(selected.model) : null;
    const canReset = chatMessages.length || chatCheck || chatBusy || chatImages.length || chatPreparing;
    $('chatResetBtn').disabled = !canReset;
    $('chatImageBtn').disabled = chatBusy || chatPreparing || builtin;
    $('chatSendBtn').disabled = chatBusy || builtin || chatPreparing;
    $('chatSendBtn').setAttribute('aria-label', chatBusy ? '답변을 기다리는 중' : '보내기');
    $('chatStatus').textContent = builtin ? 'No AI' : chatBusy ? '답변 작성 중' : model?.name || '';
    chatPanel.classList.toggle('is-typing', chatBusy);
    chatInput.readOnly = chatBusy && !!chatMessages.at(-1)?.images?.length;
    $('chatTip').textContent = chatPreparing ? '사진 준비 중…'
      : chatImages.length ? '사진 ' + chatImages.length + '장 · ' + (model?.name || '점검 모델') + '에 전송'
        : 'Enter 전송　 Shift + Enter 줄바꿈';
    $('chatTip').classList.toggle('with-files', !!chatImages.length || chatPreparing);
  }

  function renderChatImages() {
    const box = $('chatUploads');
    box.replaceChildren();
    box.hidden = !chatImages.length;
    chatStarters.hidden = !!chatImages.length;
    saveSoon();
    chatImages.forEach((url, i) => {
      const item = el('div', 'chat-upload');
      const remove = button('chat-remove', '', () => {
        chatImages.splice(i, 1);
        showError($('chatError'), '');
        renderChatImages();
        chatInput.focus({ preventScroll: true });
      });
      remove.setAttribute('aria-label', '사진 ' + (i + 1) + ' 삭제');
      remove.append(chatIcon('chatX'));
      item.append(chatPhotoButton(url, i), remove);
      box.append(item);
    });
    syncChatControls();
  }

  async function attachChatFiles(files) {
    if (!files.length || chatBusy || chatPreparing || usingBuiltin()) return;
    const error = $('chatError');
    const reason = chatVisionError();
    if (reason) return showError(error, reason);
    if (files.some(file => !IMAGE_TYPES.includes(file.type))) {
      return showError(error, 'PNG, JPG, WEBP 사진만 첨부할 수 있어요.');
    }
    if (chatImages.length + files.length > modelInfo.max_chat_images) {
      return showError(error, '한 번에 사진을 ' + modelInfo.max_chat_images + '장까지 첨부할 수 있어요.');
    }
    const id = chatId;
    showError(error, '');
    chatPreparing = true;
    syncChatControls();
    try {
      const ready = [];
      for (const file of files) {
        const url = await shrinkImage(file, 1600);
        if (id !== chatId) return;
        if (!url.startsWith('data:image/jpeg;base64,') || url.length - url.indexOf(',') - 1 > Math.ceil(4 * 1024 * 1024 / 3) * 4) {
          throw new Error('사진을 4MB 이하로 줄이지 못했습니다. 작은 사진을 골라 주세요.');
        }
        ready.push(url);
      }
      chatImages.push(...ready);
      if (!usingBuiltin() && !$('tab-chat').hidden) chatInput.focus({ preventScroll: true });
    } catch (err) {
      if (id === chatId) showError(error, err.message);
    } finally {
      if (id === chatId) {
        chatPreparing = false;
        renderChatImages();
      }
    }
  }

  function sizeChatInput() {
    if (!chatInput.clientWidth) return;
    chatInput.style.height = 'auto';
    chatInput.style.height = chatInput.scrollHeight + 'px';
  }

  function updateChatCount() {
    showCount($('chatCount'), chatInput.value.trim().length, limits.maxQuestion);
    sizeChatInput();
  }

  function decisionText(group) {
    const decision = decisions[group.id];
    if (!decision) return '';
    if (decision.type === 'fixed') return `"${decision.text}"(으)로 고쳐 씀`;
    if (decision.type === 'removed') return '이 구절을 빼기로 함';
    return '근거가 있어 그대로 두기로 함';
  }

  // 지금 화면의 점검 결과를 대화에 붙일 모양으로 만든다.
  // 조항의 글과 법령 조문은 보내지 않는다. 서버가 가진 자료에서 다시 찾아 붙인다.
  function checkForChat() {
    const category = currentCategory();
    const facts = $('factsText').value.trim().slice(0, limits.maxFacts);
    const findings = R.findings.slice(0, 60).map((finding, index) => {
      const group = groupById(finding.group);
      return {
        number: index + 1,
        quote: finding.quote,
        rule_id: finding.rule_id,
        rule_title: finding.rule_title,
        type_label: finding.type_label,
        reason: finding.reason.slice(0, 1000),
        suggestion: finding.suggestion.slice(0, 1000),
        group: finding.group,
        fragment: group.before,
        proposals: group.suggestions.slice(0, 8).map((item) => (item.text + (item.note ? ' ※ ' + item.note : '')).slice(0, 300)),
        decision: decisionText(group).slice(0, 400),
        laws: pickLaws(finding.rule_id, category).map((provision) => provision.id),
      };
    });
    const notes = R.needs_check.slice(0, 60)
      .map((item) => ({ quote: item.quote, question: item.question.slice(0, 1000) }));
    const view = { text: R.text, facts, categoryLabel: categoryLabel(category), findings, notes };
    const revised = finalText && finalText !== R.text ? finalText.slice(0, limits.maxChars * 2) : '';
    return {run:runId, view, payload:chatPayload(view,category,revised)};
  }

  function chatPayload({text, facts, findings, notes}, category, revised) {
    return {
      text, product_facts:facts, category, revised,
      findings: findings.map(({ quote, rule_id, reason, suggestion, group, fragment, proposals, decision }) =>
        ({ quote, rule_id, reason, suggestion, group, fragment, proposals, decision })),
      needs_check: notes.map(({quote, question}) => ({quote, question})),
    };
  }

  // 지적 카드 위의 "챗봇에게 자세히 묻기": 추천 문구까지 다 나온 뒤에 누를 수 있다.
  function syncAskBot() {
    const node = $('askBotBtn');
    node.hidden = usingBuiltin() || !R || (R.findings.length === 0 && R.needs_check.length === 0);
    node.disabled = pending();
  }

  function renderChatAttached() {
    const box = $('chatAttached');
    box.replaceChildren();
    box.hidden = !chatCheck;
    if (!chatCheck) return;
    const { view } = chatCheck;

    const details = el('details', 'laws chat-check');
    details.open = chatCheckOpen;
    details.addEventListener('toggle', () => { if (details.isConnected) chatCheckOpen = details.open; });
    const summary = el('summary');
    const size = [`지적 ${view.findings.length}건`];
    if (view.notes.length) size.push(`따로 확인할 표현 ${view.notes.length}건`);
    summary.append(el('b', null, '점검 결과 '), `${size.join(' · ')} · ${view.categoryLabel}`,
      el('span', 'more', '내용 보기'));

    const body = el('div', 'chat-check-body');
    body.append(el('p', 'chat-check-text', view.text));
    if (view.facts) body.append(el('p', 'how', `상품 정보: ${view.facts}`));
    view.findings.forEach((finding) => {
      const item = el('div', 'chat-check-item');
      const head = el('div', 'chat-check-head');
      head.append(el('span', 'num', String(finding.number)), el('span', 'quote', `"${finding.quote}"`),
        el('span', 'chip', finding.type_label));
      item.append(head, el('div', 'rule-line', `근거: ${finding.rule_id} ${finding.rule_title}`),
        el('div', null, finding.reason));
      const lines = [];
      if (finding.suggestion) lines.push(`고치는 방법: ${finding.suggestion}`);
      if (finding.fragment) lines.push(`고칠 구절: ${finding.fragment}`);
      if (finding.proposals.length) lines.push(`추천 문구: ${finding.proposals.join(' / ')}`);
      if (finding.decision) lines.push(`정한 것: ${finding.decision}`);
      if (finding.laws.length) lines.push(`해당할 수 있는 법령: ${finding.laws.join(', ')}`);
      lines.forEach((line) => item.append(el('div', 'how', line)));
      body.append(item);
    });
    view.notes.forEach((note) => {
      const item = el('div', 'chat-check-item');
      item.append(el('div', 'rule-line', '따로 확인할 표현'), el('div', 'quote', `"${note.quote}"`),
        el('div', 'how', note.question));
      body.append(item);
    });
    details.append(summary, body);

    const row = el('div', 'chat-attached-row');
    row.append(details, button('btn ghost small', '연결 해제', () => {
      chatCheck = null;
      renderChat();
    }));
    box.append(row);
  }

  // 수정안을 받은 그 점검 결과가 아직 화면에 있을 때만 카드의 입력칸에 넣을 수 있다.
  function canUseRewrite(rewrite, run) {
    if (!rewrite.finding || !R || run !== runId || pending()) return false;
    const group = R.groups.find((item) => item.id === rewrite.group);
    return Boolean(group) && group.before === rewrite.before;
  }

  // 수정안을 그 지적 카드의 입력칸에 넣는다. 문구에 반영하는 것(적용)은 판매자가 한다.
  function useRewrite(rewrite) {
    const card = cards.querySelector(`.card[data-n="${rewrite.finding}"]`);
    if (!card) return;
    showTab('check');
    if (card.classList.contains('off')) {
      typeFilter = 'all';
      renderFilters();
      applyFilter();
    }
    openCard(card, true);
    pick(rewrite.group, rewrite.text, card.querySelector('.fix'));
  }

  function rewriteList(rewrites, run) {
    const box = el('div', 'chat-rewrites');
    box.append(el('span', 'sug-label', '수정안'));
    rewrites.forEach((rewrite) => {
      const row = el('div', 'chat-rewrite');
      const text = el('div', 'chat-rewrite-text');
      if (rewrite.finding) {
        const original = el('div', 'chat-original');
        original.append(el('span', null, `지적 ${rewrite.finding}`), el('s', null, rewrite.before));
        text.append(original);
      }
      text.append(el('b', null, rewrite.text));
      const actions = el('div', 'chat-rewrite-actions');
      if (canUseRewrite(rewrite, run)) {
        actions.append(button('btn ghost small', '입력칸에 넣기', () => useRewrite(rewrite)));
      }
      const copy = button('btn ghost small', '복사', async () => {
        try {
          await navigator.clipboard.writeText(rewrite.text);
          copy.textContent = '복사됨';
        } catch (err) {
          copy.textContent = '복사 실패';
        }
        setTimeout(() => { copy.textContent = '복사'; }, 1500);
      });
      actions.append(copy);
      row.append(text, actions);
      box.append(row);
    });
    return box;
  }

  function chatRow(message, fresh) {
    const mine = message.role === 'user';
    const row = el('div', 'chat-msg ' + message.role + (fresh ? ' new' : ''));
    const stack = el('div', 'chat-stack');
    const bubble = el('div', 'chat-bubble');
    const byline = el('div', 'chat-byline');
    if (!mine) byline.append(chatIcon('chatPortrait'), el('b', 'chat-speaker', 'AI 문구 편집자'));
    if (message.time) {
      const time = el('time', 'chat-time', chatClock.format(message.time));
      time.dateTime = message.time.toISOString();
      byline.append(time);
    }
    if (mine) stack.append(bubble, byline);
    else stack.append(byline, bubble);
    row.append(stack);
    if (mine) {
      if (message.images.length) {
        const pictures = el('div', 'chat-pictures');
        message.images.forEach((url, i) => pictures.append(chatPhotoButton(url, i, true)));
        bubble.append(pictures);
      }
      if (message.content) bubble.append(el('div', 'chat-answer', message.content));
      return row;
    }
    if (message.waiting) {
      bubble.classList.add('waiting');
      bubble.append(el('span', null, '답변을 작성하고 있습니다'));
      return row;
    }

    const data = message.data;
    bubble.append(el('div', 'chat-answer', data.answer));
    if (data.rewrites.length) bubble.append(rewriteList(data.rewrites, message.run));

    const refs = el('div', 'chat-refs');
    data.sources.forEach((source) => {
      const chip = button('chat-ref', `${source.rule_id} ${source.title}`, () => openRule(source.rule_id));
      chip.title = '눌러서 기준 보기';
      refs.append(chip);
    });
    data.help.forEach((ref) => {
      refs.append(button('chat-ref', `사용법 · ${ref.title}`, () => openHelp(ref.id)));
    });
    if (refs.childElementCount) {
      refs.prepend(el('span', 'sug-label', '근거'));
      bubble.append(refs);
    }

    // 조문은 서버가 근거 조항과 상품 종류에 맞춰 붙인 것이다. 그 상품에만 적용되는 조문을 앞에 둔다.
    const lawIds = [...new Set(data.sources.flatMap((source) => source.laws))];
    const provisions = LAWS ? lawIds.map((id) => LAWS.byId[id]).filter(Boolean) : [];
    if (provisions.length) {
      bubble.append(lawsBox(provisions.filter((p) => !isCommon(p)).concat(provisions.filter(isCommon))));
    }

    const removed = data.removed_sentences + data.removed_echoes + data.removed_assurances;
    if (removed) {
      bubble.append(el('div', 'chat-note', `서버 검증에서 답의 문장 ${removed}개를 뺐습니다.`));
    }
    if (data.rejected_rewrites.length) {
      const rejected = el('details', 'chat-rejected');
      rejected.append(el('summary', null, `걸러 낸 수정안 ${data.rejected_rewrites.length}개`));
      const list = el('ul');
      data.rejected_rewrites.forEach((item) => list.append(el('li', null, `"${item.text}" — ${item.why}`)));
      rejected.append(list);
      bubble.append(rejected);
    }
    bubble.append(el('div', 'model-used', data.meta.mode === 'mock'
      ? '모의 응답 · ' + data.meta.prompt_profile : data.meta.prompt_profile + ' · ' + resultInstructions(data.meta)));
    return row;
  }

  function showChatLatest() {
    chatLatest.hidden = !chatMessages.length || chatLog.scrollHeight - chatLog.clientHeight - chatLog.scrollTop < 60;
  }

  function renderChat(fresh = false) {
    renderChatAttached();
    const empty = chatMessages.length === 0;
    const rows = [];
    let day = '';
    for (const message of chatMessages) {
      const date = chatDay.format(message.time);
      if (day !== date) rows.push(el('div', 'chat-date', date));
      day = date;
      rows.push(chatRow(message, fresh && message === chatMessages.at(-1)));
    }
    if (chatBusy) rows.push(chatRow({ role: 'assistant', waiting: true }, true));
    chatPanel.classList.toggle('is-empty', empty);
    chatStarters.replaceChildren();
    if (!chatBusy && !usingBuiltin()) {
      const questions = empty ? CHAT_STARTERS : (chatCheck ? CHAT_FOLLOW_UPS : []);
      for (const [question, icon, topic] of questions) {
        const quick = button('chat-quick', '', () => sendChat(question));
        if (topic) {
          const label = el('b', 'chat-topic', topic);
          label.prepend(chatIcon(null, icon));
          quick.append(label);
        }
        quick.append(el('span', null, question), chatIcon('chatArrow'));
        chatStarters.append(quick);
      }
    }
    chatWelcome.hidden = !empty && !usingBuiltin();
    rows.push(chatWelcome);
    rows.push(chatStarters);
    chatLog.replaceChildren(...rows);
    syncChatControls();
    // 짧은 답변은 맨 아래로, 긴 답변은 첫 줄을 읽을 수 있도록 질문부터 표시한다.
    const asked = [...chatLog.querySelectorAll('.chat-msg.user')].pop();
    if (empty) chatLog.scrollTop = 0;
    else if (chatBusy || usingBuiltin()) chatLog.scrollTop = chatLog.scrollHeight;
    else if (asked) {
      const reply = asked.nextElementSibling;
      const seeAnswer = reply ? reply.offsetTop - Math.min(116, chatLog.clientHeight * .25) : 0;
      chatLog.scrollTop = Math.max(0, asked.offsetTop - 16, seeAnswer);
    }
    showChatLatest();
  }

  // 답에 딸린 수정안은 화면에는 따로 보이지만 대화 글에는 없다. 다음 질문에서 AI가 알 수 있게 붙여 보낸다.
  function chatContent(message) {
    if (message.role === 'user') return message.content || '사진 속 문구를 읽고 오해할 만한 표현과 고치는 방법을 알려 주세요.';
    if (message.data.rewrites.length === 0) return message.content;
    const shown = message.data.rewrites
      .map((rewrite) => `${rewrite.finding ? `지적 ${rewrite.finding}: ` : ''}${rewrite.text}`).join(' / ');
    return `${message.content}\n(함께 낸 수정안: ${shown})`;
  }

  function startChat(attached) {
    chatId += 1;
    chatMessages = [];
    chatPreparing = false;
    chatImages = [];
    chatInput.value = '';
    updateChatCount();
    renderChatImages();
    chatCheck = attached;
    chatCheckOpen = false;
    chatBusy = false;
    showError($('chatError'), '');
    renderChat();
  }

  async function sendChat(preset) {
    if (usingBuiltin() || chatBusy || chatPreparing) return;
    const errorNode = $('chatError');
    showError(errorNode, '');
    const question = (preset === undefined ? chatInput.value : preset).trim();
    // 전송 후에 붙인 사진이 이전 대화에 섞이지 않도록 배열을 분리한다.
    const images = preset === undefined ? [...chatImages] : [];
    if (images.length) {
      const reason = chatVisionError();
      if (reason) return showError(errorNode, reason);
    }
    if (!question && !images.length) {
      chatInput.focus();
      return;
    }
    if (question.length > limits.maxQuestion) {
      showError(errorNode, `질문이 너무 깁니다. ${limits.maxQuestion}자 이하로 줄여 주세요.`);
      return;
    }
    // 붙여 둔 점검 결과가 지금 화면의 점검이면, 그 사이 카드에서 정한 내용까지 넣어 새로 만든다.
    if (chatCheck && chatCheck.run === runId && R && !pending()) chatCheck = checkForChat();

    const id = chatId;
    const run = chatCheck ? chatCheck.run : 0;
    chatMessages.push({ role: 'user', content: question, images, time: new Date() });
    if (images.length) {
      chatImages = [];
      renderChatImages();
    }
    if (preset === undefined) {
      chatInput.value = '';
      updateChatCount();
    }
    chatBusy = true;
    saveSoon();
    renderChat(true);
    try {
      const data = await api('/api/chat', {
        ...(images.length ? { images } : {}),
        messages: chatMessages.slice(-CHAT_SENT_AT_ONCE)
          .map((message) => ({ role: message.role, content: chatContent(message).slice(0, 6000) })),
        check: chatCheck ? chatCheck.payload : null,
      });
      if (id !== chatId) return;
      chatMessages.push({ role: 'assistant', content: data.answer, data, run, time: new Date() });
    } catch (err) {
      if (id !== chatId) return;
      // 답을 받지 못한 질문은 대화에서 빼고 입력칸에 돌려놓는다.
      chatMessages.pop();
      if (images.length) {
        chatImages = images;
        renderChatImages();
      }
      if (!chatInput.value.trim()) {
        chatInput.value = question;
        updateChatCount();
      }
      showError(errorNode, err.message);
    } finally {
      if (id === chatId) {
        chatBusy = false;
        renderChat(errorNode.hidden);
        saveSoon();
      }
    }
  }

  // "챗봇에게 자세히 묻기": 새 대화를 열고, 점검 결과 전체를 붙여 지적을 설명해 달라고 묻는다.
  function askBot() {
    if (!R || pending()) return;
    const count = R.findings.length;
    startChat(checkForChat());
    showTab('chat');
    sendChat(count > 0
      ? `이 점검 결과의 지적 ${count}건을 하나씩 자세히 설명해 주세요. 왜 문제가 될 수 있는지와 어떻게 고치면 좋은지 알려 주세요.`
      : '이 점검 결과에서 따로 확인할 표현을 자세히 설명해 주세요. 무엇을 확인하면 되는지 알려 주세요.');
  }

  // 챗봇 탭을 열 때: 수정안의 "입력칸에 넣기"는 점검 화면의 상태에 따라 달라지므로 다시 그린다.
  function openChat() {
    renderChat();
    sizeChatInput();
    if (!usingBuiltin() && !matchMedia('(pointer: coarse)').matches) chatInput.focus({ preventScroll: true });
  }

  $('chatSettings').addEventListener('click', () => openSettings());
  $('chatImageBtn').addEventListener('click', () => {
    const reason = chatVisionError();
    if (reason) return showError($('chatError'), reason);
    $('chatImageInput').click();
  });
  $('chatImageInput').addEventListener('change', event => {
    const files = Array.from(event.target.files);
    event.target.value = '';
    attachChatFiles(files);
  });
  watchDrop(chatPanel, attachChatFiles);
  document.addEventListener('paste', event => {
    if ($('tab-chat').hidden || document.querySelector('dialog[open]') || usingBuiltin()) return;
    const files = Array.from(event.clipboardData?.files || []);
    if (!files.length) return;
    event.preventDefault();
    attachChatFiles(files);
  });
  $('chatReuse').addEventListener('click', () => {
    const url = chatPhoto.querySelector('img').src;
    chatPhoto.close();
    const reason = chatVisionError();
    if (reason) return showError($('chatError'), reason);
    if (chatImages.length >= modelInfo.max_chat_images) {
      return showError($('chatError'), '한 번에 사진을 ' + modelInfo.max_chat_images + '장까지 첨부할 수 있어요.');
    }
    if (!chatImages.includes(url)) chatImages.push(url);
    showError($('chatError'), '');
    renderChatImages();
    chatInput.focus({ preventScroll: true });
  });
  $('chatPhotoClose').addEventListener('click', () => chatPhoto.close());
  chatPhoto.addEventListener('click', event => { if (event.target === chatPhoto) chatPhoto.close(); });
  chatPhoto.addEventListener('close', () => chatPhoto.querySelector('img').removeAttribute('src'));
  chatLog.addEventListener('scroll', showChatLatest, { passive: true });
  chatLatest.addEventListener('click', () => chatLog.scrollTo({ top: chatLog.scrollHeight, behavior: reduced ? 'instant' : 'smooth' }));
  new ResizeObserver(showChatLatest).observe(chatLog);
  $('askBotBtn').addEventListener('click', askBot);
  $('chatSendBtn').addEventListener('click', () => sendChat());
  $('chatResetBtn').addEventListener('click', () => {
    startChat(null);
    if (!usingBuiltin()) chatInput.focus({ preventScroll: true });
  });
  chatInput.addEventListener('input', updateChatCount);
  chatInput.addEventListener('keydown', (event) => {
    // 한글을 조합하는 중의 Enter는 글자를 확정하는 것이므로 넘긴다.
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    sendChat();
  });
  if (location.hash === '#chat') showTab('chat');
  else renderChat();

  // ------------------------------------------------------------ 작업 저장 및 이어하기

  // 화면의 데이터만 보관한다. 연결 키, 서버 상태, 모델 지침과 설정은 기기에 남긴다.
  function captureWork() {
    const waiting = chatBusy ? chatMessages.at(-1) : null;
    const result = R && !pending() ? R : null;
    const open = cards.querySelector('.card.open');
    const details = [...cards.querySelectorAll('details')].flatMap((d,i) => d.open ? [i] : []);
    return {
      tab: tabs.querySelector('.active')?.dataset.tab || 'check', run: runId,
      single: {
        text: copyText.value, facts: factsText.value, category: categorySelect.value,
        editing: !result || !$('editBox').hidden, result, decisions, drafts, notes: draftNotes,
        filter: typeFilter, open: open?.dataset.n || '', details, process: $('processBox').open,
        interrupted: checkBtn.disabled && !result, note: suggestNote,
      },
      batch: {
        text: batchText.value, sources: batchSources, open: !batchEditor.hidden,
        report: batchMonitor.hidden ? null : batchReport,
      },
      chat: {
        messages: waiting ? chatMessages.slice(0,-1) : chatMessages,
        draft: chatInput.value || waiting?.content || '', photos: waiting?.images?.length ? waiting.images : chatImages,
        link: chatCheck || null, open: chatCheckOpen,
      },
    };
  }

  function restoreBatch(b) {
    batchText.value = b?.text || '';
    batchSources = b?.sources || [];
    trackedValue = batchSources.length ? batchText.value : '';
    beforeEdit = null;
    batchReport = b?.report || null;
    batchRows.replaceChildren();
    $('batchMap').replaceChildren();
    $('batchActive').replaceChildren();
    batchMonitor.hidden = $('batchResult').hidden = $('batchEdit').hidden = $('batchBars').hidden = true;
    $('batchImageNote').hidden = true;
    batchBtn.textContent = '한꺼번에 점검';
    showError($('batchError'), '');
    updateBatchCount();
    showBatchEditor(true);
    if (!batchReport) return;
    const entries = makeBatchEntries(splitBatch());
    const {items, types, caption, elapsed} = batchReport;
    if (!items.some(Boolean)) {
      $('batchMap').replaceChildren();
      batchReport = null;
      return;
    }
    entries.forEach((entry,i) => {
      if (items[i]) addBatchRow(entry,items[i]);
      else entry.tile.dataset.state = 'stopped';
    });
    $('batchMap').style.setProperty('--tiles', Math.min(entries.length,10));
    $('batchModel').textContent = caption;
    $('batchElapsed').textContent = elapsed;
    batchMonitor.hidden = $('batchEdit').hidden = false;
    showBatchBars({by_type:types});
    updateBatchMeter(entries,items.every(Boolean) ? 'complete' : 'stopped');
    showBatchEditor(b.open);
    batchBtn.textContent = '다시 점검';
  }

  async function restoreWork(data) {
    const a = data?.single, c = data?.chat;
    // 기존 요청·카드 이동 타이머와 저장 파일 안 점검 번호를 서로 분리한다.
    const id = ++runId;
    stopScan();
    resetResult();
    showError($('checkError'), '');
    $('imageNote').hidden = true;
    $('resultPanel').classList.remove('no-findings');
    $('resultEmpty').hidden = !!a?.result;
    copyText.value = a?.text || '';
    factsText.value = a?.facts || '';
    categorySelect.value = a?.category || '';
    if (categorySelect.selectedIndex < 0) categorySelect.value = '';
    updateCharCount();
    updateFactsCount();
    setMode(a?.editing === false && a.result ? 'view' : 'edit');
    builtinRun = a?.result ? a.result.meta.mode === 'builtin' : usingBuiltin();
    setStep(-1);
    if (a?.result) {
      decisions = a.decisions;
      drafts = a.drafts;
      draftNotes = a.notes;
      typeFilter = a.filter;
      suggestNote = a.note || '';
      showRetrieved(a.result.retrieved,id);
      await showFindings(a.result,id,true);
      refresh();
      applyFilter();
      cards.querySelectorAll('.card').forEach(node => node.classList.toggle('open',node.dataset.n === a.open));
      cards.querySelectorAll('details').forEach((node,i) => { node.open = a.details.includes(i); });
      $('processBox').open = !!a.process;
      if (suggestNote) showError($('copyError'),suggestNote);
      setStep(4);
      $('stepNote').textContent = '저장한 점검 결과 · 지적 ' + R.findings.length + '건';
    } else if (a?.interrupted) {
      $('stepNote').textContent = '점검 전 입력을 복원했습니다. 점검을 시작해 주세요.';
    }
    restoreBatch(data?.batch);
    chatId++;
    chatBusy = chatPreparing = false;
    chatCheckOpen = !!c?.open;
    chatCheck = c?.link || null;
    // 현재 점검에 연결됐던 답만 새 카드로 옮길 수 있다.
    const linkRun = run => run && run === data?.run && R ? id : 0;
    if (chatCheck) {
      chatCheck.run = linkRun(chatCheck.run);
      if (chatCheck.run) chatCheck = checkForChat();
      else {
        // 지나간 점검에 대한 추가 질문도 화면에서 볼 수 있는 항목으로 다시 구성한다.
        const {view, payload} = chatCheck;
        chatCheck = {run:0, view, payload: chatPayload(view, payload.category, payload.revised)};
      }
    }
    chatMessages = (c?.messages || []).map(m => ({
      ...m, time: new Date(m.time), ...(m.role === 'assistant' ? {run: linkRun(m.run), content:m.data.answer} : {}),
    }));
    chatInput.value = c?.draft || '';
    chatImages = c?.photos || [];
    showError($('chatError'), '');
    updateChatCount();
    renderChatImages();
    showTab(data?.tab || 'check');
    if (data?.tab !== 'chat') renderChat();
    window.scrollTo(0,0);
  }

  function workBusy() {
    return checkBtn.disabled || batchBtn.disabled || chatBusy || chatPreparing ||
      [...Object.values(IMAGE_BUTTONS),'batchImageBtn'].some(id => $(id).disabled && !usingBuiltin());
  }

  // ------------------------------------------------------------ 시작

  categorySelect.addEventListener('change', syncCategory);
  // 세 자료를 한꺼번에 요청한다. 점검 기준은 법령 자료가 있어야 그릴 수 있어서, 받아 두기만 하고 그리는 것은 뒤에 한다.
  const healthReady = loadHealth();
  const rulesRequest = api('/api/guidelines');
  rulesRequest.catch(() => {});
  const rulesReady = loadLaws().then(() => loadRules(rulesRequest));
  shelf = window.createWorkShelf({
    ready: Promise.all([healthReady, rulesReady]),
    capture: captureWork, restore: restoreWork, busy: workBusy, toast: notifyModel,
  });
  for (const node of [copyText, factsText, batchText, chatInput]) node.addEventListener('input', saveSoon);
  categorySelect.addEventListener('change', saveSoon);
  for (const page of [checkTab, $('tab-batch'), $('tab-chat')]) {
    page.addEventListener('click', saveSoon);
    page.addEventListener('toggle', saveSoon, true);
  }
})();
