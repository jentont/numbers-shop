(() => {
  const button = document.querySelector('#music');
  const music = new Audio('static/winter.mp3');
  music.loop = true;
  music.volume = 0.26;
  let enabled = true;
  try { enabled = localStorage.getItem('solik.music') !== 'off'; } catch {}
  const sync = () => button.setAttribute('aria-pressed', String(!music.paused));
  const resume = () => {
    if (enabled && document.visibilityState === 'visible' && music.paused)
      music.play().catch(sync);
  };
  music.onplaying = music.onpause = sync;
  const labels = {ru:'Фоновая музыка',en:'Background music',zh:'背景音乐',es:'Música de fondo',hi:'पृष्ठभूमि संगीत',ar:'موسيقى الخلفية'};
  const label = () => button.setAttribute('aria-label', labels[document.documentElement.lang] || labels.en);
  label();
  new MutationObserver(label).observe(document.documentElement,{attributes:true,attributeFilter:['lang']});
  button.onclick = () => {
    enabled = music.paused;
    if (enabled) resume(); else music.pause();
    try { localStorage.setItem('solik.music', enabled ? 'on' : 'off'); } catch {}
  };
  document.addEventListener('visibilitychange', () => document.hidden ? music.pause() : resume());
  document.addEventListener('click', e => { if (!button.contains(e.target)) resume(); });
  resume();

  const snow = document.createElement('div');
  snow.id = 'snow';
  snow.setAttribute('aria-hidden','true');
  for(let i=0;i<42;i++){
    const dot = document.createElement('i');
    const size = 1+Math.random()*3;
    dot.style.cssText = 'left:'+Math.random()*100+'%;width:'+size+'px;height:'+size+'px;opacity:'+(size*.13)+';animation-duration:'+(24-size*3.6)+'s;animation-delay:-'+Math.random()*26+'s';
    snow.append(dot);
  }
  document.body.append(snow);
  const lights = document.createElement('div');
  lights.className = 'winter-lights';
  lights.setAttribute('aria-hidden','true');
  let art = '<path d="M0 1 Q100 36 200 1 Q300 36 400 1" stroke="#828796" fill="none"/>';
  for(let i=0;i<20;i++){
    const x=10+i*20, u=x%200/200, y=1+70*u*(1-u);
    art += `<g transform="translate(${x} ${y})"><path d="M0 0v5" stroke="#aaa"/><ellipse cy="6" rx="2.2" ry="3.3" fill="white" style="animation-delay:-${i*.73}s"/></g>`;
  }
  for(const x of [40,360]){
    art += `<g transform="translate(${x} 12)" stroke="#eee" fill="none"><path d="M0 0v12"/><circle cy="19" r="7"/><path d="M-6 16l3 4 3-4 3 4 3-4"/></g>`;
  }
  lights.innerHTML = '<svg width="100%" height="100%" viewBox="0 0 400 42" preserveAspectRatio="none">'+art+'</svg>';
  document.querySelector('.top').after(lights);
})();
