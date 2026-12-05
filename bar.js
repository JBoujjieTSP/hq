// HQ top bar, shared by the hub and the desk: helpers, the clock and the system chips.
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function barChips(v, al){
  const chip = (l, val, hot, tip) => `<span class="chip${hot ? " hot" : ""}" title="${tip}">${l} <b>${esc(val)}</b></span>`;
  if (!v) return "";
  return chip("CPU", v.cpu_pct + "%", v.cpu_pct > 85, "Mac CPU use")
    + chip("MEM", v.mem_free == null ? "?" : v.mem_free + "%", v.mem_free != null && v.mem_free < 15, "Free memory")
    + chip("SWAP", v.swap_used == null ? "?" : `${v.swap_used}/${v.swap_total}G`, v.swap_total && v.swap_used / v.swap_total > .8, "Swap used / total")
    + (al || []).filter(a => a.id.startsWith("claude_")).map(a => chip(a.id === "claude_5h" ? "5H" : "WK", (a.used == null ? "?" : a.used + "%") + (a.resets ? " ↻" + a.resets : ""),
        (a.used ?? 0) >= 80, `Claude ${a.id === "claude_5h" ? "5-hour" : "weekly"} usage${a.resets ? ", resets " + esc(a.resets) : ""}`)).join("")
    + chip("TEMP", v.speed_limit < 100 ? `HOT ${v.speed_limit}%` : "OK", v.speed_limit < 100, v.speed_limit < 100 ? "The Mac is throttling to cool down" : "No thermal throttling");
}
(function tick(){ const d = new Date(), tm = d.toLocaleTimeString([], {hour12:false}), c = $("clock"), sc = $("slimclock");
  if (c) c.textContent = d.toLocaleDateString(undefined, {weekday:"short", day:"2-digit", month:"short"}).toUpperCase() + "  " + tm;
  if (sc) sc.textContent = tm; setTimeout(tick, 1000 - d.getMilliseconds()); })();
// push to talk, shared: hold to record, release to get the words back (Whisper runs on this Mac)
const MIC = {stream:null, ctx:null, src:null, proc:null, chunks:[], rec:false, busy:false, t0:0, idleT:null, maxT:null};
async function micStart(onMax){ // "" once recording, else a message to show
  if (MIC.rec || MIC.busy) return "busy";
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return "This browser can't use the microphone here. Use localhost or the Tailscale https address.";
  try {
    if (!(MIC.stream && MIC.stream.active)) {
      MIC.stream = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1, echoCancellation:true, noiseSuppression:true, autoGainControl:true}});
      MIC.ctx = MIC.ctx || new (window.AudioContext || window.webkitAudioContext)();
      MIC.src = MIC.ctx.createMediaStreamSource(MIC.stream); MIC.proc = MIC.ctx.createScriptProcessor(4096, 1, 1);
      MIC.proc.onaudioprocess = e => { if (MIC.rec) MIC.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0))); };
      MIC.src.connect(MIC.proc); MIC.proc.connect(MIC.ctx.destination);
    }
    if (MIC.ctx.state === "suspended") await MIC.ctx.resume();
  } catch(e) { return "I couldn't use the microphone. Allow mic access for this page and try again."; }
  MIC.chunks = []; MIC.rec = true; MIC.t0 = performance.now(); clearTimeout(MIC.maxT); MIC.maxT = setTimeout(onMax, 30000);   // hard stop at 30 s
  return "";
}
async function micStop(){ // {text} or {error, quiet}
  if (!MIC.rec) return {skip:true};
  MIC.rec = false; clearTimeout(MIC.maxT); clearTimeout(MIC.idleT);
  MIC.idleT = setTimeout(() => { try { MIC.stream.getTracks().forEach(t => t.stop()); MIC.src.disconnect(); MIC.proc.disconnect(); } catch(e) {} MIC.stream = null; }, 60000);   // free the mic a minute after the last use
  if (performance.now() - MIC.t0 < 350) return {error:"Hold the button while you talk."};
  const rate = MIC.ctx.sampleRate, n = MIC.chunks.reduce((a, c) => a + c.length, 0), all = new Float32Array(n);
  let o = 0; MIC.chunks.forEach(c => { all.set(c, o); o += c.length; });
  const ratio = rate / 16000, out = new Int16Array(Math.floor(n / ratio));   // average down to 16 kHz mono int16
  for (let i = 0; i < out.length; i++) {
    const a = Math.floor(i * ratio), b = Math.min(n, Math.floor((i + 1) * ratio)); let s = 0;
    for (let k = a; k < b; k++) s += all[k];
    out[i] = Math.max(-1, Math.min(1, s / Math.max(1, b - a))) * 32767;
  }
  // silence gate: Whisper invents words ("thank you", "the world") from silence, so quiet presses never reach it
  let loud = 0;
  for (let i = 0; i + 800 <= out.length; i += 800) { let e = 0; for (let k = i; k < i + 800; k++) e += (out[k]/32768) ** 2; if (Math.sqrt(e/800) > .012) loud++; }
  if (loud < 4) return {error:"I didn't hear anything. Hold the button and speak a little louder.", quiet:true};
  MIC.busy = true;
  try {
    const r = await fetch("/api/voice", {method:"POST", headers:{"Content-Type":"application/octet-stream", "X-HQ":"1"}, body:out.buffer});
    if (r.status === 401) { location.reload(); return {skip:true}; }
    const j = await r.json();
    return j.error ? {error:"Speech recognition failed: " + j.error} : j.text ? {text:j.text} : {error:"I didn't hear anything.", quiet:true};
  } catch(e) { return {error:"Couldn't reach HQ: " + e.message}; }
  finally { MIC.busy = false; }
}
