/**
 * 组装 GitHub Pages 站点到 site/dist。
 *
 * 不需要打包器：直接复用 app/web 的界面，加上站点专用的 web-backend.js，
 * 再把 npm 安装的 ffmpeg.wasm 运行文件复制到 dist/vendor 下。
 */
import { cp, mkdir, readdir, rm, stat, writeFile } from 'node:fs/promises';
import { dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const siteDir = dirname(fileURLToPath(import.meta.url));
const projectDir = dirname(siteDir);
const webDir = join(projectDir, 'app', 'web');
const dist = join(siteDir, 'dist');

const sharedFiles = ['styles.css', 'app.js', 'favicon.svg'];
const siteFiles = ['index.html', 'online.css', 'web-backend.js', 'coi-serviceworker.js'];

async function copyJsFiles(source, target) {
  await mkdir(target, { recursive: true });
  const entries = await readdir(source, { withFileTypes: true });
  for (const entry of entries) {
    if (entry.isFile() && entry.name.endsWith('.js')) {
      await cp(join(source, entry.name), join(target, entry.name));
    }
  }
}

async function totalBytes(directory) {
  let total = 0;
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const full = join(directory, entry.name);
    if (entry.isDirectory()) total += await totalBytes(full);
    else total += (await stat(full)).size;
  }
  return total;
}

await rm(dist, { recursive: true, force: true });
await mkdir(join(dist, 'vendor', 'ffmpeg'), { recursive: true });
await mkdir(join(dist, 'vendor', 'util'), { recursive: true });
await mkdir(join(dist, 'vendor', 'core'), { recursive: true });
await mkdir(join(dist, 'vendor', 'core-mt'), { recursive: true });

// 本地完整版与在线版共用同一套界面与交互脚本。
for (const name of sharedFiles) {
  await cp(join(webDir, name), join(dist, name));
}
for (const name of siteFiles) {
  await cp(join(siteDir, name), join(dist, name));
}

// 只带运行所需的 ESM 文件，不带 Node 端代码与类型声明。
const nm = join(siteDir, 'node_modules');
await copyJsFiles(join(nm, '@ffmpeg', 'ffmpeg', 'dist', 'esm'), join(dist, 'vendor', 'ffmpeg'));
await copyJsFiles(join(nm, '@ffmpeg', 'util', 'dist', 'esm'), join(dist, 'vendor', 'util'));
for (const name of ['ffmpeg-core.js', 'ffmpeg-core.wasm']) {
  await cp(join(nm, '@ffmpeg', 'core', 'dist', 'esm', name), join(dist, 'vendor', 'core', name));
  await cp(join(nm, '@ffmpeg', 'core-mt', 'dist', 'esm', name), join(dist, 'vendor', 'core-mt', name));
}

// GitHub Pages 对以 _ 开头的文件会做 Jekyll 处理，.nojekyll 用来关闭它。
await writeFile(join(dist, '.nojekyll'), '');

const bytes = await totalBytes(dist);
console.log(`FramePress online build ready: ${relative(projectDir, dist)} (${(bytes / 1024 / 1024).toFixed(1)} MB)`);
