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
