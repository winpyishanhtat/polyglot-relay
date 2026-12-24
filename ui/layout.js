// Presentation controls keep the existing room, recording and history workflows intact.
(() => {
  const main = document.querySelector('main');
  const history = document.querySelector('.history-section');
  history.id = 'history-view';
  const dashboard = document.createElement('div');
  dashboard.id = 'dashboard-view';
  for (const section of [...main.children]) if (section !== history) dashboard.append(section);
  main.prepend(dashboard);
  history.hidden = true;

  const nav = document.createElement('nav');
  nav.className = 'view-navigation'; nav.setAttribute('aria-label', 'Main navigation');
  for (const [name, panel] of [['Dashboard', dashboard], ['History', history]]) {
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = name;
    button.setAttribute('aria-controls', panel.id);
    button.setAttribute('aria-pressed', String(panel === dashboard));
    button.addEventListener('click', () => {
      dashboard.hidden = panel !== dashboard; history.hidden = panel !== history;
      for (const item of nav.children) item.setAttribute('aria-pressed', String(item === button));
      window.scrollTo({top: 0, behavior: 'smooth'});
    });
    nav.append(button);
  }
  document.querySelector('.topbar').append(nav);

  const network = document.querySelector('.network-section');
  const details = document.createElement('details'); details.className = 'network-disclosure';
  const summary = document.createElement('summary'); summary.textContent = 'Network pulse';
  details.append(summary, network, document.querySelector('.activity-section'));
  dashboard.append(details);

  const composer = document.querySelector('#composer');
  const choice = document.createElement('div'); choice.className = 'input-choice';
  choice.setAttribute('role', 'group'); choice.setAttribute('aria-label', 'Choose input type');
  const speech = [...composer.querySelectorAll('.upload-row, .record-row, #record-preview')];
  const text = document.querySelector('#text-form');
  const shared = [...composer.querySelectorAll('.source-row, .composer-footer')];
  [...speech, text, ...shared].forEach(el => { el.hidden = true; });
  const selectMode = (mode, focus = false) => {
    // Keep the recording controls accessible while capture is active.
    if (mode === 'Text' && document.querySelector('#record-timer').hidden === false) return;
    speech.forEach(el => { if (el.id !== 'record-preview') el.hidden = mode !== 'Speech'; });
    text.hidden = mode !== 'Text'; shared.forEach(el => { el.hidden = false; });
    for (const item of choice.children) item.setAttribute('aria-pressed', String(item.dataset.mode === mode));
    document.querySelector('label[for="source-lang"]').textContent = mode === 'Text' ? 'Written in' : 'Speaking in';
    if (mode === 'Text' && focus) document.querySelector('#caption-text').focus();
  };
  for (const mode of ['Speech', 'Text']) {
    const button = document.createElement('button'); button.type = 'button'; button.className = 'button secondary';
    button.dataset.mode = mode;
    const title = document.createElement('strong'); title.textContent = mode;
    const description = document.createElement('span');
    description.textContent = mode === 'Speech' ? 'Record or upload a file' : 'Type or paste a message';
    button.append(title, description);
    button.setAttribute('aria-pressed', 'false');
    button.addEventListener('click', () => selectMode(mode, true));
    choice.append(button);
  }
  composer.querySelector('.panel-heading').after(choice);
  choice.after(composer.querySelector('.source-row'));
  selectMode('Speech');
  document.querySelector('label[for="caption-text"]').textContent = 'Your message';
  document.querySelector('#lede-text').textContent = 'Choose speech or text, then follow your message across nine languages.';
  const steps = document.querySelector('.pipeline-steps');
  steps.setAttribute('aria-live', 'polite');
  window.updateJourney = (data) => {
    const targets = (data.chunks || []).flatMap(c => Object.values(c.targets));
    const count = statuses => targets.filter(t => statuses.includes(t.status)).length;
    const busy = data.media?.status === 'transcribing' || data.recording;
    const states = [
      ['Input', busy ? 'In progress' : targets.length ? 'Received' : 'Ready', busy ? 'amber' : 'neutral'],
      ['Queued', count(['awaiting_broker', 'queued', 'retrying', 'quota_wait']), 'blue'],
      ['Translating', count(['processing', 'translating']), 'amber'],
      ['Complete', count(['completed', 'source']), 'green'],
      ['Needs attention', count(['failed', 'unavailable', 'interrupted']) + (data.media?.status === 'failed' ? 1 : 0), 'rose'],
    ];
    steps.replaceChildren(...states.map(([label, value, color]) => {
      const chip = document.createElement('span');
      chip.className = `journey-chip tone-${color}`;
      chip.setAttribute('aria-label', `${label}: ${value}`);
      const name = document.createElement('span'); name.textContent = label;
      const number = document.createElement('strong'); number.textContent = value;
      chip.append(name, number); return chip;
    }));
  };
  window.updateJourney({});
})();
