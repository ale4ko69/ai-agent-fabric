# License source references

- `input-otp.txt`: https://github.com/guilhermerodz/input-otp/blob/3632450db66703f2455d092c3295c98ed92cef0d/LICENSE, the `gitHead` published for version 1.4.1.
- `esbuild.txt`: the LICENSE.md shipped in the matching `esbuild` 0.25.12 package; its platform package `@esbuild/win32-x64` has the same version. Upstream: https://github.com/evanw/esbuild/blob/v0.25.12/LICENSE.md.

`client-only`, `dlv`, and `use-composed-ref` are installed transitive dependencies
whose published archives omit license text. They are excluded from the notice
inventory only if the reproducible production build's `BUNDLE_MODULES.json`
reports no rendered JavaScript from them and their installed packages have no CSS
files. The build fails if either condition changes. `dlv` is a Tailwind build-time
dependency; the other two come from unused components of the UI package.
