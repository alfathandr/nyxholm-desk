/* Membuat ulang components/bundle.js dari components/src. */
import { build } from "esbuild";
const g = { react: "window.React", "react-dom": "window.ReactDOM" };
await build({
  entryPoints: ["components/src/index.js"], outfile: "components/bundle.js", bundle: true, minify: true, format: "iife", globalName: "__nx",
  footer: { js: "window.NyxTrade=__nx;" }, define: { "process.env.NODE_ENV": '"production"' }, jsx: "transform", legalComments: "none",
  plugins: [{ name: "react-global", setup(b) {
    b.onResolve({ filter: /^react(-dom)?$/ }, (a) => ({ path: a.path, namespace: "g" }));
    b.onLoad({ filter: /.*/, namespace: "g" }, (a) => ({ contents: `module.exports=${g[a.path]}` }));
  } }]
});
