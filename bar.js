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
// Lock each clock's width to the widest text it can ever show, measured in the font the current theme uses.
// Some theme fonts (Orbitron in Orrery) have digits of different widths, so "1" and "8" would move the button beside it.
function clockLock(){
  const opts = {weekday:"short", day:"2-digit", month:"short"};
  for (const [id, dated] of [["clock", true], ["slimclock", false]]) {
    const el = $(id); if (!el || !el.offsetParent) continue;
    const cs = getComputedStyle(el), m = document.createElement("span");
    m.style.cssText = "position:absolute;visibility:hidden;white-space:pre;left:-9999px";
    for (const k of ["fontFamily","fontSize","fontWeight","fontStyle","letterSpacing","fontVariantNumeric","textTransform"]) m.style[k] = cs[k];
    document.body.appendChild(m);
    const w = t => (m.textContent = t, m.getBoundingClientRect().width);
    let dg = "0", dw = 0; for (const x of "0123456789") { const v = w(x); if (v > dw) { dw = v; dg = x; } }
    const tm = dg + dg + ":" + dg + dg + ":" + dg + dg;
    let max = w(tm);
    if (dated) for (let mo = 0; mo < 12; mo++) for (let day = 1; day <= 7; day++)   // every month name x every weekday name
      max = Math.max(max, w(new Date(2026, mo, day).toLocaleDateString(undefined, opts).toUpperCase().replace(/\d/g, dg) + "  " + tm));
    m.remove();
    el.style.width = el.style.minWidth = Math.ceil(max + 2) + "px";
  }
}
{ let q = 0; const re = () => { cancelAnimationFrame(q); q = requestAnimationFrame(clockLock); };
  re(); if (document.fonts) document.fonts.ready.then(re), document.fonts.addEventListener("loadingdone", re);
  addEventListener("resize", re);
  const mo = new MutationObserver(re);   // theme switches change the font
  mo.observe(document.documentElement, {attributes:true, attributeFilter:["class","data-theme","style"]});
  if (document.body) mo.observe(document.body, {attributes:true, attributeFilter:["class","data-theme"]});
  else addEventListener("DOMContentLoaded", () => mo.observe(document.body, {attributes:true, attributeFilter:["class","data-theme"]})); }

// Brief button: Jarvis's latest briefing on every project, and "Make a new one" (a Claude run, 1-2 min)
const BRIEF = {poll:null, arm:null};
async function briefGet(){ const r = await fetch("/api/brief", {credentials:"same-origin", cache:"no-store"}); return r.ok ? r.json() : null; }
function briefRender(d){
  const ov = $("briefov"); if (!ov) return;
  const b = d.brief || {}, ps = Array.isArray(b.projects) ? b.projects : [], at = (b.attention || []);
  const nice = n => String(n || "").replace(/-/g, " ");
  ov.querySelector(".bx").innerHTML = `<div class="bh"><b>BRIEFING</b><span>${b.at ? "made " + esc(b.at) + (b.why ? " · " + esc(b.why) : "") : "none yet"}</span>
      <button class="bnew" id="briefnew" ${d.running ? "disabled" : ""}>${d.running ? "Making a new one… (1-2 min)" : "Make a new one"}</button><button id="briefx" aria-label="Close">✕</button></div>
    <div class="hl">${esc(b.headline || "No briefing yet.")}</div>
    ${b.skipped ? `<div class="nx" style="color:var(--amb)">Last attempt skipped: ${esc(b.skipped)}</div>` : ""}
    ${at.length ? `<h4>NEEDS YOU</h4><ul>${at.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}
    ${Object.keys(b.campaign_views || {}).length ? `<h4>CAMPAIGN VIEWS${b.campaign_views_at ? ` <span style="font-weight:normal;opacity:.7">(live, ${esc(b.campaign_views_at)})</span>` : ""}</h4>`
        + Object.entries(b.campaign_views).map(([proj, rows]) => `<div class="pj"><span class="n">${esc(nice(proj))}</span>`
          + rows.map(r => `<div>${esc(r.campaign)} · ${esc(r.platform)} · <b>${r.views == null ? esc(r.note || "?") : Number(r.views).toLocaleString() + " views"}</b>`
            + ` · <a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title || r.url)}</a>`
            + `<span style="opacity:.7"> (posted ${esc(r.posted)}${r.submitted ? ", submitted" : ""})</span></div>`).join("") + `</div>`).join("") : ""}
    ${ps.length ? `<h4>PROJECTS</h4>` + ps.map(p => `<div class="pj"><span class="n">${esc(nice(p.name))}</span>${p.stage ? `<span class="st">${esc(String(p.stage).toUpperCase())}</span>` : ""}
        <div>${esc(p.status_line || "")}</div>${p.next ? `<div class="nx">Next: ${esc(p.next)}</div>` : ""}</div>`).join("") : ""}
    ${!ps.length && b.raw ? `<h4>WHAT CAME BACK</h4><div class="raw">${esc(String(b.raw).slice(0, 1500))}</div>` : ""}`;
  $("briefx").onclick = briefClose;
  const nb = $("briefnew");
  nb.onclick = async () => {
    if (nb.disabled) return;
    if (!BRIEF.arm) { BRIEF.arm = setTimeout(() => { BRIEF.arm = null; if ($("briefnew")) $("briefnew").textContent = "Make a new one"; }, 4000);
      nb.textContent = "Tap again: uses Claude"; return; }
    clearTimeout(BRIEF.arm); BRIEF.arm = null; nb.disabled = true; nb.textContent = "Starting…";
    const r = await fetch("/api/jarvis", {method:"POST", credentials:"same-origin", headers:{"Content-Type":"application/json", "X-HQ":"1"}, body:JSON.stringify({op:"brief"})});
    const msg = r.ok ? (await r.json()).msg || "" : "Couldn't start it";
    if (/skip/i.test(msg) || !r.ok) { nb.disabled = false; nb.textContent = "Make a new one"; ov.querySelector(".hl").insertAdjacentHTML("afterend", `<div class="nx" style="color:var(--amb)">${esc(msg)}</div>`); return; }
    briefWatch(b.at);
  };
  if (d.running && !BRIEF.poll) briefWatch(b.at);
}
function briefWatch(oldAt){
  clearInterval(BRIEF.poll);
  BRIEF.poll = setInterval(async () => {
    const d = await briefGet(); if (!d) return;
    if (!d.running || (d.brief || {}).at !== oldAt) { clearInterval(BRIEF.poll); BRIEF.poll = null; if ($("briefov")) briefRender(d); }
  }, 5000);
}
async function briefOpen(){
  if (!$("briefov")) {
    const ov = document.createElement("div"); ov.id = "briefov"; ov.innerHTML = `<div class="bx" role="dialog" aria-label="Briefing"><div class="hl">Loading…</div></div>`;
    ov.addEventListener("click", e => { if (e.target === ov) briefClose(); });
    document.body.appendChild(ov);
  }
  const d = await briefGet();
  if (!d) { $("briefov").querySelector(".bx").innerHTML = `<div class="hl">Couldn't load the briefing.</div>`; return; }
  briefRender(d);
}
function briefClose(){ const ov = $("briefov"); if (ov) ov.remove(); clearInterval(BRIEF.poll); BRIEF.poll = null; }
addEventListener("keydown", e => { if (e.key === "Escape" && $("briefov")) briefClose(); });
addEventListener("click", e => { const t = e.target.closest && e.target.closest("#briefbtn"); if (t) { e.preventDefault(); briefOpen(); } });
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
