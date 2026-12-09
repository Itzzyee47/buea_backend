// Compress the pipeline's raw chunk GLBs: node tools/optimize.mjs <rawDir> <outDir> <meshopt|draco>
// Called by scripts/p6_export.py. Also used by server/ to optimise uploaded custom assets (single file mode:
// node tools/optimize.mjs <in.glb> <out.glb> meshopt).
import { NodeIO, Logger } from '@gltf-transform/core';
import { ALL_EXTENSIONS } from '@gltf-transform/extensions';
import { dedup, prune, weld, meshopt, draco } from '@gltf-transform/functions';
import { MeshoptEncoder, MeshoptDecoder } from 'meshoptimizer';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';

const [src, dst, mode = 'meshopt'] = process.argv.slice(2);
if (!src || !dst) {
  console.error('usage: node tools/optimize.mjs <rawDir|in.glb> <outDir|out.glb> [meshopt|draco]');
  process.exit(2);
}

await MeshoptEncoder.ready;
await MeshoptDecoder.ready;
const deps = { 'meshopt.encoder': MeshoptEncoder, 'meshopt.decoder': MeshoptDecoder };
if (mode === 'draco') {
  // Optional dependency: npm i draco3dgltf
  const draco3d = (await import('draco3dgltf')).default;
  deps['draco3d.encoder'] = await draco3d.createEncoderModule();
  deps['draco3d.decoder'] = await draco3d.createDecoderModule();
}
const io = new NodeIO().registerExtensions(ALL_EXTENSIONS).registerDependencies(deps);

// 16-bit positions: a 500 m chunk keeps ~8 mm precision, so 4 cm road offsets never z-fight.
// UVs outside [0,1] (tiling road/building atlases) are left as float by quantize().
const compress = mode === 'draco'
  ? draco({ quantizePosition: 16 })
  : meshopt({ encoder: MeshoptEncoder, level: 'medium', quantizePosition: 16, quantizeNormal: 8 });

async function optimizeFile(inFile, outFile) {
  const doc = await io.read(inFile);
  doc.setLogger(new Logger(Logger.Verbosity.WARN));
  // keepAttributes: materials get their textures at runtime (web/src/materials.js), so the GLB materials
  // have no maps and a default prune() would strip every TEXCOORD_0.
  await doc.transform(dedup(), prune({ keepAttributes: true }), weld(), compress);
  await io.write(outFile, doc);
  return [fs.statSync(inFile).size, fs.statSync(outFile).size];
}

if (fs.statSync(src).isFile()) {
  fs.mkdirSync(path.dirname(path.resolve(dst)), { recursive: true });
  const [a, b] = await optimizeFile(src, dst);
  console.log(JSON.stringify({ in: a, out: b }));
} else {
  fs.mkdirSync(dst, { recursive: true });
  const files = fs.readdirSync(src).filter((f) => f.endsWith('.glb'));
  let inBytes = 0, outBytes = 0, next = 0;
  const t0 = Date.now();
  const worker = async () => {
    while (next < files.length) {
      const f = files[next++];
      const [a, b] = await optimizeFile(path.join(src, f), path.join(dst, f));
      inBytes += a; outBytes += b;
    }
  };
  await Promise.all(Array.from({ length: Math.max(2, os.cpus().length) }, worker));
  const mb = (n) => (n / 1048576).toFixed(1);
  console.log(`${mode}: ${files.length} GLBs ${mb(inBytes)} MB -> ${mb(outBytes)} MB in ${((Date.now() - t0) / 1000).toFixed(0)}s`);
}
