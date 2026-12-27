#!/usr/bin/env node
// Draws the pictures octo's GitHub page uses, from the site's own colours, type and tentacle.
//   .github/assets/banner-light.png, banner-dark.png   the top of README.md
//   .github/assets/social-preview.png                  Settings > General > Social preview
//
//   node scripts/make-github-art.mjs      (needs Chrome and the internet, for the typeface)
import { readFileSync } from 'node:fs';
import puppeteer from 'puppeteer-core';

const here = (path) => new URL(path, import.meta.url);
const out = (name) => here(`../../.github/assets/${name}`).pathname;
const curl = readFileSync(here('../public/art/tentacle-curl.svg'), 'utf8');
const mark = readFileSync(here('../public/favicon.svg'), 'utf8');

const LIGHT = { paper: '#f5f4f9', ink: '#15131f', muted: '#6a6680', accent: '#5b3cf5', body: '#dcd7f8', ring: '#f5f4f9', line: '#5b3cf5' };
const DARK = { paper: '#15131f', ink: '#f5f4f9', muted: '#a9a5bd', accent: '#a594ff', body: '#3a2f78', ring: '#15131f', line: '#a594ff' };

const arm = (c, style) => `<div class="arm" style="${style}">${curl
  .replaceAll('#DCD7F8', c.body).replaceAll('#F5F4F9', c.ring).replaceAll('#5B3CF5', c.line)}</div>`;

const page = (c, { height, sub }) => `<!doctype html><meta charset="utf-8">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@500;600&display=block">
<style>
  * { box-sizing: border-box; margin: 0 }
  body { width: 1280px; height: ${height}px; overflow: hidden; position: relative; background: ${c.paper}; color: ${c.ink}; font-family: Geist }
  .text { position: absolute; left: 80px; top: 0; bottom: 0; display: flex; flex-direction: column; justify-content: center }
  .name { display: flex; align-items: center; gap: 12px; font-size: 32px; font-weight: 600; letter-spacing: -0.03em; margin-bottom: 32px }
  .name svg { width: 40px; height: 40px }
  .name svg path { fill: ${c.accent} } .name svg circle { fill: ${c.paper} }
  h1 { font-size: 76px; line-height: 80px; font-weight: 600; letter-spacing: -0.04em }
  h1 b { font-weight: 600; color: ${c.accent} }
  p { margin-top: 28px; width: 640px; font-size: 28px; line-height: 40px; color: ${c.muted} }
  .arm { position: absolute } .arm svg { display: block; width: 100%; height: auto }
</style>
<div class="text"><div class="name">${mark}octo</div>
<h1>You built it.<br>octo <b>keeps it working</b>.</h1>${sub ? `<p>${sub}</p>` : ''}</div>
${arm(c, `width: 250px; right: 40px; top: ${height - 372}px`)}
${arm(c, `width: 170px; right: 262px; top: ${height - 196}px; transform: scaleX(-1)`)}`;

const browser = await puppeteer.launch({
  executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome-stable', args: ['--force-color-profile=srgb'],
});
async function draw(name, html, height, scale) {
  const tab = await browser.newPage();
  await tab.setViewport({ width: 1280, height, deviceScaleFactor: scale });
  await tab.setContent(html, { waitUntil: 'networkidle0' });
  await tab.evaluate(() => document.fonts.ready);
  if (!(await tab.evaluate(() => document.fonts.check('600 76px Geist') && document.fonts.size > 0))) throw new Error('Geist did not load');
  await tab.screenshot({ path: out(name) });
  await tab.close();
}
const SUB = 'It uses your app like a person would, finds what broke, and opens a pull request with the fix.';
await Promise.all([
  draw('banner-light.png', page(LIGHT, { height: 400 }), 400, 2),
  draw('banner-dark.png', page(DARK, { height: 400 }), 400, 2),
  draw('social-preview.png', page(LIGHT, { height: 640, sub: SUB }), 640, 1), // GitHub's size, under its 1 MB limit
]);
await browser.close();
