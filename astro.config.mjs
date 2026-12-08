import { defineConfig } from 'astro/config';
import sitemap from '@astrojs/sitemap';

export default defineConfig({
  site: 'https://www.eliburgessconsulting.com',
  integrations: [
    sitemap({
      filter: (page) => !page.includes('/booking/manage'),
    }),
  ],
  vite: {
    plugins: [
      {
        name: 'dev-trailing-slash-redirect',
        configureServer(server) {
          server.middlewares.use((req, res, next) => {
            if (!req.url || (req.method !== 'GET' && req.method !== 'HEAD')) return next();
            const [pathname, query] = req.url.split('?');
            const lastSeg = pathname.split('/').pop() || '';
            const isInternal =
              pathname.startsWith('/_') ||
              pathname.startsWith('/@') ||
              pathname.startsWith('/src/') ||
              pathname.startsWith('/node_modules/');
            if (pathname !== '/' && !pathname.endsWith('/') && !isInternal && !lastSeg.includes('.')) {
              res.writeHead(302, { Location: `${pathname}/${query ? `?${query}` : ''}` });
              res.end();
              return;
            }
            next();
          });
        },
      },
    ],
  },
  server: {
    host: '0.0.0.0',
    port: 4321,
  },
});
