import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, type Plugin } from 'vite';

const rootDir = fileURLToPath(new URL('.', import.meta.url));
const INCLUDE = /<!--\s*include:\s*([\w./-]+)\s*-->/g;

// Build-time HTML partials: `<!-- include: src/octo/partials/x.html -->` is
// replaced by that file's contents (recursively), so each page section lives
// in its own file.
function htmlIncludes(): Plugin {
  const expand = (html: string, depth = 0): string => {
    if (depth > 4) throw new Error('html include nesting is too deep');
    return html.replace(INCLUDE, (_, file: string) => expand(readFileSync(resolve(rootDir, file), 'utf8'), depth + 1));
  };
  return {
    name: 'octo-html-includes',
    transformIndexHtml: { order: 'pre', handler: (html) => expand(html) },
    handleHotUpdate({ file, server }) {
      if (file.includes('/src/octo/partials/')) server.ws.send({ type: 'full-reload' });
    },
  };
}

export default defineConfig({
  appType: 'mpa',
  plugins: [htmlIncludes()],
  build: {
    rollupOptions: {
      input: {
        main: resolve(rootDir, 'index.html'),
        signIn: resolve(rootDir, 'sign-in/index.html'),
        signUp: resolve(rootDir, 'sign-up/index.html'),
        connect: resolve(rootDir, 'connect/index.html'),
      },
    },
  },
});
