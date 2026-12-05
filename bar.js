// HQ top bar, shared by the hub and the desk: helpers, the clock and the system chips.
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function barChips(v, al){
  const chip = (l, val, hot) => `<span class="chip${hot ? " hot" : ""}">${l} <b>${esc(val)}</b></span>`;
  if (!v) return "";
  return chip("CPU", v.cpu_pct + "%", v.cpu_pct > 85)
    + chip("MEM FREE", v.mem_free == null ? "?" : v.mem_free + "%", v.mem_free != null && v.mem_free < 15)
    + chip("SWAP", v.swap_used == null ? "?" : `${v.swap_used}/${v.swap_total}G`, v.swap_total && v.swap_used / v.swap_total > .8)
    + (al || []).filter(a => a.id.startsWith("claude_")).map(a => `<span class="chip${(a.used ?? 0) >= 80 ? " hot" : ""}">${a.id === "claude_5h" ? "CLAUDE 5H" : "CLAUDE WK"} <b>${a.used == null ? "?" : a.used + "%"}</b>${a.resets ? " ↻" + esc(a.resets) : ""}</span>`).join("")
    + chip("THERMAL", v.speed_limit < 100 ? `THROTTLED ${v.speed_limit}%` : "NOMINAL", v.speed_limit < 100);
}
(function tick(){ const d = new Date(), tm = d.toLocaleTimeString([], {hour12:false}), c = $("clock"), sc = $("slimclock");
  if (c) c.textContent = d.toLocaleDateString(undefined, {weekday:"short", day:"2-digit", month:"short"}).toUpperCase() + "  " + tm;
  if (sc) sc.textContent = tm; setTimeout(tick, 1000 - d.getMilliseconds()); })();
