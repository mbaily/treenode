import { defineConfig } from 'vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { resolve } from 'path';

export default defineConfig({
  base: './',
  plugins: [svelte()],
  build: {
    outDir: resolve(__dirname, '../src/treenode/web/static/app'),
    emptyOutDir: true,
    sourcemap: false,
    chunkSizeWarningLimit: 700,
    target: ['es2022', 'safari16', 'chrome110', 'firefox115'],
    rollupOptions: {
      input: resolve(__dirname, 'src/main.ts'),
      output: {
        entryFileNames: 'app.js',
        chunkFileNames: 'chunks/[name]-[hash].js',
        assetFileNames: (info) =>
          info.name && info.name.endsWith('.css') ? 'app.css' : 'assets/[name]-[hash][extname]',
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['src/**/*.test.ts'],
  },
});
