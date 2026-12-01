(() => {
  'use strict';

  const widgets = window.PortfolioEditorWidgets;
  const { decorateVisibility, prototypeFrame, showPoll } = window.PortfolioEditorLive;
  const stage = document.getElementById('audience-stage');
  const frame = stage.querySelector('iframe');
  const status = document.getElementById('audience-status');
  const pollPanel = document.getElementById('audience-poll');
  const preview = document.getElementById('audience-prototype-dialog');
  const play = document.getElementById('audience-prototype');
  const target = frame.contentDocument;
  const deck = target.createElement('main');
  deck.id = 'deck';
  deck.className = 'portfolio-presenting';
  target.body.replaceChildren(deck);
  let voter = crypto.randomUUID();
  let answers = {};
  let key, activityKey, activityIdentity;
  let activities = [];
  let selections = {};
  const activityBusy = new Set();
  const activityErrors = new Map();
  function loadVoter(identity) {
    if (identity === activityIdentity) return;
    activityIdentity = identity;
    key = 'portfolio-poll:' + (identity || location.pathname);
    activityKey = 'portfolio-widgets:' + (identity || location.pathname);
    answers = {};
    selections = {};
    try {
      const saved = JSON.parse(localStorage.getItem(key));
      if (saved?.voter) {
        voter = saved.voter;
        answers = saved.answers || {};
      }
      const cards = JSON.parse(localStorage.getItem(activityKey));
      if (cards && typeof cards === 'object' && !Array.isArray(cards)) selections = cards;
      localStorage.setItem(key, JSON.stringify({ voter, answers }));
    } catch { /* Use browser-session identity if storage is unavailable. */ }
  }

  let doc;
  let numberingSlides;
  let slide;
  let live;
  let results;
  let event = -1;
  let revision = -1;
  let renderedRevision = -1;
  let selectedId;
  let busy = false;
  let votingSignature, paintedWidgets, paintedSection, cueKey, cueTime;

  const fitSlide = () => window.PortfolioSlideViewport.fitScreen(frame,stage,deck);
  new ResizeObserver(fitSlide).observe(stage);

  async function vote(index) {
    if (busy || !slide?.presentation?.poll) return;
    const { id } = slide.presentation.poll;
    busy = true;
    renderPoll();
    try {
      const response = await fetch('vote', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ poll: id, voter, option: index }) });
      if (!response.ok) throw new Error();
      answers[id] = index;
      try { localStorage.setItem(key, JSON.stringify({ voter, answers })); } catch { /* In-memory voting remains active. */ }
    } catch {
      status.textContent = '투표를 등록하지 못했습니다. 현재 장표에서 다시 시도해 주세요.';
    } finally {
      busy = false;
      renderPoll();
    }
  }

  function renderPoll() {
    const poll = slide?.presentation?.poll;
    const signature = JSON.stringify([poll, results, poll && answers[poll.id], busy]);
    if (signature === votingSignature) return;
    votingSignature = signature;
    showPoll(pollPanel, poll, results, vote, poll ? answers[poll.id] : -1, busy);
  }

  async function choose(widget, index) {
    const slideId = slide?.id;
    if (!slideId || !slide.presentation?.widgets?.some(item => item.id === widget.id)) return;
    const identity = slideId + ':' + widget.id;
    if (activityBusy.has(identity)) return;
    const result = activities.find(row => row.id === widget.id && row.slide === slideId);
    if (widget.kind === 'alignment' && result?.closed) return;
    const option = widget.kind === 'stamps' && selections[identity] === index ? null : index;
    activityBusy.add(identity);
    activityErrors.delete(identity);
    drawWidgets();
    try {
      const response = await fetch('activity-vote', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slide: slideId, widget: widget.id, voter, option }) });
      if (!response.ok) throw new Error();
      if (option === null) delete selections[identity];
      else selections[identity] = option;
      try { localStorage.setItem(activityKey, JSON.stringify(selections)); } catch { /* Keep reactions for the current visit. */ }
    } catch {
      activityErrors.set(identity, '응답을 등록하지 못했습니다. 다시 시도해 주세요.');
    } finally {
      activityBusy.delete(identity);
      drawWidgets();
    }
  }

  function drawWidgets() {
    if (!slide || !deck.firstElementChild) return;
    const section = widgets.onScreen(frame);
    const list = slide.presentation?.widgets;
    const results = activities.filter(row => row.slide === slide.id);
    const choice = id => selections[slide.id + ':' + id];
    const pending = new Set();
    const errors = new Map();
    for (const { id } of list || []) {
      const key = slide.id + ':' + id;
      if (activityBusy.has(key)) pending.add(id);
      if (activityErrors.has(key)) errors.set(id, activityErrors.get(key));
    }
    const signature = JSON.stringify([list, results, list?.map(({ id }) => choice(id)), [...pending], [...errors]]);
    if (section === paintedSection && signature === paintedWidgets) return;
    paintedSection = section;
    paintedWidgets = signature;
    widgets.draw(section, list, { results, vote: choose, choice, pending, errors });
  }

  let removeYouTube;
  function draw() {
    const index = live && doc?.slides.findIndex(item => item.id === live.slide);
    slide = typeof index === 'number' && index >= 0 ? doc.slides[index] : undefined;
    if (!slide) {
      frame.hidden = true;
      window.PortfolioObjectMotion.clear(deck);
      widgets.onScreen(frame).replaceChildren();
      paintedSection = undefined;
      removeYouTube?.();
      deck.replaceChildren();
      selectedId = undefined;
      play.disabled = true;
      if (preview.open) preview.close();
      status.textContent = '발표 시작을 기다리는 중입니다.';
      renderPoll();
      return;
    }
    let previous;
    if (selectedId !== slide.id || renderedRevision !== revision) {
      if (selectedId !== slide.id) {
        previous = deck.firstElementChild;
        if (preview.open) preview.close();
      }
      selectedId = slide.id;
      renderedRevision = revision;
      const view = window.PortfolioEditorPresentation.slideSection(target, slide, index, true, numberingSlides);
      for (const video of deck.querySelectorAll('video')) video.pause();
      deck.replaceChildren(view);
      frame.hidden = false;
      fitSlide();
      removeYouTube?.();
      removeYouTube = window.PortfolioYouTube.mount(view, frame, stage);
      window.PortfolioEditorPresentation.playVideos?.(view);
    }
    decorateVisibility(deck, live.step, { started: cueTime, instant: live.settled === true });
    play.disabled = !slide.presentation?.prototype || slide.presentation.prototypeOptions?.audience === false;
    status.textContent = slide.title;
    renderPoll();
    drawWidgets();
    if (previous) {
      window.PortfolioSlideMotion?.play(previous, deck.firstElementChild, slide.presentation);
      window.PortfolioObjectMotion.clear(previous);
    }
  }

  play.addEventListener('click', () => {
    if (!play.disabled && prototypeFrame(preview.querySelector('.live-prototype'), slide?.presentation?.prototype, slide?.presentation?.prototypeOptions)) preview.showModal();
  });
  document.getElementById('audience-prototype-close').addEventListener('click', () => preview.close());
  preview.addEventListener('close', () => preview.querySelector('.live-prototype').replaceChildren());

  async function read() {
    let remaining = true;
    try {
      const res = await fetch('state?after=' + event + '&revision=' + revision, { cache: 'no-store' });
      if (res.status === 404) {
        remaining = false;
        live = null;
        draw();
        status.textContent = '발표 공유가 종료됐습니다.';
        return;
      }
      if (!res.ok) throw new Error();
      const data = await res.json();
      loadVoter(data.activityIdentity || location.pathname);
      event = data.event;
      revision = data.revision;
      live = data.live;
      const key = live && JSON.stringify([live.slide, live.step, live.started]);
      if (key !== cueKey) {
        cueKey = key;
        cueTime = live && (Number.isFinite(data.motionElapsed) ? Date.now() - data.motionElapsed : live.started);
      }
      results = data.results;
      activities = data.activities || [];
      if (data.document) {
        doc = window.PortfolioIO.fromModel(data.document, true);
        // The room omits hidden slides. Preserve a row break even when a whole intervening row was hidden.
        let row = 0;
        numberingSlides = data.document.slides.map(slide => {
          if (slide.startsNumberRow) row++;
          return {id:slide.id, section:row};
        });
        const style = target.createElement('style');
        style.textContent = doc.css + window.PortfolioEditorTheme.rules(doc.slides) +
          'html,body{width:1440px;height:900px;margin:0;overflow:hidden}';
        target.head.replaceChildren(style);
      }
      draw();
    } catch {
      status.textContent = '발표에 다시 연결하는 중입니다.';
      await new Promise(resolve => window.setTimeout(resolve, 1250));
    } finally {
      if (remaining) window.setTimeout(read, 75);
    }
  }
  read();
})();
