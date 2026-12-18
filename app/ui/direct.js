// Conexión directa entre dos FLACo con WebRTC, sin abrir puertos.
// Python trae y lleva las señales (mensajes privados de Soulseek) y los archivos (puente local).
// Cada enlace atiende una petición a la vez: {op:'list'}, {op:'get',p,from} o {op:'stop'};
// la respuesta son bloques binarios y un aviso final {end:true} o {end:true,err}.
const direct = (() => {
  const ICE = [{urls: ['stun:stun.l.google.com:19302', 'stun:stun.cloudflare.com:3478']}];
  const BLOCK = 64 * 1024, HIGH = 8 << 20, LOW = 2 << 20, SAVE = 1 << 20;
  const OPEN_MS = 60000, QUIET_MS = 45000;
  const out = new Map();      // amigo -> enlace que abrí yo para bajar
  const inc = new Map();      // amigo -> enlace que abrió para bajar de mí
  const opening = new Map();  // amigo -> promesa en curso
  const retryAt = new Map();
  const pumping = new Set();
  let base = '';
  const py = () => window.pywebview.api;

  const b64 = buf => { let s = ''; for (const c of new Uint8Array(buf)) s += String.fromCharCode(c); return btoa(s) };
  const pipe = (data, t) => new Response(new Blob([data]).stream().pipeThrough(t)).arrayBuffer();
  const pack = async d => b64(await pipe(JSON.stringify({type: d.type, sdp: slim(d.sdp)}), new CompressionStream('deflate-raw')));
  const unpack = async s => JSON.parse(new TextDecoder().decode(
    await pipe(Uint8Array.from(atob(s), c => c.charCodeAt(0)), new DecompressionStream('deflate-raw'))));
  // Solo rutas UDP: acorta el mensaje.
  const slim = sdp => sdp.split('\r\n').filter(l => !(l.startsWith('a=candidate') && !/ udp /i.test(l))).join('\r\n');

  function gathered(pc) {
    return new Promise(done => {
      if (pc.iceGatheringState === 'complete') return done();
      const t = setTimeout(done, 5000);
      pc.addEventListener('icegatheringstatechange', () => {
        if (pc.iceGatheringState === 'complete') { clearTimeout(t); done() }
      });
    });
  }

  function peer(user, map, id) {
    const pc = new RTCPeerConnection({iceServers: ICE});
    const link = {user, id, pc, dc: null, dead: false, job: null, sending: null};
    link.kill = () => {
      if (link.dead) return;
      link.dead = true;
      if (link.sending) link.sending.abort();
      if (link.job) link.job.fail(new Error('enlace'));
      if (map.get(user) === link) map.delete(user);
      pc.close();
    };
    pc.onconnectionstatechange = () => { if (['failed', 'closed'].includes(pc.connectionState)) link.kill() };
    return link;
  }

  // --- Quien baja ---

  function open(user) {
    const l = out.get(user);
    if (l && !l.dead && l.dc.readyState === 'open') return Promise.resolve(l);
    if (!opening.has(user)) opening.set(user, dial(user).finally(() => opening.delete(user)));
    return opening.get(user);
  }

  async function dial(user) {
    const old = out.get(user);
    if (old) old.kill();
    const id = [...crypto.getRandomValues(new Uint8Array(8))].map(b => b.toString(16).padStart(2, '0')).join('');
    const link = peer(user, out, id);
    out.set(user, link);
    const dc = link.dc = link.pc.createDataChannel('flaco');
    dc.binaryType = 'arraybuffer';
    dc.onclose = link.kill;
    dc.onmessage = e => { if (link.job) link.job.take(e.data) };
    const ready = new Promise((ok, no) => {
      const t = setTimeout(() => { link.kill(); no(new Error('sin respuesta')) }, OPEN_MS);
      dc.onopen = () => { clearTimeout(t); ok(link) };
    });
    try {
      await link.pc.setLocalDescription(await link.pc.createOffer());
      await gathered(link.pc);
      const r = await py().directo_enviar(user, id, 'o', await pack(link.pc.localDescription));
      if (!r.ok) throw new Error(r.error);
      return await ready;
    } catch (e) { ready.catch(() => {}); link.kill(); throw e }
  }

  // onData se llama en orden; la promesa termina con el aviso final.
  function ask(link, req, onData) {
    return new Promise((ok, no) => {
      let timer;
      const finish = (fn, v) => { clearTimeout(timer); link.job = null; fn(v) };
      const alive = () => { clearTimeout(timer); timer = setTimeout(() => { link.kill() }, QUIET_MS) };
      link.job = {
        take(d) {
          alive();
          if (typeof d !== 'string') return onData(d);
          const m = JSON.parse(d);
          if (m.end) m.err ? finish(no, new Error(m.err)) : finish(ok);
        },
        fail: e => finish(no, e),
      };
      alive();
      if (link.dead || link.dc.readyState !== 'open') return link.job.fail(new Error('enlace'));
      link.dc.send(JSON.stringify(req));
    });
  }

  async function idle(link) { while (link.busy) await link.busy.catch(() => {}) }

  async function exclusive(link, work) {
    await idle(link);
    const p = link.busy = work();
    try { return await p } finally { if (link.busy === p) link.busy = null }
  }

  async function catalog(user) {
    const link = await open(user), parts = [];
    link.wanted = true;  // la descarga en curso cede el turno al terminar su canción
    try {
      await exclusive(link, () => ask(link, {op: 'list'}, d => parts.push(d)));
    } finally { link.wanted = false }
    return new Blob(parts).text();
  }

  async function fetchOne(link, item) {
    let chunks = [], held = 0, at = item.from, stopped = false, saving = Promise.resolve();
    const save = () => {
      if (!held) return;
      const body = new Blob(chunks), pos = at;
      at += held; chunks = []; held = 0;
      saving = saving.then(async () => {
        if (stopped) return;
        const r = await fetch(`${base}/r?i=${item.id}&f=${pos}`, {method: 'POST', body});
        if (!r.ok) { stopped = true; if (!link.dead) link.dc.send('{"op":"stop"}') }  // en pausa
      });
      saving.catch(() => {});
    };
    await ask(link, {op: 'get', p: item.p, from: item.from}, d => {
      chunks.push(d); held += d.byteLength;
      if (held >= SAVE) save();
    });
    save();
    await saving;
  }

  async function pump(user) {
    if (pumping.has(user)) return;
    pumping.add(user);
    try {
      const link = await open(user);
      while (!link.dead) {
        if (link.wanted) await new Promise(r => setTimeout(r, 50));
        const more = await exclusive(link, async () => {
          const item = await py().directo_siguiente(user);
          if (!item) return false;
          let err = '';
          try { await fetchOne(link, item) } catch (e) { err = link.dead ? 'enlace' : e.message || 'error' }
          await py().directo_fin(item.id, err);
          return true;
        });
        if (!more) break;
      }
    } catch (e) { retryAt.set(user, Date.now() + 20000) } finally { pumping.delete(user) }
  }

  // --- Quien comparte ---

  async function answer(user, id, data) {
    const old = inc.get(user);
    if (old) old.kill();
    const link = peer(user, inc, id);
    inc.set(user, link);
    const t = setTimeout(() => { if (!link.dc || link.dc.readyState !== 'open') link.kill() }, OPEN_MS);
    link.pc.ondatachannel = e => {
      const dc = link.dc = e.channel;
      dc.binaryType = 'arraybuffer';
      dc.bufferedAmountLowThreshold = LOW;
      dc.onclose = () => { clearTimeout(t); link.kill() };
      dc.onmessage = m => { if (typeof m.data === 'string') serve(link, JSON.parse(m.data)) };
    };
    try {
      await link.pc.setRemoteDescription(await unpack(data));
      await link.pc.setLocalDescription(await link.pc.createAnswer());
      await gathered(link.pc);
      const r = await py().directo_enviar(user, id, 'a', await pack(link.pc.localDescription));
      if (!r.ok) throw new Error(r.error);
    } catch (e) { link.kill() }
  }

  function room(dc) {
    if (dc.bufferedAmount < HIGH) return null;
    return new Promise((ok, no) => {
      const clean = () => { dc.removeEventListener('bufferedamountlow', low); dc.removeEventListener('close', gone) };
      const low = () => { clean(); ok() }, gone = () => { clean(); no(new Error('enlace')) };
      dc.addEventListener('bufferedamountlow', low); dc.addEventListener('close', gone);
    });
  }

  async function push(link, bytes) {
    for (let i = 0; i < bytes.byteLength; i += BLOCK) {
      await room(link.dc);
      link.dc.send(bytes.subarray(i, i + BLOCK));
    }
  }

  async function serve(link, req) {
    if (req.op === 'stop') { if (link.sending) link.sending.abort(); return }
    if (link.sending) return;
    const ctl = link.sending = new AbortController();
    let err;
    try {
      if (req.op === 'list') await push(link, new TextEncoder().encode(await py().directo_indice(link.user)));
      else if (req.op === 'get') {
        const q = new URLSearchParams({p: String(req.p), f: String(Number(req.from) || 0), u: link.user});
        const r = await fetch(`${base}/s?${q}`, {signal: ctl.signal});
        if (!r.ok) throw new Error('el archivo ya no está en la carpeta');
        const reader = r.body.getReader();
        for (let x; !(x = await reader.read()).done;) {
          if (ctl.signal.aborted) break;
          await push(link, x.value);
        }
      }
    } catch (e) { if (!ctl.signal.aborted) err = e.message || 'error' }
    link.sending = null;
    if (!link.dead && link.dc.readyState === 'open') link.dc.send(JSON.stringify({end: true, err}));
  }

  // --- Lo llama Python: señales nuevas y amigos con canciones pendientes ---

  function tick(signals, waiting) {
    for (const s of signals) {
      if (s.k === 'o') answer(s.u, s.i, s.d);
      else {
        const l = out.get(s.u);
        if (l && l.id === s.i && !l.dead && !l.pc.remoteDescription) {
          unpack(s.d).then(d => l.pc.setRemoteDescription(d)).catch(() => l.kill());
        }
      }
    }
    for (const u of waiting) if ((retryAt.get(u) || 0) < Date.now()) pump(u);
    return true;
  }

  function drop(user) { for (const m of [out, inc]) { const l = m.get(user); if (l) l.kill() } }
  function reset() { for (const m of [out, inc]) for (const l of [...m.values()]) l.kill() }

  return {tick, catalog, drop, reset, start: url => { base = url }, links: {out, inc}};
})();
