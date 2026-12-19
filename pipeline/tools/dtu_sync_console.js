/*
 * ResultHub — DTU result sync. Paste into the DevTools console on https://exam.dtu.ac.in/result.htm
 * (Chrome or Edge) after the page has loaded normally in your browser.
 *
 * What it does:
 *   1. Reads every B.Tech result PDF linked on THIS page (O25_/E26_/SUM26_… *BTECH* files,
 *      regular / RE / REV; skips consolidated lists, notices, M.Tech/MBA/PhD/… ).
 *   2. Adds a green button. Click it and choose  resulthubnsut/pipeline/data/inbox/dtu
 *      (allow "edit files" when Chrome asks). The folder choice is remembered next time.
 *   3. Skips files already in that folder or its processed/ and ignored/ subfolders, and downloads
 *      the rest one at a time (2.5 s apart) straight into the inbox.
 * The pipeline's watch (cron, or Jobs → Watch DTU in the dashboard) then parses and stages them.
 *
 * Re-run it whenever DTU publishes new results: only new files are fetched. It stops by itself if
 * the site starts answering with a verification page instead of PDFs — reload the page, pass the
 * check, paste again.
 */
(() => {
  const DELAY_MS = 2500;
  const ONLY_LATEST_FOLDER = true; // result_2026/ only; set false to include older result_YYYY/ folders
  const NAME_RX = /^(?:O|E|S|SUM)\d{2}_(?:(?:RE|REV)_)?BTECH_[A-Z0-9_]+\.pdf$/i;

  if (location.hostname !== 'exam.dtu.ac.in') {
    console.error('Open https://exam.dtu.ac.in/result.htm and run this there.');
    return;
  }
  if (!window.showDirectoryPicker) {
    console.error('This browser has no folder-access API — use Chrome or Edge.');
    return;
  }

  // 1. B.Tech result links on the page (deduplicated by file name)
  const links = new Map();
  for (const a of document.querySelectorAll('a[href]')) {
    let url;
    try { url = new URL(a.getAttribute('href'), location.href); } catch { continue; }
    if (url.hostname !== location.hostname) continue;
    const name = url.pathname.split('/').pop();
    if (!NAME_RX.test(name) || /CON|CONVO|NOTICE/i.test(name)) continue;
    const folder = url.pathname.split('/').slice(-2, -1)[0] || '';
    if (!links.has(name)) links.set(name, { name, url: url.href, folder });
  }
  let files = [...links.values()];
  if (ONLY_LATEST_FOLDER) {
    const latest = files.map((f) => f.folder).filter((f) => /^result_\d{4}$/.test(f)).sort().pop();
    if (latest) files = files.filter((f) => f.folder === latest);
  }
  console.log(`ResultHub: ${files.length} B.Tech result PDFs listed on this page.`);

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  document.getElementById('resulthub-sync')?.remove();
  const btn = Object.assign(document.createElement('button'), {
    id: 'resulthub-sync',
    textContent: `ResultHub: sync ${files.length} B.Tech PDFs → choose inbox folder`,
  });
  Object.assign(btn.style, {
    position: 'fixed', top: '12px', right: '12px', zIndex: 2147483647, padding: '10px 14px',
    background: '#16a34a', color: '#fff', border: 0, borderRadius: '8px', font: '600 14px system-ui',
    cursor: 'pointer', boxShadow: '0 2px 8px rgba(0,0,0,.3)', maxWidth: '420px', textAlign: 'left',
  });
  document.body.appendChild(btn);
  const status = (t) => { btn.textContent = t; console.log('ResultHub:', t); };

  const namesIn = async (dir) => {
    const out = new Set();
    for await (const [name, handle] of dir.entries()) {
      if (handle.kind === 'file') out.add(name);
      else if (['processed', 'ignored'].includes(name) || /^\d{4}-\d{2}$/.test(name)) {
        for (const n of await namesIn(handle)) out.add(n); // processed/<yyyy-mm>/…
      }
    }
    return out;
  };

  btn.onclick = async () => {
    let dir;
    try {
      dir = await window.showDirectoryPicker({ id: 'resulthub-dtu-inbox', mode: 'readwrite' });
    } catch {
      return status('Folder not chosen — click to try again');
    }
    btn.disabled = true;
    const have = await namesIn(dir);
    const todo = files.filter((f) => !have.has(f.name));
    status(`${todo.length} new of ${files.length} (others already in the inbox)`);

    let ok = 0;
    for (const [i, f] of todo.entries()) {
      try {
        const res = await fetch(f.url, { credentials: 'same-origin' });
        const type = res.headers.get('content-type') || '';
        if (!res.ok || !type.includes('pdf')) {
          status(`Stopped at ${f.name} (HTTP ${res.status}). Reload the page, pass the check, paste again.`);
          btn.disabled = false;
          return;
        }
        const blob = await res.blob();
        const w = await (await dir.getFileHandle(f.name, { create: true })).createWritable();
        await w.write(blob);
        await w.close();
        ok += 1;
        status(`[${i + 1}/${todo.length}] ${f.name} (${Math.round(blob.size / 1024)} KB)`);
      } catch (e) {
        console.warn(`Failed ${f.name}: ${e.message} — re-run to retry.`);
      }
      await sleep(DELAY_MS);
    }
    status(`Done — ${ok} new PDF(s) saved. The pipeline's DTU watch will stage them.`);
    btn.disabled = false;
  };

  console.log('ResultHub: click the green button (top-right) and pick pipeline/data/inbox/dtu');
})();
