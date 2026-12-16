// Watches Otter's live transcript and sends each finished piece of speech, with the speaker's
// name, to PBD Call Copilot. Only text that appears after the page opened is sent.
(() => {
  const ROW = '[data-testid="transcript-bubble-row"]';
  const sent = new Map();      // block id -> text already sent
  const changed = new Map();   // block id -> [text, time it last changed]
  let baseline = false, lastSpeaker = "";
  const STABLE_MS = 3000;      // the newest block counts as finished after 3 s without change

  function rows() {
    return [...document.querySelectorAll(ROW)].map(r => {
      const nameEl = r.querySelector('[data-testid="speaker-name"]');
      const name = nameEl ? nameEl.innerText.trim() : "";
      if (name) lastSpeaker = name;
      const bubble = r.querySelector('[data-id="transcript-bubble"]');
      const id = (bubble && bubble.getAttribute("data-uuid")) || r.id;
      return {id, speaker: name || lastSpeaker, text: bubble ? bubble.innerText.replace(/\s+/g, " ").trim() : ""};
    }).filter(r => r.id && r.text);
  }

  function send(speaker, text) {
    try { chrome.runtime.sendMessage({type: "line", speaker, text}, () => void chrome.runtime.lastError); }
    catch (e) { /* extension reloaded: page needs a refresh */ }
  }

  function tick() {
    const all = rows();
    if (!baseline) {             // what's already on the page is history, not live speech
      all.forEach(r => sent.set(r.id, r.text));
      baseline = true;
      return;
    }
    const now = Date.now();
    all.forEach((r, i) => {
      const prev = changed.get(r.id);
      if (!prev || prev[0] !== r.text) changed.set(r.id, [r.text, now]);
      const done = i < all.length - 1 || now - changed.get(r.id)[1] >= STABLE_MS;
      if (!done) return;
      const old = sent.get(r.id) || "";
      if (r.text === old) return;
      // new words added to the block: send only those; a rewritten block: send it again whole
      const fresh = r.text.startsWith(old) ? r.text.slice(old.length).trim() : r.text;
      sent.set(r.id, r.text);
      if (fresh) send(r.speaker, fresh);
    });
  }

  setInterval(tick, 1000);
})();
