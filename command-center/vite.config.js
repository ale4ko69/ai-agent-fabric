import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'node:path';

// Keep a portable list of modules which actually contributed JS to the bundle.
function bundleInventory() {
  return {name:'bundle-inventory', generateBundle(_options, bundle) {
    const modules = new Set();
    for (const chunk of Object.values(bundle)) if (chunk.type === 'chunk') {
      for (const [id, details] of Object.entries(chunk.modules)) {
        const relative = path.relative(process.cwd(), id).replaceAll('\\', '/');
        if (details.renderedLength > 0 && relative.startsWith('node_modules/')) modules.add(relative);
      }
    }
    this.emitFile({type:'asset',fileName:'BUNDLE_MODULES.json',source:JSON.stringify([...modules].sort(),null,2)+'\n'});
  }};
}
export default defineConfig({plugins:[react(),bundleInventory()], build:{outDir:'dist',emptyOutDir:true,rollupOptions:{output:{entryFileNames:'app.js',chunkFileNames:'chunk-[name].js',assetFileNames:'asset-[name][extname]'}}}});
