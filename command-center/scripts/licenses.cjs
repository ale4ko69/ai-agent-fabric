const fs = require('node:fs');
const path = require('node:path');
const lock = JSON.parse(fs.readFileSync('package-lock.json', 'utf8'));
const bundled = JSON.parse(fs.readFileSync('dist/BUNDLE_MODULES.json', 'utf8'));
// These installed transitive packages omit copyright/license text. They are
// excluded only when Rollup confirms no JS contribution and their archives
// contain no CSS inputs. Stop the build if either fact changes.
const excluded = new Set(['node_modules/client-only', 'node_modules/dlv', 'node_modules/use-composed-ref']);
function containsCss(directory) {
  return fs.readdirSync(directory, {withFileTypes:true}).some(entry =>
    entry.isDirectory() ? containsCss(path.join(directory,entry.name)) : entry.name.endsWith('.css'));
}
// Packages whose published archives omit the license file. These copies come
// from the exact upstream release or the matching parent package.
const fallback = {
  'node_modules/@esbuild/win32-x64': 'licenses/esbuild.txt',
  'node_modules/input-otp': 'licenses/input-otp.txt',
};
let output = 'Third-party dependency license inventory\n\n';
for (const [location, entry] of Object.entries(lock.packages).sort(([a],[b])=>a.localeCompare(b))) {
  if (!location) continue;
  if (!entry.license) throw Error(`Missing license declaration: ${location}`);
  const directory = path.resolve(location);
  if (!fs.existsSync(directory) && entry.optional) continue;
  if (!fs.existsSync(directory)) throw Error(`Missing installed dependency: ${location}`);
  if (excluded.has(location)) {
    if (bundled.some(id => id.startsWith(location+'/')) || containsCss(directory))
      throw Error(`Excluded license-unknown package contributes to the build: ${location}`);
    continue;
  }
  output += `\n=== ${location} ${entry.version} (${entry.license}) ===\n`;
  const license = fs.readdirSync(directory).find(name => /^(licen[cs]e|copying)([.\-_]|$)/i.test(name));
  const licensePath = license ? path.join(directory, license) : fallback[location];
  if (!licensePath) throw Error(`Missing license text: ${location}`);
  const terms = fs.readFileSync(licensePath, 'utf8');
  if (!terms.trim()) throw Error(`Empty license text: ${location}`);
  output += terms + '\n';
}
fs.writeFileSync('dist/THIRD_PARTY_LICENSES.txt', output);
