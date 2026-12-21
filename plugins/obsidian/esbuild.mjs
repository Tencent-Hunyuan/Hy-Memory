import { build } from "esbuild";
import { copyFile, mkdir } from "node:fs/promises";

const output = "dist/hy-memory";
await mkdir(output, { recursive: true });
await build({
  entryPoints: ["src/main.ts"],
  bundle: true,
  platform: "node",
  format: "cjs",
  target: "es2022",
  external: ["obsidian"],
  outfile: output + "/main.js",
  legalComments: "eof",
});
for (const name of ["manifest.json", "styles.css"]) {
  await copyFile(name, output + "/" + name);
}
