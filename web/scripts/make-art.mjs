#!/usr/bin/env node
// Writes the octo landing page's decorative art into public/:
//   art/tentacle-curl.svg            light-violet curl with sucker rings (hero, close)
//   art/tentacle-curl-on-accent.svg  the same curl for the violet safety band
//   art/tentacle-curl-thin.svg       a thinner curl (radius 22 to 5) for the close section
//   favicon.svg                      the octo mark
//
//   node scripts/make-art.mjs
//
// The tentacle uses the same math as the Figma design: a centreline of three cubic
// Béziers sampled at 60 samples per segment (t = i / 60, 180 samples), a radius that
// tapers linearly by sample from 26 to 6, and a sucker ring at every 12th sample from
// sample 6 to 10 samples before the tip. Figma drew the body as one circle per sample;
// here the body is the envelope of those circles, fitted with cubic Béziers, so the
// file stays a few KB.
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');

// Centreline in page coordinates: base at the bottom-left, curl at the top-right.
const SEGS = [
  [[30, 990], [60, 800], [60, 640], [150, 560]],
  [[150, 560], [230, 490], [300, 560], [250, 620]],
  [[250, 620], [215, 660], [172, 612], [205, 586]],
];
const PER_SEG = 60;
const SAMPLES = SEGS.length * PER_SEG; // 180, indices 0..179; the tip is sample 179
const TIP = SAMPLES - 1;
// Tube radius at the base and the tip; `thin` (the close section) uses 22 and 5.
let R_BASE = 26;
let R_TIP = 6;
const OFFSET = [-4, -513]; // page coordinates -> viewBox 0 0 280 510
const VIEW = [280, 510];
const FIT_TOLERANCE = 0.1; // px, max distance between the fitted outline and the envelope

const add = (a, b) => [a[0] + b[0], a[1] + b[1]];
const sub = (a, b) => [a[0] - b[0], a[1] - b[1]];
const mul = (a, k) => [a[0] * k, a[1] * k];
const len = (a) => Math.hypot(a[0], a[1]);
const unit = (a) => mul(a, 1 / len(a));
const cross = (a, b) => a[0] * b[1] - a[1] * b[0];

function point(seg, t) {
  const [a, b, c, d] = SEGS[seg];
  const u = 1 - t;
  return add(add(mul(a, u * u * u), mul(b, 3 * u * u * t)), add(mul(c, 3 * u * t * t), mul(d, t * t * t)));
}
function deriv(seg, t) {
  const [a, b, c, d] = SEGS[seg];
  const u = 1 - t;
  return add(add(mul(sub(b, a), 3 * u * u), mul(sub(c, b), 6 * u * t)), mul(sub(d, c), 3 * t * t));
}
// Radius tapers linearly with the sample index k = 60 * seg + 60 * t.
const radiusAt = (seg, t) => R_BASE + ((R_TIP - R_BASE) * (PER_SEG * (seg + t))) / TIP;
let DR_DT = ((R_TIP - R_BASE) * PER_SEG) / TIP;
function setRadii(base, tip) { R_BASE = base; R_TIP = tip; DR_DT = ((R_TIP - R_BASE) * PER_SEG) / TIP; }

// One side of the envelope of the circles: P + r(-rho T +/- sqrt(1 - rho^2) N), rho = dr/ds.
// `tangent` overrides the unit tangent and speed (used at segment joins).
function envelope(seg, t, side, tangent) {
  const d = deriv(seg, t);
  const [T, speed] = tangent ?? [unit(d), len(d)];
  const N = [-T[1], T[0]];
  const rho = DR_DT / speed;
  const r = radiusAt(seg, t);
  return add(point(seg, t), mul(add(mul(T, -rho), mul(N, side * Math.sqrt(1 - rho * rho))), r));
}
function envelopeDeriv(seg, t, side) {
  const h = 1e-5;
  const t0 = Math.max(0, t - h);
  const t1 = Math.min(1, t + h);
  return mul(sub(envelope(seg, t1, side), envelope(seg, t0, side)), 1 / (t1 - t0));
}

// Unit tangent and speed at a join, averaged over both sides so the outline stays closed.
function joinTangent(seg) {
  const a = deriv(seg - 1, 1);
  const b = deriv(seg, 0);
  return [unit(add(unit(a), unit(b))), (len(a) + len(b)) / 2];
}

// Fit one side of one segment on [t0, t1] with cubic Béziers (Hermite form), splitting until
// the fit is within tolerance. Returns [p0, c1, c2, p1] pieces in order of increasing t.
// p0 and p1 may sit a fraction of a pixel off the envelope (segment joins); that offset is
// spread linearly over the span before measuring the fit.
function fitSide(seg, t0, t1, side, p0, p1, depth = 0) {
  if (depth > 12) throw new Error(`outline fit did not converge on segment ${seg}`);
  const e0 = sub(p0, envelope(seg, t0, side));
  const e1 = sub(p1, envelope(seg, t1, side));
  const target = (s) => add(envelope(seg, t0 + (t1 - t0) * s, side), add(mul(e0, 1 - s), mul(e1, s)));
  const d0 = envelopeDeriv(seg, t0, side);
  const d1 = envelopeDeriv(seg, t1, side);
  const h = (t1 - t0) / 3;
  const c1 = add(p0, mul(d0, h));
  const c2 = sub(p1, mul(d1, h));
  let err = 0;
  for (let i = 1; i < 8; i++) {
    const s = i / 8;
    const u = 1 - s;
    const b = add(add(mul(p0, u * u * u), mul(c1, 3 * u * u * s)), add(mul(c2, 3 * u * s * s), mul(p1, s * s * s)));
    err = Math.max(err, len(sub(b, target(s))));
  }
  if (err <= FIT_TOLERANCE) return [[p0, c1, c2, p1]];
  const tm = (t0 + t1) / 2;
  const pm = target(0.5);
  return [...fitSide(seg, t0, tm, side, p0, pm, depth + 1), ...fitSide(seg, tm, t1, side, pm, p1, depth + 1)];
}

// The last sample sits at t = 59/60 on the last segment, as in the design.
const lastSeg = SEGS.length - 1;
const tipT = (TIP - lastSeg * PER_SEG) / PER_SEG;
const spans = SEGS.map((_, s) => [s, 0, s === lastSeg ? tipT : 1]);

function sidePieces(side) {
  const pieces = [];
  for (const [seg, t0, t1] of spans) {
    const p0 = envelope(seg, t0, side, seg > 0 ? joinTangent(seg) : undefined);
    const p1 = envelope(seg, t1, side, seg < lastSeg ? joinTangent(seg + 1) : undefined);
    pieces.push(...fitSide(seg, t0, t1, side, p0, p1));
  }
  return pieces;
}

// Cusp check: the inner side must keep moving forward, or the outline would fold.
for (const side of [1, -1]) {
  for (const [seg, t0, t1] of spans) {
    for (let i = 0; i <= 200; i++) {
      const t = t0 + ((t1 - t0) * i) / 200;
      const forward = envelopeDeriv(seg, t, side)[0] * deriv(seg, t)[0] + envelopeDeriv(seg, t, side)[1] * deriv(seg, t)[1];
      if (forward <= 0) throw new Error(`outline folds on side ${side} at segment ${seg}, t ${t.toFixed(3)}`);
    }
  }
}

const fmt = (v) => {
  const s = (Math.round(v * 10) / 10).toFixed(1).replace(/\.0$/, '');
  return s === '-0' ? '0' : s.replace(/^(-?)0\./, '$1.');
};
const pt = (p) => `${fmt(p[0] + OFFSET[0])} ${fmt(p[1] + OFFSET[1])}`;
// Join numbers SVG-style: a space only where the next number has no sign or leading dot to split on.
const nums = (...ps) => ps.map(pt).join(' ').replace(/ (?=-)/g, '');

// A cap as two arcs (each under 180 degrees) from `from` through `mid` to `to` around `centre`.
function cap(centre, r, from, mid, to) {
  const sweep = (a, b) => (cross(sub(a, centre), sub(b, centre)) > 0 ? 1 : 0);
  const rr = fmt(r);
  return `A${rr} ${rr} 0 0 ${sweep(from, mid)} ${nums(mid)}A${rr} ${rr} 0 0 ${sweep(mid, to)} ${nums(to)}`;
}

function bodyPath() {
  const left = sidePieces(1);
  const right = sidePieces(-1).reverse().map(([a, b, c, d]) => [d, c, b, a]);
  const tip = point(lastSeg, tipT);
  const tipT_ = unit(deriv(lastSeg, tipT));
  const base = point(0, 0);
  const baseT = unit(deriv(0, 0));
  let d = `M${nums(left[0][0])}`;
  for (const [, c1, c2, p1] of left) d += `C${nums(c1, c2, p1)}`;
  d += cap(tip, R_TIP, left.at(-1)[3], add(tip, mul(tipT_, R_TIP)), right[0][0]);
  for (const [, c1, c2, p1] of right) d += `C${nums(c1, c2, p1)}`;
  d += cap(base, R_BASE, right.at(-1)[3], sub(base, mul(baseT, R_BASE)), left[0][0]);
  return `${d}Z`;
}

// Sucker rings: every 12th sample from sample 6, stopping 10 samples before the tip.
// The ring's outer diameter is 0.9 x the local radius (Figma strokes inside), so the
// centred 1.5px SVG stroke sits on a circle 0.75px smaller.
const RING_STROKE = 1.5;
function rings() {
  const out = [];
  for (let k = 6; k <= TIP - 10; k += 12) {
    const seg = Math.floor(k / PER_SEG);
    const t = (k % PER_SEG) / PER_SEG;
    const r = 0.45 * radiusAt(seg, t) - RING_STROKE / 2;
    const [x, y] = point(seg, t);
    out.push(`<circle cx="${fmt(x + OFFSET[0])}" cy="${fmt(y + OFFSET[1])}" r="${fmt(r)}"/>`);
  }
  return out.join('');
}

function tentacle({ body, ringFill, ringStroke, ringStrokeOpacity }) {
  const opacity = ringStrokeOpacity == null ? '' : ` stroke-opacity="${ringStrokeOpacity}"`;
  return [
    `<svg xmlns="http://www.w3.org/2000/svg" width="${VIEW[0]}" height="${VIEW[1]}" viewBox="0 0 ${VIEW[0]} ${VIEW[1]}">`,
    `<!-- octo tentacle curl. Generated by scripts/make-art.mjs; edit that, not this file. -->`,
    `<path fill="${body}" d="${bodyPath()}"/>`,
    `<g fill="${ringFill}" stroke="${ringStroke}"${opacity} stroke-width="${RING_STROKE}">${rings()}</g>`,
    `</svg>`,
    '',
  ].join('\n');
}

// The octo mark from the spec, scaled about its centre to fill the 24 x 24 box so it
// still reads in a 16px tab.
const MARK = 'M12 3C7.6 3 5 6.2 5 10c0 2.4 1 4 2.4 5l-2.2 4.6c-.2.6.4 1 .9.6L8.8 17l.8 3.8c.1.6.9.6 1 0l.7-3.4h1.4l.7 3.4c.1.6.9.6 1 0l.8-3.8 2.7 3.2c.5.4 1.1 0 .9-.6L16.6 15c1.4-1 2.4-2.6 2.4-5 0-3.8-2.6-7-7-7z';
const favicon = [
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">',
  '<g transform="translate(12 12) scale(1.24) translate(-12 -12.1)">',
  `<path fill="#5B3CF5" d="${MARK}"/>`,
  '<circle cx="9.6" cy="9.8" r="1.1" fill="#F5F4F9"/><circle cx="14.4" cy="9.8" r="1.1" fill="#F5F4F9"/>',
  '</g>',
  '</svg>',
  '',
].join('\n');

const files = {
  'public/art/tentacle-curl.svg': tentacle({ body: '#DCD7F8', ringFill: '#F5F4F9', ringStroke: '#5B3CF5' }),
  'public/art/tentacle-curl-on-accent.svg': tentacle({ body: '#6F53F6', ringFill: '#5B3CF5', ringStroke: '#FFFFFF', ringStrokeOpacity: '.55' }),
  'public/favicon.svg': favicon,
};
setRadii(22, 5);
files['public/art/tentacle-curl-thin.svg'] = tentacle({ body: '#DCD7F8', ringFill: '#F5F4F9', ringStroke: '#5B3CF5' });
setRadii(26, 6);
for (const [rel, text] of Object.entries(files)) {
  const path = join(ROOT, rel);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, text);
  console.log(`${rel}  ${Buffer.byteLength(text)} bytes`);
}
