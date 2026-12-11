// Copy buttons, and the demo: the two sessions play out line by line while the tool fills its outline on the board.
// Without JavaScript, or with reduced motion, the page shows the finished state.
(() => {
  for (const button of document.querySelectorAll("[data-copy]")) {
    let timer = 0;
    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.copy);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent || "");
        button.textContent = "Copied";
      } catch {
        button.textContent = "Select it to copy";
      }
      clearTimeout(timer);
      timer = setTimeout(() => {
        button.textContent = "Copy";
      }, 1800);
    });
  }

  const demo = document.getElementById("demo");
  if (!demo || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const steps = [...demo.querySelectorAll(".step[data-at]")];
  const slot = demo.querySelector(".slot.target");
  const replay = demo.querySelector(".replay");
  if (!steps.length || !slot || !replay) return;
  const last = Math.max(...steps.map((s) => Number(s.dataset.at)));
  let timers = [];

  function play() {
    timers.forEach(clearTimeout);
    timers = [];
    demo.classList.add("playing");
    steps.forEach((s) => s.classList.remove("on"));
    slot.classList.remove("filled", "used");
    replay.hidden = false;
    replay.disabled = true;
    for (let t = 1; t <= last; t++) {
      timers.push(
        setTimeout(() => {
          steps.filter((s) => Number(s.dataset.at) === t).forEach((s) => s.classList.add("on"));
          if (t === Number(slot.dataset.fill)) slot.classList.add("filled");
          if (t === Number(slot.dataset.use)) slot.classList.add("used");
          if (t === last) replay.disabled = false;
        }, 300 + t * 850),
      );
    }
  }

  replay.addEventListener("click", play);
  const watch = new IntersectionObserver(
    (entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        watch.disconnect();
        play();
      }
    },
    { threshold: 0.1 },
  );
  watch.observe(demo);
})();

// Textured organic light-beam + density-mapped ASCII intersection renderer for #ascii-stage.
// Smooth painterly grain beam renders across the dark ground and transforms into live ASCII glyphs inside the code card.
(() => {
  const stage = document.getElementById("ascii-stage");
  if (!stage) return;
  const beamCanvas = stage.querySelector(".ascii-beam");
  const card = stage.querySelector(".ascii-card");
  const glyphCanvas = stage.querySelector(".ascii-glyphs");
  const beaconCore = stage.querySelector(".ascii-beacon-core");
  if (!beamCanvas || !card || !glyphCanvas) return;

  const bctx = beamCanvas.getContext("2d");
  const gctx = glyphCanvas.getContext("2d");
  if (!bctx || !gctx) return;

  const lines = [...card.querySelectorAll(".ascii-line")];
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const GLYPHS = " .:-=+*#%@";

  // Precomputed smooth 2D value-noise table for fast organic painterly grain without per-frame allocations.
  const GRID = 64;
  const perm = new Uint8Array(GRID * GRID);
  let seed = 1337;
  for (let i = 0; i < perm.length; i++) {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    perm[i] = seed >>> 24;
  }

  function hash2(ix, iy) {
    return perm[((iy & (GRID - 1)) * GRID + (ix & (GRID - 1)))] / 255;
  }

  function vnoise(x, y) {
    const ix = Math.floor(x);
    const iy = Math.floor(y);
    const fx = x - ix;
    const fy = y - iy;
    const ux = fx * fx * (3 - 2 * fx);
    const uy = fy * fy * (3 - 2 * fy);
    const a = hash2(ix, iy);
    const b = hash2(ix + 1, iy);
    const c = hash2(ix, iy + 1);
    const d = hash2(ix + 1, iy + 1);
    return a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy;
  }

  function fbm(x, y) {
    return vnoise(x, y) * 0.56 + vnoise(x * 2.07 + 11.3, y * 2.07 + 5.7) * 0.3 + vnoise(x * 4.19 + 3.1, y * 4.19 + 19.4) * 0.14;
  }

  // Offscreen low-res buffer for the smooth textured painterly beam (upscaled smoothly onto beamCanvas).
  const off = document.createElement("canvas");
  const octx = off.getContext("2d");
  let oimg = null;

  let sw = 0;
  let sh = 0;
  let cw = 0;
  let ch = 0;
  let cx0 = 0;
  let cy0 = 0;
  let ox = 0;
  let oy = 0;
  let dpr = 1;

  function resize() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    const sr = stage.getBoundingClientRect();
    const cr = card.getBoundingClientRect();
    sw = Math.max(1, Math.round(sr.width));
    sh = Math.max(1, Math.round(sr.height));
    cw = Math.max(1, Math.round(cr.width));
    ch = Math.max(1, Math.round(cr.height));
    cx0 = cr.left - sr.left;
    cy0 = cr.top - sr.top;
    if (beaconCore) {
      const br = beaconCore.getBoundingClientRect();
      ox = br.left - sr.left + br.width * 0.5;
      oy = br.top - sr.top + br.height * 0.5;
    } else {
      ox = sw * 0.9;
      oy = sh * 0.87;
    }

    beamCanvas.width = sw;
    beamCanvas.height = sh;
    glyphCanvas.width = Math.round(cw * dpr);
    glyphCanvas.height = Math.round(ch * dpr);
    gctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    off.width = Math.max(80, Math.round(sw / 4));
    off.height = Math.max(80, Math.round(sh / 4));
    oimg = octx.createImageData(off.width, off.height);
  }

  let pointerActive = false;
  let pointerAngle = -2.08;
  let currentAngle = -2.08;

  stage.addEventListener("pointermove", (e) => {
    const r = stage.getBoundingClientRect();
    const dx = e.clientX - r.left - ox;
    const dy = e.clientY - r.top - oy;
    let a = Math.atan2(dy, dx);
    // Clamp into upper-left sweep arc so the beam stays composed on the card.
    a = Math.max(-2.72, Math.min(-1.62, a));
    pointerAngle = a;
    pointerActive = true;
  });

  stage.addEventListener("pointerleave", () => {
    pointerActive = false;
  });

  // Reusable sample scratch buffer (zero per-pixel allocations) + hoisted per-frame constants.
  const _sample = { intensity: 0, r: 0, g: 0, b: 0 };
  let fBx = 0;
  let fBy = 0;
  let fInvReach = 1;
  let fInvHeight = 1;
  let fT1 = 0;
  let fT2 = 0;
  let fT3 = 0;
  let fT4 = 0;
  let fT5 = 0;
  let fT6 = 0;
  let fTGrain = 0;

  function prepareFrame(angle, t) {
    fBx = Math.cos(angle);
    fBy = Math.sin(angle);
    const span = Math.max(sw, sh, 1);
    fInvReach = 1 / (span * 1.32);
    fInvHeight = 1 / (span * 0.86);
    fT1 = t * 0.1;
    fT2 = -t * 0.08;
    fT3 = -t * 0.09 + 7.2;
    fT4 = t * 0.11 + 3.4;
    fT5 = t * 0.12;
    fT6 = -t * 0.09;
    fTGrain = t * 8;
  }

  // Sample beam intensity + domain-warped organic grain + workshop chromatic ramp at stage coordinates (px, py).
  function sampleField(px, py) {
    const dx = px - ox;
    const dy = py - oy;
    if (dx * dx + dy * dy < 36) return null;
    const along = dx * fBx + dy * fBy;
    if (along <= 0) return null;
    const cross = Math.abs(dx * -fBy + dy * fBx);
    // Cone widens organically with distance from the beacon lens.
    const halfWidth = 10 + along * 0.27;
    const edge = cross / halfWidth;
    if (edge >= 1.38) return null;

    const radial = Math.max(0, 1 - Math.pow(edge, 1.8));
    const reach = Math.exp(-Math.pow(along * fInvReach, 1.85));
    // Domain-warped painterly fBM + fine film grain.
    const warpX = fbm(px * 0.011 + fT1, py * 0.011 + fT2);
    const warpY = fbm(px * 0.014 + fT3, py * 0.014 + fT4);
    const n1 = fbm(px * 0.014 + warpX * 1.45 + fT5, py * 0.014 + warpY * 1.45 + fT6);
    const grain = (hash2((px * 0.9) | 0, (py * 0.9 + fTGrain) | 0) - 0.5) * 0.14;
    const intensity = Math.max(0, Math.min(1, radial * reach * (0.52 + 0.78 * n1) + grain * radial));
    if (intensity < 0.025) return null;

    // Color shifts smoothly: machine emerald (#67df7f) -> warm workshop amber-gold (#e8cc6e) -> luminous chalk mist (#d8eee6)
    const heightMix = Math.max(0, Math.min(1, along * fInvHeight + (warpY - 0.5) * 0.3));
    let r;
    let g;
    let b;
    if (heightMix < 0.45) {
      const k = heightMix / 0.45;
      r = 103 + (232 - 103) * k;
      g = 223 + (204 - 223) * k;
      b = 127 + (110 - 127) * k;
    } else {
      const k = (heightMix - 0.45) / 0.55;
      r = 232 + (216 - 232) * k + (n1 - 0.5) * 34;
      g = 204 + (238 - 204) * k;
      b = 110 + (230 - 110) * k + (warpX - 0.5) * 36;
    }
    _sample.intensity = intensity;
    _sample.r = r < 0 ? 0 : r > 255 ? 255 : r;
    _sample.g = g < 0 ? 0 : g > 255 ? 255 : g;
    _sample.b = b < 0 ? 0 : b > 255 ? 255 : b;
    return _sample;
  }

  let running = false;
  let rafId = 0;
  let startTs = 0;
  let lastDrawTs = 0;

  function renderFrame(ts, forceDraw) {
    if (!startTs) startTs = ts;
    // Pace ambient beam animation to ~30fps to save laptop CPU/battery; pointer tracking remains instant.
    if (!forceDraw && !reduced && !pointerActive && lastDrawTs && ts - lastDrawTs < 32) {
      if (running) rafId = requestAnimationFrame(renderFrame);
      return;
    }
    lastDrawTs = ts;
    const t = reduced ? 2.4 : (ts - startTs) * 0.001;
    const targetAngle = pointerActive ? pointerAngle : -2.18 + Math.sin(t * 0.52) * 0.42;
    currentAngle += (targetAngle - currentAngle) * (reduced ? 1 : 0.14);
    prepareFrame(currentAngle, t);

    // 1. Paint smooth textured organic gradient beam onto offscreen buffer, then draw smoothly onto stage canvas.
    if (oimg) {
      const ow = off.width;
      const oh = off.height;
      const data = oimg.data;
      const sx = sw / ow;
      const sy = sh / oh;
      for (let y = 0; y < oh; y++) {
        const py = y * sy;
        for (let x = 0; x < ow; x++) {
          const px = x * sx;
          const idx = (y * ow + x) * 4;
          const s = sampleField(px, py);
          if (!s) {
            data[idx] = 17;
            data[idx + 1] = 21;
            data[idx + 2] = 18;
            data[idx + 3] = 255;
          } else {
            const a = s.intensity * 0.96;
            const r = 17 + s.r * a;
            const g = 21 + s.g * a;
            const b = 18 + s.b * a;
            data[idx] = r > 255 ? 255 : r;
            data[idx + 1] = g > 255 ? 255 : g;
            data[idx + 2] = b > 255 ? 255 : b;
            data[idx + 3] = 255;
          }
        }
      }
      octx.putImageData(oimg, 0, 0);
      bctx.imageSmoothingEnabled = true;
      bctx.drawImage(off, 0, 0, sw, sh);
    }

    // 2. Transform the intersecting slice strictly inside .ascii-card into live density-mapped ASCII glyphs!
    gctx.clearRect(0, 0, cw, ch);
    const cellW = 7.5;
    const cellH = 11.5;
    gctx.font = '500 10.5px "Martian Mono", ui-monospace, "SF Mono", Menlo, monospace';
    gctx.textBaseline = "top";
    for (let gy = 2; gy < ch - 2; gy += cellH) {
      const py = cy0 + gy + cellH * 0.5;
      for (let gx = 4; gx < cw - 4; gx += cellW) {
        const px = cx0 + gx + cellW * 0.5;
        const s = sampleField(px, py);
        if (!s || s.intensity < 0.08) continue;
        const gIdx = Math.min(GLYPHS.length - 1, Math.floor(s.intensity * GLYPHS.length));
        const chGlyph = GLYPHS[gIdx];
        if (chGlyph === " ") continue;
        const alpha = Math.min(0.84, 0.18 + s.intensity * 0.66);
        gctx.fillStyle = `rgba(${s.r | 0}, ${s.g | 0}, ${s.b | 0}, ${alpha.toFixed(2)})`;
        gctx.fillText(chGlyph, gx, gy);
      }
    }

    // 3. Light up checkmarks cleanly as the beam sweeps across the card's rows.
    const progress = (currentAngle - -2.62) / (-1.74 - -2.62);
    lines.forEach((el, i) => {
      const threshold = 0.14 + i * 0.16;
      el.classList.toggle("lit", reduced || progress >= threshold);
    });

    if (running && !reduced) {
      rafId = requestAnimationFrame(renderFrame);
    }
  }

  resize();
  renderFrame(performance.now(), true);
  const ro = new ResizeObserver(() => {
    resize();
    if (reduced || !running) renderFrame(performance.now(), true);
  });
  ro.observe(stage);

  if (reduced) {
    renderFrame(performance.now(), true);
    return;
  }

  const io = new IntersectionObserver(
    (entries) => {
      const vis = entries.some((e) => e.isIntersecting);
      if (vis && !running) {
        running = true;
        rafId = requestAnimationFrame(renderFrame);
      } else if (!vis && running) {
        running = false;
        cancelAnimationFrame(rafId);
      }
    },
    { threshold: 0.05 },
  );
  io.observe(stage);
})();
