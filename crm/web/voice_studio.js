/* Unstop Live Gemini Voice Studio
 * Real-time bidirectional browser voice client over WS /api/cms/v1/unhold/live/{account_id}
 * - Mic capture: Web Audio API -> downsampled 16 kHz Int16 PCM -> base64 JSON frames
 * - Speaker playback: incoming 24 kHz Int16 PCM -> gapless AudioBuffer queue + barge-in flush
 * - Live streaming transcript (CUSTOMER / AGENT) + real-time Tool & Created Issues panel
 */
(function () {
  "use strict";

  const studio = {
    ws: null,
    sessionId: null,
    accountId: null,
    mode: "INBOUND",
    micStream: null,
    recCtx: null,
    processor: null,
    sourceNode: null,
    playCtx: null,
    nextPlayTime: 0,
    activeSources: [],
    muted: false,
    connected: false,
    inDraft: "",
    outDraft: "",
  };

  function _esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function floatTo16kPcmBase64(float32, inputSampleRate) {
    const targetRate = 16000;
    const ratio = inputSampleRate / targetRate;
    const outLen = Math.max(1, Math.floor(float32.length / ratio));
    const buf = new ArrayBuffer(outLen * 2);
    const view = new DataView(buf);
    for (let i = 0; i < outLen; i++) {
      const idx = Math.min(float32.length - 1, Math.floor(i * ratio));
      const s = Math.max(-1, Math.min(1, float32[idx]));
      view.setInt16(i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin);
  }

  function flushPlayback() {
    studio.activeSources.forEach((src) => {
      try { src.stop(); } catch (_) {}
    });
    studio.activeSources = [];
    if (studio.playCtx) {
      studio.nextPlayTime = studio.playCtx.currentTime;
    }
  }

  function playPcm24kBase64(b64) {
    if (!studio.playCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      studio.playCtx = new AudioCtx({ sampleRate: 24000 });
      studio.nextPlayTime = studio.playCtx.currentTime;
    }
    if (studio.playCtx.state === "suspended") {
      studio.playCtx.resume().catch(() => {});
    }
    const bin = atob(b64);
    const len = bin.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    const view = new DataView(bytes.buffer);
    const sampleCount = Math.floor(len / 2);
    if (!sampleCount) return;

    const audioBuf = studio.playCtx.createBuffer(1, sampleCount, 24000);
    const channel = audioBuf.getChannelData(0);
    for (let i = 0; i < sampleCount; i++) {
      channel[i] = view.getInt16(i * 2, true) / 32768;
    }
    const src = studio.playCtx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(studio.playCtx.destination);
    const now = studio.playCtx.currentTime;
    if (studio.nextPlayTime < now) studio.nextPlayTime = now + 0.02;
    src.start(studio.nextPlayTime);
    studio.nextPlayTime += audioBuf.duration;
    studio.activeSources.push(src);
    src.onended = () => {
      studio.activeSources = studio.activeSources.filter((x) => x !== src);
    };
  }

  function setStatus(text, tone) {
    const el = document.getElementById("vs-status");
    if (!el) return;
    const bg = tone === "ok" ? "rgba(16,185,129,0.14)" : (tone === "warn" ? "rgba(245,158,11,0.14)" : (tone === "danger" ? "rgba(239,68,68,0.14)" : "var(--paper)"));
    const fg = tone === "ok" ? "#059669" : (tone === "warn" ? "#D97706" : (tone === "danger" ? "#DC2626" : "var(--ink-soft)"));
    el.textContent = text;
    el.style.background = bg;
    el.style.color = fg;
  }

  function appendTranscript(speaker, text) {
    const feed = document.getElementById("vs-transcript");
    if (!feed || !text || !text.trim()) return;
    const empty = feed.querySelector(".vs-empty");
    if (empty) empty.remove();
    const row = document.createElement("div");
    row.style.cssText = `padding:8px 11px;border-radius:9px;border:1px solid var(--line);background:${
      speaker === "CUSTOMER" ? "var(--surface)" : (speaker === "SYSTEM" ? "var(--paper)" : "rgba(27,77,255,0.06)")
    }`;
    row.innerHTML = `<div style="display:flex;justify-content:space-between;font-size:11px;margin-bottom:3px">
      <strong class="mono">${_esc(speaker)}</strong>
      <span class="muted mono">${new Date().toLocaleTimeString()}</span>
    </div><div style="white-space:pre-wrap;font-size:13px;line-height:1.45">${_esc(text)}</div>`;
    feed.appendChild(row);
    feed.scrollTop = feed.scrollHeight;
  }

  function appendAction(name, result, srId) {
    const feed = document.getElementById("vs-actions");
    if (!feed) return;
    const empty = feed.querySelector(".vs-empty");
    if (empty) empty.remove();
    const row = document.createElement("div");
    row.style.cssText = "padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--surface)";
    const ok = result && result.ok !== false;
    const statusText = result?.status || result?.decision || (ok ? "OK" : (result?.error || "ERROR"));
    const badgeColor = srId ? "#059669" : (ok ? "#1B4DFF" : "#DC2626");
    row.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:4px">
      <strong class="mono" style="font-size:12px">${_esc(name)}</strong>
      <span class="mono" style="font-size:11px;padding:2px 7px;border-radius:99px;background:var(--paper);color:${badgeColor};font-weight:600">${_esc(statusText)}</span>
    </div>
    ${srId ? `<div style="font-size:12px;margin-bottom:3px"><strong>Issue Created:</strong> <code class="mono">${_esc(srId)}</code></div>` : ""}
    <div class="muted" style="font-size:11.5px;word-break:break-word">${_esc(JSON.stringify(result || {}).slice(0, 180))}</div>`;
    feed.appendChild(row);
    feed.scrollTop = feed.scrollHeight;
  }

  function updateButtons() {
    const startBtn = document.getElementById("vs-start-btn");
    const muteBtn = document.getElementById("vs-mute-btn");
    const stopBtn = document.getElementById("vs-stop-btn");
    const sendBtn = document.getElementById("vs-text-send");
    const viewBtn = document.getElementById("vs-view-session");
    if (startBtn) startBtn.disabled = studio.connected;
    if (muteBtn) {
      muteBtn.disabled = !studio.connected;
      muteBtn.textContent = studio.muted ? "Unmute Mic" : "Mute Mic";
    }
    if (stopBtn) stopBtn.disabled = !studio.connected;
    if (sendBtn) sendBtn.disabled = !studio.connected;
    if (viewBtn) {
      viewBtn.hidden = !studio.sessionId;
      viewBtn.dataset.vsSession = studio.sessionId || "";
    }
  }

  async function startMic() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      appendTranscript("SYSTEM", "Microphone API unavailable in this browser context — you can still type messages below.");
      return;
    }
    try {
      studio.micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      studio.recCtx = new AudioCtx();
      studio.sourceNode = studio.recCtx.createMediaStreamSource(studio.micStream);
      studio.processor = studio.recCtx.createScriptProcessor(4096, 1, 1);
      studio.processor.onaudioprocess = (ev) => {
        if (!studio.connected || studio.muted || !studio.ws || studio.ws.readyState !== WebSocket.OPEN) return;
        const input = ev.inputBuffer.getChannelData(0);
        const b64 = floatTo16kPcmBase64(input, studio.recCtx.sampleRate);
        studio.ws.send(JSON.stringify({ type: "audio", data: b64 }));
      };
      studio.sourceNode.connect(studio.processor);
      studio.processor.connect(studio.recCtx.destination);
      setStatus("LIVE · Mic Streaming (16kHz PCM)", "ok");
    } catch (err) {
      appendTranscript("SYSTEM", `Mic permission denied (${err.message}). Text turns over live WebSocket still work.`);
      setStatus("LIVE · Text Only (Mic Off)", "warn");
    }
  }

  function stopMic() {
    if (studio.processor) { try { studio.processor.disconnect(); } catch (_) {} studio.processor = null; }
    if (studio.sourceNode) { try { studio.sourceNode.disconnect(); } catch (_) {} studio.sourceNode = null; }
    if (studio.recCtx) { try { studio.recCtx.close(); } catch (_) {} studio.recCtx = null; }
    if (studio.micStream) {
      studio.micStream.getTracks().forEach((t) => t.stop());
      studio.micStream = null;
    }
    flushPlayback();
  }

  async function startCall() {
    if (studio.connected) return;
    const accSel = document.getElementById("vs-account");
    const modeSel = document.getElementById("vs-mode");
    const accountId = accSel ? accSel.value : "";
    const mode = modeSel ? modeSel.value : "INBOUND";
    if (!accountId) {
      if (typeof toast === "function") toast("Select a customer account first.", "error");
      return;
    }

    studio.accountId = accountId;
    studio.mode = mode;
    studio.sessionId = null;
    studio.muted = false;
    studio.inDraft = "";
    studio.outDraft = "";

    const tf = document.getElementById("vs-transcript");
    const af = document.getElementById("vs-actions");
    if (tf) tf.innerHTML = `<div class="muted vs-empty">Connecting to Gemini Live API…</div>`;
    if (af) af.innerHTML = `<div class="muted vs-empty">Waiting for agent tool calls &amp; created issues…</div>`;

    setStatus("Connecting…", "warn");
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const actor = encodeURIComponent((window.state && window.state.actor) || localStorage.getItem("unstop.actor") || "ops.one");
    const wsUrl = `${proto}//${window.location.host}/api/cms/v1/unhold/live/${encodeURIComponent(accountId)}?mode=${encodeURIComponent(mode)}&actor=${actor}&caller_verified=true`;

    const ws = new WebSocket(wsUrl);
    studio.ws = ws;

    ws.onopen = async () => {
      studio.connected = true;
      updateButtons();
      await startMic();
    };

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (msg.type === "session") {
        studio.sessionId = msg.session_id;
        updateButtons();
        const label = msg.engine === "gemini_live"
          ? `LIVE · ${msg.model || "Gemini Live"} (${msg.session_id})`
          : `Connected (Local Fallback · ${msg.session_id})`;
        setStatus(label, msg.engine === "gemini_live" ? "ok" : "warn");
        appendTranscript("SYSTEM", `Session ${msg.session_id} started (${msg.engine}${msg.model ? ` · ${msg.model}` : ""}). Speak into your mic or type below.`);
      } else if (msg.type === "audio" && msg.data) {
        playPcm24kBase64(msg.data);
      } else if (msg.type === "interrupted") {
        flushPlayback();
        setStatus("LIVE · Barge-in detected", "ok");
      } else if (msg.type === "input_transcript" && msg.text) {
        studio.inDraft += msg.text;
        if (msg.finished) {
          appendTranscript("CUSTOMER", studio.inDraft);
          studio.inDraft = "";
        }
      } else if (msg.type === "output_transcript" && msg.text) {
        studio.outDraft += msg.text;
        if (msg.finished) {
          appendTranscript("AGENT", studio.outDraft);
          studio.outDraft = "";
        }
      } else if (msg.type === "text" && msg.text) {
        appendTranscript("AGENT", msg.text);
      } else if (msg.type === "tool") {
        appendAction(msg.name, msg.result, msg.service_request_id);
      } else if (msg.type === "turn_complete") {
        if (studio.inDraft.trim()) { appendTranscript("CUSTOMER", studio.inDraft); studio.inDraft = ""; }
        if (studio.outDraft.trim()) { appendTranscript("AGENT", studio.outDraft); studio.outDraft = ""; }
      }
    };

    ws.onerror = () => {
      setStatus("Connection error", "danger");
    };

    ws.onclose = () => {
      studio.connected = false;
      stopMic();
      updateButtons();
      setStatus(studio.sessionId ? `Call Ended · Saved (${studio.sessionId})` : "Disconnected", "plain");
      if (studio.sessionId) {
        appendTranscript("SYSTEM", `Call ended and saved to VoiceSession ${studio.sessionId}. Click "Inspect Saved Call" to view full stored issues.`);
      }
    };
  }

  function stopCall() {
    if (studio.ws && studio.ws.readyState === WebSocket.OPEN) {
      try { studio.ws.send(JSON.stringify({ type: "close" })); } catch (_) {}
      try { studio.ws.close(); } catch (_) {}
    }
    studio.connected = false;
    stopMic();
    updateButtons();
  }

  function sendTextTurn() {
    const inp = document.getElementById("vs-text-input");
    if (!inp || !studio.ws || studio.ws.readyState !== WebSocket.OPEN) return;
    const text = inp.value.trim();
    if (!text) return;
    inp.value = "";
    appendTranscript("CUSTOMER", text);
    studio.ws.send(JSON.stringify({ type: "text", text }));
  }

  window.renderLiveVoiceStudioHtml = function renderLiveVoiceStudioHtml(accounts) {
    const opts = (accounts || []).map((a) => {
      const name = a.customer_name || a.full_name || a.account_id;
      const prog = a.program_name || a.programme_code || "";
      const dpd = a.dpd ? ` · ${a.dpd} DPD` : "";
      return `<option value="${_esc(a.account_id)}">${_esc(name)} — ${_esc(prog)}${_esc(dpd)} (${_esc(a.account_id)})</option>`;
    }).join("");

    return `
      <div class="card" id="live-voice-studio" style="margin-bottom:16px;border:1.5px solid var(--brand)">
        <div class="card-head">
          <div>
            <h2>Live Gemini Voice Studio</h2>
            <p class="hint">Talk live with your microphone (16 kHz PCM → Gemini Live API → 24 kHz audio) and watch Queries, Service Requests &amp; Complaints get created in real time.</p>
          </div>
          <span id="vs-status" class="mono" style="font-size:11.5px;padding:4px 10px;border-radius:99px;background:var(--paper);color:var(--ink-soft);font-weight:600">Idle · Ready</span>
        </div>
        <div class="grid grid-3" style="gap:10px;margin-bottom:12px">
          <div class="field"><label>Customer Account</label>
            <select id="vs-account">${opts || `<option value="">No accounts loaded</option>`}</select></div>
          <div class="field"><label>Agent Mode</label>
            <select id="vs-mode">
              <option value="INBOUND">Inbound Support (Coordinator + Specialists)</option>
              <option value="OUTBOUND_PRE_DUE_REMINDER">Outbound Pre-Due Reminder</option>
              <option value="OUTBOUND_COLLECTIONS_OTS">Outbound Collections / OTS</option>
            </select></div>
          <div class="field" style="display:flex;align-items:flex-end;gap:8px">
            <button class="btn" type="button" id="vs-start-btn">Start Live Voice Call</button>
            <button class="btn btn-secondary" type="button" id="vs-mute-btn" disabled>Mute Mic</button>
            <button class="btn btn-danger" type="button" id="vs-stop-btn" disabled>End Call</button>
          </div>
        </div>
        <div class="grid grid-2" style="gap:12px">
          <div>
            <div style="font-size:12px;font-weight:600;margin-bottom:6px;color:var(--ink-soft)">LIVE TRANSCRIPT</div>
            <div id="vs-transcript" style="height:240px;overflow:auto;display:flex;flex-direction:column;gap:8px;padding:10px;background:var(--paper);border:1px solid var(--line);border-radius:10px">
              <div class="muted vs-empty">Click "Start Live Voice Call" and speak naturally — e.g. "Check my balance", "Waive my convenience fee", or "Change my billing cycle to the 20th".</div>
            </div>
            <div style="display:flex;gap:8px;margin-top:8px">
              <input id="vs-text-input" type="text" placeholder="Or type a message into the live voice session…" style="flex:1" />
              <button class="btn btn-secondary btn-sm" type="button" id="vs-text-send" disabled>Send</button>
            </div>
          </div>
          <div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
              <span style="font-size:12px;font-weight:600;color:var(--ink-soft)">AGENT TOOL CALLS &amp; CREATED ISSUES</span>
              <button class="btn btn-quiet btn-sm" type="button" id="vs-view-session" hidden>Inspect Saved Call →</button>
            </div>
            <div id="vs-actions" style="height:282px;overflow:auto;display:flex;flex-direction:column;gap:8px;padding:10px;background:var(--paper);border:1px solid var(--line);border-radius:10px">
              <div class="muted vs-empty">Every tool invocation and created Service Request / Query / Complaint appears here live.</div>
            </div>
          </div>
        </div>
      </div>`;
  };

  document.addEventListener("click", (e) => {
    if (e.target.id === "vs-start-btn") { startCall(); return; }
    if (e.target.id === "vs-stop-btn") { stopCall(); return; }
    if (e.target.id === "vs-mute-btn") {
      studio.muted = !studio.muted;
      updateButtons();
      setStatus(studio.muted ? "LIVE · Mic Muted" : "LIVE · Mic Streaming (16kHz PCM)", studio.muted ? "warn" : "ok");
      return;
    }
    if (e.target.id === "vs-text-send") { sendTextTurn(); return; }
    if (e.target.id === "vs-view-session" && e.target.dataset.vsSession) {
      if (typeof showCallDetail === "function") {
        showCallDetail(e.target.dataset.vsSession);
      }
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "vs-text-input" && e.key === "Enter") {
      e.preventDefault();
      sendTextTurn();
    }
  });
})();
