// Passes lines from the Otter page to the Copilot app on this computer (only 127.0.0.1).
const URL = "http://127.0.0.1:47613/line";
chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg && msg.type === "line") {
    fetch(URL, {method: "POST", headers: {"Content-Type": "application/json", "X-PBD-Copilot": "1"},
                body: JSON.stringify({source: "Otter", speaker: msg.speaker, text: msg.text})})
      .then(r => r.json()).then(d => {
        chrome.action.setBadgeText({text: d.listening ? "ON" : "", tabId: sender.tab && sender.tab.id});
        chrome.action.setBadgeBackgroundColor({color: "#04849E"});
        reply({ok: true, listening: d.listening});
      })
      .catch(() => { chrome.action.setBadgeText({text: ""}); reply({ok: false}); });
    return true;   // reply comes later
  }
});
