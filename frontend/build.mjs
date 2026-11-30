import { copyFile, mkdir } from 'node:fs/promises';
import { build } from 'esbuild';

const vendor = 'static/vendor';
await mkdir(`${vendor}/fonts`, { recursive: true });
const assets = {
  'htmx.org/dist/htmx.min.js': 'htmx.min.js',
  'cytoscape/dist/cytoscape.min.js': 'cytoscape.min.js',
  'frappe-gantt/dist/frappe-gantt.css': 'frappe-gantt.css',
  'frappe-gantt/dist/frappe-gantt.umd.js': 'frappe-gantt.umd.js',
  'frappe-gantt/license.txt': 'frappe-gantt-LICENSE.txt',
  '@floating-ui/core/dist/floating-ui.core.umd.min.js': 'floating-ui.core.min.js',
  '@floating-ui/dom/dist/floating-ui.dom.umd.min.js': 'floating-ui.dom.min.js',
  '@floating-ui/core/LICENSE': 'floating-ui-LICENSE.txt',
  '@fontsource-variable/inter/files/inter-latin-standard-normal.woff2': 'fonts/inter-normal.woff2',
  '@fontsource-variable/inter/files/inter-latin-standard-italic.woff2': 'fonts/inter-italic.woff2',
  '@fontsource-variable/inter/LICENSE': 'fonts/inter-OFL.txt',
  '@fontsource/ibm-plex-mono/files/ibm-plex-mono-latin-500-normal.woff2': 'fonts/ibm-plex-mono-medium.woff2',
  '@fontsource/ibm-plex-mono/LICENSE': 'fonts/ibm-plex-mono-OFL.txt',
};
await Promise.all(Object.entries(assets).map(([source, target]) => copyFile(`node_modules/${source}`, `${vendor}/${target}`)));
await build({ entryPoints: ['frontend/bpm-editor.js'], bundle: true, minify: true,
  outfile: `${vendor}/bpm-editor.js`, loader: { '.woff': 'file', '.woff2': 'file', '.ttf': 'file', '.eot': 'file', '.svg': 'file' },
  legalComments: 'linked', target: ['es2022'] });
await build({ entryPoints: ['frontend/bpm-viewer.js'], bundle: true, minify: true,
  outfile: `${vendor}/bpm-viewer.js`, loader: { '.woff': 'file', '.woff2': 'file', '.ttf': 'file', '.eot': 'file', '.svg': 'file' },
  legalComments: 'linked', target: ['es2022'] });
await copyFile('node_modules/bpmn-js/LICENSE', `${vendor}/bpmn-js-LICENSE.txt`);
await build({ entryPoints: ['frontend/searchable-select.js'], bundle: true, minify: true,
  outfile: 'static/js/searchable-select.js', legalComments: 'linked', target: ['es2022'] });
await copyFile('node_modules/tom-select/LICENSE', `${vendor}/tom-select-LICENSE.txt`);
