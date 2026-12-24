(function () {
  const c = document.createElement("canvas");
  c.id = "snow";
  document.body.prepend(c);
  const ctx = c.getContext("2d");
  let w, h, flakes = [];
  function resize() {
    w = c.width = window.innerWidth;
    h = c.height = window.innerHeight;
  }
  window.addEventListener("resize", resize);
  resize();
  for (let i = 0; i < 95; i++) {
    flakes.push({
      x: Math.random() * w, y: Math.random() * h,
      r: Math.random() * 2.6 + .7, speed: Math.random() * .9 + .35,
      drift: Math.random() * Math.PI * 2
    });
  }
  function tick() {
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "rgba(255,255,255,.78)";
    for (const f of flakes) {
      f.y += f.speed;
      f.drift += .012;
      f.x += Math.sin(f.drift) * .45;
      if (f.y > h + 5) { f.y = -5; f.x = Math.random() * w; }
      ctx.beginPath();
      ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
      ctx.fill();
    }
    requestAnimationFrame(tick);
  }
  tick();
})();
