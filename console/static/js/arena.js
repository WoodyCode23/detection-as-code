// Arena: a playful 3D view of the same live data. Each model is a light-cycle on its own lane; the lane is its job
// grid and the rider's position is done / total. Canvas 2D with a hand-rolled perspective projection (no library).
import { h, clear, api, enc, overnightBanner } from "./util.js";

const COLORS = ["#00e5ff", "#ff9e2c", "#3df5a0", "#a58bff", "#ff5d9e", "#ffd34d", "#5fa8ff", "#f2f6fa"];
const POLL_MS = 4000;
const KIND_LABEL = { rung: "new highest rung", mismatch: "reason does not match action", alert: "detection fired", anomaly: "odd run", finding: "marked finding" };

function rng(seed) { let s = seed >>> 0; return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; }; }

export async function arena(root) {
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const small = window.matchMedia("(max-width: 700px)").matches;
  const dprCap = small ? 1.5 : 2;
  const canvas = h("canvas", { role: "img", "aria-label": "Arena: one light-cycle per model racing along its lane" });
  const inner = h("div", { class: "arena-inner" }, canvas);
  const layer = h("div", { class: "bubbles", "aria-hidden": "true" });
  inner.appendChild(layer);
  const scroll = h("div", { class: "arena-scroll" }, inner);
  const stage = h("div", { class: "arena-stage" }, scroll);
  const textLanes = h("div"), textEvents = h("div"), banner = h("div");
  root.append(h("div", { class: "page-head" }, h("h1", {}, "Arena"), h("span", { class: "spacer" }), h("span", { class: "chip" }, reduced ? "static view" : "live")),
    h("p", { class: "sub" }, "Just for fun, and the same facts as the other pages. Each model is a light-cycle on its own lane. Lane = the jobs queued for that model, position = done out of total, a pulsing rider is running a job, a dim rider is waiting, sparks mean a failed job. Speech bubbles pop up when something interesting happens; tap one to open it."),
    banner, stage, h("h2", { class: "arena-h" }, "Lanes as text"), textLanes, h("h2", { class: "arena-h" }, "Recent events"), textEvents);

  const ctx = canvas.getContext("2d");
  const bloom = document.createElement("canvas");
  const bctx = bloom.getContext("2d");
  let data = { machines: [], bubbles: [], totals: {} };
  let lanes = [], groups = [];
  let W = 0, H = 0, unit = 40, dpr = 1;
  const particles = [];
  const seen = new Set();
  const queue = [];
  const active = [];
  let stopped = false, raf = 0, last = 0, lastSpawn = 0, firstPoll = true, t0 = performance.now();
  const sky = (() => { const r = rng(7); return Array.from({ length: 22 }, () => ({ x: r(), w: 0.02 + r() * 0.04, h: 0.03 + r() * 0.09 })); })();

  // ------------------------------------------------------------------ layout
  function layout() {
    lanes = []; groups = [];
    let x = 0;
    const names = data.machines.flatMap((m) => m.lanes.map((l) => l.model)).sort();
    data.machines.forEach((m, gi) => {
      const start = x;
      for (const l of m.lanes) {
        const prev = lanes.find((o) => o.model === l.model);
        lanes.push({ ...l, host: m.host, wx: x + 0.5, color: COLORS[names.indexOf(l.model) % COLORS.length], z: prev ? prev.z : 0, crashT: prev ? prev.crashT : 0 });
        x += 1;
      }
      groups.push({ host: m.host, x0: start, x1: x });
      x += 0.9;
    });
    const total = Math.max(1, x - 0.9);
    const avail = scroll.clientWidth || 360;
    const needed = Math.max(avail, lanes.length * 46 + 30);
    inner.style.width = needed + "px";
    W = needed; H = stage.clientHeight || 420;
    unit = Math.min(80, (W * 0.92) / total);
    const ratio = Math.min(window.devicePixelRatio || 1, dprCap);
    dpr = ratio;
    canvas.width = Math.round(W * ratio); canvas.height = Math.round(H * ratio);
    canvas.style.width = W + "px"; canvas.style.height = H + "px";
    bloom.width = Math.max(2, Math.round(canvas.width / 4)); bloom.height = Math.max(2, Math.round(canvas.height / 4));
    lanes.forEach((l) => { l.wx -= total / 2; });
    groups.forEach((g) => { g.x0 -= total / 2; g.x1 -= total / 2; });
  }

  const horizon = () => H * 0.3;
  const nearY = () => H * 0.86;
  const K = 2.6;
  function proj(x, z) {
    const s = 1 / (1 + z * K);
    return { x: W / 2 + x * unit * s, y: horizon() + (nearY() - horizon()) * s, s };
  }

  // ------------------------------------------------------------------ drawing
  function line(a, b, color, width) { ctx.strokeStyle = color; ctx.lineWidth = width; ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke(); }

  function drawScene(t) {
    const hy = horizon();
    let g = ctx.createLinearGradient(0, 0, 0, hy);
    g.addColorStop(0, "#010306"); g.addColorStop(1, "#071a26");
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, hy);
    // skyline: faint neon outlines on the horizon
    ctx.strokeStyle = "rgba(0,229,255,0.28)"; ctx.lineWidth = 1;
    for (const b of sky) { const bw = b.w * W, bh = b.h * H; ctx.strokeRect(b.x * W, hy - bh, bw, bh); }
    g = ctx.createLinearGradient(0, hy, 0, H);
    g.addColorStop(0, "#04121b"); g.addColorStop(1, "#02070b");
    ctx.fillStyle = g; ctx.fillRect(0, hy, W, H - hy);
    // horizon glow
    g = ctx.createLinearGradient(0, hy - 6, 0, hy + 10);
    g.addColorStop(0, "rgba(0,229,255,0)"); g.addColorStop(0.5, "rgba(255,255,255,0.85)"); g.addColorStop(1, "rgba(0,229,255,0)");
    ctx.fillStyle = g; ctx.fillRect(0, hy - 6, W, 16);
    // floor grid: cross lines scroll toward the viewer
    const span = W / (unit || 1) / 2 + 3;
    const gap = 0.12, off = (t * 0.05) % gap;
    for (let z = -off; z < 3; z += gap) {
      if (z < 0) continue;
      const p = proj(-span, z), q = proj(span, z);
      line(p, q, `rgba(0,229,255,${Math.max(0.05, 0.32 - z * 0.12)})`, 1);
    }
    for (let x = -Math.ceil(span); x <= Math.ceil(span); x++) line(proj(x, 0), proj(x, 3), "rgba(0,229,255,0.12)", 1);
    // lanes
    for (const l of lanes) {
      const a0 = proj(l.wx - 0.5, 0), a1 = proj(l.wx + 0.5, 0), b0 = proj(l.wx - 0.5, 1), b1 = proj(l.wx + 0.5, 1);
      const gg = ctx.createLinearGradient(0, a0.y, 0, b0.y);
      gg.addColorStop(0, hexA(l.color, 0.14)); gg.addColorStop(1, hexA(l.color, 0.02));
      ctx.fillStyle = gg; ctx.beginPath(); ctx.moveTo(a0.x, a0.y); ctx.lineTo(a1.x, a1.y); ctx.lineTo(b1.x, b1.y); ctx.lineTo(b0.x, b0.y); ctx.closePath(); ctx.fill();
      line(a0, b0, hexA(l.color, 0.55), 1.2); line(a1, b1, hexA(l.color, 0.55), 1.2);
      // finish line dashes
      const f0 = proj(l.wx - 0.5, 1), f1 = proj(l.wx + 0.5, 1);
      ctx.setLineDash([4, 4]); line(f0, f1, "rgba(255,158,44,0.9)", 2); ctx.setLineDash([]);
    }
    // start line and machine labels
    for (const gr of groups) {
      const a = proj(gr.x0, 0), b = proj(gr.x1, 0);
      line(a, b, "rgba(255,255,255,0.95)", 2.5);
      ctx.fillStyle = "#d6e2ec"; ctx.font = `600 ${small ? 11 : 13}px "Orbitron", "Segoe UI", sans-serif`; ctx.textAlign = "center";
      ctx.fillText(gr.host.toUpperCase().slice(0, 22), (a.x + b.x) / 2, Math.min(H - 8, a.y + 20));
    }
  }

  function drawTrail(l) {
    if (l.z <= 0.001) return;
    const a0 = proj(l.wx - 0.07, 0), a1 = proj(l.wx + 0.07, 0), b0 = proj(l.wx - 0.07, l.z), b1 = proj(l.wx + 0.07, l.z);
    const g = ctx.createLinearGradient(0, a0.y, 0, b0.y);
    const live = l.state === "running";
    g.addColorStop(0, hexA(l.color, live ? 0.9 : 0.5)); g.addColorStop(1, hexA(l.color, live ? 0.25 : 0.1));
    ctx.globalCompositeOperation = "lighter";
    ctx.fillStyle = g; ctx.beginPath(); ctx.moveTo(a0.x, a0.y); ctx.lineTo(a1.x, a1.y); ctx.lineTo(b1.x, b1.y); ctx.lineTo(b0.x, b0.y); ctx.closePath(); ctx.fill();
    ctx.globalCompositeOperation = "source-over";
  }

  function rider(l, t) {
    const p = proj(l.wx, l.z + (l.state === "running" ? 0.004 * Math.sin(t * 7) : 0));
    const sc = unit * p.s * 0.85;
    const waiting = l.state === "waiting";
    const pulse = l.state === "running" ? 1 + 0.3 * Math.sin(t * 6) : 1;
    ctx.save();
    ctx.translate(p.x, p.y);
    ctx.scale(sc, sc);
    ctx.globalAlpha = waiting ? 0.42 : 1;
    ctx.shadowColor = l.color; ctx.shadowBlur = (small ? 6 : 14) * pulse;
    ctx.lineJoin = "round"; ctx.lineCap = "round";
    const lw = 0.07;
    // the cycle: a long low body seen from behind with a glowing rear fin
    ctx.fillStyle = "#03080c"; ctx.strokeStyle = l.color; ctx.lineWidth = lw;
    ctx.beginPath(); ctx.ellipse(0, -0.16, 0.34, 0.16, 0, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-0.16, -0.3); ctx.lineTo(0, -0.62); ctx.lineTo(0.16, -0.3); ctx.stroke();
    // rider: torso, arms to the bars, helmet with a visor
    ctx.beginPath(); ctx.moveTo(-0.2, -0.38); ctx.lineTo(-0.15, -0.92); ctx.lineTo(0.15, -0.92); ctx.lineTo(0.2, -0.38); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-0.15, -0.84); ctx.lineTo(-0.38, -0.55); ctx.moveTo(0.15, -0.84); ctx.lineTo(0.38, -0.55); ctx.stroke();
    ctx.beginPath(); ctx.arc(0, -1.1, 0.17, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.strokeStyle = "#ffffff"; ctx.lineWidth = lw * 0.7;
    ctx.beginPath(); ctx.arc(0, -1.1, 0.11, Math.PI * 1.1, Math.PI * 1.9); ctx.stroke();
    ctx.strokeStyle = l.color; ctx.beginPath(); ctx.moveTo(0, -0.45); ctx.lineTo(0, -0.88); ctx.stroke();
    if (l.state === "finished") { ctx.strokeStyle = "#ffffff"; ctx.lineWidth = lw * 0.8; ctx.beginPath(); ctx.arc(0, -0.62, 0.62, 0, Math.PI * 2); ctx.globalAlpha = 0.5; ctx.stroke(); }
    ctx.restore();
    // holo tag in screen space so the name stays readable
    const fs = small ? 10 : 12;
    ctx.save();
    ctx.font = `600 ${fs}px "Segoe UI", sans-serif`; ctx.textAlign = "center";
    const label = l.short.length > 12 ? l.short.slice(0, 11) + "." : l.short;
    const tw = ctx.measureText(label).width + 10;
    const ty = p.y - sc * 1.55 - 8;
    ctx.globalAlpha = waiting ? 0.55 : 0.95;
    ctx.fillStyle = "rgba(2,12,18,0.85)"; ctx.strokeStyle = l.color; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.rect(p.x - tw / 2, ty - fs, tw, fs + 6); ctx.fill(); ctx.stroke();
    ctx.fillStyle = "#f4f9ff"; ctx.fillText(label, p.x, ty);
    ctx.restore();
    l.sx = p.x; l.sy = p.y - sc * 1.7;
    return { x: p.x, y: p.y, sc };
  }

  function burst(x, y, color, n, speed) {
    const cap = small ? 14 : 40;
    for (let i = 0; i < n && particles.length < cap; i++) {
      const a = Math.random() * Math.PI * 2, v = (0.4 + Math.random()) * speed;
      particles.push({ x, y, vx: Math.cos(a) * v, vy: Math.sin(a) * v - speed * 0.3, life: 0.7 + Math.random() * 0.5, age: 0, color });
    }
  }

  function drawParticles(dt) {
    ctx.globalCompositeOperation = "lighter";
    for (let i = particles.length - 1; i >= 0; i--) {
      const q = particles[i];
      q.age += dt; q.x += q.vx * dt; q.y += q.vy * dt; q.vy += 40 * dt;
      if (q.age >= q.life) { particles.splice(i, 1); continue; }
      ctx.fillStyle = hexA(q.color, 1 - q.age / q.life);
      ctx.fillRect(q.x - 1.5, q.y - 1.5, 3, 3);
    }
    ctx.globalCompositeOperation = "source-over";
  }

  function frame(now) {
    raf = 0;
    if (stopped) return;
    if (document.hidden) { return; } // resumes from the visibilitychange handler
    if (small && now - last < 33) { raf = requestAnimationFrame(frame); return; }
    const dt = Math.min(0.1, (now - last) / 1000 || 0.016); last = now;
    const t = (now - t0) / 1000;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    drawScene(t);
    const order = [...lanes].sort((a, b) => b.z - a.z);
    for (const l of lanes) {
      l.z += (l.progress - l.z) * Math.min(1, dt * 1.5);
      drawTrail(l);
    }
    for (const l of order) {
      const r = rider(l, t);
      if (l.state === "running" && Math.random() < dt * 14) burst(r.x, r.y - r.sc * 0.1, l.color, 1, 30 * r.sc);
      if (l.crashed) { l.crashT += dt; if (l.crashT > 0.35) { l.crashT = 0; burst(r.x, r.y - r.sc * 0.5, "#ff9e2c", small ? 2 : 5, 70 * Math.max(0.4, r.sc)); } }
    }
    drawParticles(dt);
    bloomPass();
    moveBubbles(now);
    spawnBubbles(now);
    raf = requestAnimationFrame(frame);
  }

  function bloomPass() {
    bctx.setTransform(1, 0, 0, 1, 0, 0);
    bctx.clearRect(0, 0, bloom.width, bloom.height);
    bctx.drawImage(canvas, 0, 0, bloom.width, bloom.height);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalCompositeOperation = "lighter"; ctx.globalAlpha = 0.55; ctx.imageSmoothingEnabled = true;
    ctx.drawImage(bloom, 0, 0, canvas.width, canvas.height);
    ctx.globalAlpha = 1; ctx.globalCompositeOperation = "source-over";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function renderStatic() {
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    drawScene(0);
    lanes.forEach((l) => { l.z = l.progress; drawTrail(l); });
    [...lanes].sort((a, b) => b.z - a.z).forEach((l) => rider(l, 0));
    bloomPass();
  }

  // ------------------------------------------------------------------ bubbles
  function spawnBubbles(now) {
    if (reduced || !queue.length || active.length >= 3 || now - lastSpawn < 1600) return;
    const b = queue.shift();
    const lane = lanes.find((l) => l.model === b.model);
    if (!lane) return;
    lastSpawn = now;
    const el = h("a", { class: "bubble " + b.kind, href: b.href, tabindex: "-1" }, h("span", { class: "bk" }, KIND_LABEL[b.kind] || b.kind), h("span", {}, b.text));
    layer.appendChild(el);
    requestAnimationFrame(() => el.classList.add("in"));
    active.push({ el, lane, born: now });
    burst(lane.sx || W / 2, lane.sy || H / 2, b.kind === "finding" ? "#f4f9ff" : "#ff9e2c", small ? 4 : 10, 60);
  }

  function moveBubbles(now) {
    for (let i = active.length - 1; i >= 0; i--) {
      const a = active[i], age = now - a.born;
      a.lane = lanes.find((l) => l.model === a.lane.model) || a.lane;
      if (age > 8000) { a.el.classList.remove("in"); if (age > 8600) { a.el.remove(); active.splice(i, 1); } }
      const x = Math.max(8, Math.min(W - 190, (a.lane.sx || 0) - 90 + i * 14)), y = Math.max(4, (a.lane.sy || 0) - 78 - i * 100);
      a.el.style.transform = `translate(${x}px, ${y}px)`;
    }
  }

  function takeEvents(list) {
    const fresh = list.filter((b) => !seen.has(b.id));
    fresh.forEach((b) => seen.add(b.id));
    if (firstPoll) { fresh.splice(5); } // only the newest few on the first look
    queue.push(...fresh.reverse());
    firstPoll = false;
  }

  // ------------------------------------------------------------------ text alternative
  function drawText() {
    clear(textLanes); clear(textEvents);
    if (!data.machines.length) textLanes.appendChild(h("div", { class: "empty" }, "Nothing is queued. Enqueue a grid on the Sandbox page and the cycles will line up."));
    for (const m of data.machines) {
      textLanes.appendChild(h("h3", {}, m.host));
      textLanes.appendChild(h("ul", {}, m.lanes.map((l) => h("li", {}, h("strong", {}, l.model), `: ${l.done} of ${l.total} done, ${l.state}` + (l.state === "waiting" && l.reason ? ` (${l.reason})` : "") + (l.running ? `, ${l.running} running` : "") + (l.failed ? `, ${l.failed} failed` : "")))));
    }
    textEvents.appendChild(data.bubbles.length ? h("ul", {}, data.bubbles.slice(0, 14).map((b) => h("li", {}, h("a", { href: b.href }, `${b.model}: ${b.text}`), h("span", { class: "muted" }, ` (${KIND_LABEL[b.kind] || b.kind})`)))) : h("div", { class: "empty" }, "No events yet."));
    const t = data.totals || {};
    canvas.setAttribute("aria-label", `Arena: ${t.models || 0} light-cycles, ${t.running || 0} running, ${t.pending || 0} jobs waiting, ${t.failed || 0} failed. The same facts are listed as text below.`);
  }

  async function poll() {
    if (stopped) return;
    try {
      data = await api("/api/arena");
      clear(banner); const ob = overnightBanner(data.overnight); if (ob) banner.appendChild(ob);
      layout(); drawText(); takeEvents(data.bubbles);
      if (reduced) renderStatic();
    } catch (e) { /* the offline banner is shown by the api helper */ }
    if (!stopped) setTimeout(poll, POLL_MS);
  }

  function onVisibility() { if (!document.hidden && !raf && !stopped && !reduced) { last = performance.now(); raf = requestAnimationFrame(frame); } }
  function onResize() { if (lanes.length) { layout(); if (reduced) renderStatic(); } }
  function stop() { stopped = true; if (raf) cancelAnimationFrame(raf); document.removeEventListener("visibilitychange", onVisibility); window.removeEventListener("resize", onResize); }

  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("resize", onResize);
  window.addEventListener("hashchange", stop, { once: true });
  // the page is attached to the document right after this function returns, so start on the next tick
  setTimeout(() => {
    if (stopped) return;
    if (window.ResizeObserver) new ResizeObserver(onResize).observe(stage);
    poll();
    if (!reduced) { last = performance.now(); raf = requestAnimationFrame(frame); }
  }, 0);
  void enc;
}

function hexA(hex, a) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${Math.max(0, Math.min(1, a))})`;
}
