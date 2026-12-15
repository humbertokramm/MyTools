/* ------------------------------------------------------------------
   Gancho do termoview.py: termografia alinhada sobre a vista 2D da placa.

   Cada foto visivel (DC) recebe uma homografia H: pixel da foto -> placa
   (mil, as mesmas coordenadas do PcbDoc). Ela vem de:
     - 4 cantos arrastados sobre a placa (perspectiva livre), ou
     - 4+ pares de pontos foto <-> placa (minimos quadrados; manda quando existe).
   A termica (IR) segue a foto pelo registro IR -> DC da camera (escala +
   deslocamento, ajustavel). Sombras sao poligonos em pixels da foto: o que
   cai dentro delas nao conta.

   A foto e a termica sao elementos por cima do canvas, com matrix3d. Nada do
   desenho do viewer muda: o drawPCB original roda e, depois dele, a camada.
   ------------------------------------------------------------------ */
(function () {
  'use strict';

  const LISTA_PADRAO = '';   // a lista vem do alinhamento ou do componentes.txt da pasta
  const IDS = { topCobre: 1, botCobre: 32, topSilk: 33, botSilk: 34, padsVias: 74 };
  const MIL_MM = 0.0254;

  const T = {
    pares: [], fotos: {}, orfas: {}, atual: null, modo: 'navegar', camada: 'ambas', opac: 0.6,
    escala: { auto: true, lo: 25, hi: 75 }, mosaico: false, marcar: true,
    componentes: LISTA_PADRAO, grudar: true, parPend: null, polyPend: null,
    ir: {}, imgs: {}, canvasIR: {}, resultado: null, versaoEscala: 0,
  };

  /* ---------------- matrizes 3x3 (linha a linha) ---------------- */
  const mul = (A, B) => [
    A[0] * B[0] + A[1] * B[3] + A[2] * B[6], A[0] * B[1] + A[1] * B[4] + A[2] * B[7], A[0] * B[2] + A[1] * B[5] + A[2] * B[8],
    A[3] * B[0] + A[4] * B[3] + A[5] * B[6], A[3] * B[1] + A[4] * B[4] + A[5] * B[7], A[3] * B[2] + A[4] * B[5] + A[5] * B[8],
    A[6] * B[0] + A[7] * B[3] + A[8] * B[6], A[6] * B[1] + A[7] * B[4] + A[8] * B[7], A[6] * B[2] + A[7] * B[5] + A[8] * B[8]];
  function inv(m) {
    const [a, b, c, d, e, f, g, h, i] = m;
    const A = e * i - f * h, B = -(d * i - f * g), C = d * h - e * g;
    const det = a * A + b * B + c * C;
    if (!det) return null;
    return [A / det, -(b * i - c * h) / det, (b * f - c * e) / det,
            B / det, (a * i - c * g) / det, -(a * f - c * d) / det,
            C / det, -(a * h - b * g) / det, (a * e - b * d) / det];
  }
  const ap = (H, x, y) => { const w = H[6] * x + H[7] * y + H[8]; return [(H[0] * x + H[1] * y + H[2]) / w, (H[3] * x + H[4] * y + H[5]) / w]; };

  function normaliza(pts) {
    let cx = 0, cy = 0; pts.forEach(p => { cx += p[0]; cy += p[1]; }); cx /= pts.length; cy /= pts.length;
    let d = 0; pts.forEach(p => { d += Math.hypot(p[0] - cx, p[1] - cy); }); d = (d / pts.length) || 1;
    const s = Math.SQRT2 / d;
    return [s, 0, -s * cx, 0, s, -s * cy, 0, 0, 1];
  }
  /* Homografia src -> dst por minimos quadrados (DLT normalizado, h33 = 1). */
  function homografia(src, dst) {
    if (src.length < 4) return null;
    const Ts = normaliza(src), Td = normaliza(dst);
    const N = Array.from({ length: 8 }, () => new Array(9).fill(0));
    for (let k = 0; k < src.length; k++) {
      const [x, y] = ap(Ts, src[k][0], src[k][1]), [X, Y] = ap(Td, dst[k][0], dst[k][1]);
      const rows = [[x, y, 1, 0, 0, 0, -X * x, -X * y, X], [0, 0, 0, x, y, 1, -Y * x, -Y * y, Y]];
      for (const r of rows) for (let i = 0; i < 8; i++) for (let j = 0; j < 9; j++) N[i][j] += r[i] * r[j];
    }
    for (let c = 0; c < 8; c++) {                       // Gauss com pivo parcial
      let p = c; for (let r = c + 1; r < 8; r++) if (Math.abs(N[r][c]) > Math.abs(N[p][c])) p = r;
      if (Math.abs(N[p][c]) < 1e-12) return null;
      [N[c], N[p]] = [N[p], N[c]];
      for (let r = 0; r < 8; r++) if (r !== c) { const k = N[r][c] / N[c][c]; for (let j = c; j < 9; j++) N[r][j] -= k * N[c][j]; }
    }
    const h = N.map((r, i) => r[8] / r[i]);
    const Hn = [h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7], 1];
    const H = mul(inv(Td), mul(Hn, Ts));
    return H.map(v => v / H[8]);
  }

  /* ---------------- estado de cada foto ---------------- */
  function foto(id) {
    if (!T.fotos[id]) {
      const par = T.pares.find(p => p.id === id) || {};
      T.fotos[id] = { lado: 'Top', condicao: par.condicao_padrao || 'com carga', cantos: null,
                      pares: [], sombras: [], adesivos: [], ir: null, w: 0, h: 0 };
    }
    return T.fotos[id];
  }
  const parDe = id => T.pares.find(p => p.id === id);
  const cantosDC = f => [[0, 0], [f.w, 0], [f.w, f.h], [0, f.h]];

  /* H da foto: pares (4+) mandam; senao os cantos. Atualiza f._H e f._Hi. */
  function recalcula(f) {
    let H = null;
    if (f.pares.length >= 4) {
      H = homografia(f.pares.map(p => p.f), f.pares.map(p => p.p));
      if (H && f.w) f.cantos = cantosDC(f).map(c => ap(H, c[0], c[1]));
    } else if (f.cantos && f.w) {
      H = homografia(cantosDC(f), f.cantos);
    }
    f._H = H; f._Hi = H ? inv(H) : null;
    f._v = (f._v || 0) + 1;
  }
  const alinhada = f => !!(f && f._H);

  function regIR(f, id) {
    if (f.ir) return f.ir;
    const r = (parDe(id) || {}).registro || f.irAuto;       // irAuto: copia gravada no alinhamento
    if (r) return { x0: r.x0, y0: r.y0, largura: r.largura };
    // sem registro: valor tipico da FLIR E30 nas fotos do 48VS (1664x1248 -> x0 374, y0 559, L 750)
    const w = f.w || 1664, h = f.h || 1248;
    return { x0: w * 0.225, y0: h * 0.448, largura: w * 0.451 };
  }
  const irDC = (f, id) => { const r = regIR(f, id), d = T.ir[id]; const e = r.largura / (d ? d.w : 160); return [e, 0, r.x0, 0, e, r.y0, 0, 0, 1]; };

  function dentro(poly, x, y) {
    let s = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const [xi, yi] = poly[i], [xj, yj] = poly[j];
      if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) s = !s;
    }
    return s;
  }
  const naSombra = (f, u, v) => f.sombras.some(p => dentro(p, u, v));
  /* Adesivo: poligono na FOTO (onde o adesivo aparece, com a paralaxe que
     tiver) que mede um componente - designador ou nome livre ("SOM"). Vale
     mesmo dentro de uma sombra: da para sombrear o dissipador inteiro e
     deixar so o adesivo. Devolve o nome, ou null. */
  const naAdesivo = (f, u, v) => { const a = (f.adesivos || []).find(a => dentro(a.poly, u, v)); return a ? a.nome : null; };
  const invalido = (f, u, v) => naSombra(f, u, v) && !naAdesivo(f, u, v);

  /* ---------------- carga do servidor ---------------- */
  const enc = rel => rel.split('/').map(encodeURIComponent).join('/');

  async function carregarIR(id) {
    if (T.ir[id]) return T.ir[id];
    const r = await fetch('termo/ir/' + enc(id), { cache: 'no-store' });
    const d = await r.json();
    if (d.erro) throw new Error(d.erro);
    T.ir[id] = d;
    return d;
  }

  function carregarFoto(id) {
    const par = parDe(id);
    if (T.imgs[id]) return Promise.resolve(T.imgs[id]);
    return new Promise((ok, falha) => {
      const im = new Image();
      im.onload = () => { T.imgs[id] = im; const f = foto(id); f.w = im.naturalWidth; f.h = im.naturalHeight; recalcula(f); ok(im); };
      im.onerror = () => falha(new Error('nao abriu ' + par.dc));
      im.src = 'termo/arq/' + enc(par.dc);
    });
  }

  let timerSalvar = null;
  function sujo() {
    marcaStatusSalvo('alterado…');
    clearTimeout(timerSalvar);
    timerSalvar = setTimeout(salvar, 1200);
  }
  // registro automatico IR->foto (anotado/resumo.json) copiado para o alinhamento,
  // para nao depender daquela pasta continuar existindo
  function irAutoDe(f, id) {
    const r = (parDe(id) || {}).registro || f.irAuto;
    return r ? { x0: r.x0, y0: r.y0, largura: r.largura } : null;
  }
  // Toda gravacao diz de que pasta a pagina veio. Se a aba ficou aberta e outro
  // termoview (outra pasta) subiu na mesma porta, o servidor recusa (409).
  const enviar = (url, corpo) => fetch(url, { method: 'POST', body: corpo,
    headers: { 'X-Termo-Pasta': encodeURIComponent(T.pasta || '') } });
  async function avisoOutraPasta(r) {
    const j = await r.json().catch(() => ({}));
    const msg = 'Esta página foi aberta para ' + (T.pasta || '?') + ', mas o termoview nesta porta agora serve ' +
                (j.pasta_do_servidor || 'outra pasta') + '. Nada foi gravado. Recarregue a página (F5).';
    setStatus('Termografia: ' + msg);
    if (!avisoOutraPasta.feito) { avisoOutraPasta.feito = true; alert(msg); }
  }
  async function salvar() {
    const fotos = Object.assign({}, T.orfas);
    for (const [id, f] of Object.entries(T.fotos)) {
      if (!f.cantos && !f.pares.length && !f.sombras.length && !f.adesivos.length && !f.ir && !f.descartada && f.condicao === (parDe(id) || {}).condicao_padrao && f.lado === 'Top') continue;
      fotos[id] = { dc: (parDe(id) || {}).dc, lado: f.lado, condicao: f.condicao, w: f.w, h: f.h, descartada: !!f.descartada,
                    cantos: f.cantos, pares: f.pares, sombras: f.sombras, adesivos: f.adesivos, ir: f.ir, ir_auto: irAutoDe(f, id), H: f._H || null };
    }
    const corpo = { versao: 1, placa: (S.pcb && S.pcb.name) || '', salvo_em: new Date().toISOString(),
                    componentes: T.componentes, escala: T.escala, fotos };
    try {
      const r = await enviar('termo/alinhamento.json', JSON.stringify(corpo));
      if (r.status === 409) { avisoOutraPasta(r); throw new Error('página de outra pasta — recarregue (F5)'); }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      marcaStatusSalvo('salvo ' + new Date().toLocaleTimeString().slice(0, 5));
    } catch (e) { marcaStatusSalvo('ERRO ao salvar: ' + (e.message || e)); }
  }

  /* ---------------- vista ---------------- */
  const dpr = () => devicePixelRatio || 1;
  function V3() { const m = viewMatrix(); return [m[0], m[2], m[4], m[1], m[3], m[5], 0, 0, 1]; }
  function css3d(M) {
    const m = M.map(v => v / M[8]);
    return 'matrix3d(' + [m[0], m[3], 0, m[6], m[1], m[4], 0, m[7], 0, 0, 1, 0, m[2], m[5], 0, m[8]].join(',') + ')';
  }
  const ladoDaVista = () => (S.pcbView.flip ? 'Bottom' : 'Top');

  function aplicaLado(lado) {
    const baixo = lado === 'Bottom';
    S.pcbView.flip = baixo;
    const chk = document.getElementById('optFlip'); if (chk) chk.checked = baixo;
    const manter = [baixo ? IDS.botCobre : IDS.topCobre, baixo ? IDS.botSilk : IDS.topSilk, IDS.padsVias, 'holes', 'board'];
    S.visible = new Set(manter.filter(k => typeof k !== 'number' || S.pcb.layers.has(k)));
    S.active = null;
    try { renderSide(); } catch (e) {}
    redraw();
  }

  /* ---------------- camada por cima do canvas ---------------- */
  let camada, imgEl, marcas, mctx;
  function montaCamada() {
    const host = cv.parentNode;
    camada = document.createElement('div');
    camada.id = 'termoCamada';
    camada.style.cssText = 'position:absolute;pointer-events:none;overflow:hidden;left:0;top:0';
    imgEl = document.createElement('img');
    imgEl.style.cssText = 'position:absolute;left:0;top:0;transform-origin:0 0;display:none;max-width:none';
    camada.appendChild(imgEl);
    marcas = document.createElement('canvas');
    marcas.style.cssText = 'position:absolute;left:0;top:0;z-index:5';
    camada.appendChild(marcas);
    mctx = marcas.getContext('2d');
    host.insertBefore(camada, cv.nextSibling);
  }

  const PALETA = [[0, 0, 0, 20], [0.15, 40, 0, 140], [0.35, 150, 0, 160], [0.55, 225, 60, 50],
                  [0.75, 250, 160, 0], [0.9, 255, 230, 70], [1, 255, 255, 255]];
  function cor(v) {
    v = Math.max(0, Math.min(1, v));
    for (let k = 1; k < PALETA.length; k++) {
      const a = PALETA[k - 1], b = PALETA[k];
      if (v <= b[0]) { const t = (v - a[0]) / (b[0] - a[0]); return [0, 1, 2].map(i => a[i + 1] + (b[i + 1] - a[i + 1]) * t); }
    }
    return [255, 255, 255];
  }
  function faixa(d) {
    if (!T.escala.auto) return [T.escala.lo, T.escala.hi];
    const s = d.t.slice().sort((a, b) => a - b);
    return [s[Math.floor(s.length * 0.02)], s[s.length - 1]];
  }

  /* Canvas da termica de uma foto: pixels fora da foto ou na sombra ficam transparentes. */
  function canvasIR(id) {
    const d = T.ir[id], f = foto(id);
    if (!d) return null;
    let c = T.canvasIR[id];
    const chave = [f._v, T.versaoEscala, JSON.stringify(regIR(f, id))].join('|');
    if (c && c._chave === chave) return c;
    if (!c) {
      c = document.createElement('canvas'); c.width = d.w; c.height = d.h;
      c.style.cssText = 'position:absolute;left:0;top:0;transform-origin:0 0';
      camada.insertBefore(c, marcas);
      T.canvasIR[id] = c;
    }
    const [lo, hi] = faixa(d), r = regIR(f, id), e = r.largura / d.w;
    const g = c.getContext('2d'), im = g.createImageData(d.w, d.h);
    for (let j = 0; j < d.h; j++) for (let i = 0; i < d.w; i++) {
      const k = j * d.w + i, u = r.x0 + (i + 0.5) * e, v = r.y0 + (j + 0.5) * e;
      const fora = (f.w && (u < 0 || v < 0 || u > f.w || v > f.h)) || invalido(f, u, v);
      const [R, G, B] = cor((d.t[k] - lo) / ((hi - lo) || 1));
      im.data[4 * k] = R; im.data[4 * k + 1] = G; im.data[4 * k + 2] = B; im.data[4 * k + 3] = fora ? 0 : 255;
    }
    g.putImageData(im, 0, 0);
    c._chave = chave;
    return c;
  }

  function atualizaCamada() {
    if (!camada) return;
    const naPlaca = S.view === 'pcb';
    camada.style.display = naPlaca ? '' : 'none';
    if (!naPlaca) return;
    camada.style.left = cv.offsetLeft + 'px'; camada.style.top = cv.offsetTop + 'px';
    camada.style.width = cv.clientWidth + 'px'; camada.style.height = cv.clientHeight + 'px';
    const Vc = mul([1 / dpr(), 0, 0, 0, 1 / dpr(), 0, 0, 0, 1], V3());
    const f = T.atual ? foto(T.atual) : null;
    const lado = ladoDaVista();

    // foto atual
    const mostraFoto = f && alinhada(f) && T.imgs[T.atual] && (T.camada === 'foto' || T.camada === 'ambas');
    if (mostraFoto) {
      if (imgEl.src !== T.imgs[T.atual].src) imgEl.src = T.imgs[T.atual].src;
      imgEl.style.width = f.w + 'px'; imgEl.style.height = f.h + 'px';
      imgEl.style.transform = css3d(mul(Vc, f._H));
      imgEl.style.opacity = (T.parPend ? 0.15 : T.opac);
      imgEl.style.display = '';
    } else imgEl.style.display = 'none';

    // termica: a da foto atual, ou todas as alinhadas deste lado (mosaico)
    const queroIR = T.camada === 'termica' || T.camada === 'ambas';
    const ids = new Set();
    if (queroIR) {
      if (T.mosaico) {
        const cond = f ? f.condicao : null;
        for (const [id, g] of Object.entries(T.fotos)) if (alinhada(g) && !g.descartada && g.lado === lado && (!cond || g.condicao === cond)) ids.add(id);
      } else if (f && alinhada(f)) ids.add(T.atual);
    }
    for (const [id, c] of Object.entries(T.canvasIR)) if (!ids.has(id)) c.style.display = 'none';
    for (const id of ids) {
      if (!T.ir[id]) { carregarIR(id).then(redraw).catch(() => {}); continue; }
      const g = foto(id), c = canvasIR(id);
      c.style.transform = css3d(mul(Vc, mul(g._H, irDC(g, id))));
      c.style.opacity = T.camada === 'ambas' ? Math.min(0.85, 1.1 - T.opac * 0.6) : 0.9;
      c.style.display = '';
    }
    desenhaMarcas(f, lado);
  }

  /* ---------------- marcas (cantos, pares, sombras, resultados) ---------------- */
  function desenhaMarcas(f, lado) {
    const d = dpr();
    if (marcas.width !== cv.width || marcas.height !== cv.height) { marcas.width = cv.width; marcas.height = cv.height; }
    marcas.style.width = cv.clientWidth + 'px'; marcas.style.height = cv.clientHeight + 'px';
    mctx.setTransform(1, 0, 0, 1, 0, 0); mctx.clearRect(0, 0, marcas.width, marcas.height);
    const dev = (x, y) => toDev(x, y);
    const fotoDev = (u, v) => dev(...ap(f._H, u, v));
    mctx.lineWidth = 1.5 * d; mctx.font = (11 * d) + 'px Segoe UI, Arial'; mctx.textBaseline = 'bottom';

    if (T.marcar && T.resultado) desenhaResultados(lado, dev, d);
    if (!f || !alinhada(f)) return;

    // sombras
    for (const poly of f.sombras) {
      mctx.beginPath(); poly.forEach((p, i) => { const q = fotoDev(p[0], p[1]); i ? mctx.lineTo(...q) : mctx.moveTo(...q); }); mctx.closePath();
      mctx.fillStyle = 'rgba(255,40,40,0.28)'; mctx.fill(); mctx.strokeStyle = '#ff5050'; mctx.stroke();
    }
    // adesivos (ciano, com o nome do componente que medem)
    for (const a of f.adesivos) {
      const qs = a.poly.map(p => fotoDev(p[0], p[1]));
      mctx.beginPath(); qs.forEach((q, i) => (i ? mctx.lineTo(...q) : mctx.moveTo(...q))); mctx.closePath();
      mctx.fillStyle = 'rgba(0,230,255,0.10)'; mctx.fill(); mctx.strokeStyle = '#00e6ff'; mctx.lineWidth = 2 * d; mctx.stroke(); mctx.lineWidth = 1.5 * d;
      const x = Math.min(...qs.map(q => q[0])), y = Math.min(...qs.map(q => q[1]));
      const txt = '◆ ' + a.nome, w = mctx.measureText(txt).width;
      mctx.fillStyle = 'rgba(0,0,0,0.75)'; mctx.fillRect(x - 2 * d, y - 15 * d, w + 4 * d, 14 * d);
      mctx.fillStyle = '#00e6ff'; mctx.fillText(txt, x, y - 2 * d);
    }
    if (T.polyPend && T.polyPend.length) {
      const c = T.modo === 'adesivo' ? '#00e6ff' : '#ffd040';
      mctx.beginPath(); T.polyPend.forEach((p, i) => { const q = fotoDev(p[0], p[1]); i ? mctx.lineTo(...q) : mctx.moveTo(...q); });
      mctx.strokeStyle = c; mctx.setLineDash([5 * d, 4 * d]); mctx.stroke(); mctx.setLineDash([]);
      T.polyPend.forEach(p => { const q = fotoDev(p[0], p[1]); mctx.fillStyle = c; mctx.fillRect(q[0] - 3 * d, q[1] - 3 * d, 6 * d, 6 * d); });
    }
    // contorno da foto e cantos
    const cs = cantosDC(f).map(c => fotoDev(c[0], c[1]));
    mctx.beginPath(); cs.forEach((q, i) => (i ? mctx.lineTo(...q) : mctx.moveTo(...q))); mctx.closePath();
    mctx.strokeStyle = 'rgba(120,200,255,0.8)'; mctx.stroke();
    if (T.modo === 'cantos') {
      const livre = f.pares.length < 4;
      cs.forEach((q, i) => {
        mctx.beginPath(); mctx.arc(q[0], q[1], 7 * d, 0, 2 * Math.PI);
        mctx.fillStyle = livre ? 'rgba(80,180,255,0.85)' : 'rgba(120,120,120,0.7)'; mctx.fill();
        mctx.fillStyle = '#fff'; mctx.fillText(['↖', '↗', '↘', '↙'][i], q[0] + 9 * d, q[1] - 4 * d);
      });
    }
    // pares
    f.pares.forEach((p, i) => {
      const a = fotoDev(p.f[0], p.f[1]), b = dev(p.p[0], p.p[1]);
      mctx.strokeStyle = '#40ff90'; mctx.beginPath(); mctx.moveTo(...a); mctx.lineTo(...b); mctx.stroke();
      mctx.beginPath(); mctx.arc(a[0], a[1], 4 * d, 0, 2 * Math.PI); mctx.stroke();
      mctx.beginPath(); mctx.moveTo(b[0] - 5 * d, b[1]); mctx.lineTo(b[0] + 5 * d, b[1]); mctx.moveTo(b[0], b[1] - 5 * d); mctx.lineTo(b[0], b[1] + 5 * d); mctx.stroke();
      mctx.fillStyle = '#40ff90'; mctx.fillText(String(i + 1), b[0] + 6 * d, b[1] - 3 * d);
    });
    if (T.parPend) {
      const a = fotoDev(T.parPend.f[0], T.parPend.f[1]);
      mctx.strokeStyle = '#ffd040'; mctx.beginPath(); mctx.arc(a[0], a[1], 6 * d, 0, 2 * Math.PI); mctx.stroke();
    }
  }

  function corTemp(t, lo, hi) { const [r, g, b] = cor(0.25 + 0.75 * (t - lo) / ((hi - lo) || 1)); return 'rgb(' + [r, g, b].map(Math.round).join(',') + ')'; }

  function desenhaResultados(lado, dev, d) {
    const R = T.resultado, conds = R.condicoes;
    const todos = []; for (const r of R.linhas) for (const c of conds) if (r.melhor[c]) todos.push(r.melhor[c].max);
    if (!todos.length) return;
    const lo = Math.min(...todos), hi = Math.max(...todos);
    for (const r of R.linhas) {
      if (r.lado !== lado || !r.comp) continue;
      const b = r.comp.bbox;
      const q = [[b.x0, b.y0], [b.x1, b.y0], [b.x1, b.y1], [b.x0, b.y1]].map(p => dev(p[0], p[1]));
      const ref = r.melhor[conds[0]];
      mctx.strokeStyle = ref ? corTemp(ref.max, lo, hi) : '#888'; mctx.lineWidth = 2 * d;
      mctx.beginPath(); q.forEach((p, i) => (i ? mctx.lineTo(...p) : mctx.moveTo(...p))); mctx.closePath(); mctx.stroke();
      const txt = r.des + '  ' + conds.map(c => (r.melhor[c] ? (r.melhor[c].via === 'verso' ? '↕' : '') + r.melhor[c].max.toFixed(1) : '—')).join(' | ');
      const x = Math.min(...q.map(p => p[0])), y = Math.min(...q.map(p => p[1]));
      const w = mctx.measureText(txt).width;
      mctx.fillStyle = 'rgba(0,0,0,0.72)'; mctx.fillRect(x - 2 * d, y - 15 * d, w + 4 * d, 14 * d);
      mctx.fillStyle = '#fff'; mctx.fillText(txt, x, y - 2 * d);
    }
  }

  /* ---------------- interacao no canvas ---------------- */
  let cantoArrastado = null, baixo = null;
  const devDoEvento = e => { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) * dpr(), (e.clientY - r.top) * dpr()]; };

  cv.addEventListener('pointerdown', e => {
    baixo = { x: e.clientX, y: e.clientY };
    const f = T.atual ? foto(T.atual) : null;
    if (T.modo !== 'cantos' || !alinhada(f) || f.pares.length >= 4 || e.button !== 0) return;
    const p = devDoEvento(e);
    const cs = cantosDC(f).map(c => toDev(...ap(f._H, c[0], c[1])));
    const k = cs.findIndex(q => Math.hypot(q[0] - p[0], q[1] - p[1]) < 12 * dpr());
    if (k < 0) return;
    cantoArrastado = k;
    e.stopImmediatePropagation();
    cv.setPointerCapture(e.pointerId);
  }, true);

  cv.addEventListener('pointermove', e => {
    if (cantoArrastado !== null) {
      const f = foto(T.atual);
      f.cantos[cantoArrastado] = screenToBoard(e.clientX, e.clientY);
      recalcula(f); redraw();
      e.stopImmediatePropagation();
      return;
    }
    mostraCursor(e);
  }, true);

  cv.addEventListener('pointerup', e => {
    if (cantoArrastado !== null) { cantoArrastado = null; e.stopImmediatePropagation(); sujo(); atualizaPainel(); return; }
    const b = baixo; baixo = null;
    if (!b || Math.abs(e.clientX - b.x) + Math.abs(e.clientY - b.y) > 4) return;      // foi arrasto
    // o viewer continua recebendo o pointerup (encerra o arrasto dele); so o
    // clique de selecao dele e desviado, pelo pcbClick abaixo
    if (modoDeClique()) cliqueNoModo(screenToBoard(e.clientX, e.clientY), e);
  }, true);

  const modoPoligono = () => T.modo === 'sombra' || T.modo === 'adesivo';
  const modoDeClique = () => T.modo === 'pares' || modoPoligono();
  const pcbClickDoViewer = pcbClick;
  pcbClick = function () {
    if (modoDeClique()) return;
    return pcbClickDoViewer.apply(this, arguments);
  };

  cv.addEventListener('dblclick', e => { if (T.modo !== 'navegar') e.stopImmediatePropagation(); }, true);

  function padSob(x, y) {
    const lado = ladoDaVista(), camadaCobre = lado === 'Bottom' ? IDS.botCobre : IDS.topCobre;
    let melhor = null, dm = 1e9;
    for (const q of S.pcb.pads) {
      if (q.layer !== camadaCobre && q.layer !== IDS.padsVias) continue;
      const a = -q.rot * Math.PI / 180, dx = x - q.x, dy = y - q.y;
      const lx = dx * Math.cos(a) - dy * Math.sin(a), ly = dx * Math.sin(a) + dy * Math.cos(a);
      const dentroPad = Math.abs(lx) <= q.sx / 2 && Math.abs(ly) <= q.sy / 2;
      const dd = Math.hypot(dx, dy);
      if ((dentroPad || dd < 30) && dd < dm) { dm = dd; melhor = q; }
    }
    return melhor;
  }

  function cliqueNoModo(pb, e) {
    const f = foto(T.atual);
    if (!alinhada(f)) { setStatus('Termografia: posicione a foto primeiro (modo Cantos).'); return; }
    const pf = ap(f._Hi, pb[0], pb[1]);
    if (modoPoligono()) {
      if (!T.polyPend) T.polyPend = [];
      if (T.polyPend.length >= 3) {
        const a = toDev(...ap(f._H, T.polyPend[0][0], T.polyPend[0][1])), p = devDoEvento(e);
        if (Math.hypot(a[0] - p[0], a[1] - p[1]) < 10 * dpr()) { fechaPoligono(); return; }
      }
      T.polyPend.push(pf); redraw(); avisoModo();
      return;
    }
    // pares: 1o clique na foto, 2o na placa
    if (!T.parPend) { T.parPend = { f: pf }; redraw(); avisoModo(); return; }
    let p = pb, ref = '';
    if (T.grudar && !e.altKey) {
      const q = padSob(pb[0], pb[1]);
      if (q) { p = [q.x, q.y]; const c = q.comp !== undefined && q.comp !== 0xFFFF ? S.pcb.comps[q.comp] : null; ref = (c ? c.designator + '.' : 'via ') + (q.name || ''); }
    }
    f.pares.push({ f: T.parPend.f, p, ref });
    T.parPend = null;
    recalcula(f); sujo(); atualizaPainel(); redraw(); avisoModo();
  }

  /* Sugestao de nome para um adesivo: o componente selecionado, ou o maior
     componente deste lado sob o centro do adesivo (no dissipador, o chip). */
  function sugereNome(f, poly) {
    if (S.selComp) return S.selComp.designator;
    let cx = 0, cy = 0; poly.forEach(p => { cx += p[0]; cy += p[1]; }); cx /= poly.length; cy /= poly.length;
    const [x, y] = ap(f._H, cx, cy);
    let melhor = null;
    for (const c of S.pcb.comps) {
      if (c.layer !== f.lado || !c.bbox.has(x, y)) continue;
      if (!melhor || c.bbox.w * c.bbox.h > melhor.bbox.w * melhor.bbox.h) melhor = c;
    }
    return melhor ? melhor.designator : '';
  }

  function fechaPoligono() {
    const f = foto(T.atual), poly = T.polyPend;
    T.polyPend = null;
    if (poly && poly.length >= 3) {
      if (T.modo === 'adesivo') {
        const nome = (prompt('Este adesivo mede qual componente? (designador, ex. I5, ou um nome livre, ex. SOM)', sugereNome(f, poly)) || '').trim();
        if (nome) { f.adesivos.push({ nome: nome.toUpperCase(), poly }); incluiNaLista(nome.toUpperCase()); f._v++; sujo(); }
      } else { f.sombras.push(poly); f._v++; sujo(); }
    }
    atualizaPainel(); redraw(); avisoModo();
  }

  function incluiNaLista(nome) {
    if (!listaDesignadores().includes(nome)) T.componentes = T.componentes.replace(/\s*$/, '') + '\n' + nome;
  }

  addEventListener('keydown', e => {
    if (e.target && /INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
    if (modoPoligono() && T.polyPend) {
      if (e.key === 'Enter') { fechaPoligono(); e.preventDefault(); e.stopImmediatePropagation(); }
      else if (e.key === 'Escape') { T.polyPend = null; redraw(); avisoModo(); e.stopImmediatePropagation(); }
      else if (e.key === 'Backspace') { T.polyPend.pop(); redraw(); e.preventDefault(); e.stopImmediatePropagation(); }
    } else if (T.modo === 'pares' && T.parPend && e.key === 'Escape') {
      T.parPend = null; redraw(); avisoModo(); e.stopImmediatePropagation();
    }
  }, true);

  function mostraCursor(e) {
    const el = document.getElementById('termoCursor');
    if (!el || !T.atual) return;
    const f = foto(T.atual), d = T.ir[T.atual];
    if (!alinhada(f) || !d) { el.textContent = ''; return; }
    const pb = screenToBoard(e.clientX, e.clientY), pf = ap(f._Hi, pb[0], pb[1]);
    const r = regIR(f, T.atual), es = r.largura / d.w;
    const i = Math.floor((pf[0] - r.x0) / es), j = Math.floor((pf[1] - r.y0) / es);
    if (i < 0 || j < 0 || i >= d.w || j >= d.h) { el.textContent = 'fora da térmica'; return; }
    const ad = naAdesivo(f, pf[0], pf[1]);
    el.textContent = d.t[j * d.w + i].toFixed(1) + ' °C' + (ad ? '  (adesivo ' + ad + ')' : naSombra(f, pf[0], pf[1]) ? '  (sombra)' : '') +
                     '   foto ' + pf[0].toFixed(0) + ',' + pf[1].toFixed(0);
  }

  /* ---------------- calculo por componente ---------------- */
  function listaDesignadores() {
    return [...new Set(T.componentes.replace(/#.*$/gm, '').split(/[\s,;]+/).map(s => s.trim().toUpperCase()).filter(Boolean))];
  }

  const PRIO_VIA = { adesivo: 0, caixa: 1, verso: 2 };

  async function calcular() {
    const ids = Object.keys(T.fotos).filter(id => alinhada(T.fotos[id]) && !T.fotos[id].descartada);
    if (!ids.length) { setStatus('Termografia: nenhuma foto alinhada ainda.'); return; }
    setStatus('Termografia: lendo ' + ids.length + ' térmica(s)…');
    await Promise.all(ids.map(id => carregarIR(id).catch(() => null)));
    const desig = listaDesignadores();
    const porNome = new Map(S.pcb.comps.map(c => [(c.designator || '').toUpperCase(), c]));
    const conds = [...new Set(ids.map(id => T.fotos[id].condicao))].sort((a, b) => (a === 'com carga' ? -1 : b === 'com carga' ? 1 : a.localeCompare(b)));
    const linhas = desig.map(des => ({ des, comp: porNome.get(des) || null, lado: (porNome.get(des) || {}).layer || '', por: {}, melhor: {} }));
    for (const id of ids) {
      const f = T.fotos[id], d = T.ir[id];
      if (!d) continue;
      const r = regIR(f, id), e = r.largura / d.w;
      const c0 = ap(f._H, f.w / 2, f.h / 2), c1 = ap(f._H, f.w / 2 + e, f.h / 2);
      const mmpx = Math.hypot(c1[0] - c0[0], c1[1] - c0[1]) * MIL_MM;
      // pts: [x, y (placa, mil), T, adesivo|null]. Pixel de adesivo vale mesmo na sombra.
      const pts = [];
      for (let j = 0; j < d.h; j++) for (let i = 0; i < d.w; i++) {
        const u = r.x0 + (i + 0.5) * e, v = r.y0 + (j + 0.5) * e;
        if (u < 0 || v < 0 || u > f.w || v > f.h) continue;
        const ad = naAdesivo(f, u, v);
        if (!ad && naSombra(f, u, v)) continue;
        const b = ap(f._H, u, v); pts.push([b[0], b[1], d.t[j * d.w + i], ad]);
      }
      const nomesAdesivo = new Set(f.adesivos.map(a => a.nome));
      for (const L of linhas) {
        let n = 0, sm = 0, mx = -1e9, sub = false;
        if (nomesAdesivo.has(L.des)) {
          // medido pelo adesivo: so os pixels dele, a caixa do componente nao entra
          for (const p of pts) if (p[3] === L.des) { n++; sm += p[2]; if (p[2] > mx) mx = p[2]; }
          if (!n) continue;
          if (!L.lado) L.lado = f.lado;
          (L.por[f.condicao] = L.por[f.condicao] || []).push({ foto: id, max: mx, media: sm / n, n, mmpx, sub: false, via: 'adesivo' });
          continue;
        }
        if (!L.comp) continue;
        // foto da outra face: mede pelo verso (mesmas coordenadas de placa, leitura atenuada pela PCB)
        const verso = L.comp.layer !== f.lado;
        const b = L.comp.bbox;
        // pixel que esta num adesivo pertence ao componente do adesivo, nao ao vizinho
        for (const p of pts) if (!p[3] && p[0] >= b.x0 && p[0] <= b.x1 && p[1] >= b.y0 && p[1] <= b.y1) { n++; sm += p[2]; if (p[2] > mx) mx = p[2]; }
        if (!n) {   // componente menor que um pixel: pega o pixel mais proximo do centro, se estiver a < 1 pixel
          const cx = (b.x0 + b.x1) / 2, cy = (b.y0 + b.y1) / 2, lim = mmpx / MIL_MM;
          let dm = 1e9, best = null; for (const p of pts) { if (p[3]) continue; const dd = Math.hypot(p[0] - cx, p[1] - cy); if (dd < dm) { dm = dd; best = p; } }
          if (best && dm < lim) { n = 1; sm = mx = best[2]; sub = true; }
        }
        if (!n) continue;
        const reg = { foto: id, max: mx, media: sm / n, n, mmpx, sub, via: verso ? 'verso' : 'caixa' };
        (L.por[f.condicao] = L.por[f.condicao] || []).push(reg);
      }
    }
    for (const L of linhas) for (const c of conds) {
      const l = L.por[c] || [];
      // adesivo vence a caixa, que vence o verso; entre iguais, a foto de melhor resolucao
      l.sort((a, b) => PRIO_VIA[a.via] - PRIO_VIA[b.via] || a.mmpx - b.mmpx || b.n - a.n);
      if (l.length) L.melhor[c] = l[0];
      const v = l.find(o => o.via === 'verso');
      if (v) (L.verso = L.verso || {})[c] = v;
    }
    T.resultado = { condicoes: conds, linhas, quando: new Date() };
    atualizaPainel(); redraw();
    const semDado = linhas.filter(L => !Object.keys(L.melhor).length).map(L => L.des);
    setStatus('Termografia: ' + linhas.length + ' componente(s), ' + ids.length + ' foto(s)' +
              (semDado.length ? ' — sem cobertura: ' + semDado.join(' ') : ''));
  }

  async function exportar() {
    if (!T.resultado) await calcular();
    const R = T.resultado; if (!R) return;
    const n = v => v.toFixed(1).replace('.', ',');
    const cab = ['componente', 'lado', 'descricao'];
    for (const c of R.condicoes) cab.push(c + ' max', c + ' media', c + ' n_px', c + ' mm_px', c + ' via', c + ' foto',
                                          c + ' verso max', c + ' verso foto', c + ' outras fotos (max)');
    const linhas = [cab.join(';')];
    for (const L of R.linhas) {
      const cel = [L.des, L.lado, ((L.comp && L.comp.desc) || '').replace(/;/g, ',')];
      for (const c of R.condicoes) {
        const m = L.melhor[c], v = (L.verso || {})[c];
        const outras = (L.por[c] || []).slice(1).map(o => o.foto.split('/').pop() + '=' + n(o.max) + (o.via === 'verso' ? '(verso)' : '')).join(' ');
        cel.push(m ? n(m.max) : '', m ? n(m.media) : '', m ? m.n + (m.sub ? ' (sub)' : '') : '', m ? n(m.mmpx) : '', m ? m.via : '', m ? m.foto : '',
                 v ? n(v.max) : '', v ? v.foto : '', outras);
      }
      linhas.push(cel.join(';'));
    }
    const r = await enviar('termo/resultado.csv', linhas.join('\r\n') + '\r\n');
    if (r.status === 409) { avisoOutraPasta(r); return; }
    const j = await r.json().catch(() => ({}));
    setStatus(r.ok ? 'Termografia: CSV gravado em ' + j.arquivo : 'Termografia: erro ao gravar CSV');
  }

  /* ---------------- painel ---------------- */
  let painel;
  function montaPainel() {
    const st = document.createElement('style');
    st.textContent = `
#termoPainel{position:absolute;left:8px;top:8px;width:340px;max-height:calc(100% - 16px);overflow:auto;z-index:20;
  background:rgba(22,24,28,0.94);color:#ddd;border:1px solid #444;border-radius:6px;font:12px "Segoe UI",Arial,sans-serif;box-shadow:0 4px 16px #0008}
#termoPainel .cab{display:flex;justify-content:space-between;align-items:center;padding:6px 8px;background:#2b2f36;cursor:move;border-radius:6px 6px 0 0;font-weight:600}
#termoPainel .corpo{padding:6px 8px}
#termoPainel .sec{border-top:1px solid #3a3a3a;padding:6px 0}
#termoPainel .sec:first-child{border-top:0}
#termoPainel .tit{color:#8ab4ff;font-weight:600;margin-bottom:3px}
#termoPainel select,#termoPainel input[type=text],#termoPainel input[type=number],#termoPainel textarea{background:#111;color:#ddd;border:1px solid #555;border-radius:3px;font:12px Consolas,monospace}
#termoPainel button{background:#333a44;color:#ddd;border:1px solid #556;border-radius:3px;padding:2px 7px;cursor:pointer;font:12px "Segoe UI",Arial}
#termoPainel button:hover{background:#435064}
#termoPainel button.on{background:#2d6cdf;color:#fff;border-color:#2d6cdf}
#termoPainel .lin{display:flex;gap:5px;align-items:center;flex-wrap:wrap;margin:3px 0}
#termoPainel table{border-collapse:collapse;width:100%;font:11px Consolas,monospace}
#termoPainel td,#termoPainel th{border-bottom:1px solid #333;padding:2px 3px;text-align:right;white-space:nowrap}
#termoPainel td:first-child,#termoPainel th:first-child{text-align:left}
#termoPainel tr.cl{cursor:pointer} #termoPainel tr.cl:hover{background:#2a3340}
#termoPainel .aviso{color:#ffd040;min-height:15px}
#termoPainel .fraco{color:#888}
#termoPainel .x{padding:0 5px;margin-left:4px}`;
    document.head.appendChild(st);
    painel = document.createElement('div');
    painel.id = 'termoPainel';
    painel.innerHTML = `
<div class="cab"><span>🌡 Termografia</span><span><span id="termoSalvo" class="fraco"></span> <button id="termoRecolhe" title="Recolher">–</button></span></div>
<div class="corpo" id="termoCorpo">
 <div class="sec">
  <div class="lin"><select id="termoFoto" style="flex:1"></select>
    <button id="termoDescarta" title="Tira esta foto da lista, do mosaico e do cálculo. Os arquivos e o alinhamento ficam como estão.">Descartar</button></div>
  <div class="lin"><label class="fraco"><input type="checkbox" id="termoMostraDesc"> mostrar descartadas</label></div>
  <div class="lin">Lado <button data-lado="Top">Top</button><button data-lado="Bottom">Bottom</button>
    &nbsp;Condição <input type="text" id="termoCond" style="width:110px"></div>
 </div>
 <div class="sec">
  <div class="tit">Exibir</div>
  <div class="lin"><button data-cam="foto">Foto</button><button data-cam="termica">Térmica</button><button data-cam="ambas">Ambas</button><button data-cam="nada">Nada</button>
    <label title="Todas as térmicas alinhadas deste lado e desta condição"><input type="checkbox" id="termoMosaico"> mosaico</label></div>
  <div class="lin">Opacidade da foto <input type="range" id="termoOpac" min="0" max="1" step="0.05" style="flex:1"></div>
  <div class="lin">Escala <label><input type="checkbox" id="termoAuto"> auto</label>
    <input type="number" id="termoLo" step="1" style="width:52px"> a <input type="number" id="termoHi" step="1" style="width:52px"> °C</div>
  <div class="lin fraco" id="termoCursor"></div>
 </div>
 <div class="sec">
  <div class="tit">Alinhar</div>
  <div class="lin"><button data-modo="navegar">Navegar</button><button data-modo="cantos">Cantos</button><button data-modo="pares">Pares</button><button data-modo="sombra">Sombra</button><button data-modo="adesivo" title="Região na foto que mede um componente (ex. adesivo sobre o dissipador)">Adesivo</button></div>
  <div class="aviso" id="termoAviso"></div>
  <div class="lin"><button id="termoInicial" title="Põe a foto no meio da tela, para começar">Reposicionar</button>
    <button id="termoGira" title="Gira a foto 90° sobre a placa">Girar 90°</button>
    <label title="O 2º clique do par vai para o centro do pad mais próximo (Alt desliga na hora)"><input type="checkbox" id="termoGrudar"> grudar no pad</label></div>
  <div id="termoPares"></div>
  <div class="lin" id="termoSombras"></div>
  <div id="termoAdesivos"></div>
 </div>
 <div class="sec">
  <div class="tit">Térmica ↔ foto</div>
  <div class="lin">
   <button data-ir="-1,0">◀</button><button data-ir="1,0">▶</button><button data-ir="0,-1">▲</button><button data-ir="0,1">▼</button>
   <button data-ir="esc-">−</button><button data-ir="esc+">+</button><button data-ir="reset" title="Volta ao registro automático">auto</button>
   <span class="fraco">Shift = passo maior</span></div>
  <div class="lin fraco" id="termoReg"></div>
 </div>
 <div class="sec">
  <div class="tit">Componentes <button id="termoCompsArq" class="x" title="Recarrega a lista do componentes.txt da pasta das fotos" style="display:none">↺ componentes.txt</button></div>
  <textarea id="termoComps" rows="5" style="width:100%;box-sizing:border-box"></textarea>
  <div class="lin"><button id="termoCalc">Calcular</button><button id="termoCsv">Gravar CSV</button>
    <label><input type="checkbox" id="termoMarcar"> marcar na placa</label></div>
  <div id="termoTabela"></div>
 </div>
</div>`;
    (cv.parentNode).appendChild(painel);

    // arrastar pelo cabecalho
    const cab = painel.querySelector('.cab');
    cab.addEventListener('pointerdown', e => {
      if (e.target.tagName === 'BUTTON') return;
      const r0 = painel.getBoundingClientRect(), p0 = painel.parentNode.getBoundingClientRect(), x0 = e.clientX, y0 = e.clientY;
      const mv = ev => { painel.style.left = (r0.left - p0.left + ev.clientX - x0) + 'px'; painel.style.top = (r0.top - p0.top + ev.clientY - y0) + 'px'; };
      const up = () => { removeEventListener('pointermove', mv); removeEventListener('pointerup', up); };
      addEventListener('pointermove', mv); addEventListener('pointerup', up);
    });
    painel.addEventListener('wheel', e => e.stopPropagation());
    const q = s => painel.querySelector(s);
    q('#termoRecolhe').onclick = () => { const c = q('#termoCorpo'); const fechado = c.style.display === 'none'; c.style.display = fechado ? '' : 'none'; q('#termoRecolhe').textContent = fechado ? '–' : '+'; };
    q('#termoFoto').onchange = e => selecionar(e.target.value);
    q('#termoDescarta').onclick = () => {
      const id = T.atual; if (!id) return;
      const f = foto(id);
      f.descartada = !f.descartada; f._v++; sujo();
      if (f.descartada && !T.mostrarDescartadas) selecionar('');   // sai da lista: nao fica em cima da placa
      else { atualizaPainel(); redraw(); }
      setStatus('Termografia: ' + id.split('/').pop() + (f.descartada ? ' descartada (os arquivos continuam na pasta)' : ' recuperada'));
    };
    q('#termoMostraDesc').onchange = e => { T.mostrarDescartadas = e.target.checked; atualizaPainel(); };
    painel.querySelectorAll('[data-lado]').forEach(b => b.onclick = () => {
      if (!T.atual) return; const f = foto(T.atual); f.lado = b.dataset.lado; f._v++; aplicaLado(f.lado); sujo(); atualizaPainel();
    });
    q('#termoCond').onchange = e => { if (!T.atual) return; foto(T.atual).condicao = e.target.value.trim() || 'com carga'; sujo(); atualizaPainel(); };
    painel.querySelectorAll('[data-cam]').forEach(b => b.onclick = () => { T.camada = b.dataset.cam; atualizaPainel(); redraw(); });
    q('#termoMosaico').onchange = e => { T.mosaico = e.target.checked; redraw(); };
    q('#termoOpac').oninput = e => { T.opac = parseFloat(e.target.value); redraw(); };
    q('#termoAuto').onchange = e => { T.escala.auto = e.target.checked; T.versaoEscala++; sujo(); redraw(); };
    q('#termoLo').onchange = e => { T.escala.lo = parseFloat(e.target.value); T.escala.auto = false; T.versaoEscala++; sujo(); atualizaPainel(); redraw(); };
    q('#termoHi').onchange = e => { T.escala.hi = parseFloat(e.target.value); T.escala.auto = false; T.versaoEscala++; sujo(); atualizaPainel(); redraw(); };
    painel.querySelectorAll('[data-modo]').forEach(b => b.onclick = () => {
      T.modo = b.dataset.modo; T.parPend = null; T.polyPend = null; atualizaPainel(); avisoModo(); redraw();
    });
    q('#termoInicial').onclick = () => { if (T.atual) { posicaoInicial(foto(T.atual), true); } };
    q('#termoGira').onclick = () => {
      const f = T.atual && foto(T.atual); if (!alinhada(f)) return;
      if (f.pares.length >= 4) { setStatus('Termografia: com 4+ pares quem manda são os pares; apague-os para girar.'); return; }
      f.cantos = [f.cantos[3], f.cantos[0], f.cantos[1], f.cantos[2]]; recalcula(f); sujo(); redraw();
    };
    q('#termoGrudar').onchange = e => { T.grudar = e.target.checked; };
    painel.querySelectorAll('[data-ir]').forEach(b => b.onclick = ev => {
      if (!T.atual) return; const f = foto(T.atual), k = ev.shiftKey ? 10 : 2, a = b.dataset.ir;
      if (a === 'reset') f.ir = null;
      else {
        const r = Object.assign({}, regIR(f, T.atual));
        if (a === 'esc-' || a === 'esc+') {
          const s = (a === 'esc+' ? 1 : -1) * (ev.shiftKey ? 0.02 : 0.005), cx = r.x0 + r.largura / 2, cy = r.y0 + r.largura * 0.375;
          r.largura *= 1 + s; r.x0 = cx - r.largura / 2; r.y0 = cy - r.largura * 0.375;
        } else { const [dx, dy] = a.split(',').map(Number); r.x0 += dx * k; r.y0 += dy * k; }
        f.ir = r;
      }
      f._v++; sujo(); atualizaPainel(); redraw();
    });
    q('#termoComps').onchange = e => { T.componentes = e.target.value; sujo(); };
    q('#termoCompsArq').onclick = async () => {
      const l = await fetch('termo/lista.json', { cache: 'no-store' }).then(r => r.json()).catch(() => ({}));
      if (l.componentes == null) { setStatus('Termografia: não há componentes.txt na pasta.'); return; }
      if (l.componentes.trim() !== T.componentes.trim() && !confirm('Trocar a lista atual pela do componentes.txt?')) return;
      T.componentes = l.componentes; q('#termoComps').value = T.componentes; sujo();
    };
    q('#termoCalc').onclick = () => { T.componentes = q('#termoComps').value; calcular(); };
    q('#termoCsv').onclick = () => { T.componentes = q('#termoComps').value; exportar(); };
    q('#termoMarcar').onchange = e => { T.marcar = e.target.checked; redraw(); };
  }

  function marcaStatusSalvo(t) { const el = document.getElementById('termoSalvo'); if (el) el.textContent = t; }

  function avisoModo() {
    const el = document.getElementById('termoAviso'); if (!el) return;
    const f = T.atual ? foto(T.atual) : null;
    let t = '';
    if (!T.atual) t = 'Escolha uma foto.';
    else if (T.modo === 'cantos') t = f.pares.length >= 4 ? 'Com 4+ pares os cantos seguem os pares.' : 'Arraste as 4 bolinhas até a foto casar com a placa (roda = zoom).';
    else if (T.modo === 'pares') t = T.parPend ? '2) Clique o MESMO ponto na PLACA (Esc cancela).' : '1) Clique um ponto nítido na FOTO (canto de CI, pad, furo).';
    else if (T.modo === 'sombra') t = T.polyPend ? 'Clique os vértices; Enter ou clique no 1º fecha; Backspace desfaz; Esc cancela.' : 'Clique para começar um polígono de sombra.';
    else if (T.modo === 'adesivo') t = T.polyPend ? 'Contorne o adesivo POR DENTRO (sem pegar a borda do metal); Enter fecha.' : 'Contorne na foto o adesivo; ao fechar, diga qual componente ele mede. Vale mesmo dentro de uma sombra.';
    el.textContent = t;
  }

  function residuoMM(f, p) { const q = ap(f._H, p.f[0], p.f[1]); return Math.hypot(q[0] - p.p[0], q[1] - p.p[1]) * MIL_MM; }

  function atualizaPainel() {
    if (!painel) return;
    const q = s => painel.querySelector(s);
    const sel = q('#termoFoto'), atual = T.atual;
    const grupos = {};
    let nDesc = 0;
    for (const p of T.pares) {
      const f = foto(p.id);
      if (f.descartada) { nDesc++; if (!T.mostrarDescartadas && p.id !== atual) continue; }
      (grupos[f.condicao] = grupos[f.condicao] || []).push(p);
    }
    sel.innerHTML = '<option value="">— escolha a foto —</option>' + Object.entries(grupos).map(([c, l]) =>
      '<optgroup label="' + c + '">' + l.map(p => {
        const f = foto(p.id), ok = f.descartada ? '✖ ' : alinhada(f) ? (f.pares.length >= 4 ? '✔✔ ' : '✔ ') : '· ';
        return '<option value="' + p.id + '"' + (p.id === atual ? ' selected' : '') + (p.dc ? '' : ' disabled') + '>' + ok +
          p.ir.split('/').pop() + (p.dc ? '' : ' (sem DC)') + '  ' + f.lado + '  ' + p.hora + '</option>';
      }).join('') + '</optgroup>').join('');
    const f = atual ? foto(atual) : null;
    q('#termoDescarta').textContent = f && f.descartada ? 'Recuperar' : 'Descartar';
    q('#termoDescarta').disabled = !f;
    q('#termoMostraDesc').checked = !!T.mostrarDescartadas;
    q('#termoMostraDesc').parentNode.lastChild.textContent = ' mostrar descartadas' + (nDesc ? ' (' + nDesc + ')' : '');
    painel.querySelectorAll('[data-lado]').forEach(b => b.classList.toggle('on', !!f && f.lado === b.dataset.lado));
    q('#termoCond').value = f ? f.condicao : '';
    painel.querySelectorAll('[data-cam]').forEach(b => b.classList.toggle('on', T.camada === b.dataset.cam));
    painel.querySelectorAll('[data-modo]').forEach(b => b.classList.toggle('on', T.modo === b.dataset.modo));
    q('#termoMosaico').checked = T.mosaico;
    q('#termoOpac').value = T.opac;
    q('#termoAuto').checked = T.escala.auto;
    q('#termoLo').value = T.escala.lo; q('#termoHi').value = T.escala.hi;
    q('#termoGrudar').checked = T.grudar;
    q('#termoMarcar').checked = T.marcar;
    if (document.activeElement !== q('#termoComps')) q('#termoComps').value = T.componentes;

    // pares
    let h = '';
    if (f && f.pares.length) {
      const rs = f.pares.map(p => (f._H && f.pares.length >= 4 ? residuoMM(f, p) : null));
      const val = rs.filter(r => r !== null);
      h += '<div class="fraco">' + f.pares.length + ' par(es)' + (val.length ? ' — resíduo RMS ' +
        Math.sqrt(val.reduce((a, r) => a + r * r, 0) / val.length).toFixed(2) + ' mm, máx ' + Math.max(...val).toFixed(2) + ' mm' +
        (f.pares.length === 4 ? ' — com 4 pares o resíduo é sempre 0: ponha 5+ para medir o erro' : '') : ' (4+ para valer)') + '</div>';
      h += '<table>' + f.pares.map((p, i) => '<tr><td>' + (i + 1) + ' ' + (p.ref || '(livre)') + '</td><td>' +
        (rs[i] !== null ? rs[i].toFixed(2) + ' mm' : '') + '<button class="x" data-delpar="' + i + '">×</button></td></tr>').join('') + '</table>';
    }
    q('#termoPares').innerHTML = h;
    q('#termoPares').querySelectorAll('[data-delpar]').forEach(b => b.onclick = () => {
      f.pares.splice(parseInt(b.dataset.delpar, 10), 1); recalcula(f); sujo(); atualizaPainel(); redraw();
    });
    q('#termoSombras').innerHTML = f ? (f.sombras.length + ' sombra(s) ' + (f.sombras.length ? '<button id="termoSomUlt">apagar última</button><button id="termoSomTodas">apagar todas</button>' : '')) : '';
    if (f && f.sombras.length) {
      q('#termoSomUlt').onclick = () => { f.sombras.pop(); f._v++; sujo(); atualizaPainel(); redraw(); };
      q('#termoSomTodas').onclick = () => { if (confirm('Apagar as ' + f.sombras.length + ' sombras desta foto?')) { f.sombras = []; f._v++; sujo(); atualizaPainel(); redraw(); } };
    }
    q('#termoAdesivos').innerHTML = f && f.adesivos.length ? '<table>' + f.adesivos.map((a, i) =>
      '<tr><td style="color:#00e6ff">◆ ' + a.nome + '</td><td><button class="x" data-renad="' + i + '" title="Renomear">✎</button>' +
      '<button class="x" data-delad="' + i + '" title="Apagar">×</button></td></tr>').join('') + '</table>' : '';
    q('#termoAdesivos').querySelectorAll('[data-delad]').forEach(b => b.onclick = () => {
      f.adesivos.splice(parseInt(b.dataset.delad, 10), 1); f._v++; sujo(); atualizaPainel(); redraw();
    });
    q('#termoAdesivos').querySelectorAll('[data-renad]').forEach(b => b.onclick = () => {
      const a = f.adesivos[parseInt(b.dataset.renad, 10)];
      const nome = (prompt('Componente medido por este adesivo:', a.nome) || '').trim().toUpperCase();
      if (nome) { a.nome = nome; incluiNaLista(nome); f._v++; sujo(); atualizaPainel(); redraw(); }
    });
    if (f) { const r = regIR(f, atual); q('#termoReg').textContent = (f.ir ? 'manual' : 'automático') + ': x0 ' + r.x0.toFixed(0) + '  y0 ' + r.y0.toFixed(0) + '  largura ' + r.largura.toFixed(0) + ' px da foto'; }
    else q('#termoReg').textContent = '';

    // resultados
    const R = T.resultado;
    if (R) {
      const conds = R.condicoes;
      q('#termoTabela').innerHTML = '<table><tr><th>comp</th>' + conds.map(c => '<th title="máx (média) · mm/px">' + c + '</th>').join('') + '</tr>' +
        R.linhas.map((L, i) => '<tr class="cl" data-lin="' + i + '"><td>' + L.des + (L.comp ? '' : ' ?') + ' <span class="fraco">' + (L.lado || '').slice(0, 1) + '</span></td>' +
          conds.map(c => { const m = L.melhor[c], v = (L.verso || {})[c];
            const dica = m ? m.foto + ' · ' + m.n + ' px' + (m.sub ? ' (sub-pixel)' : '') + (m.via === 'verso' ? ' · medido pelo verso' : '') +
                             (v && v !== m ? ' · pelo verso: ' + v.max.toFixed(1) + ' °C (' + v.foto + ')' : '') : 'sem foto cobrindo';
            return '<td title="' + dica + '">' +
            (m ? (m.via === 'adesivo' ? '<span style="color:#00e6ff" title="medido pelo adesivo">◆</span>' : '') +
                 (m.via === 'verso' ? '<span style="color:#ffb000" title="medido pela outra face">↕</span>' : '') + m.max.toFixed(1) + ' <span class="fraco">(' + m.media.toFixed(1) + ') ' + m.mmpx.toFixed(1) + '</span>' : '<span class="fraco">—</span>') + '</td>'; }).join('') + '</tr>').join('') + '</table>';
      q('#termoTabela').querySelectorAll('[data-lin]').forEach(tr => tr.onclick = () => {
        const L = R.linhas[parseInt(tr.dataset.lin, 10)]; if (!L.comp) return;
        if (ladoDaVista() !== L.comp.layer) aplicaLado(L.comp.layer);
        selectComp(L.comp, { zoom: false }); fitPCB(L.comp.bbox);
      });
    } else q('#termoTabela').innerHTML = '';
  }

  /* Foto no meio da tela, sem perspectiva, ocupando ~80% - ponto de partida. */
  function posicaoInicial(f, forcar) {
    if (f.cantos && !forcar) return;
    const r = cv.getBoundingClientRect(), k = 0.8 * Math.min(r.width / f.w, r.height / f.h);
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2, W = f.w * k / 2, Hh = f.h * k / 2;
    f.cantos = [[cx - W, cy - Hh], [cx + W, cy - Hh], [cx + W, cy + Hh], [cx - W, cy + Hh]].map(p => screenToBoard(p[0], p[1]));
    if (forcar) f.pares = [];
    recalcula(f); sujo(); atualizaPainel(); redraw();
  }

  async function selecionar(id) {
    T.parPend = null; T.polyPend = null;
    T.atual = id || null;
    atualizaPainel(); avisoModo();
    if (!id) { redraw(); return; }
    const f = foto(id);
    aplicaLado(f.lado);
    try {
      await carregarFoto(id);
      if (!f.cantos) { posicaoInicial(f); if (T.modo === 'navegar') { T.modo = 'cantos'; avisoModo(); } }
      carregarIR(id).then(() => { atualizaPainel(); redraw(); }).catch(e => setStatus('Termografia: ' + (e.message || e)));
    } catch (e) { setStatus('Termografia: ' + (e.message || e)); }
    atualizaPainel(); redraw();
  }

  // para inspecao pelo console (F12): __termo.T, __termo.recalcula(f), ...
  window.__termo = { T, recalcula, foto, calcular, homografia, ap, atualizaPainel, sujo };

  /* ---------------- inicio ---------------- */
  const drawPCBDoViewer = drawPCB;
  drawPCB = function () {
    const r = drawPCBDoViewer.apply(this, arguments);
    try { atualizaCamada(); } catch (e) { console.error('termoview', e); }
    return r;
  };

  async function inicio() {
    if (!S.pcb) { setTimeout(inicio, 400); return; }
    try {
      const [lista, alin] = await Promise.all([
        fetch('termo/lista.json', { cache: 'no-store' }).then(r => r.json()),
        fetch('termo/alinhamento.json', { cache: 'no-store' }).then(r => r.json()).catch(() => ({})),
      ]);
      T.pares = lista.pares || [];
      T.pasta = lista.pasta || '';
      // lista: a gravada no alinhamento; numa pasta nova, a do componentes.txt; senao vazia
      if (alin.componentes != null) T.componentes = alin.componentes;
      else if (lista.componentes != null) T.componentes = lista.componentes;
      if (alin.escala) T.escala = Object.assign(T.escala, alin.escala);
      for (const [id, g] of Object.entries(alin.fotos || {})) {
        // foto que saiu da pasta: o alinhamento dela fica guardado (volta se o
        // arquivo voltar), mas nao entra na lista, no mosaico nem no calculo
        if (!parDe(id)) { T.orfas[id] = g; continue; }
        const f = foto(id);
        Object.assign(f, { lado: g.lado || 'Top', condicao: g.condicao || f.condicao, cantos: g.cantos || null,
                           pares: g.pares || [], sombras: g.sombras || [], adesivos: g.adesivos || [],
                           ir: g.ir || null, irAuto: g.ir_auto || null, w: g.w || 0, h: g.h || 0, descartada: !!g.descartada });
        recalcula(f);
      }
      // registro do resumo.json ainda nao copiado para o alinhamento: grava uma vez
      const faltaCopia = Object.entries(T.fotos).some(([id, f]) => {
        const r = (parDe(id) || {}).registro;
        return r && (!f.irAuto || f.irAuto.x0 !== r.x0 || f.irAuto.y0 !== r.y0 || f.irAuto.largura !== r.largura);
      });
      montaCamada(); montaPainel(); atualizaPainel(); avisoModo();
      if (lista.componentes != null) painel.querySelector('#termoCompsArq').style.display = '';
      const n = Object.values(T.fotos).filter(alinhada).length;
      marcaStatusSalvo(n ? n + ' alinhada(s)' : '');
      if (faltaCopia && Object.keys(alin.fotos || {}).length) sujo();
      setStatus('Termografia: ' + T.pares.length + ' foto(s) em ' + lista.pasta);
      redraw();
    } catch (e) {
      setStatus('Termografia: não consegui ler a pasta (' + (e.message || e) + ')');
    }
  }
  if (document.readyState === 'complete') setTimeout(inicio, 0);
  else addEventListener('load', () => setTimeout(inicio, 0));
})();
