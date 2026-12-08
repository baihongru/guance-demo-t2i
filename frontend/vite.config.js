import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';

export default defineConfig({
  plugins: [vue(), {
    name: 'public-rum-config',
    configureServer(server) {
      server.middlewares.use('/rum-config.json', (_request, response) => {
        response.setHeader('Content-Type', 'application/json');
        response.setHeader('Cache-Control', 'no-store');
        response.end(process.env.T2I_PUBLIC_RUM_CONFIG || '{"enabled":false}');
      });
    },
  }],
  envDir: false,
  server: {
    host: process.env.T2I_FRONTEND_HOST || '127.0.0.1',
    port: Number(process.env.T2I_FRONTEND_PORT || 5173),
    strictPort: true,
    proxy: { '/api/': { target: process.env.T2I_API_TARGET || 'http://127.0.0.1:8080', changeOrigin: false } },
  },
  build: { sourcemap: false },
});
