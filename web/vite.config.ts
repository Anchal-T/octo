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

// Clerk's own links drop the trailing slash (`/sign-up`), and Vite's dev and
// preview servers only serve the page at `/sign-up/`. Redirect the bare paths
// there, as Vercel does with `trailingSlash: true` in vercel.json.
const PAGES = ['/sign-in', '/sign-up', '/connect', '/run', '/app'];
function trailingSlash(): Plugin {
  const redirect = (req: { url?: string }, res: { statusCode: number; setHeader(k: string, v: string): void; end(): void }, next: () => void) => {
    const [path, rest = ''] = (req.url ?? '').split(/(?=[?#])/);
    if (PAGES.includes(path)) {
      res.statusCode = 308;
      res.setHeader('Location', `${path}/${rest}`);
      res.end();
      return;
    }
    next();
  };
  return {
    name: 'octo-trailing-slash',
    configureServer(server) { server.middlewares.use(redirect); },
    configurePreviewServer(server) { server.middlewares.use(redirect); },
  };
}

// Local dev only: with BACKEND_DEV_URL set (e.g. http://127.0.0.1:8003), send
// `/backend/...` to that backend and strip the `/backend` prefix. Unset leaves
// the server config exactly as before.
const backendDevUrl = process.env.BACKEND_DEV_URL;

export default defineConfig({
  appType: 'mpa',
  plugins: [htmlIncludes(), trailingSlash()],
  ...(backendDevUrl
    ? {
        server: {
          proxy: {
            '/backend': {
              target: backendDevUrl,
              changeOrigin: true,
              rewrite: (path: string) => path.replace(/^\/backend/, ''),
            },
          },
        },
      }
    : {}),
  build: {
    rollupOptions: {
      input: {
        main: resolve(rootDir, 'index.html'),
        signIn: resolve(rootDir, 'sign-in/index.html'),
        signUp: resolve(rootDir, 'sign-up/index.html'),
        connect: resolve(rootDir, 'connect/index.html'),
        run: resolve(rootDir, 'run/index.html'),
        app: resolve(rootDir, 'app/index.html'),
        notFound: resolve(rootDir, '404.html'),
      },
    },
  },
});
